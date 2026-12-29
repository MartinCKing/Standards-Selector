"""Nightly Standards Selector discovery and guarded SOPP refresh.
Only SOPP is an authoritative replacement adapter. Other catalogues are
review-only: discovery is not evidence of completeness or currency.
"""
from contextlib import closing
import argparse, concurrent.futures, datetime as dt, gzip, json, re, shutil, sqlite3, time
from pathlib import Path
from urllib.parse import urljoin, urlsplit, urlunsplit
from urllib.request import Request, urlopen
from lxml import html

CONFIG = {'SOPP': ['FDA_CBER_SOPPs.csv', 'https://www.fda.gov/vaccines-blood-biologics/guidance-compliance-regulatory-information-biologics/biologics-procedures-sopps', '/media/|/vaccines-blood-biologics/']}
FIELDS = "id,acronym,designation,title,abstract,link,source"
SOPP = re.compile(r"^SOPP\s+(\d{4}(?:\.\d+)?)\s*[:–—-]\s*(.+)$", re.I)
EXCLUDE = re.compile(r"\b(?:withdrawn|superseded|obsolete|archived|draft|consultation|concept paper)\b", re.I)

def clean(s):
    return " ".join(s.split())

def norm(url):
    p = urlsplit(url)
    return urlunsplit((p.scheme.lower(), p.netloc.lower(), p.path.rstrip("/"), p.query, ""))

def fetch(url):
    for attempt in range(3):
        try:
            req = Request(url, headers={"User-Agent":"StandardsSelector-CatalogueMonitor/1.0", "Accept":"text/html,application/xhtml+xml"})
            with urlopen(req, timeout=25) as r:
                if "html" not in r.headers.get("Content-Type", "").lower():
                    raise ValueError("Expected HTML catalogue, not document content")
                content = r.read(12_000_001)
                if len(content)>12_000_000: raise ValueError("Catalogue too large")
                return html.fromstring(content), r.geturl()
        except Exception:
            if attempt == 2: raise
            time.sleep(2**attempt)

def links(tree, base, pattern):
    output={}
    for a in tree.xpath("//main//a[@href] | //article//a[@href]"):
        title=clean(a.text_content())
        url=urljoin(base,a.get("href"))
        if urlsplit(url).scheme not in ("https","http") or not re.search(pattern,url,re.I): continue
        if len(title)<8 or EXCLUDE.search(title): continue
        output[norm(url)]={"title":title,"url":url}
    if not output:  # Older catalogues sometimes lack semantic main/article.
        for a in tree.xpath("//a[@href]"):
            title=clean(a.text_content()); url=urljoin(base,a.get("href"))
            if urlsplit(url).scheme in ("https","http") and re.search(pattern,url,re.I) and len(title)>=8 and not EXCLUDE.search(title):
                output[norm(url)]={"title":title,"url":url}
    return list(output.values())

def parse_sopp(tree, base, source, existing):
    # FDA's single official catalogue is organized by named sections.
    sections={m.group(1) for h in tree.xpath("//h2|//h3|//h4") if (m:=re.search(r"Section\s+(8\d{3})", clean(h.text_content()),re.I))}
    if not {"8000","8100","8200","8300","8400"}.issubset(sections):
        raise ValueError("FDA section completeness check failed")
    found={}
    for a in tree.xpath("//a[@href]"):
        m=SOPP.match(clean(a.text_content()))
        if not m: continue
        code,title=m.groups(); url=urljoin(base,a.get("href"))
        if urlsplit(url).hostname not in ("www.fda.gov","fda.gov"): raise ValueError("Unexpected SOPP link host")
        if EXCLUDE.search(title): continue
        if code in found and found[code][4]!=url: raise ValueError("Duplicate SOPP designation")
        found[code]=("SOPP",code,title,"",url,source)
    if len(found)<max(45, int(len(existing)*0.85)):
        raise ValueError(f"Only {len(found)} SOPPs; expected complete catalogue")
    # Guard against source layout dropping a whole section or unexpectedly removing records.
    old={r[2] for r in existing}
    if len(old-set(found))>max(3,int(len(old)*0.10)):
        raise ValueError("Unexpected number of removals; manual investigation required")
    return list(found.values())

def scan(name, existing):
    source,seed,pattern=CONFIG[name]
    result={"name":name,"source":source,"catalogue":seed,"existing":len(existing),"mode":"review-only","candidates":[]}
    try:
        tree,base=fetch(seed)
        if name=="SOPP":
            records=parse_sopp(tree,base,source,existing)
            result.update(mode="validated replacement", records=records, status="ok", found=len(records))
        else:
            candidates=links(tree,base,pattern)
            known={norm(r[5]) for r in existing}
            result.update(status="review" if candidates else "no candidates; existing retained",
                          found=len(candidates), matched=sum(norm(c["url"]) in known for c in candidates),
                          candidates=[c for c in candidates if norm(c["url"]) not in known])
    except Exception as e:
        result.update(status="failed; existing retained", error=str(e), found=0)
    return result

def write_index(c, out):
    stamp=dt.datetime.now(dt.timezone.utc).isoformat()
    c.execute("INSERT OR REPLACE INTO metadata(key,value) VALUES('exported_utc',?)",(stamp,))
    c.commit()
    rows=[list(r) for r in c.execute("SELECT id,acronym,designation,title,'',link,source FROM standards ORDER BY id")]
    with gzip.open(out/"search-index.json.gz","wt",encoding="utf-8",compresslevel=9) as f:
        json.dump({"format":1,"exported":stamp,"rows":rows},f,ensure_ascii=False,separators=(",",":"))

def verify(out):
    with closing(sqlite3.connect(out/"public.sqlite3")) as c:
        assert c.execute("PRAGMA integrity_check").fetchone()==("ok",)
        rows=[list(r) for r in c.execute("SELECT id,acronym,designation,title,'',link,source FROM standards ORDER BY id")]
    with gzip.open(out/"search-index.json.gz","rt",encoding="utf-8") as f:
        index=json.load(f)
    if index["format"]!=1 or index["rows"]!=rows: raise ValueError("SQLite and fast index disagree")

def apply(c, report):
    source=report["source"]
    old={r[2]:r for r in c.execute(f"SELECT {FIELDS} FROM standards WHERE source=?",(source,))}
    if len(old)!=report["existing"]: raise ValueError("Duplicate existing SOPP designations")
    new={r[1]:r for r in report.pop("records")}
    removed=updated=added=0
    for code,row in old.items():
        if code not in new:
            c.execute("DELETE FROM standards WHERE id=?",(row[0],)); removed+=1
        elif tuple(row[1:])!=tuple(new[code]):
            c.execute("UPDATE standards SET acronym=?,designation=?,title=?,abstract=?,link=?,source=? WHERE id=?",(*new[code],row[0]));updated+=1
    for code,row in new.items():
        if code not in old:
            c.execute("INSERT INTO standards(acronym,designation,title,abstract,link,source) VALUES(?,?,?,?,?,?)",row);added+=1
    report.update(added=added,updated=updated,removed=removed)
    return added+updated+removed

def main():
    p=argparse.ArgumentParser()
    p.add_argument("--db",type=Path,default=Path("public.sqlite3"))
    p.add_argument("--output",type=Path,required=True)
    p.add_argument("--source",default="SOPP",choices=["SOPP"])
    p.add_argument("--verify-only",action="store_true")
    a=p.parse_args()
    if a.verify_only: verify(a.output);return
    a.output.mkdir(parents=True,exist_ok=True)
    names=list(CONFIG) if a.source=="All" else [a.source]
    with closing(sqlite3.connect(f"{a.db.resolve().as_uri()}?mode=ro",uri=True)) as c:
        existing={name:c.execute(f"SELECT {FIELDS} FROM standards WHERE source=?",(CONFIG[name][0],)).fetchall() for name in names}
        if not all(existing.values()): raise ValueError("Source label absent; check deployed database")
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        reports=list(pool.map(lambda name:scan(name,existing[name]),names))
    if "SOPP" not in names:
        report={"changed":0,"sources":reports}
        (a.output/"update-report.json").write_text(json.dumps(report,indent=2,ensure_ascii=False),encoding="utf-8")
        for r in reports:
            print(f"{r['name']}: {r['status']} ({r['found']} candidates)")
        return
    output_db=a.output/"public.sqlite3"
    shutil.copy2(a.db,output_db)
    changed=0
    with closing(sqlite3.connect(output_db)) as c:
        for r in reports:
            if r["mode"]=="validated replacement": changed+=apply(c,r)
        c.commit()
        write_index(c,a.output)
    verify(a.output)
    report={"changed":changed,"sources":reports}
    (a.output/"update-report.json").write_text(json.dumps(report,indent=2,ensure_ascii=False),encoding="utf-8")
    print("| Source | Existing | Found | Status |\n|---|---:|---:|---|")
    for r in reports: print(f"| {r['name']} | {r['existing']} | {r['found']} | {r['status']} |")
    if any(r["name"]=="SOPP" and r["status"]!="ok" for r in reports):
        print("::warning::SOPP validation failed; no SOPP data published.")

if __name__=="__main__": main()


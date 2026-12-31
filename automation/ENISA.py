"""Independent ENISA updater; approval-gated publication."""
from contextlib import closing
import argparse, datetime as dt, gzip, hashlib, json, os, re, sqlite3, time, subprocess, tempfile
from pathlib import Path
from urllib.parse import urljoin, urlsplit, urlunsplit, urlencode, parse_qs
from urllib.request import Request, urlopen, build_opener, HTTPRedirectHandler
from urllib.error import HTTPError
from lxml import html
NAME = 'ENISA'
SOURCE = 'Guidance_ENISA.csv'
CATALOGUE = 'https://www.enisa.europa.eu/publications?f%5B0%5D=type%3A515'
LINK_PATTERN = '/articles/|/uploads/|\\.pdf'
BUILTIN = 'enisa-publications-v1'

EXCLUDE = re.compile(r"\b(?:withdrawn|superseded|obsolete|archived|draft|consultation|concept paper)\b", re.I)

def clean(s):
    return " ".join(s.split())

def norm(url):
    p = urlsplit(url)
    return urlunsplit((p.scheme.lower(), p.netloc.lower(), p.path.rstrip("/"), p.query, ""))

def fetch(url, diagnostics=None):
    import requests
    diagnostics = diagnostics if diagnostics is not None else []
    headers = {"User-Agent": "StandardsSelector-CatalogueMonitor/2.0",
               "Accept": "text/html,application/xhtml+xml",
               "Accept-Language": "en", "Cache-Control": "no-cache"}
    def validate(content, final, content_type, status):
        if status != 200: raise ValueError(f"HTTP {status}")
        if urlsplit(final).scheme != "https" or urlsplit(final).hostname not in ("www.enisa.europa.eu", "enisa.europa.eu"):
            raise ValueError("Unexpected catalogue destination")
        if "html" not in content_type.lower(): raise ValueError("Expected HTML catalogue")
        if not content or len(content)>12_000_000: raise ValueError("Empty or oversized catalogue")
        return html.fromstring(content), final
    for method in ("requests", "curl"):
        for attempt in range(1, 4):
            entry = {"method": method, "attempt": attempt}
            diagnostics.append(entry)
            start = time.monotonic()
            try:
                if method == "requests":
                    with requests.get(url, headers=headers, timeout=(10, 25), stream=True) as r:
                        status = r.status_code
                        entry["http_status"] = status
                        if status in (401, 403, 429, 451):
                            raise PermissionError(f"HTTP {status}; access restricted or rate limited")
                        r.raise_for_status()
                        content = bytearray()
                        for chunk in r.iter_content(65536):
                            content.extend(chunk)
                            if len(content)>12_000_000: raise ValueError("Catalogue too large")
                        result = validate(bytes(content), r.url, r.headers.get("Content-Type", ""), status)
                else:
                    with tempfile.TemporaryDirectory() as tmp:
                        target = Path(tmp)/"catalogue.html"
                        cmd = ["curl", "--silent", "--show-error", "--location", "--max-redirs", "5",
                               "--proto", "=https", "--proto-redir", "=https", "--connect-timeout", "10",
                               "--max-time", "40", "--max-filesize", "12000000", "--compressed",
                               "--output", str(target), "--write-out", "%{http_code}\n%{content_type}\n%{url_effective}"]
                        for key, value in headers.items(): cmd.extend(["--header", f"{key}: {value}"])
                        proc = subprocess.run(cmd+[url], capture_output=True, text=True, timeout=45)
                        entry["curl_exit"] = proc.returncode
                        parts = proc.stdout.splitlines()
                        if parts and parts[0].isdigit():
                            status = int(parts[0]); entry["http_status"] = status
                            if status in (401,403,429,451): raise PermissionError(f"HTTP {status}; access restricted or rate limited")
                        if proc.returncode: raise OSError(proc.stderr.strip()[:500] or "curl failed")
                        status, ctype, final = parts
                        result = validate(target.read_bytes(), final, ctype, int(status))
                entry["outcome"] = "success"
                return result
            except PermissionError as exc:
                entry["error"] = str(exc)
                raise
            except Exception as exc:
                entry["error"] = f"{type(exc).__name__}: {exc}"[:500]
                if attempt < 3: time.sleep(2**attempt)
            finally:
                entry["elapsed_seconds"] = round(time.monotonic()-start, 2)
    raise ValueError("Catalogue retrieval failed with requests and curl; inspect retrieval_attempts")



def designation(title):
    for pattern, label in [(r'threat landscape','Threat Landscape'),(r'handbook','Handbook'),(r'overview','Overview'),(r'methodolog','Methodology'),(r'framework','Framework'),(r'toolkit','Toolkit'),(r'checklist','Checklist'),(r'guid(?:e|ance|eline)|(?:good|best) practices|playbook','Guidance'),(r'recommendation','Recommendation'),(r'report','Report'),(r'study','Study')]:
        if re.search(pattern,title,re.I): return label
    return 'Publication'

def parse_page(tree, base):
    # Scope to the all-publications section, not the featured cards.
    headings=tree.xpath('//h2 | //h3 | //h4')
    active=False; rows={}
    for heading in headings:
        if clean(heading.text_content()).lower()=='all publications': active=True; continue
        if not active: continue
        for a in heading.xpath('.//a[@href]'):
            link=norm(urljoin(base,a.get('href'))); u=urlsplit(link)
            if u.scheme!='https' or u.hostname not in ('www.enisa.europa.eu','enisa.europa.eu') or not re.fullmatch(r'/publications/[^/]+',u.path) or u.query: continue
            title=clean(a.text_content())
            if not title: continue
            desc=''
            for card in heading.iterancestors():
                if len(card.xpath('.//h2[a] | .//h3[a] | .//h4[a]'))!=1: break
                parts=[clean(x.text_content()) for x in card.xpath('.//p') if clean(x.text_content())]
                if parts: desc=' '.join(parts); break
            rows[link]=dict(title=title,link=link,abstract=desc)
    if not rows: raise ValueError('No publication cards found after All publications heading')
    return list(rows.values())

def extract(result):
    docs={}; page=0; expected=None
    while page<150:
        url=CATALOGUE+('&page='+str(page) if page else '')
        tree,base=fetch(url,result.setdefault('retrieval_attempts',[]))
        if expected is None:
            m=re.search(r'ENISA Reports\s*\(([\d,]+)\)',clean(tree.text_content()),re.I)
            if not m: raise ValueError('Missing advertised ENISA Reports count')
            expected=int(m.group(1).replace(',',''))
        rows=parse_page(tree,base)
        for row in rows:
            if row['link'] in docs: raise ValueError('Duplicate across pages; pagination not verified')
            docs[row['link']]=row
        page+=1
        result.update(found=len(docs),pages=page,expected=expected)
        if len(docs)==expected: break
        if len(docs)>expected: raise ValueError('More records than advertised; filter may not be applied')
        time.sleep(1)
    if not docs or len(docs)!=expected: raise ValueError('Incomplete catalogue')
    result['candidates']=list(docs.values())
    result['missing_abstracts']=sum(not r['abstract'] for r in docs.values())
    return list(docs.values())

def prepare(dbpath,out,candidates,result):
    changes=[]; updates={}; additions=0
    with closing(sqlite3.connect(dbpath.resolve().as_uri()+'?mode=ro',uri=True)) as src, closing(sqlite3.connect(out/'public.sqlite3')) as db:
        if src.execute('PRAGMA integrity_check').fetchall()!=[('ok',)]: raise ValueError('Input integrity failed')
        src.backup(db)
        sql='SELECT id,acronym,designation,title,abstract,link,source FROM standards ORDER BY id'
        before=db.execute(sql).fetchall(); old=[r for r in before if r[6]==SOURCE]; result['existing']=len(old)
        links={norm(r[5]):r for r in old}
        if len(links)!=len(old): raise ValueError('Duplicate existing ENISA URLs')
        for c in candidates:
            row=(NAME,designation(c['title']),c['title'],c['abstract'],c['link'],SOURCE)
            r=links.get(c['link'])
            if r:
                if r[1:]!=row:
                    db.execute('UPDATE standards SET acronym=?,designation=?,title=?,abstract=?,link=?,source=? WHERE id=? AND source=?',row+(r[0],SOURCE)); updates[r[0]]=(r[0],)+row; changes.append(dict(change='updated',id=r[0],before=r[1:],after=row))
            else:
                db.execute('INSERT INTO standards(acronym,designation,title,abstract,link,source) VALUES(?,?,?,?,?,?)',row); additions+=1; changes.append(dict(change='new',after=row))
        after=db.execute(sql).fetchall(); byid={r[0]:r for r in after}
        if len(after)!=len(before)+additions or any(byid.get(r[0])!=updates.get(r[0],r) for r in before): raise ValueError('Unexpected database change')
        if changes: db.execute("INSERT OR REPLACE INTO metadata(key,value) VALUES('exported_utc',?)",(dt.datetime.now(dt.timezone.utc).isoformat(),))
        db.commit()
        (out/'search-index.json.gz').write_bytes(gzip.compress(json.dumps(payload(db),ensure_ascii=False,separators=(',',':')).encode(),mtime=0))
    verify(out)
    (out/'catalogue-changes.json').write_text(json.dumps(changes,ensure_ascii=False,indent=2))
    result.update(new=additions,updated=len(updates),removed=0,unchanged=len(old)-len(updates),status='validated')
    return len(changes)

def payload(db):
    stamp=db.execute("SELECT value FROM metadata WHERE key='exported_utc'").fetchone()[0]
    return {"format":1,"exported":stamp,"rows":[list(r) for r in db.execute("SELECT id,acronym,designation,title,'',link,source FROM standards ORDER BY id")]}

def verify(out):
    for name in ("public.sqlite3","search-index.json.gz"):
        if (out/name).stat().st_size>=95_000_000: raise ValueError("File approaching GitHub size limit")
    with closing(sqlite3.connect((out/"public.sqlite3").resolve().as_uri()+"?mode=ro",uri=True)) as db:
        if db.execute("PRAGMA integrity_check").fetchall()!=[("ok",)]: raise ValueError("SQLite integrity failed")
        expected=payload(db)
    with gzip.open(out/"search-index.json.gz","rt",encoding="utf-8") as f:
        if json.load(f)!=expected: raise ValueError("Fast-load index mismatch")


def main():
    p=argparse.ArgumentParser(); p.add_argument('--db',type=Path,default=Path('public.sqlite3')); p.add_argument('--output',type=Path,required=True); p.add_argument('--verify-only',action='store_true'); args=p.parse_args()
    if args.verify_only: verify(args.output); return
    out=args.output; out.mkdir(parents=True,exist_ok=True)
    identity=hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
    result=dict(name=NAME,source=SOURCE,catalogue=CATALOGUE,mode=BUILTIN,existing=0,found=0)
    report=dict(eligible=False,changed=0,adapter_id=identity,sources=[result])
    try:
        with closing(sqlite3.connect(args.db.resolve().as_uri()+'?mode=ro',uri=True)) as db: result['existing']=db.execute('SELECT count(*) FROM standards WHERE source=?',(SOURCE,)).fetchone()[0]
        candidates=extract(result); changed=prepare(args.db,out,candidates,result)
        (out/'approval.json').write_text(json.dumps(dict(source=SOURCE,adapter_id=identity),sort_keys=True)+'\n')
        report.update(eligible=True,changed=changed)
    except Exception as exc:
        result.update(status='blocked; existing retained',error=str(exc))
        for n in ('public.sqlite3','search-index.json.gz','approval.json','catalogue-changes.json'): (out/n).unlink(missing_ok=True)
    (out/'update-report.json').write_text(json.dumps(report,ensure_ascii=False,indent=2))
    print(json.dumps({k:v for k,v in result.items() if k!='candidates'},indent=2))
if __name__=='__main__': main()

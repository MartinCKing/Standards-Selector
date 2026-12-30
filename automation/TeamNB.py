"""Mirror the official Team-NB public document tables; approval-gated publication."""
from contextlib import closing
import argparse, datetime as dt, gzip, hashlib, json, re, sqlite3, time
from pathlib import Path
from urllib.parse import urljoin, urlsplit, urlunsplit
from urllib.request import Request, urlopen
from lxml import html
NAME = 'Team-NB'
SOURCE = 'Guidance_Team-NB.csv'
CATALOGUE = 'https://www.team-nb.org/team-nb-documents/'
BUILTIN = 'official-public-document-tables'

EXCLUDE = re.compile(r"\b(?:withdrawn|superseded|obsolete|archived|draft|consultation|concept paper)\b", re.I)

def clean(s):
    return " ".join(s.split())

def norm(url):
    p = urlsplit(url)
    return urlunsplit((p.scheme.lower(), p.netloc.lower(), p.path.rstrip("/"), p.query, ""))

def fetch(url):
    for attempt in range(3):
        try:
            req = Request(url, headers={"User-Agent":"StandardsSelector-CatalogueMonitor/1.0", "Accept":"text/html,application/xhtml+xml", "Cache-Control":"no-cache"})
            with urlopen(req, timeout=25) as r:
                if urlsplit(r.geturl()).hostname not in ('www.team-nb.org','team-nb.org') or urlsplit(r.geturl()).path.rstrip('/')!='/team-nb-documents': raise ValueError('Unexpected catalogue redirect')
                if "html" not in r.headers.get("Content-Type", "").lower():
                    raise ValueError("Expected HTML catalogue, not document content")
                content = r.read(12_000_001)
                if len(content)>12_000_000: raise ValueError("Catalogue too large")
                return html.fromstring(content), r.geturl()
        except Exception:
            if attempt == 2: raise
            time.sleep(2**attempt)

def publication_date(value):
    m=re.fullmatch(r'(\d{1,2})(?:-(\d{1,2}))?/(\d{1,2})/(\d{4})',clean(value))
    if not m: raise ValueError('Missing or invalid publication date: '+value)
    first,last,month,year=m.groups()
    d=dt.date(int(year),int(month),int(last or first))
    if last and int(last)<int(first): raise ValueError('Invalid publication date range')
    return d.isoformat()


def parse_catalogue(tree,base):
    headings=tree.xpath('//*[@id and starts-with(@id,"toggle_")]')
    if not headings: raise ValueError('No Team-NB document accordions')
    sections={}; records={}; inactive=set(); duplicate_count=0; raw_count=0
    for h in headings:
        name=clean(h.text_content())
        if name in sections: raise ValueError('Duplicate catalogue section: '+name)
        y=re.fullmatch(r'Documents (\d{4})',name)
        if name not in ('Team-NB Code of Conduct','Team-NB Positions Papers') and not y: raise ValueError('Unexpected catalogue section: '+name)
        panel=tree.xpath('//*[@id=$id]',id=h.get('id')[7:])
        if len(panel)!=1: raise ValueError('Missing or duplicate accordion contents: '+name)
        tables=panel[0].xpath('.//table')
        if len(tables)!=1: raise ValueError('Expected one complete document table: '+name)
        count=0
        for tr in tables[0].xpath('.//tr'):
            cells=tr.xpath('./td|./th'); anchors=tr.xpath('.//a[@href]')
            if not anchors and not clean(tr.text_content()): continue # blank spacer row
            if len(cells)!=2 or len(anchors)!=1 or not cells[0].xpath('.//a[@href]'): raise ValueError('Malformed catalogue row: '+name)
            a=anchors[0]; title=clean(a.text_content()); date_text=clean(cells[1].text_content()); day=publication_date(date_text)
            url=urljoin(base,a.get('href')); u=urlsplit(url)
            if not title or u.scheme!='https' or u.hostname not in ('www.team-nb.org','team-nb.org') or u.username or u.password or not u.path.startswith('/wp-content/uploads/') or not re.search(r'\.(pdf|docx?|pptx?|xlsx?)$',u.path,re.I): raise ValueError('Unexpected document link: '+url)
            raw_count+=1; count+=1; key=norm(url)
            if EXCLUDE.search(title): inactive.add(key); continue
            category='Code of Conduct' if name=='Team-NB Code of Conduct' else ('List of Position Papers' if re.search(r'List[- ]?Position',title,re.I) else 'Position Paper') if name=='Team-NB Positions Papers' else name
            row=('TEAM-NB',day+' | '+category,title,'Publication date: '+date_text+'; official section: '+name,url,SOURCE)
            if key in records:
                duplicate_count+=1
                # Primary Code/Position sections are listed first; preserve them.
                continue
            records[key]=row
        if not count: raise ValueError('Empty catalogue section: '+name)
        sections[name]=count
    if not {'Team-NB Code of Conduct','Team-NB Positions Papers'}<=sections.keys(): raise ValueError('Current guidance sections absent')
    years=sorted(int(k[-4:]) for k in sections if re.fullmatch(r'Documents \d{4}',k))
    if not years or years!=list(range(years[0],years[-1]+1)) or years[-1]<dt.date.today().year-1: raise ValueError('Annual catalogue sections incomplete')
    if len(records)<70 or len(years)<6 or sections['Team-NB Positions Papers']<20: raise ValueError('Unexpectedly small catalogue; review required')
    # A document explicitly excluded in one section must not survive through another.
    for key in inactive: records.pop(key,None)
    rows=sorted(records.values(),key=lambda r:(r[1][:10],r[2].casefold(),r[4]),reverse=True)
    evidence={'sections':sections,'raw_document_rows':raw_count,'unique_documents':len(rows),'duplicate_links':duplicate_count,'excluded':len(inactive)}
    return rows,inactive,evidence


def extract_builtin(old):
    first=parse_catalogue(*fetch(CATALOGUE))
    time.sleep(3)
    second=parse_catalogue(*fetch(CATALOGUE))
    if first!=second: raise ValueError('Two independent catalogue reads differ; no database update')
    return first


FIELDS = "id,acronym,designation,title,abstract,link,source"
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

def prepare(dbpath,out,old,rows,inactive,match_designation=False):
    key=lambda row: row[1] if match_designation else norm(row[4])
    if not rows or any(len(row)!=6 or row[5]!=SOURCE for row in rows): raise ValueError("Invalid catalogue records")
    new={key(r):r for r in rows}
    if len(new)!=len(rows): raise ValueError("Duplicate current record identity")
    oldkeys={key(r[1:]) for r in old}
    removed=[r for r in old if key(r[1:]) not in new]
    old_documents={norm(r[5]) for r in old if '/wp-content/uploads/' in r[5] and re.search(r'\.(pdf|docx?|pptx?|xlsx?)(?:$|\?)',r[5],re.I)}
    if len(new)<max(70,int(len(old_documents)*0.70)):
        raise ValueError("Catalogue more than 30% smaller than previously listed document count; review required")
    report={"new":0,"updated":0,"removed":0,"unchanged":0,"explicitly_inactive":len(inactive)}
    changes=[]
    with closing(sqlite3.connect(dbpath.resolve().as_uri()+"?mode=ro",uri=True)) as src, closing(sqlite3.connect(out/"public.sqlite3")) as db:
        if src.execute("PRAGMA integrity_check").fetchall()!=[("ok",)]: raise ValueError("Input integrity failed")
        src.backup(db)
        other=db.execute("SELECT * FROM standards WHERE source<>? ORDER BY id",(SOURCE,)).fetchall()
        # Keep stable IDs for matching current records; deduplicate legacy rows.
        used=set()
        for prev in old:
            ident=key(prev[1:])
            if ident not in new or ident in used:
                db.execute("DELETE FROM standards WHERE id=? AND source=?",(prev[0],SOURCE))
                report["removed"]+=1
                changes.append({"change":"removed","before":list(prev[1:])})
            else:
                used.add(ident); row=new[ident]
                if tuple(prev[1:])!=row:
                    db.execute("UPDATE standards SET acronym=?,designation=?,title=?,abstract=?,link=? WHERE id=? AND source=?",(*row[:5],prev[0],SOURCE))
                    report["updated"]+=1;changes.append({"change":"updated","before":list(prev[1:]),"after":list(row)})
                else: report["unchanged"]+=1
        for ident,row in new.items():
            if ident not in used:
                db.execute("INSERT INTO standards(acronym,designation,title,abstract,link,source) VALUES(?,?,?,?,?,?)",row)
                report["new"]+=1;changes.append({"change":"new","after":list(row)})
        if db.execute("SELECT * FROM standards WHERE source<>? ORDER BY id",(SOURCE,)).fetchall()!=other:
            raise ValueError("Another catalogue changed")
        active=db.execute("SELECT acronym,designation,title,abstract,link,source FROM standards WHERE source=?",(SOURCE,)).fetchall()
        if len(active)!=len(new) or {key(r):r for r in active}!=new: raise ValueError("Source reconciliation failed")
        changed=sum(report[x] for x in ("new","updated","removed"))
        if changed:
            db.execute("INSERT OR REPLACE INTO metadata(key,value) VALUES('exported_utc',?)",(dt.datetime.now(dt.timezone.utc).isoformat(),))
        db.commit()
        (out/"search-index.json.gz").write_bytes(gzip.compress(json.dumps(payload(db),ensure_ascii=False,separators=(",",":")).encode(),mtime=0))
    verify(out)
    (out/"catalogue-changes.json").write_text(json.dumps(changes,ensure_ascii=False,indent=2),encoding="utf-8")
    return changed,report

def main():
    p=argparse.ArgumentParser(description=NAME+" independent catalogue updater")
    p.add_argument("--db",type=Path,default=Path("public.sqlite3"))
    p.add_argument("--output",type=Path,required=True)
    p.add_argument("--verify-only",action="store_true")
    args=p.parse_args()
    if args.verify_only: verify(args.output);return
    args.output.mkdir(parents=True,exist_ok=True)
    adapter=BUILTIN
    identity=hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
    result={"name":NAME,"source":SOURCE,"catalogue":CATALOGUE,"mode":adapter,"existing":0,"found":0}
    report={"eligible":False,"changed":0,"adapter_id":identity,"sources":[result]}
    try:
        with closing(sqlite3.connect(args.db.resolve().as_uri()+"?mode=ro",uri=True)) as db:
            old=db.execute(f"SELECT {FIELDS} FROM standards WHERE source=? ORDER BY id",(SOURCE,)).fetchall()
        result["existing"]=len(old)
        if not old: raise ValueError("Existing database source not found")
        rows,inactive,evidence=extract_builtin(old)
        result.update(evidence)
        match_designation=False
        result["found"]=len(rows)
        changed,counts=prepare(args.db,args.output,old,rows,inactive,match_designation)
        result.update(counts,status="validated")
        report.update(eligible=True,changed=changed)
        (args.output/"approval.json").write_text(json.dumps({"source":SOURCE,"adapter_id":identity},sort_keys=True)+"\n",encoding="utf-8")
    except Exception as exc:
        result.update(status="blocked; existing retained",error=str(exc))
        # Do not leave publishable data files after a failed check.
        for n in ("public.sqlite3","search-index.json.gz","approval.json"):
            (args.output/n).unlink(missing_ok=True)
    (args.output/"update-report.json").write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding="utf-8")
    print(json.dumps({k:v for k,v in result.items() if k!="candidates"},ensure_ascii=False,indent=2))

if __name__=="__main__": main()

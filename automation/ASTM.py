"""Independent ASTM updater; approval-gated publication."""
from contextlib import closing
import argparse, csv, datetime as dt, gzip, hashlib, json, os, re, sqlite3, time
from pathlib import Path
from urllib.parse import urlencode, quote, urlsplit, urlunsplit
from urllib.request import Request, urlopen, build_opener, HTTPRedirectHandler
from urllib.error import HTTPError
NAME = 'ASTM'
SOURCE = 'Standards_ASTM.csv'
CATALOGUE = 'https://www.astm.org/'
BUILTIN = 'crossref-discovery'

EXCLUDE = re.compile(r"\b(?:withdrawn|superseded|obsolete|archived|draft|consultation|concept paper)\b", re.I)

def clean(s):
    return " ".join(s.split())

def norm(url):
    p = urlsplit(url)
    return urlunsplit((p.scheme.lower(), p.netloc.lower(), p.path.rstrip("/"), p.query, ""))

CROSSREF = "https://api.crossref.org/works"
LIFE_SCIENCE = re.compile(
    r"medical|surgic|implant|prosthe|orthop|orthot|dental|dentistr|"
    r"pharma|biopharma|biotech|biologic|biomaterial|biocompat|bioassay|"
    r"diagnostic|in vitro|clinical|laboratory|microbiolog|sterili[sz]|"
    r"disinfect|antimicrobial|aseptic|wound|catheter|syringe|needle|"
    r"blood|tissue|cell therap|gene therap|vaccine|health ?care|"
    r"medical device|sterile barrier|packaging|drug deliver|"
    r"personal protective|respirator|surgical mask|cleanroom|"
    r"endotoxin|bioburden|toxicolog|nanomedicine|dialysis|ophthalm",
    re.I,
)

def family(value):
    m=re.search(r"(?i)\b([a-z])0*(\d+)(?:m)?(?=[- /.(]|$)",value)
    return (m.group(1).upper()+str(int(m.group(2)))) if m else ""

QUERIES = (
    "medical", "surgical", "implant", "pharmaceutical", "biotechnology",
    "biological", "biocompatibility", "diagnostic", "sterilization",
    "disinfection", "packaging", "laboratory", "healthcare", "dental",
    "prosthetic", "blood", "tissue", "cell therapy", "microbiology",
    "respirator", "drug delivery", "vaccine",
)
PAGE_SIZE = 100
MAX_PAGES_PER_QUERY = 10

def crossref_page(query,offset):
    args={"filter":"prefix:10.1520,type:standard","query.title":query,
          "select":"DOI,title,type","rows":PAGE_SIZE,"offset":offset}
    email=os.environ.get("CROSSREF_MAILTO","").strip()
    if email: args["mailto"]=email
    req=Request(CROSSREF+"?"+urlencode(args),headers={
        "Accept":"application/json",
        "User-Agent":"StandardsSelector-ASTM/1.0"+(" (mailto:"+email+")" if email else "")})
    for attempt in range(4):
        try:
            with urlopen(req,timeout=65) as r:
                raw=r.read(30_000_001)
                if len(raw)>30_000_000: raise ValueError("Crossref page too large")
                data=json.loads(raw)
            if data.get("status")!="ok": raise ValueError("Crossref response not OK")
            return data["message"]
        except HTTPError as exc:
            if exc.code not in {429,500,502,503,504} or attempt==3: raise
            delay=exc.headers.get("Retry-After","")
            time.sleep(max(2**(attempt+2),min(int(delay),120)) if delay.isdigit() else 2**(attempt+2))
        except OSError:
            if attempt==3: raise
            time.sleep(2**(attempt+2))

def date_parts(record):
    for key in ('published','published-print','published-online','issued'):
        v=record.get(key,{}); parts=v.get('date-parts',[]) if isinstance(v,dict) else []
        if not isinstance(parts,list) or len(parts)!=1 or not isinstance(parts[0],list): continue
        p=parts[0]
        if not 1<=len(p)<=3 or any(type(x) is not int for x in p) or not 1800<=p[0]<=2099: continue
        try: dt.date(p[0],p[1] if len(p)>1 else 1,p[2] if len(p)>2 else 1)
        except ValueError: continue
        return '-'.join([str(p[0])]+[f'{x:02d}' for x in p[1:]])
    return ''


def explicit_publication_date(value):
    if not isinstance(value,str) or not re.fullmatch(r'(?:18|19|20)\d{2}(?:-\d{2}(?:-\d{2})?)?',value): return ''
    try:
        parts=value.split('-');dt.date(int(parts[0]),int(parts[1]) if len(parts)>1 else 1,int(parts[2]) if len(parts)>2 else 1)
    except ValueError: return ''
    return value


def discover(old,out,fetch_page=crossref_page,queries=QUERIES,pause=time.sleep):
    previous={family(r[2]) for r in old}-{""}
    found={}; seen=set(); coverage=[]
    for query in queries:
        group={"query":query,"reported_total":None,"unique_dois":0,"pages":0,
               "coverage":"limited"}
        local=set()
        for page in range(MAX_PAGES_PER_QUERY):
            try:
                response=fetch_page(query,page*PAGE_SIZE)
                batch=response["items"]
                if not isinstance(batch,list): raise ValueError("Invalid Crossref result list")
                if group["reported_total"] is None:
                    group["reported_total"]=int(response["total-results"])
            except (OSError,ValueError,KeyError,TypeError) as exc:
                group["error"]=f"{type(exc).__name__}: {str(exc)[:200]}"
                break
            group["pages"]+=1; before=len(local)
            for record in batch:
                doi=str(record.get("DOI","")).strip()
                if not doi.lower().startswith("10.1520/") or record.get("type")!="standard": continue
                ident=doi.lower()
                local.add(ident); seen.add(ident)
                titles=record.get("title") or []
                title=clean(titles[0]) if titles and isinstance(titles[0],str) else ""
                code=doi.split("/",1)[1].upper()
                if not title: continue
                if not (family(code) in previous or LIFE_SCIENCE.search(title)): continue
                if ident not in found:
                    found[ident]={"designation_hint":code,"title":title,"doi":doi,
                                  "link":"https://doi.org/"+quote(doi,safe="/"),
                                  "status":"unverified","publication_date":date_parts(record),"matched_existing_family":family(code) in previous,
                                  "matched_queries":[]}
                if query not in found[ident]["matched_queries"]:
                    found[ident]["matched_queries"].append(query)
            group["unique_dois"]=len(local)
            print(f"ASTM Crossref {query!r} page {page+1}: {len(local)} distinct; {len(found)} total candidates",flush=True)
            if len(batch)<PAGE_SIZE:
                group["coverage"]="reported count matched" if len(local)==group["reported_total"] else "short response; incomplete"
                break
            if len(local)==before:
                group["coverage"]="repeated page; incomplete";break
            if len(local)>=group["reported_total"]:
                group["coverage"]="reported count matched";break
            pause(1)
        else: group["coverage"]="per-query limit reached; incomplete"
        coverage.append(group)
        pause(1)
    (out/"astm-discovery-coverage.json").write_text(json.dumps(coverage,ensure_ascii=False,indent=2),encoding="utf-8")
    if not found: raise ValueError("No candidate metadata returned; inspect astm-discovery-coverage.json")
    rows=sorted(found.values(),key=lambda x:x["doi"].lower())
    (out/"astm-candidates.json").write_text(json.dumps(rows,ensure_ascii=False,indent=2),encoding="utf-8")
    with (out/"astm-candidates.csv").open("w",newline="",encoding="utf-8-sig") as f:
        w=csv.DictWriter(f,fieldnames=list(rows[0]))
        w.writeheader()
        for row in rows:
            csvrow=dict(row,matched_queries="; ".join(row["matched_queries"]))
            # Protect spreadsheet viewers from formula injection in external strings.
            for key,value in csvrow.items():
                if isinstance(value,str) and value.lstrip().startswith(("=","+","-","@")):
                    csvrow[key]="'"+value
            w.writerow(csvrow)
    return {"found":len(rows),"scanned_dois":len(seen),"queries":len(coverage),
            "complete_queries":sum(g["coverage"]=="reported count matched" for g in coverage),
            "catalogue_complete":False,
            "status":"targeted discovery only; active status unverified; existing retained"}


FIELDS = "id,acronym,designation,title,abstract,link,source"
INACTIVE = {"withdrawn", "superseded", "obsolete", "draft", "archived", "cancelled"}

class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None

def feed_json(url):
    p=urlsplit(url)
    if p.scheme!="https" or not p.hostname or p.username or p.password:
        raise ValueError("Authorized feed must use HTTPS without embedded credentials")
    headers={"Accept":"application/json","User-Agent":"StandardsSelector/1.0"}
    token=os.environ.get("CATALOGUE_FEED_TOKEN")
    if token: headers["Authorization"]="Bearer "+token
    # Do not forward credentials through redirects.
    try:
        with build_opener(NoRedirect()).open(Request(url,headers=headers),timeout=90) as r:
            raw=r.read(40_000_001)
            if len(raw)>40_000_000: raise ValueError("Feed exceeds 40 MB")
    except HTTPError as e:
        raise ValueError(f"Feed HTTP status {e.code}") from None
    except OSError:
        raise ValueError("Authorized feed could not be reached") from None
    return json.loads(raw)

def checked_link(value):
    if not isinstance(value,str) or len(value)>5000: raise ValueError("Invalid document URL")
    p=urlsplit(value)
    if p.scheme!="https" or not p.hostname or p.username or p.password or not (p.hostname=="astm.org" or p.hostname.endswith(".astm.org")):
        raise ValueError("Invalid document URL")
    return value

def parse_feed(data):
    # Contract is an authorized full metadata snapshot of the existing source scope.
    if not isinstance(data,dict) or data.get("format")!=1 or data.get("source")!=SOURCE or data.get("scope")!=SOURCE or data.get("complete") is not True:
        raise ValueError("Feed must explicitly certify full coverage of the existing source scope")
    if not isinstance(data.get("records"),list) or not isinstance(data.get("generated_at"),str):
        raise ValueError("Feed lacks records or generated_at")
    timestamp=dt.datetime.fromisoformat(data["generated_at"].replace("Z","+00:00"))
    now=dt.datetime.now(dt.timezone.utc)
    if timestamp.tzinfo is None or not -dt.timedelta(minutes=10)<=now-timestamp<=dt.timedelta(days=7):
        raise ValueError("Feed timestamp not current (refresh at least weekly)")
    active=[]; inactive=set(); seen=set()
    for row in data["records"]:
        if not isinstance(row,dict): raise ValueError("Invalid feed record")
        link=checked_link(row.get("link")); key=norm(link)
        if key in seen: raise ValueError("Duplicate link in full feed")
        seen.add(key)
        status=row.get("status")
        if status=="transition":
            end=dt.date.fromisoformat(row["valid_until"])
            if end<now.date(): inactive.add(key);continue
        elif status in INACTIVE:
            inactive.add(key);continue
        elif status!="current":
            raise ValueError("Unrecognized or missing document status")
        title=row.get("title");designation=row.get("designation")
        if not isinstance(title,str) or not title.strip() or not isinstance(designation,str) or not designation.strip():
            raise ValueError("Current record missing title or designation")
        acronym=row.get("acronym",NAME);date=explicit_publication_date(row.get("publication_date"));abstract=("Publication date: "+date+"; " if date else "")
        if not all(isinstance(v,str) for v in (acronym,abstract)): raise ValueError("Invalid metadata")
        active.append((acronym,designation,title,abstract,link,SOURCE))
    if not active: raise ValueError("No current records in feed")
    return active,inactive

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
    for prev in old:
        ident=key(prev[1:]);row=new.get(ident)
        if row and row[1]==prev[2] and row[2]==prev[3] and not row[3].startswith('Publication date:') and prev[4].startswith('Publication date:'):
            new[ident]=(*row[:3],prev[4],*row[4:])
    if len(new)!=len(rows): raise ValueError("Duplicate current record identity")
    oldkeys={key(r[1:]) for r in old}
    removed=[r for r in old if key(r[1:]) not in new]
    unconfirmed=sum(norm(r[5]) not in inactive for r in removed)
    if unconfirmed>max(3,int(len(old)*0.15)):
        raise ValueError(f"Too many unconfirmed removals: {unconfirmed}; review required")
    if len(new)<max(1,int((len(old)-sum(norm(r[5]) in inactive for r in old))*0.80)):
        raise ValueError("Catalogue unexpectedly small")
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
    feed=os.environ.get("CATALOGUE_FEED_URL","").strip()
    adapter=("authorized-feed" if feed else BUILTIN)
    identity=hashlib.sha256(Path(__file__).read_bytes()+b"\0"+feed.encode()).hexdigest()
    result={"name":NAME,"source":SOURCE,"catalogue":CATALOGUE,"mode":adapter,"existing":0,"found":0}
    report={"eligible":False,"changed":0,"adapter_id":identity,"sources":[result]}
    try:
        with closing(sqlite3.connect(args.db.resolve().as_uri()+"?mode=ro",uri=True)) as db:
            old=db.execute(f"SELECT {FIELDS} FROM standards WHERE source=? ORDER BY id",(SOURCE,)).fetchall()
        result["existing"]=len(old)
        if not old: raise ValueError("Existing database source not found")
        if feed:
            rows,inactive=parse_feed(feed_json(feed)); match_designation=False
        else:
            result.update(discover(old,args.output))
            report["discovery_only"]=True
            (args.output/"update-report.json").write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding="utf-8")
            print(json.dumps(result,ensure_ascii=False,indent=2))
            return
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

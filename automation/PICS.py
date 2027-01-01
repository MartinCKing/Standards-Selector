"""Independent PICS updater; approval-gated publication."""
from contextlib import closing
import argparse, datetime as dt, gzip, hashlib, json, os, re, shutil, socket, sqlite3, subprocess, tempfile, time
from pathlib import Path
from urllib.parse import urljoin, urlsplit, urlunsplit
from urllib.request import Request, urlopen, build_opener, HTTPRedirectHandler
from urllib.error import HTTPError
from lxml import html
NAME = 'PICS'
SOURCE = 'Guidance_PICS.csv'
CATALOGUE = 'https://picscheme.org/en/publications'
LINK_PATTERN = '/docview/'
BUILTIN = 'PIC/S official public catalogue'

EXCLUDE = re.compile(r"\b(?:withdrawn|superseded|obsolete|archived|draft|consultation)\b", re.I)

def clean(s):
    return " ".join(s.split())

def norm(url):
    p = urlsplit(url.strip())
    if p.hostname in ('picscheme.org','www.picscheme.org') and re.fullmatch(r'/docview/\d+/?',p.path):
        return 'https://picscheme.org'+p.path.rstrip('/')
    return urlunsplit((p.scheme.lower(), p.netloc.lower(), p.path.rstrip("/"), p.query, ""))

def fetch(url, attempt=0):
    # Try normal dual-stack HTTPS, IPv4 on retry, then normal HTTPS again.
    # No alternate IP, proxy or disabled TLS verification.
    host=urlsplit(url).hostname
    try:
        ips=socket.getaddrinfo(host,443,socket.AF_INET,socket.SOCK_STREAM)
        print('PIC/S DNS IPv4:',', '.join(sorted({x[4][0] for x in ips})),flush=True)
    except OSError as exc:
        print('PIC/S IPv4 DNS resolution:',exc,flush=True)
    curl=shutil.which('curl') or shutil.which('curl.exe')
    if curl:
        with tempfile.TemporaryDirectory() as temp:
            body=Path(temp)/'catalogue.html'
            ip_options=['--ipv4'] if attempt==1 else []
            connect=[30,45,60][min(attempt,2)]
            total=connect+45
            print(f'PIC/S HTTPS attempt {attempt+1}: {"IPv4" if ip_options else "normal address selection"}, connect timeout {connect}s',flush=True)
            command=[curl,*ip_options,'--silent','--show-error','--fail','--location','--max-redirs','3','--proto','=https','--proto-redir','=https','--connect-timeout',str(connect),'--max-time',str(total),'--max-filesize','12000000','--user-agent','StandardsSelector-CatalogueMonitor/1.0','--header','Accept: text/html,application/xhtml+xml','--output',str(body),'--write-out','%{http_code}\n%{url_effective}\n%{content_type}\n',url]
            run=subprocess.run(command,capture_output=True,text=True,encoding='utf-8',errors='replace',timeout=total+10)
            if run.returncode: raise OSError(f'HTTPS request failed (curl {run.returncode}): {run.stderr.strip()} {run.stdout.strip()}')
            status,final,ctype=run.stdout.strip().split('\n',2)
            if status!='200' or 'html' not in ctype.lower() or body.stat().st_size>12_000_000: raise ValueError('Unexpected PIC/S HTTPS response: '+run.stdout.strip())
            return html.fromstring(body.read_bytes()),final
    # Standard HTTPS fallback for local computers without curl (not GitHub).
    req=Request(url,headers={'User-Agent':'StandardsSelector-CatalogueMonitor/1.0','Accept':'text/html,application/xhtml+xml'})
    with urlopen(req,timeout=[45,60,75][min(attempt,2)]) as r:
        if 'html' not in r.headers.get('Content-Type','').lower(): raise ValueError('Expected HTML catalogue')
        content=r.read(12_000_001)
        if len(content)>12_000_000: raise ValueError('Catalogue too large')
        return html.fromstring(content),r.geturl()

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
    if p.scheme not in ("http","https") or not p.hostname or p.username or p.password:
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
        acronym=row.get("acronym",NAME);abstract=row.get("abstract","")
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

def pics_rows(tree, base, tab):
    matches=[]
    for table in tree.xpath("//table"):
        headers=[clean(x.text_content()).casefold() for x in table.xpath(".//th")]
        if all(h in headers for h in ("reference","category","section")) and tab.casefold() in headers:
            matches.append(table)
    if len(matches)!=1: raise ValueError("PIC/S expected one "+tab+" publication table")
    rows={}
    for tr in matches[0].xpath(".//tr[td]"):
        cells=tr.xpath("./td")
        if len(cells)!=4: raise ValueError("Malformed PIC/S "+tab+" row: expected four columns")
        # The official HTML includes a literal trailing space, e.g. href="/docview/4768 ".
        # Browsers trim it, but Python urljoin does not. Strip BEFORE URL validation.
        anchors=[a for a in cells[0].xpath(".//a[@href]") if re.fullmatch(r"/docview/\d+/?",urlsplit(urljoin(base,a.get("href").strip())).path)]
        if not anchors: raise ValueError("PIC/S "+tab+" row has no valid document link: "+clean(cells[0].text_content())[:120])
        if len(anchors)!=1: raise ValueError("Ambiguous PIC/S document link")
        a=anchors[0]; raw=urljoin(base,a.get("href").strip()); u=urlsplit(raw)
        if u.scheme not in ('http','https') or u.hostname not in ("picscheme.org","www.picscheme.org") or u.username or u.password: raise ValueError("Unexpected PIC/S host")
        url=norm(raw)
        title=clean(a.text_content()); reference=clean(cells[1].text_content()) or "Publication"
        category=clean(cells[2].text_content());section=clean(cells[3].text_content())
        if not title or not category or not section: raise ValueError("Missing PIC/S document metadata")
        key=norm(url)
        date=clean(a.get('title') or '')
        if not re.fullmatch(r'\d{4}-\d{2}-\d{2}',date): date=''
        if date:
            try: date=dt.date.fromisoformat(date).isoformat()
            except ValueError: date=''
        abstract=('Publication date: '+date+'; ' if date else '')+'Visit the link for more information'
        row=("PIC/S",reference,title,abstract,url,SOURCE)
        if key in rows: raise ValueError("Duplicate PIC/S catalogue document: "+url)
        rows[key]=row
    if not rows: raise ValueError("Empty PIC/S "+tab+" table")
    return rows

def reference_names(reference):
    from zipfile import ZipFile
    if reference.is_dir(): return {p.name for p in reference.iterdir() if p.is_file()}
    if not reference.is_file(): raise ValueError("Missing saved PIC/S reference: "+str(reference))
    with ZipFile(reference) as z:
        names=z.namelist()
        if len(names)!=len(set(names)): raise ValueError("Duplicate names in PIC/S ZIP")
        if len(names)>4 or any(n not in {"Latest.html","All.html","Draft.html","Archives.html"} for n in names):
            raise ValueError("ZIP must contain only the named PIC/S HTML files at its root")
        if any(i.file_size>12_000_000 or i.file_size==0 for i in z.infolist()):
            raise ValueError("Invalid archived HTML file size")
        return set(names)

def reference_page(reference, name):
    from zipfile import ZipFile
    if name not in reference_names(reference): raise ValueError("Missing saved PIC/S page: "+name)
    if reference.is_dir():
        path=reference/name
        if path.stat().st_size>12_000_000: raise ValueError("Saved page exceeds size limit")
        return path.read_bytes()
    with ZipFile(reference) as z: return z.read(name)

def read_tab(tab,suffix,saved_dir=None):
        if saved_dir is not None:
            name=tab+'.html'
            raw=reference_page(saved_dir,name)
            if not raw or len(raw)>12_000_000: raise ValueError('Invalid saved PIC/S page size: '+name)
            tree=html.fromstring(raw); base=CATALOGUE+suffix
            if not any(clean(h.text_content()).casefold()=='publications' for h in tree.xpath('//h1')): raise ValueError('PIC/S publications heading absent in '+name)
            rows=pics_rows(tree,base,tab)
            print(f'PIC/S saved {tab}: {len(rows)} validated document links',flush=True)
            return rows
        for attempt in range(3):
            try:
                tree,base=fetch(CATALOGUE+suffix,attempt)
                if urlsplit(base).hostname not in ('picscheme.org','www.picscheme.org') or urlsplit(base).path.rstrip('/')!='/en/publications': raise ValueError('Unexpected PIC/S catalogue redirect')
                if not any(clean(h.text_content()).casefold()=="publications" for h in tree.xpath("//h1")):
                    raise ValueError("PIC/S publications heading absent")
                rows=pics_rows(tree,base,tab)
                print(f'PIC/S {tab}: {len(rows)} validated document links',flush=True)
                return rows
            except Exception as exc:
                print(f'PIC/S {tab} attempt {attempt+1}/3 failed: {exc}',flush=True)
                if attempt==2: raise
                time.sleep(15*(attempt+1))


def excluded_title(row):
    # Concept papers outside the official Drafts/Archives tabs are published
    # regulatory-development documents, not final GMP requirements. Keep the
    # source title/reference so users can identify them as concept papers.
    return bool(re.search(r"^draft\b|\b(?:superseded|withdrawn|obsolete|archived)\b",row[2],re.I))


def merge_publisher_date(row,oldrow):
    if not oldrow: return row
    new=re.match(r'^Publication date: (\d{4}-\d{2}-\d{2});',row[3])
    old=re.match(r'^Publication date: (\d{4}-\d{2}-\d{2});',oldrow[4] or '')
    if not new or (old and old[1]>=new[1]):
        return (*row[:3],oldrow[4] or row[3],*row[4:])
    rest=re.sub(r'^Publication date: \d{4}-\d{2}-\d{2};\s*','',oldrow[4] or '') or 'Visit the link for more information'
    return (*row[:3],'Publication date: '+new[1]+'; '+rest,*row[4:])


def extract_builtin(old,mode='full',saved_dir=None):
    # Saved files are used only after an explicit manual selection.
    def read(tab,suffix):
        return read_tab(tab,suffix,saved_dir)
    if saved_dir is not None:
        names=reference_names(saved_dir)
        for tab in (('Latest','Draft','Archives') if mode=='latest' else ('All','Draft','Archives')):
            if tab+'.html' not in names: raise ValueError('Missing saved PIC/S '+tab+'.html')
    previous={norm(r[5]):r for r in old}
    if mode=='latest':
        latest=read('Latest','?tri=date')
        if len(latest)<5: raise ValueError('PIC/S Latest unexpectedly small')
        chosen={k:r for k,r in latest.items() if not excluded_title(r)}
        if not chosen: raise ValueError('No eligible latest documents')
        # On an unchanged day only the small Latest page is needed. On a new
        # or changed document, verify the separate status views before adding.
        candidates={k:merge_publisher_date(r,previous.get(k)) for k,r in chosen.items() if k not in previous or merge_publisher_date(r,previous[k])!=tuple(previous[k][1:])}
        excluded=set(latest)-set(chosen)
        if candidates:
            drafts=read('Draft','?tri=draft'); archives=read('Archives','?tri=archives')
            if set(drafts)&set(archives): raise ValueError('PIC/S draft/archive tabs overlap')
            excluded|=set(drafts)|set(archives)
        merged={k:tuple(r[1:]) for k,r in previous.items()}
        for key,row in candidates.items():
            if key in excluded: continue
            oldrow=previous.get(key)
            row=merge_publisher_date(row,oldrow)
            merged[key]=row
        # A partial snapshot is never proof that absent records are obsolete.
        return list(merged.values()),set(),False,{'mode':'latest','latest':len(latest),'eligible_latest':len(set(chosen)-excluded),'candidate_changes':len(set(candidates)-excluded),'catalogue_after':len(merged),'removals':'none; full refresh required'}
    results={tab:read(tab,suffix) for tab,suffix in (("All","?tri=all"),("Draft","?tri=draft"),("Archives","?tri=archives"))}
    full=results["All"]
    if len(full)<100: raise ValueError("PIC/S full catalogue incomplete")
    excluded=set(results["Draft"])|set(results["Archives"])
    if not excluded<=set(full) or set(results['Draft'])&set(results['Archives']): raise ValueError('PIC/S draft/archive tabs disagree with All; no publication')
    # Confirm explicit archive/draft lists; keep new documents only from the official public catalogue.
    active=[];inactive=set(excluded)
    for key,row in full.items():
        if key in excluded or excluded_title(row):
            inactive.add(key);continue
        oldrow=previous.get(key)
        row=merge_publisher_date(row,oldrow)
        active.append(row)
    if len(active)<60: raise ValueError("PIC/S current catalogue incomplete")
    return active,inactive,False,{'all':len(full),'drafts':len(results['Draft']),'archives':len(results['Archives']),'excluded':len(inactive),'current':len(active)}

def main():
    p=argparse.ArgumentParser(description=NAME+" independent catalogue updater")
    p.add_argument("--db",type=Path,default=Path("public.sqlite3"))
    p.add_argument("--output",type=Path,required=True)
    p.add_argument("--verify-only",action="store_true")
    p.add_argument("--mode",choices=('latest','full'),default='full')
    p.add_argument("--saved-reference","--saved-dir",dest="saved_dir",type=Path,help="Explicitly use freshly saved official public HTML directory or ZIP; never automatic")
    args=p.parse_args()
    if args.verify_only: verify(args.output);return
    args.output.mkdir(parents=True,exist_ok=True)
    feed=os.environ.get("CATALOGUE_FEED_URL","").strip()
    if args.saved_dir: feed=''  # Explicit manual snapshot selection wins.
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
        elif BUILTIN!="not-configured":
            rows,inactive,match_designation,evidence=extract_builtin(old,args.mode,args.saved_dir)
            result['catalogue_counts']=evidence
            result['mode']=adapter+' - '+args.mode+(' (manual saved HTML)' if args.saved_dir else ' (live)')
        else:
            # Landing-page discovery is never proof of complete and current coverage.
            try:
                tree,base=fetch(CATALOGUE)
                candidates=links(tree,base,LINK_PATTERN)
                result["found"]=len(candidates)
                result["candidates"]=candidates
            except Exception as exc:
                result["monitor_error"]=type(exc).__name__
            raise ValueError("Complete authorized current-status feed not configured; no database changes")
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

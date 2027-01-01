"""Independent IPEC updater; approval-gated publication."""
from contextlib import closing
import argparse, datetime as dt, gzip, hashlib, json, os, re, sqlite3, time, subprocess, tempfile
from pathlib import Path
from urllib.parse import urljoin, urlsplit, urlunsplit
from urllib.request import Request, urlopen, build_opener, HTTPRedirectHandler
from urllib.error import HTTPError
from lxml import html
NAME = 'IPEC'
SOURCE = 'Guidance_IPEC.csv'
CATALOGUE = 'https://www.ipec-europe.org/guidelines.html'
LINK_PATTERN = '/articles/|/uploads/|\\.pdf'
BUILTIN = 'public-guidelines-additive-v2'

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
        if urlsplit(final).scheme != "https" or urlsplit(final).hostname not in ("www.ipec-europe.org", "ipec-europe.org"):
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


# Public catalogue is a discovery source, not a complete current-status feed.
# Never delete or overwrite legacy metadata using this source.
RESOURCE = re.compile(r"^/ajax_calls/request-resource\.php$")
VERSION = re.compile(r"\bVersion\s*:\s*(\d+(?:\.\d+)*)\b", re.I)
FIRST = re.compile(r"\bFirst publication date\s*:\s*(\d{4})\b", re.I)

def title_key(value):
    return re.sub(r"[^\w]+", " ", value.casefold()).strip()

def resource_url(value, base):
    url = urljoin(base, value)
    p = urlsplit(url)
    if (p.scheme == 'https' and p.netloc.lower() == 'www.ipec-europe.org'
            and RESOURCE.fullmatch(p.path) and re.fullmatch(r'id=\d+', p.query)):
        return norm(url)
    return None

def parse_public(tree, base):
    if urlsplit(base).hostname != 'www.ipec-europe.org':
        raise ValueError('Unexpected public catalogue host')
    headings = tree.xpath('//h1 | //h2 | //h3 | //h4 | //h5 | //h6')
    found = []
    for heading in headings:
        anchors = [(a, resource_url(a.get('href'), base)) for a in heading.xpath('.//a[@href]')]
        anchors = [(a, u) for a, u in anchors if u]
        if not anchors:
            continue
        if len(anchors) != 1:
            raise ValueError('Ambiguous resource heading')
        a, url = anchors[0]
        title = clean(a.text_content())
        # Find the smallest enclosing card with exactly one resource heading.
        context = None
        for parent in heading.iterancestors():
            resource_headings = [h for h in parent.xpath('.//h1 | .//h2 | .//h3 | .//h4 | .//h5 | .//h6')
                if any(resource_url(x.get('href'), base) for x in h.xpath('.//a[@href]'))]
            if len(resource_headings) != 1:
                break
            body = clean(" ".join(parent.itertext()))
            if VERSION.search(body) and FIRST.search(body):
                context = body
        if not context or not title:
            raise ValueError('Resource heading missing catalogue metadata: ' + title)
        versions = VERSION.findall(context)
        first = FIRST.findall(context)
        if len(versions) != 1 or len(first) != 1:
            raise ValueError('Ambiguous version metadata: ' + title)
        # No claim that member-only, ToC or superseded items are current.
        review = bool(EXCLUDE.search(context) or re.search(
            r'new version|general availability|table of contents|\bToC\b|members only|IPEC Europe Members',
            context, re.I))
        found.append(dict(title=title, link=url, version=versions[0],
                          first_publication=first[0], review=review))
    if len(found) < 15 or len({r['link'] for r in found}) != len(found):
        raise ValueError('Public catalogue unexpectedly small or contains duplicate resources')
    return found

def extract_builtin(old, result):
    tree, base = fetch(CATALOGUE, result.setdefault("retrieval_attempts", []))
    candidates = parse_public(tree, base)
    result['candidates'] = candidates
    result['found'] = len(candidates)
    rows = [tuple(r[1:]) for r in old]
    links_seen = {norm(r[4]) for r in rows}
    titles_seen = {title_key(r[2]) for r in rows}
    for c in candidates:
        if c['review']:
            c['decision'] = 'manual review: access or status ambiguity'
        elif c['link'] in links_seen or title_key(c['title']) in titles_seen:
            c['decision'] = 'existing match: retain metadata; review revision manually'
            for i,oldrow in enumerate(rows):
                if norm(oldrow[4])==c['link'] and title_key(oldrow[2])==title_key(c['title']):
                    if not re.search(r'\b(?:First publication date|Publication date|Issue date):',oldrow[3],re.I):
                        rows[i]=(*oldrow[:3],('First publication date: '+c['first_publication']+'; '+oldrow[3]).strip(),*oldrow[4:])
        else:
            c['decision'] = 'proposed addition: public catalogue listing'
            rows.append((NAME, 'Version ' + c['version'], c['title'], 'First publication date: '+c['first_publication'], c['link'], SOURCE))
            links_seen.add(c['link'])
            titles_seen.add(title_key(c['title']))
    result['coverage'] = 'public guidelines only; additive; no current-status certification'
    return rows, set(), False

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
        elif BUILTIN!="not-configured":
            rows,inactive,match_designation=extract_builtin(old, result)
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
        if feed: result["found"]=len(rows)
        changed,counts=prepare(args.db,args.output,old,rows,inactive,match_designation)
        if not feed and (counts["removed"] or counts["updated"]):
            raise ValueError("Public adapter attempted a non-additive change")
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

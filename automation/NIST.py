"""Independent NIST updater; approval-gated publication."""
from contextlib import closing
import argparse, datetime as dt, gzip, hashlib, json, os, re, sqlite3, time
from pathlib import Path
from urllib.parse import urljoin, urlsplit, urlunsplit
from urllib.request import Request, urlopen, build_opener, HTTPRedirectHandler
from urllib.error import HTTPError
from lxml import html
NAME = 'NIST'
SOURCE = 'Standards_NIST.csv'
CATALOGUE = 'https://github.com/usnistgov/NIST-Tech-Pubs/releases/latest'
LINK_PATTERN = '/publications/|nvlpubs.nist.gov/'
BUILTIN = 'official-github-mods-and-csrc-final'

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
    key=lambda row: pubkey(row[1]) if match_designation else norm(row[4])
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

# Official NIST repository + current-status catalogue.
RELEASE = "https://github.com/usnistgov/NIST-Tech-Pubs/releases/latest/download/allrecords-MODS.xml"
CURRENT = "https://csrc.nist.gov/publications/final-pubs"
MODS = "{http://www.loc.gov/mods/v3}"
DOI_RE = re.compile(r"10\.6028/[A-Za-z0-9][A-Za-z0-9._()/+\-]*", re.I)

def download(url, limit, accept):
    for i in range(3):
        try:
            req = Request(url, headers={"User-Agent":"StandardsSelector-NIST/1.0", "Accept":accept})
            with urlopen(req, timeout=180) as r:
                data = r.read(limit+1)
            if len(data)>limit or not data:
                raise ValueError("Invalid download length")
            return data
        except Exception as exc:
            print(f"NIST download attempt {i+1}/3 for {url}: {type(exc).__name__}: {exc}",flush=True)
            if i==2: raise ValueError(f"Download failed for {url}: {exc}") from exc
            time.sleep(5*(i+1))

def release_asset_host(url):
    p=urlsplit(url)
    host=(p.hostname or "").lower()
    return (p.scheme=="https" and not p.username and not p.password and
            (host=="github.com" or host.endswith(".githubusercontent.com") or
             host=="github-production-release-asset-2e65be.s3.amazonaws.com"))

class ReleaseRedirect(HTTPRedirectHandler):
    def __init__(self):
        self.tag=None
        super().__init__()
    def redirect_request(self,req,fp,code,msg,headers,newurl):
        from urllib.parse import unquote
        if not release_asset_host(newurl):
            raise ValueError("Unexpected NIST release download redirect host")
        p=urlsplit(newurl)
        if p.hostname=="github.com":
            match=re.fullmatch(r"/usnistgov/NIST-Tech-Pubs/releases/download/([^/]+)/allrecords-MODS\.xml",p.path)
            if not match: raise ValueError("Unexpected NIST release redirect path")
            self.tag=unquote(match.group(1))
        return super().redirect_request(req,fp,code,msg,headers,newurl)

def release_xml():
    # GitHub's documented latest-release asset URL avoids unauthenticated
    # REST API quotas. It resolves dynamically; never hardcode a release tag.
    limit=250_000_000
    for attempt in range(3):
        try:
            redirect=ReleaseRedirect()
            opener=build_opener(redirect)
            req=Request(RELEASE,headers={"User-Agent":"StandardsSelector-NIST/1.1","Accept":"application/xml,application/octet-stream"})
            with opener.open(req,timeout=180) as r:
                if not release_asset_host(r.geturl()):
                    raise ValueError("Unexpected final NIST release asset host")
                ct=r.headers.get("Content-Type","").lower()
                if "html" in ct or "json" in ct: raise ValueError("Expected XML asset, not an HTML or JSON response")
                claimed=r.headers.get("Content-Length")
                if claimed and (int(claimed)<1 or int(claimed)>limit):
                    raise ValueError("Invalid NIST release asset Content-Length")
                raw=r.read(limit+1)
                if not raw or len(raw)>limit: raise ValueError("Invalid NIST release asset length")
                if claimed and len(raw)!=int(claimed): raise ValueError("Incomplete NIST release asset")
            tag=redirect.tag or "latest (tag not exposed by redirect)"
            print(f"NIST direct release download: {tag}; {len(raw)} bytes; SHA256 {hashlib.sha256(raw).hexdigest()}",flush=True)
            # XML parsing and minimum catalogue count provide further checks.
            return raw,tag
        except Exception as exc:
            # Do not print signed CDN URLs or headers.
            reason=f"HTTP {exc.code}: {exc.reason}" if isinstance(exc,HTTPError) else (str(exc) if isinstance(exc,ValueError) else type(exc).__name__)
            print(f"NIST direct release attempt {attempt+1}/3 failed: {reason}",flush=True)
            if attempt==2:
                raise ValueError(f"NIST direct release download failed: {reason}") from exc
            time.sleep(10*(attempt+1))

def xmltext(el):
    return clean(" ".join(el.itertext())) if el is not None else ""

def doi_value(value):
    match=DOI_RE.search(value or "")
    return match.group().rstrip(".,;").lower() if match else ""

def pubkey(value):
    # Canonical identity, preserving revision/edition numbers.
    s=value.lower().replace("revision","r").replace("rev.","r").replace("rev-","r")
    s=re.sub(r"^10\.6028/","",s)
    s=re.sub(r"^(?:nist|nbs)[.\s_-]+","",s)
    return re.sub(r"[^a-z0-9]","",s)

def csrc_ident(url):
    path=urlsplit(url).path.lower().strip("/")
    path=re.sub(r"^(?:pubs|publications/detail)/","",path)
    path=re.sub(r"/final$","",path)
    return pubkey(path.replace("/","-"))

def titlekey(s):
    import unicodedata
    return "".join(c for c in unicodedata.normalize("NFKC",s).casefold() if c.isalnum())

def mods_status(el,title):
    # Only publication-level notes, genres and status elements; never interpret
    # an abstract discussing a different withdrawn standard as this record's status.
    if re.search(r"\b(?:public draft|draft for public comment|withdrawn publication|superseded publication)\b",title,re.I):
        return "inactive"
    current=False
    for node in list(el.findall(MODS+"note"))+list(el.findall(MODS+"genre"))+list(el.findall(MODS+"recordInfo")):
        value=xmltext(node); label=" ".join(str(node.get(k,"")) for k in ("type","displayLabel")).lower()
        if (re.search(r"\b(?:withdrawn|superseded|retired|obsolete|archived|draft)\b",value,re.I)
            and ("status" in label or "withdraw" in label or "supersed" in label or
                 re.search(r"^(?:this (?:publication|report|document) (?:has been|is) )?(?:withdrawn|superseded|retired|obsolete|archived|draft|public draft)\b",value,re.I))):
            return "inactive"
        if "status" in label and re.fullmatch(r"(?:current|final|active|published)",value,re.I): current=True
    for rel in el.findall(MODS+"relatedItem"):
        label=" ".join(str(rel.get(k,"")) for k in ("type","displayLabel")).lower()
        if re.search(r"superseded by|replaced by|withdrawn",label): return "inactive"
    return "current" if current else "unknown"

def issued_date(el):
    """Use only the publisher's MODS originInfo/dateIssued, not cataloguing dates."""
    dates=set()
    for node in el.findall(MODS+'originInfo/'+MODS+'dateIssued'):
        # Ranges, uncertain dates and supplied dates are not exact issue dates.
        if node.get('point') or node.get('qualifier'): continue
        value=xmltext(node)
        m=re.fullmatch(r'((?:18|19|20)\d{2})(?:-(\d{2})(?:-(\d{2}))?)?',value)
        if not m: continue
        y,month,day=m.groups()
        try:
            if month: dt.date(int(y),int(month),int(day or '1'))
            dates.add(value)
        except ValueError: continue
    return compatible_date(dates), bool(dates and not compatible_date(dates))


def compatible_date(dates):
    dates={x for x in dates if x}
    if not dates: return ''
    best=max(dates,key=len)
    return best if all(best==x or best.startswith(x+'-') for x in dates) else ''


def parse_mods(raw,minimum=1000):
    from lxml import etree
    root=etree.fromstring(raw,parser=etree.XMLParser(resolve_entities=False,no_network=True,huge_tree=True))
    if root.tag!=MODS+"modsCollection": raise ValueError("Expected MODS collection")
    result={}; conflicts=set(); invalid=0
    for el in root.findall(MODS+"mods"):
        # Prefer primary DOI; do not use DOI in related-item records.
        values=[doi_value(xmltext(n)) for n in el.findall(MODS+"identifier") if n.get("type","").lower()=="doi"]
        if not any(values):
            values=[doi_value(xmltext(n)) for n in el.findall(MODS+"location/"+MODS+"url") if "doi.org/" in xmltext(n).lower()]
        dois=set(filter(None,values))
        title=""
        for t in el.findall(MODS+"titleInfo"):
            if t.get("type") not in (None,"","uniform"): continue
            main=clean(" ".join(filter(None,[xmltext(t.find(MODS+"nonSort")),xmltext(t.find(MODS+"title"))])))
            sub=xmltext(t.find(MODS+"subTitle"))
            if main:
                title=main+(": "+sub if sub else "")
                break
        if len(dois)!=1 or not title:
            invalid+=1; continue
        doi=next(iter(dois)); suffix=doi.split("/",1)[1]
        # DOI is a stable designation when an official series number is absent.
        parts=suffix.split(".")
        if len(parts)>=3 and parts[0] in ("nist","nbs"):
            designation=parts[1].upper()+" "+".".join(parts[2:])
            if parts[1]!="fips": designation=parts[0].upper()+" "+designation
        else: designation=suffix
        date,date_conflict=issued_date(el)
        row={"doi":doi,"designation":designation,"title":title,
             "abstract":"\n".join(xmltext(n) for n in el.findall(MODS+"abstract") if xmltext(n)),
             "status":mods_status(el,title),"date":date,"date_conflict":date_conflict}
        if doi in result:
            prev=result[doi]
            if prev["status"]=="inactive" or row["status"]=="inactive": prev["status"]="inactive"
            elif titlekey(prev["title"])!=titlekey(title): conflicts.add(doi)
            elif doi not in conflicts:
                # Compatible partial dates may be combined; never choose between conflicting issue dates.
                if prev.get("date_conflict") or row.get("date_conflict") or (prev["date"] and row["date"] and not compatible_date([prev["date"],row["date"]])):
                    prev["date"]="";prev["date_conflict"]=True
                else: prev["date"]=compatible_date([prev["date"],row["date"]])
        else: result[doi]=row
    if len(result)<minimum: raise ValueError(f"Unexpectedly small MODS catalogue: {len(result)}")
    if invalid>max(10,len(result)*0.15): raise ValueError(f"Too many incomplete MODS records: {invalid}")
    for doi in conflicts: result[doi]["status"]="conflict"
    return result,invalid

def parse_current(raw,minimum=300):
    tree=html.fromstring(raw)
    page=clean(tree.text_content())
    counts=set(int(n.replace(",","")) for n in re.findall(r"Showing\s+([\d,]+)\s+matching records",page,re.I))
    if len(counts)!=1: raise ValueError("CSRC expected result count not found")
    expected=counts.pop()
    records={}
    for a in tree.xpath("//a[@href]"):
        url=urljoin(CURRENT,a.get("href"))
        p=urlsplit(url)
        if p.hostname!="csrc.nist.gov" or not re.match(r"/(?:pubs|publications/detail)/.+/final/?$",p.path,re.I): continue
        title=clean(a.text_content())
        if len(title)<4: continue
        url=norm(url)
        if url not in records or len(title)>len(records[url]): records[url]=title
    if len(records)!=expected or expected<minimum:
        raise ValueError(f"CSRC final list incomplete: {len(records)}/{expected} unique final links")
    return records

def reconcile(mods, current, old):
    from collections import defaultdict
    byid=defaultdict(list); bytitle=defaultdict(list)
    for doi, row in mods.items():
        byid[pubkey(doi)].append(doi)
        bytitle[titlekey(row["title"])].append(doi)
    title_counts=defaultdict(int)
    for title in current.values(): title_counts[titlekey(title)]+=1
    verified={}; unmatched=[]; conflict=[]; aliases=[]; candidates=defaultdict(list)
    for url,title in current.items():
        ids=byid.get(csrc_ident(url),[])
        method="identifier"
        if len(ids)>1:
            # A normalized identifier can collide; require the title to disambiguate.
            ids=[d for d in ids if titlekey(mods[d]["title"])==titlekey(title)]
        elif not ids:
            ids=bytitle.get(titlekey(title),[]) if title_counts[titlekey(title)]==1 else []
            method="title"
        if len(ids)!=1:
            unmatched.append({"title":title,"link":url}); continue
        doi=ids[0]
        if mods[doi]["status"] in ("inactive","conflict"):
            conflict.append({"doi":doi,"link":url,"reason":"Conflicting publication status or metadata"});continue
        candidates[doi].append({"link":url,"title":title,"method":method})

    for doi, matches in sorted(candidates.items()):
        # The same DOI can appear at a legacy CSRC URL and a newer /pubs URL.
        # Prefer publication identifier matches over title-only matches, and
        # prefer exact metadata title when multiple identifier links are present.
        exact=[x for x in matches if x["method"]=="identifier"]
        ranked=exact or matches
        titled=[x for x in ranked if titlekey(x["title"])==titlekey(mods[doi]["title"])]
        if titled: ranked=titled
        if len({titlekey(x["title"]) for x in ranked})>1:
            conflict.append({"doi":doi,"reason":"Current links have inconsistent titles; not imported","candidates":matches})
            continue
        # If title-only matches ever share a DOI but have different IDs, do
        # not pick one arbitrarily. Identifier-confirmed records are preferred.
        if not exact and len({csrc_ident(x["link"]) for x in ranked})>1:
            conflict.append({"doi":doi,"reason":"Ambiguous title-only links; not imported","candidates":matches})
            continue
        chosen=min(ranked,key=lambda x:(not urlsplit(x["link"]).path.startswith("/pubs/"),x["link"]))
        verified[doi]=chosen["link"]
        if len(matches)>1:
            aliases.append({"doi":doi,"selected":chosen["link"],"matches":matches})
    confirmed_csrc=len(verified)
    matched_links=sum(len(candidates[d]) for d in verified)
    # Assess coverage on the official result links, not unique DOIs.
    if matched_links<len(current)*0.60:
        raise ValueError(f"Only {matched_links}/{len(current)} CSRC links matched NIST metadata ({confirmed_csrc} unique DOIs); refusing update")
    for doi,row in mods.items():
        if row["status"]=="current" and doi not in verified:
            verified[doi]="https://doi.org/"+doi
    rows={}; inactive=set(); review=[]; retained=[]
    # Never remove a legacy record merely because its normalized key also
    # belongs to an unrelated withdrawn DOI.
    inactive_ids={k for k,ds in byid.items() if all(mods[d]["status"]=="inactive" for d in ds)}
    groups=defaultdict(list)
    for doi,url in verified.items():
        groups[pubkey(mods[doi]["designation"])].append(doi)
    for key,dois in groups.items():
        if len(dois)>1:
            conflict.append({"reason":"Different DOIs share a normalized designation; not imported","dois":dois})
            for doi in dois: verified.pop(doi)
            continue
        doi=dois[0];r=mods[doi];url=verified[doi]
        abstract=r["abstract"]
        date=r.get("date","")
        # Preserve a previously verified issue date only for an unchanged identity/title,
        # and never for explicitly conflicting metadata.
        if not date and not r.get("date_conflict"):
            prior=[x for x in old if pubkey(x[2])==key and titlekey(x[3])==titlekey(r["title"])]
            if len(prior)==1:
                m=re.match(r'^Publication date: ((?:18|19|20)\d{2}(?:-\d{2}(?:-\d{2})?)?);',prior[0][4])
                if m:date=m[1]
        if date: abstract=('Publication date: '+date+'; '+abstract).strip()
        rows[key]=(NAME,r["designation"],r["title"],abstract,url,SOURCE)
    for doi,r in mods.items():
        if doi not in verified and r["status"]!="inactive":
            review.append({"designation":r["designation"],"title":r["title"],"link":"https://doi.org/"+doi,"status":r["status"]})
    for prev in old:
        row=tuple(prev[1:]); key=pubkey(row[1]); link=norm(row[4])
        if key in rows: continue
        if key in inactive_ids or (urlsplit(link).hostname=="csrc.nist.gov" and re.search(r"/final$",link) and link not in current):
            inactive.add(link); continue
        rows[key]=row;retained.append({"designation":row[1],"title":row[2],"link":row[4]})
    return list(rows.values()),inactive,{"confirmed":len(verified),"review":review,"unmatched_csrc":unmatched,"conflicts":conflict,"deduplicated_csrc_links":aliases,"matched_csrc_links":matched_links,"confirmed_csrc_unique_dois":confirmed_csrc,"existing_unverified_retained":retained,"explicitly_inactive":sum(r["status"]=="inactive" for r in mods.values())}

def extract_builtin(old,output):
    raw,tag=release_xml()
    mods,invalid=parse_mods(raw)
    print(f"NIST GitHub release {tag}: {len(mods)} DOI records; {invalid} invalid records",flush=True)
    current=parse_current(download(CURRENT,30_000_000,"text/html"))
    print(f"CSRC final list: {len(current)} validated links",flush=True)
    rows,inactive,details=reconcile(mods,current,old)
    details.update(release=tag,asset_sha256=hashlib.sha256(raw).hexdigest(),asset_bytes=len(raw),metadata_count=len(mods),invalid=invalid,csrc_count=len(current))
    (output/"nist-status-review.json").write_text(json.dumps(details,ensure_ascii=False,indent=2),encoding="utf-8")
    print(f"NIST deduplicated {len(details['deduplicated_csrc_links'])} DOI link groups; conflicts {len(details['conflicts'])}",flush=True)
    print(f"NIST confirmed {details['confirmed']}; review {len(details['review'])}; existing unverified retained {len(details['existing_unverified_retained'])}",flush=True)
    return rows,inactive,True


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
            rows,inactive,match_designation=extract_builtin(old,args.output)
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

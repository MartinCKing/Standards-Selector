"""Independent IEEE updater; approval-gated publication."""
from contextlib import closing
import argparse, datetime as dt, gzip, hashlib, json, os, re, sqlite3, time
from pathlib import Path
from urllib.parse import urljoin, urlsplit, urlunsplit
from urllib.request import Request, urlopen, build_opener, HTTPRedirectHandler
from urllib.error import HTTPError
from lxml import html
NAME = 'IEEE'
SOURCE = 'Standards_IEEE.csv'
CATALOGUE = 'https://standards.ieee.org/search/'
LINK_PATTERN = '/ieee/|/standard/'
BUILTIN = 'official-ieee-sa-five-searches'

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
    key=lambda row: row[1] if match_designation else record_key(row[4])
    if not rows or any(len(row)!=6 or row[5]!=SOURCE for row in rows): raise ValueError("Invalid catalogue records")
    new={key(r):r for r in rows}
    if len(new)!=len(rows): raise ValueError("Duplicate current record identity")
    oldkeys={key(r[1:]) for r in old}
    removed=[r for r in old if key(r[1:]) not in new]
    unconfirmed=sum(record_key(r[5]) not in inactive for r in removed)
    if unconfirmed>max(3,int(len(old)*0.15)):
        raise ValueError(f"Too many unconfirmed removals: {unconfirmed}; review required")
    if len(new)<max(1,int((len(old)-sum(record_key(r[5]) in inactive for r in old))*0.80)):
        raise ValueError("Catalogue unexpectedly small")
    report={"new":0,"updated":0,"removed":0,"unchanged":0,"confirmed_exclusions":len(inactive)}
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

# IEEE's public catalogue is rendered dynamically. Search result counts and
# pagination are validated before checking the official status of each entry.
from urllib.parse import urlencode, parse_qs
from collections import defaultdict

TOPICS=("Medical","Clinical","Cybersecurity","Healthcare IT","Artificial Intelligence")
BASE="https://standards.ieee.org"
ACTIVE={"active standard","published white paper"}

def ieee_url(value, legacy=False):
    p=urlsplit(value.strip())
    if p.scheme not in ("http","https") or p.hostname!="standards.ieee.org" or p.username or p.password:
        return None
    parts=p.path.strip("/").split("/")
    if len(parts)==3 and parts[0]=="ieee" and re.fullmatch(r"\d+",parts[2]) and parts[1]:
        return BASE+"/ieee/"+parts[1]+"/"+parts[2]+"/"
    # Old user CSV sometimes concatenated two /number/id segments.
    # Only split when the designation segment repeats, then verify the detail page.
    if legacy and len(parts)==5 and parts[0]=="ieee" and parts[1]==parts[3] and re.fullmatch(r"\d+",parts[2]) and re.fullmatch(r"\d+",parts[4]):
        return BASE+"/ieee/"+parts[3]+"/"+parts[4]+"/"
    return None

def record_key(value):
    link=ieee_url(value,legacy=True)
    return "ieee:"+link.rstrip("/").split("/")[-1] if link else norm(value)

def textkey(s):
    import unicodedata
    return "".join(c for c in unicodedata.normalize("NFKC",s.replace("™","")).casefold() if c.isalnum())

def one_text(tree,xpath):
    matches=tree.xpath(xpath)
    if len(matches)!=1: raise ValueError("Missing or ambiguous IEEE field: "+xpath)
    return clean(matches[0].text_content())

def parse_search(raw, page_url):
    tree=html.fromstring(raw)
    root=tree.xpath("//*[@id='wpes-results']")
    if len(root)!=1: raise ValueError("IEEE search results container missing")
    root=root[0]
    label=one_text(root,".//*[contains(concat(' ',normalize-space(@class),' '),' results-found ')]")
    count=re.search(r"([\d,]+)\s+results? found",label,re.I)
    if not count: raise ValueError("IEEE result count missing: "+label[:120])
    total=int(count.group(1).replace(",",""))
    if total<1 or total>5000: raise ValueError(f"Unexpected IEEE result count: {total}")
    cards=[]
    for el in root.xpath(".//*[contains(concat(' ',normalize-space(@class),' '),' hit ')]"):
        post=el.get("data-post-id")
        if not post: raise ValueError("IEEE result has no post identifier")
        a=el.xpath(".//h4[contains(concat(' ',normalize-space(@class),' '),' title ')]/a[@href]")
        typ=el.get("data-ieee-type","")
        if not typ: raise ValueError("Missing IEEE result type")
        ds=el.xpath(".//*[contains(concat(' ',normalize-space(@class),' '),' designation ')]")
        designation=clean(ds[0].text_content()) if ds else ""
        href=urljoin(page_url,a[0].get("href")) if len(a)==1 else ""
        url=ieee_url(href) if href else None
        title=clean(a[0].text_content()) if len(a)==1 else ""
        issue=None
        if typ.casefold()=="standard" and not url:
            # IEEE labels some historical CD-ROM bundles as "Standard", yet
            # they have no standard designation and a blank URL path segment.
            # Count the catalogue hit, not a non-existent individual standard.
            known_bundle=bool(re.search(r"\bvuspec\b",title,re.I) and re.fullmatch(r"/ieee//\d+/?",urlsplit(href).path) and urlsplit(href).hostname=="standards.ieee.org")
            issue="known non-standard VuSpec collection" if known_bundle else "unresolved document link"
        elif typ.casefold()=="standard" and not title:
            # Valid official link still permits a status/title check.
            issue="missing search title; check official detail"
        cards.append({"post":post,"type":typ,"link":url,"title":title,"designation":designation,"original_href":href,"issue":issue})
    if not cards: raise ValueError("Empty IEEE result page")
    if len({r["post"] for r in cards})!=len(cards): raise ValueError("Duplicate IEEE result post on a page")
    next_links=[urljoin(page_url,a.get("href")) for a in root.xpath(".//a[@href]") if clean(a.text_content()).casefold()=="next" and a.get("href","").strip() not in ("","#") and a.get("aria-disabled","").lower()!="true"]
    if len(set(next_links))>1: raise ValueError("Invalid IEEE next-page links")
    return total,cards,next_links[0] if next_links else None

def search_url(topic, number=1):
    return CATALOGUE+"?"+urlencode({"q":topic,"type":"Standard","spage":number})

def retry_seconds(headers, now=None):
    from email.utils import parsedate_to_datetime
    import math
    raw=next((str(v) for k,v in (headers or {}).items() if k.lower()=="retry-after"),"").strip()
    if not raw: return 90
    if raw.isdigit(): return max(60,int(raw))
    try:
        when=parsedate_to_datetime(raw)
        if when.tzinfo is None: when=when.replace(tzinfo=dt.timezone.utc)
        now=now or dt.datetime.now(dt.timezone.utc)
        return max(60,math.ceil((when-now).total_seconds()))
    except (ValueError,TypeError,OverflowError): return 90

class RateBudget:
    """One shared, bounded Retry-After retry across a complete extraction."""
    def __init__(self): self.hits=0
    def wait(self,phase,url,headers):
        self.hits+=1
        seconds=retry_seconds(headers)
        message=f"IEEE {phase} HTTP 429 at {url}; required wait {seconds}s"
        if self.hits>1:
            raise PermissionError(message+"; repeated rate limit, no further requests or database update")
        if seconds>300:
            raise PermissionError(message+"; server requested a longer wait, stop and retry later")
        print(message+"; pausing before one retry",flush=True)
        time.sleep(seconds)

def load_search(browser_page,url,budget=None):
    budget=budget or RateBudget()
    for attempt in range(3):
        blocked=[]
        def observe(response):
            # Only IEEE navigation and search data responses, not ads/analytics.
            p=urlsplit(response.url)
            if (p.hostname=="standards.ieee.org" and response.request.resource_type in ("document","xhr","fetch") and response.status in (403,429)):
                blocked.append((response.status,response.headers))
        browser_page.on("response",observe)
        try:
            response=browser_page.goto(url,wait_until="domcontentloaded",timeout=60000)
            if response and response.status in (403,429):
                if not blocked: blocked.append((response.status,response.headers))
                raise RuntimeError("IEEE search access response")
            if response and response.status>=400: raise ValueError(f"IEEE search HTTP {response.status} at {url}")
            try:
                browser_page.get_by_role("button",name="Reject Non-Essential").click(timeout=4000)
            except Exception: pass
            browser_page.locator("#wpes-results .results-found").wait_for(state="visible",timeout=75000)
            browser_page.locator("#wpes-results .hit").first.wait_for(state="attached",timeout=30000)
            if blocked: raise RuntimeError("IEEE search data access response")
            return parse_search(browser_page.content(),browser_page.url)
        except Exception as exc:
            if blocked:
                if any(code==403 for code,_ in blocked):
                    raise PermissionError(f"IEEE search HTTP 403 at {url}; stopping")
                # Collapse multiple rate-limited responses on a single page.
                headers=max((h for code,h in blocked if code==429),key=retry_seconds)
                if attempt==2:
                    raise PermissionError(f"IEEE search HTTP 429 at {url}; retry budget exhausted")
                budget.wait("search",url,headers)
                continue
            if isinstance(exc,PermissionError): raise
            print(f"IEEE search attempt {attempt+1}/3: {url}: {exc}",flush=True)
            if attempt==2: raise
            time.sleep(10*(attempt+1))
        finally:
            browser_page.remove_listener("response",observe)

def progress_report(path,**data):
    if path is not None:
        path.write_text(json.dumps(data,ensure_ascii=False,indent=2),encoding="utf-8")


def discover(browser_page,read=load_search,delay=5.0,progress=None,topic_delay=20.0,rng=None):
    import math,random
    rng=rng or random.SystemRandom()
    combined={}; stats={}
    for topic in TOPICS:
        seen=set(); unique=set(); skipped=[]; untitled=[]; completed=[]; page_order=[]
        expected=None;per_page=None;total_pages=None

        def process(number):
            nonlocal expected,per_page,total_pages
            url=search_url(topic,number)
            progress_report(progress,phase="search",topic=topic,page=number,url=url,
                            completed_topics=stats,unique_discovered=len(combined),
                            page_order=page_order,completed_pages=completed,
                            skipped_results=skipped)
            total,cards,nxt=read(browser_page,url)
            if expected is None:
                expected=total;per_page=len(cards)
                if per_page>100: raise ValueError("Unexpected IEEE page size")
                total_pages=math.ceil(expected/per_page)
                if total_pages>1000: raise ValueError("IEEE page limit exceeded")
            if total!=expected: raise ValueError(f"IEEE result count changed during {topic} extraction")
            # The short last page can be visited before earlier full pages.
            expected_page=min(per_page,expected-(number-1)*per_page)
            if len(cards)!=expected_page:
                raise ValueError(f"IEEE incomplete {topic} page {number}: expected {expected_page}, got {len(cards)}")
            if number<total_pages:
                if not nxt: raise ValueError(f"Missing next page for IEEE {topic}, page {number}")
                q=parse_qs(urlsplit(nxt).query)
                if urlsplit(nxt).hostname!="standards.ieee.org" or q.get("q")!=[topic] or q.get("spage")!=[str(number+1)]:
                    raise ValueError(f"Unexpected IEEE navigation for {topic}, page {number}")
            elif nxt: raise ValueError(f"Unexpected additional IEEE page for {topic}")
            for card in cards:
                if card["post"] in seen: raise ValueError(f"Repeated IEEE result for {topic}, page {number}")
                seen.add(card["post"])
                if card["type"].casefold()!="standard": continue
                if not card.get("link"):
                    skipped.append({"page":number,**card})
                    print(f"IEEE {topic} page {number}: excluded search hit {card['post']}: {card.get('issue')} — {card['title']}",flush=True)
                    continue
                if not card["title"]: untitled.append({"page":number,**card})
                key=record_key(card["link"]);unique.add(key)
                if key not in combined:
                    combined[key]={"link":card["link"],"title":card["title"],"topics":[]}
                elif not combined[key]["title"] and card["title"]: combined[key]["title"]=card["title"]
                if topic not in combined[key]["topics"]: combined[key]["topics"].append(topic)
            completed.append(number)
            print(f"IEEE {topic}, page {number}: {len(seen)}/{expected} results ({len(completed)}/{total_pages} pages; {len(skipped)} excluded search hits)",flush=True)
        # The first page establishes total and page size. The rest are visited
        # in a shuffled order, but every page and every post ID is accounted for.
        process(1)
        remaining=list(range(2,total_pages+1))
        rng.shuffle(remaining)
        page_order=[1]+remaining
        print(f"IEEE {topic} page order: {page_order}",flush=True)
        for number in remaining:
            if delay: time.sleep(delay)
            process(number)
        if len(seen)!=expected or set(completed)!=set(range(1,total_pages+1)):
            raise ValueError(f"IEEE {topic} search result coverage incomplete")
        unresolved=[x for x in skipped if x.get("issue")!="known non-standard VuSpec collection"]
        stats[topic]={"reported_results":expected,"pages":total_pages,
                      "page_order":page_order,"standard_links":len(unique),
                      "skipped_results":skipped,"missing_title_to_verify":untitled,
                      "unresolved_links":len(unresolved)}
        progress_report(progress,phase="search-topic-complete",topic=topic,completed_topics=stats,unique_discovered=len(combined))
        if len(unresolved)>max(3,int(expected*0.02)):
            raise ValueError(f"Too many unresolved IEEE search links for {topic}: {len(unresolved)}; inspect ieee-progress.json")
        if topic!=TOPICS[-1] and topic_delay: time.sleep(topic_delay)
    if len(combined)<50: raise ValueError("Combined IEEE catalogue unexpectedly small")
    return combined,stats


def ieee_publication_date(tree):
    values=[]
    for el in tree.xpath('//*[@id="stnd-publication-date" or @id="stnd-pub-date" or @itemprop="datePublished"]'):
        values.append(clean(el.get('datetime') or el.get('content') or el.text_content()))
    for el in tree.xpath('//*[self::dt or self::th or self::label][translate(normalize-space(.),"ABCDEFGHIJKLMNOPQRSTUVWXYZ","abcdefghijklmnopqrstuvwxyz")="publication date"]'):
        sib=el.getnext()
        if sib is not None:values.append(clean(sib.text_content()))
    dates=set()
    for value in values:
        value=re.sub(r'^Publication date:\s*','',value,flags=re.I)
        for fmt in ('%Y-%m-%d','%B %d, %Y','%d %B %Y','%b %d, %Y','%Y-%m','%Y'):
            try:
                d=dt.datetime.strptime(value,fmt);dates.add(d.strftime(fmt) if fmt in ('%Y-%m','%Y') else d.date().isoformat());break
            except ValueError:pass
    if not dates:return ''
    best=max(dates,key=len)
    return best if all(x==best or best.startswith(x+'-') for x in dates) else ''


def parse_detail(raw, original_url, final_url):
    final=ieee_url(final_url)
    if not final or record_key(original_url)!=record_key(final):
        raise ValueError("Unexpected IEEE detail redirect (different or missing document ID)")
    tree=html.fromstring(raw)
    designation=one_text(tree,"//*[@id='stnd-designation']")
    title=one_text(tree,"//*[@id='stnd-title']")
    status=one_text(tree,"//*[@id='stnd-status']")
    if not designation or not title or not status: raise ValueError("IEEE detail metadata absent")
    state=status.casefold().replace("–","-").replace("—","-")
    if state in ACTIVE:
        # White papers are explicitly labelled as such; never call them standards.
        if ("white paper" in state)!=("white paper" in designation.casefold()): raise ValueError("IEEE white-paper status/designation mismatch")
        kind="active"
    elif re.search(r"\b(superseded|withdrawn|inactive|reserved|draft|project|archived|cancelled|obsolete|replaced)\b",state):
        kind="inactive"
    else: raise ValueError("Unrecognized IEEE publication status: "+status)
    return {"link":final,"designation":designation,"title":title,"status":status,"kind":kind,"publication_date":ieee_publication_date(tree)}

def load_detail(context,url,budget=None):
    budget=budget or RateBudget()
    for attempt in range(2):
        response=None
        try:
            response=context.request.get(url,timeout=35000)
            if response.status==403: raise PermissionError(f"IEEE detail HTTP 403 at {url}; stopping")
            if response.status==429:
                headers=response.headers
                response.dispose();response=None
                if attempt==1: raise PermissionError(f"IEEE detail HTTP 429 at {url}; repeated rate limit, stopping")
                budget.wait("detail",url,headers)
                continue
            if response.status!=200: raise ValueError(f"IEEE detail HTTP {response.status} at {url}")
            body=response.body()
            if len(body)>12_000_000: raise ValueError("IEEE detail HTML exceeds size limit")
            return parse_detail(body,url,response.url)
        except PermissionError: raise
        except Exception:
            if attempt==1: raise
            time.sleep(10)
        finally:
            if response is not None: response.dispose()

def reconcile(old,candidates,read,output,delay=3.5,progress=None):
    previous={}; unresolved=[]; inactive=set(); rows={}; failed=[]; excluded=[]; aliases=[]
    title_matches=defaultdict(list)
    for key,card in candidates.items():
        if card["title"]: title_matches[textkey(card["title"])].append(key)
    for r in old:
        key=record_key(r[5]); previous.setdefault(key,r)
        link=ieee_url(r[5],legacy=True)
        if link:
            candidates.setdefault(key,{"link":link,"title":r[3],"topics":["existing"]})
        else:
            # Old search-page links cannot prove a specific document's status.
            matches=title_matches[textkey(r[3])]
            if len(matches)==1:
                # Keep the actual legacy row until the replacement is verified.
                candidates[matches[0]].setdefault("legacy_keys",[]).append(key)
            else: unresolved.append({"link":r[5],"title":r[3],"reason":"Legacy search URL without a unique document match"})
    count=len(candidates)
    print(f"IEEE {count} distinct document IDs including existing records",flush=True)
    for i,(key,card) in enumerate(sorted(candidates.items()),1):
        progress_report(progress,phase='detail',document=i,total=count,url=card['link'],verified_current=len(rows),excluded=len(excluded),failed=len(failed))
        try:
            info=read(card["link"])
            if info["kind"]=="active":
                # Preserve already supplied abstracts; no copyrighted PDF or
                # new long abstracts are downloaded/copied into the database.
                prev=previous.get(key)
                if not prev:
                    prev=next((previous[k] for k in card.get("legacy_keys",[]) if k in previous),None)
                abstract=prev[4] if prev and prev[4] else "Visit the link for more information"
                date=info.get('publication_date','')
                if date:
                    abstract=re.sub(r'^Publication date: (?:18|19|20)\d{2}(?:-\d{2}(?:-\d{2})?)?;\s*','',abstract)
                    abstract='Publication date: '+date+'; '+abstract
                rows[key]=(NAME,info["designation"],info["title"],abstract,info["link"],SOURCE)
                for k in card.get("legacy_keys",[]): inactive.add(k)
            else:
                inactive.add(key); inactive.update(card.get("legacy_keys",[])); excluded.append(info)
        except PermissionError: raise
        except Exception as exc:
            failed.append({"link":card["link"],"title":card["title"],"error":str(exc)})
        if i%10==0 or i==count: print(f"IEEE details {i}/{count}: {len(rows)} active, {len(excluded)} inactive, {len(failed)} unverified",flush=True)
        if len(failed)>max(5,int(count*0.05)):
            (output/"ieee-status-review.json").write_text(json.dumps({"failed":failed,"inactive":excluded,"unresolved_legacy":unresolved},ensure_ascii=False,indent=2),encoding="utf-8")
            raise ValueError("Too many inaccessible IEEE details; existing database retained")
        if delay:time.sleep(delay)
    # Different IEEE pages can represent the exact same designated standard.
    # Compare both designation and title, so distinct white papers/editions remain.
    groups=defaultdict(list)
    for key,row in rows.items():
        if re.search(r"\d",row[1]) and "white paper" not in row[1].casefold():
            groups[(textkey(row[1]),textkey(row[2]))].append(key)
    for group in groups.values():
        if len(group)<2: continue
        keep=min(group,key=lambda k:(k not in previous,k))
        for duplicate in group:
            if duplicate==keep: continue
            aliases.append({"selected":rows[keep][4],"duplicate":rows[duplicate][4]})
            rows.pop(duplicate);inactive.add(duplicate)
    active_count=len(rows)
    if active_count<30: raise ValueError("Too few verified IEEE publications; existing database retained")
    retained=[]
    for key,r in previous.items():
        if key not in rows and key not in inactive:
            rows[key]=tuple(r[1:]);retained.append({"designation":r[2],"title":r[3],"link":r[5]})
    details={"verified_current":active_count,"inactive":excluded,"failed":failed,"unresolved_legacy":unresolved,"duplicate_aliases":aliases,"existing_unverified_retained":retained}
    return list(rows.values()),inactive,details

def extract_builtin(old,output):
    from playwright.sync_api import sync_playwright
    with sync_playwright() as pw:
        browser=pw.chromium.launch(headless=True)
        try:
            context=browser.new_context(locale="en-US")
            page=context.new_page()
            budget=RateBudget()
            progress=output/'ieee-progress.json'
            candidates,stats=discover(page,read=lambda page,url:load_search(page,url,budget),progress=progress)
            (output/"ieee-search-report.json").write_text(json.dumps(stats,indent=2),encoding="utf-8")
            rows,inactive,details=reconcile(old,candidates,lambda url:load_detail(context,url,budget),output,progress=progress)
            progress_report(progress,phase='complete',rows=len(rows),rate_limit_events=budget.hits)
            details["searches"]=stats
            (output/"ieee-status-review.json").write_text(json.dumps(details,ensure_ascii=False,indent=2),encoding="utf-8")
            return rows,inactive,False
        finally: browser.close()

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
            rows,inactive=parse_feed(feed_json(feed)); inactive={record_key(x) for x in inactive}; match_designation=False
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

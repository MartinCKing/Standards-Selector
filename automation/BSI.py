"""Build BSI catalogue exclusively from chronological official monthly workbooks."""
from __future__ import annotations
import argparse, calendar, datetime as dt, gzip, hashlib, io, json, os, re, sqlite3, time, unicodedata
from html.parser import HTMLParser
from collections import Counter
from contextlib import closing
from pathlib import Path
from urllib.parse import urlencode, urlsplit
from urllib.request import Request, urlopen, build_opener, HTTPRedirectHandler
from urllib.error import HTTPError
from openpyxl import load_workbook

SOURCE = "Standards_BSI.csv"
ARCHIVE = "https://knowledge.bsigroup.com/pages/update-standards-magazine"
START = "2026-12"
SCOPE = "all"
MONTHS = {v.upper():i for i,v in enumerate(calendar.month_name) if i}
HEADERS = ("Sector","Section","Designator","Title","Committee","Supersession info","ISBN","Member pricing","Non-member pricing","Contact name/email","Notes")
PUBLISHED = {
    "BRITISH STANDARDS PUBLISHED","BS EN PUBLICATIONS","BS IMPLEMENTATIONS",
    "BRITISH STANDARD IMPLEMENTATIONS","BRITISH STANDARDS REVIEWED AND CONFIRMED",
    "PUBLISHED DOCUMENTS","PUBLICLY AVAILABLE SPECIFICATIONS","BSI FLEX",
    "NEW AND REVISED BRITISH STANDARDS","UPDATED BRITISH STANDARDS",
    "PAS STANDARDS","CORRIGENDA TO BRITISH STANDARDS",
}
INTERNATIONAL = {"CEN EUROPEAN STANDARDS","CEN EUROPEAN PUBLICATIONS","CEN TECHNICAL SPECIFICATIONS","CEN REPORTS","CEN TECHNICAL REPORTS","ISO PUBLICATIONS","ISO/PAS PUBLICATIONS","IEC PUBLICATIONS","CENELEC PUBLICATIONS"}
WITHDRAWN = {"BRITISH STANDARDS WITHDRAWN","BRITISH STANDARDS PROPOSED FOR WITHDRAWAL AND WITHDRAWN"}
BRITISH = re.compile(r"^(?:BS(?:I FLEX)?|PD|PAS)\b",re.I)
DATED = re.compile(r":\d{4}\b")
DRAFT = re.compile(r"\b(?:DRAFT|PREN|DIS|FDIS|DPC)\b|/PR[A-Z0-9]+|\b\d{2}/\d+\s+DC\b",re.I)
TRANSITION = re.compile(r"remain(?:s|ing)? current|remains in force|until\s+\d|transition|coexist|proposed for withdrawal",re.I)
LIFE = re.compile(r"medical|healthcare|health care|surgic|implant|prosthe|orthop|orthot|dent(?:al|istry)|pharma|biotech|biologic|biomaterial|diagnostic|\bin vitro\b|clinical|laboratory|sterili[sz]|disinfect|antimicrobial|aseptic|wound|catheter|syringe|blood|tissue|cell therapy|gene therapy|vaccine|sterile barrier|packaging|drug delivery|cleanroom|endotoxin|bioburden|toxicolog|dialysis|ophthalm|cosmetic|quality management|risk management|information security|usability|biocompat|microbiolog",re.I)

def clean(value): return " ".join(str(value or "").split())
def canon(value): return re.sub(r"\s+","",clean(value).upper()).replace("–","-").replace("—","-")
def month_index(value):
    y,m=map(int,value.split("-"))
    if not 1<=m<=12: raise ValueError("Invalid edition month")
    return y*12+m-1
def month_str(n): return f"{n//12:04d}-{n%12+1:02d}"
def parse_title(value):
    m=re.fullmatch(r"UPDATE STANDARDS ([A-Z]+) (20\d{2})",clean(value).upper())
    if not m or m[1] not in MONTHS: raise ValueError("Unrecognized workbook edition")
    return f"{m[2]}-{MONTHS[m[1]]:02d}"
def shop_link(code):
    return "https://knowledge.bsigroup.com/search?"+urlencode({"query":code,"type":"all"})
PRODUCT_BASE="https://knowledge.bsigroup.com/products/"
LINK_KEY="bsi_verified_knowledge_links_v1"
def candidate_url(title):
    ascii_title=unicodedata.normalize("NFKD",title).encode("ascii","ignore").decode()
    slug=re.sub(r"[^a-z0-9]+","-",ascii_title.lower().replace("&"," and ")).strip("-")
    return PRODUCT_BASE+slug if slug and len(slug)<=240 else ""

def safe_product(url):
    p=urlsplit(url)
    return p.scheme=="https" and p.hostname=="knowledge.bsigroup.com" and p.path.startswith("/products/") and len(p.path)>len("/products/") and not p.username and not p.password and p.port in (None,443)

class ProductRedirect(HTTPRedirectHandler):
    def redirect_request(self,req,fp,code,msg,headers,newurl):
        if not safe_product(newurl):raise ValueError("Product redirect outside BSI Knowledge")
        return super().redirect_request(req,fp,code,msg,headers,newurl)

class Headings(HTMLParser):
    """Only capture headings, never save full standards or scope content."""
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.tag=None;self.parts=[];self.items=[]
    def handle_starttag(self,tag,attrs):
        if tag in ("h1","h2","h3"):
            self.tag=tag;self.parts=[]
    def handle_data(self,data):
        if self.tag:self.parts.append(data)
    def handle_endtag(self,tag):
        if tag==self.tag:
            self.items.append((tag,clean("".join(self.parts))))
            self.tag=None;self.parts=[]

def product_status(raw,code):
    parser=Headings();parser.feed(raw.decode("utf-8","replace"))
    for index,(tag,text) in enumerate(parser.items):
        if tag!="h1" or canon(text)!=canon(code):continue
        # BSI product header: h1 exact designation, h2 title, h3 status.
        # Restrict to the first handful of header headings, not history or scope.
        for kind,label in parser.items[index+1:index+6]:
            if kind=="h1" or label.casefold().startswith("published"):break
            if kind=="h3":
                value=label.casefold().strip()
                if value in ("current","current, under review","current under review"):return "current"
                if value in ("withdrawn","superseded","obsolete","cancelled"):return "withdrawn"
                if "draft" in value or "new work" in value:return "not-published"
        return "unverified"
    return "edition mismatch"

def check_product(code,url):
    if not safe_product(url):return "no candidate",""
    opener=build_opener(ProductRedirect())
    try:
        with opener.open(Request(url,headers={"User-Agent":"StandardsSelector-BSI/1.0","Accept":"text/html"}),timeout=15) as response:
            final=response.geturl()
            if not safe_product(final):return "unsafe redirect",""
            raw=response.read(8_000_001)
            if len(raw)>8_000_000:return "page too large",""
        return product_status(raw,code),final
    except HTTPError as exc:
        if exc.code in (403,429,503):return f"HTTP {exc.code}",""
        if exc.code==404:return "not found",""
        return f"HTTP {exc.code}",""
    except (OSError,ValueError):return "unavailable",""

def resolve_links(active,existing,out,limit,fetch=check_product,pause=time.sleep):
    today=dt.date.today(); state={}; stats=Counter(); events=[]
    # Reuse only links previously verified by this new workbook-only adapter,
    # never links imported from legacy BSI records.
    for key,entry in list(active.items()):
        cached=existing.get(key,{})
        # A confirmed withdrawn edition must not reappear merely because a
        # cache entry aged, a title was corrected or a check was rate-limited.
        if cached.get("status") in ("withdrawn","not-published") and safe_product(cached.get("url","")):
            state[key]=cached;active.pop(key);stats["cached_excluded"]+=1
            continue
        if cached.get("title")!=entry["title"]:continue
        try: age=(today-dt.date.fromisoformat(cached["checked"])).days
        except (KeyError,ValueError,TypeError):continue
        status=cached.get("status")
        if status=="current" and safe_product(cached.get("url","")) and 0<=age<180:
            entry["link"]=cached["url"];state[key]=cached;stats["cached_current"]+=1
        elif status not in ("current","withdrawn","not-published") and 0<=age<30:
            state[key]=cached;stats["cached_unresolved"]+=1
    # Preserve exact current links first; check only new/unresolved records, newest first.
    jobs=sorted((k for k in active if k not in state),key=lambda k:(active[k]["edition"],k),reverse=True)
    consecutive_errors=0
    for key in jobs[:limit]:
        entry=active[key];url=candidate_url(entry["title"])
        if not url:continue
        status,final=fetch(entry["code"],url);stats["attempted"]+=1
        print(f"BSI product {entry['code']}: {status}",flush=True)
        if status in ("HTTP 403","HTTP 429","HTTP 503"):
            stats["throttled"]+=1;break
        if status=="unavailable":
            consecutive_errors+=1
            if consecutive_errors>=3:break
        else:consecutive_errors=0
        if status=="current" and not safe_product(final):status="unsafe redirect"
        state[key]={"title":entry["title"],"checked":today.isoformat(),"status":status,"url":final if safe_product(final) else ""}
        if status=="current":
            entry["link"]=final;stats["verified_current"]+=1
        elif status in ("withdrawn","not-published") and safe_product(final):
            active.pop(key);stats["excluded"]+=1
            events.append({"designation":entry["code"],"status":status,"product_url":final})
        else:stats["unresolved"]+=1
        pause(2)
    stats["direct_links"]=sum(safe_product(r["link"]) for r in active.values())
    stats["search_fallbacks"]=len(active)-stats["direct_links"]
    (out/"bsi-product-link-report.json").write_text(json.dumps({"statistics":dict(stats),"excluded":events},indent=2),encoding="utf-8")
    return state,dict(stats)

def relevant(row,scope):
    return scope=="all" or row["sector"].casefold()=="health and environment" or row["committee"].upper().startswith("CH/") or bool(LIFE.search(row["title"]))
def parse_workbook(raw,expected=None):
    if len(raw)>15_000_000 or not raw.startswith(b"PK"): raise ValueError("Not a valid XLSX workbook")
    with closing(load_workbook(io.BytesIO(raw),read_only=True,data_only=True)) as wb:
        if "Data" not in wb.sheetnames: raise ValueError("Data worksheet missing")
        data=wb["Data"]
        edition=parse_title(data["A1"].value)
        if expected and edition!=expected: raise ValueError(f"Expected edition {expected}; received {edition}")
        header=tuple(clean(x) for x in next(data.iter_rows(min_row=3,max_row=3,max_col=11,values_only=True)))
        if header!=HEADERS: raise ValueError(f"Workbook layout changed: {header}")
        entries=[]; sections=Counter()
        for rawrow in data.iter_rows(min_row=4,max_col=11,values_only=True):
            sector,section,code,title,committee,sup,isbn,_,_,_,notes=map(clean,rawrow)
            if not any((sector,section,code,title,committee,sup,isbn,notes)): continue
            if not section or not code or not title:
                # Some decorative/footer rows are no more than a lone label; never treat them as records.
                if not section and not code: continue
                raise ValueError(f"Incomplete record: {section!r} {code!r}")
            sections[section.upper()]+=1
            entries.append(dict(sector=sector,section=section.upper(),code=code,title=title,committee=committee,supersession=sup,isbn=isbn,notes=notes))
        if len(entries)<100: raise ValueError("Unexpectedly small monthly edition")
        if not sections.keys() & (PUBLISHED|INTERNATIONAL|WITHDRAWN): raise ValueError("No recognized publication/withdrawal sections")
    return edition,entries,dict(sections)

def superseded_codes(row):
    # A workbook supplies exact designations in this field; transition notes override them.
    if not row["supersession"] or TRANSITION.search(row["notes"]): return []
    parts=re.split(r"[,;\n]+",row["supersession"])
    return [canon(x) for x in parts if BRITISH.match(clean(x)) and DATED.search(x) and not TRANSITION.search(x)]
def apply_month(active,entries,scope,edition,events,stats):
    # Withdrawal data applies regardless of sector. A combined proposed/withdrawn
    # heading is ambiguous unless the individual row expressly confirms withdrawal.
    withdrawals=set(); superseded=set(); added={}
    for row in entries:
        sec,code=row["section"],row["code"]
        key=canon(code)
        if not BRITISH.match(code) or not DATED.search(code) or DRAFT.search(code): continue
        if sec=="BRITISH STANDARDS WITHDRAWN" or (sec in WITHDRAWN and re.search(r"\bwithdrawn\b",row["notes"],re.I) and not re.search(r"propos|intention",row["notes"],re.I)):
            withdrawals.add(key);continue
        if sec not in PUBLISHED and not (sec in INTERNATIONAL and row["isbn"]): continue
        # Only a BSI-issued designation is accepted from international sections.
        if re.search(r"\b(?:draft|proposed|withdrawn|superseded)\b",row["notes"],re.I) and not TRANSITION.search(row["notes"]): 
            if re.search(r"\b(?:draft|proposed|withdrawn)\b",row["notes"],re.I): continue
        superseded.update(superseded_codes(row))
        if not relevant(row,scope):continue
        entry={"code":code,"title":row["title"],"link":shop_link(code),"edition":edition}
        if key in added and added[key]["title"]!=entry["title"]:
            raise ValueError(f"Conflicting titles in {edition}: {code}")
        added[key]=entry
    # Exact edition identity only. If a base edition is withdrawn, its amendments
    # are also withdrawn according to BSI's Section Definitions.
    def retired(key,refs):
        return key in refs or any(re.fullmatch(r".+:\d{4}",ref) and key.startswith(ref) and re.match(r"^(?:\+A|/A|\.AMD|/AMD)",key[len(ref):]) for ref in refs)
    for key,entry in added.items():
        # A later dated amendment/revision is a distinct designator, not a guessed
        # replacement. Explicit supersession/withdrawal controls removals.
        if retired(key,withdrawals|superseded): continue
        if key not in active:
            active[key]=entry;stats["added"]+=1
        elif active[key]["title"]!=entry["title"]:
            active[key]=entry;stats["updated"]+=1
    for key in list(active):
        if retired(key,withdrawals|superseded):
            entry=active.pop(key)
            stats["retired"]+=1
            events.append({"edition":edition,"event":"withdrawn" if retired(key,withdrawals) else "superseded","designation":entry["code"]})
    stats["source_withdrawals"]+=len(withdrawals)
    stats["source_supersessions"]+=len(superseded)

def allowed_file(url):
    p=urlsplit(url)
    return p.scheme=="https" and p.hostname=="pages.bsigroup.com" and p.path.lower().endswith(".xlsx") and not p.username and not p.password
def allowed_redirect(url):
    # Salesforce Account Engagement documents that its public files redirect
    # from the branded tracker domain to storage.pardot.com.
    p=urlsplit(url)
    return (p.scheme=="https" and p.hostname in {"pages.bsigroup.com","storage.pardot.com"}
            and not p.username and not p.password and p.port in (None,443))
class SafeRedirect(HTTPRedirectHandler):
    def redirect_request(self,req,fp,code,msg,headers,newurl):
        if not allowed_redirect(newurl):
            raise ValueError(f"Workbook redirect to unrecognized destination: {urlsplit(newurl).hostname}")
        print(f"BSI workbook redirect: {urlsplit(req.full_url).hostname} -> {urlsplit(newurl).hostname}",flush=True)
        return super().redirect_request(req,fp,code,msg,headers,newurl)
def download(url):
    if not allowed_file(url): raise ValueError("Not a public BSI archive Excel link")
    opener=build_opener(SafeRedirect())
    for attempt in range(3):
        try:
            with opener.open(Request(url,headers={"User-Agent":"StandardsSelector-BSI/1.0","Accept":"application/vnd.openxmlformats-officedocument.spreadsheetml.sheet,application/octet-stream"}),timeout=90) as r:
                if not allowed_redirect(r.geturl()):raise ValueError("Unexpected final workbook host")
                raw=r.read(15_000_001)
                if not raw.startswith(b"PK") or len(raw)>15_000_000:raise ValueError("Download is not a supported Excel workbook")
                return raw
        except HTTPError as exc:
            if exc.code not in {429,500,502,503,504} or attempt==2: raise
            time.sleep(10*(attempt+1))
        except OSError:
            if attempt==2: raise
            time.sleep(10*(attempt+1))

# Exact 2026 workbook links observed in the publisher's public archive.
# These are a documented seed, not guessed URLs. New editions must be
# discovered from the official archive page.
KNOWN_2026 = {
    "2026-01": "https://pages.bsigroup.com/l/35972/2026-01-11/3t9kbdd/35972/1768128381Q9p3sPZr/Update_Standards_JANUARY_2026_Edition.xlsx",
    "2026-02": "https://pages.bsigroup.com/l/35972/2026-01-28/3t9llqd/35972/1769618310Hk1ALA4N/Update_Standards_FEBRUARY_2026_Edition.xlsx",
    "2026-03": "https://pages.bsigroup.com/l/35972/2026-02-26/3t9qf53/35972/1772114260fRw5dgiG/Update_Standards_MARCH_2026_Edition.xlsx",
    "2026-04": "https://pages.bsigroup.com/l/35972/2026-03-26/3t9ssj7/35972/177453468556dcZGry/Update_Standards_APRIL_2026_Edition.xlsx",
    "2026-05": "https://pages.bsigroup.com/l/35972/2026-05-01/3t9wnfb/35972/17776213943lCGgnyq/Update_Standards_MAY_2026_Edition.xlsx",
    "2026-06": "https://pages.bsigroup.com/l/35972/2026-05-27/3t9yg9m/35972/17798780425iKcSSgj/Update_Standards_JUNE_2026_Edition.xlsx",
    "2026-07": "https://pages.bsigroup.com/l/35972/2026-07-10/3tb2v6y/35972/1783686488QMFkI5lJ/Update_Standards_JULY_2026_Edition.xlsx",
    "2026-08": "https://pages.bsigroup.com/l/35972/2026-07-28/3tb3ylp/35972/1785248144iHCeKe9z/Update_Standards_AUGUST_2026_Edition.xlsx",
    "2026-09": "https://pages.bsigroup.com/l/35972/2026-08-31/3tb5zsw/35972/1788172071ughT8nOC/Update_Standards_SEPTEMBER_2026_Edition.xlsx",
    "2026-10": "https://pages.bsigroup.com/l/35972/2026-09-29/3tb84bn/35972/17906906813cz2pFr9/Update_Standards_OCTOBER_2026_Edition.xlsx",
    "2026-11": "https://pages.bsigroup.com/l/35972/2026-10-29/3tbbn52/35972/1793273799E8ZV2M0T/Update_Standards_NOVEMBER_2026_Edition.xlsx",
    "2026-12": "https://pages.bsigroup.com/l/35972/2026-11-26/3tbdymm/35972/1795689644BmvneyEC/Update_Standards_DECEMBER_2026_Edition.xlsx",
}
def workbook_link_period(url):
    url=(url or "").strip()
    if not allowed_file(url):return None
    match=re.search(r"/Update[_ -]Standards[_ -]([A-Za-z]+)[_ -](20\d{2})[_ -]Edition\.xlsx$",urlsplit(url).path,re.I)
    if not match or match[1].upper() not in MONTHS:return None
    return f"{match[2]}-{MONTHS[match[1].upper()]:02d}"

def merge_archive_urls(target,urls,start,final):
    count=0
    for url in urls:
        url=(url or "").strip()
        period=workbook_link_period(url)
        if not period or not month_index(start)<=month_index(period)<=final:continue
        if period in target and target[period]!=url:raise ValueError(f"Conflicting public archive links for {period}")
        target[period]=url;count+=1
    return count

def archive_links(start,out):
    from playwright.sync_api import sync_playwright
    today=dt.date.today()
    final=month_index(f"{today.year}-{today.month:02d}")+1
    seeds={k:v for k,v in KNOWN_2026.items() if month_index(start)<=month_index(k)<=final}
    live={}; diagnostics={"archive":ARCHIVE,"seed_editions":sorted(seeds),"years":[]}
    error=None
    try:
        with sync_playwright() as pw:
            browser=pw.chromium.launch(headless=True)
            try:
                page=browser.new_page()
                response=page.goto(ARCHIVE,wait_until="domcontentloaded",timeout=90000)
                diagnostics["http_status"]=response.status if response else None
                if not response or response.status>=400:raise ValueError(f"BSI archive unavailable: HTTP {response.status if response else '?'}")
                page.get_by_role("heading",name="Update Standards Magazine",exact=True).wait_for(timeout=45000)
                cookie=page.get_by_role("button",name="Reject Optional Cookies",exact=True)
                def dismiss_cookies(wait=False):
                    from playwright.sync_api import TimeoutError as PlaywrightTimeout
                    if wait:
                        try: cookie.wait_for(state="visible",timeout=25000)
                        except PlaywrightTimeout: pass
                    if cookie.count() and cookie.is_visible():
                        cookie.click(timeout=15000)
                        cookie.wait_for(state="hidden",timeout=15000)
                        diagnostics["cookie_banner_rejected"]=True
                # The consent overlay is inserted asynchronously, often after the
                # page title renders. Wait for it rather than racing its arrival.
                dismiss_cookies(wait=True)
                def read_urls():
                    return page.locator("a[href]").evaluate_all("(links) => links.map(a => a.getAttribute('href'))")
                def scan():
                    merge_archive_urls(live,read_urls(),start,final)
                scan()
                for year in range(int(start[:4]),final//12+1):
                    button=page.get_by_role("button",name=f"Update Standards Magazine {year} Editions",exact=True)
                    info={"year":year,"button_found":bool(button.count())}
                    diagnostics["years"].append(info)
                    if not button.count():continue
                    before=[k for k in live if k.startswith(str(year)+"-")]
                    info["links_before"]=len(before)
                    if len(before)==12:continue
                    # Some render paths mount links before showing their text.
                    # Read hrefs, open the accordion only when needed, then wait for its DOM.
                    for attempt in range(2):
                        try:
                            dismiss_cookies()
                            if button.get_attribute("aria-expanded")!="true":button.click(timeout=15000)
                        except Exception as exc:
                            info["click_error"]=str(exc)[:300]
                        for _ in range(10):
                            scan()
                            if any(k.startswith(str(year)+"-") for k in live):break
                            time.sleep(0.7)
                        if any(k.startswith(str(year)+"-") for k in live):break
                    info["links_after"]=len([k for k in live if k.startswith(str(year)+"-")])
                diagnostics["live_editions"]=sorted(live)
                if not live:
                    diagnostics["page_text_excerpt"]=page.locator("body").inner_text()[:4500]
                    page.screenshot(path=str(out/"bsi-archive-screenshot.png"),full_page=True)
            finally:browser.close()
    except Exception as exc:
        error=f"{type(exc).__name__}: {str(exc)[:500]}"
        diagnostics["live_error"]=error
    # Live links supersede a seed URL only when found in the actual official page.
    result={**seeds,**live}
    diagnostics["available_editions"]=sorted(result)
    diagnostics["seed_fallback_editions"]=sorted(seeds.keys()-live.keys())
    (out/"bsi-archive-discovery.json").write_text(json.dumps(diagnostics,indent=2),encoding="utf-8")
    if error and (today.year>2026 or not seeds):
        raise ValueError("Live BSI archive unavailable for ongoing updates: "+error)
    if today.year>2026 and not any(k.startswith(str(today.year)+"-") for k in live):
        raise ValueError("No new-year Excel links discovered; check bsi-archive-discovery.json")
    return result

REFERENCE_NAME="bsi-reference.json.gz"
def digest_rows(rows):
    normalized=sorted(json.dumps(r,sort_keys=True,ensure_ascii=False,separators=(",",":")) for r in rows)
    return hashlib.sha256(json.dumps(normalized,ensure_ascii=False,separators=(",",":")).encode()).hexdigest()
def make_snapshot(raw,source,expected=None):
    edition,rows,sections=parse_workbook(raw,expected)
    # Store only metadata needed for the catalogue. No pricing, contacts, draft
    # titles, or complete Excel files are retained in the public reference.
    selected=[r for r in rows if r["section"] in PUBLISHED|INTERNATIONAL|WITHDRAWN and BRITISH.match(r["code"]) and DATED.search(r["code"]) and not DRAFT.search(r["code"])]
    snapshot={"edition":edition,"source":source,"workbook_rows":len(rows),"sections":sections,
              "data_digest":digest_rows(rows),"catalogue_digest":digest_rows(selected),
              "entries":selected}
    return edition,snapshot
def validate_snapshot(period,snapshot):
    if snapshot.get("edition")!=period or not isinstance(snapshot.get("entries"),list) or snapshot.get("workbook_rows",0)<100:
        raise ValueError(f"Invalid reference edition {period}")
    if digest_rows(snapshot["entries"])!=snapshot.get("catalogue_digest"):
        raise ValueError(f"Reference digest mismatch for {period}")
    for r in snapshot["entries"]:
        if r.get("section") not in PUBLISHED|INTERNATIONAL|WITHDRAWN or not BRITISH.match(r.get("code","")) or not DATED.search(r.get("code","")) or DRAFT.search(r["code"]):
            raise ValueError(f"Invalid reference entry for {period}")
    if not isinstance(snapshot.get("source"),str):raise ValueError("Reference source missing")
def load_reference(path):
    if not path.is_file():return {}
    with gzip.open(path,"rt",encoding="utf-8") as f:
        data=json.load(f)
    if data.get("format")!=1 or not isinstance(data.get("editions"),dict):raise ValueError("Unsupported BSI reference file")
    for period,snapshot in data["editions"].items():
        month_index(period);validate_snapshot(period,snapshot)
    return data["editions"]
def write_reference(path,editions):
    for period,snapshot in editions.items():validate_snapshot(period,snapshot)
    path.write_bytes(gzip.compress(json.dumps({"format":1,"editions":editions},ensure_ascii=False,sort_keys=True,separators=(",",":")).encode(),mtime=0))
def compare_reference(prior,new):
    if not prior:return "new edition"
    if prior["data_digest"]==new["data_digest"]:return "unchanged"
    if prior["catalogue_digest"]==new["catalogue_digest"]:return "other metadata changed"
    return "catalogue change"
def reconcile_reference(reference,links,manual,start,out,fetch=download,archive_ok=True,local_only=False):
    known={p:s for p,s in reference.items() if month_index(p)>=month_index(start)}
    known.update({p:s for p,s in manual.items() if month_index(p)>=month_index(start)})
    periods_available=set(known)|{p for p in links if month_index(p)>=month_index(start)}
    if not periods_available:raise ValueError("No workbook editions or validated reference")
    last=max(periods_available)
    periods=[month_str(n) for n in range(month_index(start),month_index(last)+1)]
    result={};details=[];auto_ok=archive_ok and not local_only
    blocking=[]
    for period in periods:
        old=reference.get(period); provided=manual.get(period); url=links.get(period)
        item={"edition":period,"status":"","source":url or (old or provided or {}).get("source","")}
        if provided:
            current=provided
            item["status"]=compare_reference(old,current)+" (manually supplied)"
            item["manual"]=True
            # User-supplied workbook can support manual publication; never silently
            # auto-publish when an upstream workbook did not download.
            auto_ok=False
            if old and old["data_digest"]==current["data_digest"]:
                current=old
            if url:current=dict(current,source=url)
        elif old and period!=last and (not url or url==old["source"]):
            current=old;item["status"]="validated historical reference reused"
        elif url and not local_only:
            try:
                _,current=make_snapshot(fetch(url),url,period)
                item["status"]=compare_reference(old,current)
                if old and old["data_digest"]==current["data_digest"] and old["source"]==url:
                    current=old
            except Exception as exc:
                auto_ok=False
                item["download_error"]=str(exc)[:500]
                if old and url==old.get("source"):
                    current=old;item["status"]="download unavailable; reference retained; review required"
                else:
                    current=None;item["status"]="new or changed edition unavailable; review required";blocking.append(period)
        elif old:
            current=old
            item["status"]="archive unavailable; reference retained; review required"
            auto_ok=False
        else:
            current=None;item["status"]="missing edition; review required";blocking.append(period);auto_ok=False
        if current:
            validate_snapshot(period,current);result[period]=current
            item["workbook_rows"]=current["workbook_rows"];item["catalogue_digest"]=current["catalogue_digest"]
        details.append(item)
        print(f"BSI {period}: {item['status']}",flush=True)
    if not archive_ok: auto_ok=False
    report={"first":periods[0],"last":last,"automatic_publish_allowed":auto_ok and not blocking,
            "review_required":not auto_ok or bool(blocking),"missing_or_unverified_new_editions":blocking,"editions":details}
    (out/"bsi-reference-comparison.json").write_text(json.dumps(report,indent=2,ensure_ascii=False),encoding="utf-8")
    # Do not accept gaps in the source timeline or disappear a cached edition.
    if blocking:raise ValueError("Manual review/download needed for edition(s): "+", ".join(blocking))
    return result,report

def payload(db):
    stamp=db.execute("SELECT value FROM metadata WHERE key='exported_utc'").fetchone()[0]
    return {"format":1,"exported":stamp,"rows":[list(r) for r in db.execute("SELECT id,acronym,designation,title,'',link,source FROM standards ORDER BY id")]}
def verify(out):
    for name in ("public.sqlite3","search-index.json.gz"):
        if not (out/name).is_file() or (out/name).stat().st_size>=95_000_000: raise ValueError("Missing/oversized data")
    with closing(sqlite3.connect((out/"public.sqlite3").resolve().as_uri()+"?mode=ro",uri=True)) as db:
        if db.execute("PRAGMA integrity_check").fetchall()!=[("ok",)]:raise ValueError("SQLite integrity failed")
        expected=payload(db)
    with gzip.open(out/"search-index.json.gz","rt",encoding="utf-8") as f:
        if json.load(f)!=expected:raise ValueError("Fast-load index mismatch")
def prepare(dbpath,out,active,first,last,scope,link_state=None):
    rows={k:("BSI",v["code"],v["title"],"Publication bulletin month: "+v["edition"]+"; BSI Update Standards Magazine (month of listing, not exact publication day).",v["link"],SOURCE) for k,v in active.items()}
    if not rows:raise ValueError("No relevant BSI publications; refusing empty replacement")
    stats=Counter(new=0,updated=0,removed=0,unchanged=0)
    changes=[]
    with closing(sqlite3.connect(dbpath.resolve().as_uri()+"?mode=ro",uri=True)) as src, closing(sqlite3.connect(out/"public.sqlite3")) as db:
        if src.execute("PRAGMA integrity_check").fetchall()!=[("ok",)]:raise ValueError("Input integrity failed")
        src.backup(db)
        others=db.execute("SELECT * FROM standards WHERE source<>? ORDER BY id",(SOURCE,)).fetchall()
        old=db.execute("SELECT id,acronym,designation,title,abstract,link,source FROM standards WHERE source=? ORDER BY id",(SOURCE,)).fetchall()
        used=set()
        for row in old:
            key=canon(row[2])
            if key not in rows or key in used:
                db.execute("DELETE FROM standards WHERE id=? AND source=?",(row[0],SOURCE));stats["removed"]+=1
                changes.append({"change":"removed","designation":row[2]})
            else:
                used.add(key)
                value=rows[key]
                if row[1:]!=value:
                    db.execute("UPDATE standards SET acronym=?,designation=?,title=?,abstract=?,link=? WHERE id=? AND source=?",(*value[:5],row[0],SOURCE));stats["updated"]+=1
                    changes.append({"change":"updated","designation":value[1]})
                else:stats["unchanged"]+=1
        for key,row in rows.items():
            if key not in used:
                db.execute("INSERT INTO standards(acronym,designation,title,abstract,link,source) VALUES(?,?,?,?,?,?)",row);stats["new"]+=1
                changes.append({"change":"new","designation":row[1]})
        actual=db.execute("SELECT acronym,designation,title,abstract,link,source FROM standards WHERE source=?",(SOURCE,)).fetchall()
        if len(actual)!=len(rows) or {canon(r[1]):r for r in actual}!=rows:raise ValueError("BSI source reconciliation failed")
        if db.execute("SELECT * FROM standards WHERE source<>? ORDER BY id",(SOURCE,)).fetchall()!=others:raise ValueError("Another catalogue changed")
        checkpoint=json.dumps({"start":first,"last":last,"scope":scope},sort_keys=True)
        prior=db.execute("SELECT value FROM metadata WHERE key='bsi_workbook_coverage'").fetchone()
        if prior:
            prior_data=json.loads(prior[0])
            if month_index(last)<month_index(prior_data["last"]):raise ValueError("Archive would roll back a previously applied edition")
            if prior_data["start"]!=first or prior_data["scope"]!=scope:raise ValueError("Existing BSI source configuration changed; review required")
        changed=stats["new"]+stats["updated"]+stats["removed"]
        if link_state is not None:
            encoded=json.dumps(link_state,ensure_ascii=False,sort_keys=True,separators=(",",":"))
            previous_links=db.execute("SELECT value FROM metadata WHERE key=?",(LINK_KEY,)).fetchone()
            if not previous_links or previous_links[0]!=encoded:
                db.execute("INSERT OR REPLACE INTO metadata(key,value) VALUES(?,?)",(LINK_KEY,encoded))
                changed=max(1,changed)
        if changed or not prior or prior[0]!=checkpoint:
            db.execute("INSERT OR REPLACE INTO metadata(key,value) VALUES('bsi_workbook_coverage',?)",(checkpoint,))
            db.execute("INSERT OR REPLACE INTO metadata(key,value) VALUES('exported_utc',?)",(dt.datetime.now(dt.timezone.utc).isoformat(),))
            changed=max(1,changed)
        db.commit()
        (out/"search-index.json.gz").write_bytes(gzip.compress(json.dumps(payload(db),ensure_ascii=False,separators=(",",":")).encode(),mtime=0))
    verify(out)
    (out/"catalogue-changes.json").write_text(json.dumps(changes,ensure_ascii=False,indent=2),encoding="utf-8")
    return changed,dict(stats),len(old)

def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--db",type=Path,default=Path("public.sqlite3"))
    p.add_argument("--output",type=Path,required=True)
    p.add_argument("--input-xlsx",type=Path,nargs="+",help="Manual workbook(s) for offline review")
    p.add_argument("--reference",type=Path,default=Path("automation")/REFERENCE_NAME)
    p.add_argument("--input-dir",type=Path,default=Path("automation/bsi-input"),help="Optional manually supplied official workbooks")
    p.add_argument("--start",default=os.environ.get("BSI_START_EDITION") or START)
    p.add_argument("--scope",choices=("lifescience","all"),default=os.environ.get("BSI_SCOPE") or SCOPE)
    p.add_argument("--verify-only",action="store_true")
    p.add_argument("--link-limit",type=int,default=120,help="Maximum public product checks per online run; stops on 403/429")
    args=p.parse_args()
    if args.verify_only:
        verify(args.output)
        if not load_reference(args.output/REFERENCE_NAME):raise ValueError("Validated workbook reference missing")
        return
    out=args.output;out.mkdir(parents=True,exist_ok=True)
    identity=hashlib.sha256(Path(__file__).read_bytes()+args.start.encode()+args.scope.encode()).hexdigest()
    result={"source":SOURCE,"existing":0,"found":0,"status":"blocked","scope":args.scope}
    report={"eligible":False,"changed":0,"automatic_publish_allowed":False,"review_required":True,"adapter_id":identity,"sources":[result]}
    try:
        month_index(args.start)
        with closing(sqlite3.connect(args.db.resolve().as_uri()+"?mode=ro",uri=True)) as src:
            result["existing"]=src.execute("SELECT COUNT(*) FROM standards WHERE source=?",(SOURCE,)).fetchone()[0]
            saved_links=src.execute("SELECT value FROM metadata WHERE key=?",(LINK_KEY,)).fetchone()
            cached_links=json.loads(saved_links[0]) if saved_links else {}
        reference=load_reference(args.reference)
        manual={}
        paths=list(args.input_xlsx or [])
        if args.input_dir.is_dir():paths.extend(sorted(args.input_dir.glob("*.xlsx")))
        for path in paths:
            raw=path.read_bytes();edition,snapshot=make_snapshot(raw,"manually supplied workbook")
            if edition in manual and manual[edition]["data_digest"]!=snapshot["data_digest"]:
                raise ValueError("Conflicting manual workbook editions: "+edition)
            manual[edition]=snapshot
        archive_ok=not bool(args.input_xlsx)
        links={}
        if archive_ok:
            try:
                links=archive_links(args.start,out)
                diagnostic=json.loads((out/"bsi-archive-discovery.json").read_text(encoding="utf-8"))
                if diagnostic.get("live_error") or not diagnostic.get("live_editions"):archive_ok=False
            except Exception as exc:
                result["archive_warning"]=str(exc)[:400];archive_ok=False
        # Even if archive discovery failed, its known public 2026 links can be
        # attempted; a validated reference can be retained if they fail.
        if not args.input_xlsx:
            for period,url in KNOWN_2026.items():
                if month_index(period)>=month_index(args.start):links.setdefault(period,url)
        resolved,comparison=reconcile_reference(reference,links,manual,args.start,out,archive_ok=archive_ok,local_only=bool(args.input_xlsx))
        report.update(automatic_publish_allowed=comparison["automatic_publish_allowed"],review_required=comparison["review_required"])
        result["reference_comparison"]={k:v for k,v in comparison.items() if k!="editions"}
        periods=sorted(resolved)
        active={};events=[];stats=Counter();coverage=[]
        for period in periods:
            snapshot=resolved[period]
            apply_month(active,snapshot["entries"],args.scope,period,events,stats)
            coverage.append({"edition":period,"source":snapshot["source"],"records":snapshot["workbook_rows"],"sections":snapshot["sections"],"active_after":len(active)})
            print(f"BSI {period}: {snapshot['workbook_rows']} workbook rows; {len(active)} cumulative catalogue records",flush=True)
        (out/"bsi-editions.json").write_text(json.dumps(coverage,indent=2),encoding="utf-8")
        (out/"bsi-retirements.json").write_text(json.dumps(events,indent=2),encoding="utf-8")
        # Preserve pre-start snapshots for optional future backfill without
        # changing the requested catalogue scope.
        full_reference={**reference,**resolved}
        write_reference(out/REFERENCE_NAME,full_reference)
        reference_changed=full_reference!=reference
        if not args.input_xlsx:
            link_state,link_stats=resolve_links(active,cached_links,out,max(0,min(args.link_limit,120)))
            result["knowledge_links"]=link_stats
        else:
            # Offline preview does not visit the shop; previously validated links
            # may still be reused. No legacy product metadata is imported.
            link_state,link_stats=resolve_links(active,cached_links,out,0)
            result["knowledge_links"]=link_stats
        result.update(found=len(active),first_edition=periods[0],last_edition=periods[-1],workbook_statistics=dict(stats))
        changed,counts,existing=prepare(args.db,out,active,periods[0],periods[-1],args.scope,link_state)
        result.update(counts,status="validated workbook catalogue",existing=existing)
        report.update(eligible=True,changed=max(changed,int(reference_changed)))
        (out/"approval.json").write_text(json.dumps({"source":SOURCE,"adapter_id":identity},sort_keys=True)+"\n",encoding="utf-8")
    except Exception as exc:
        result.update(status="blocked; existing retained",error=str(exc))
        for n in ("public.sqlite3","search-index.json.gz","approval.json"):(out/n).unlink(missing_ok=True)
    (out/"update-report.json").write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding="utf-8")
    print(json.dumps(report,ensure_ascii=False,indent=2))
if __name__=="__main__":main()

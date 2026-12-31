"""MedTech Europe (MTE) metadata-only, incremental catalogue updater.

Use only after confirming the publisher permits collecting and republishing
bibliographic metadata in the intended catalogue. This never downloads PDFs,
article text or abstracts. No documents are deleted if they leave the listing.
"""
from contextlib import closing, nullcontext
import argparse, datetime as dt, gzip, hashlib, json, re, sqlite3, time
from pathlib import Path
from urllib.parse import urljoin, urlsplit
from urllib.robotparser import RobotFileParser
from lxml import html

NAME = 'MTE'
SOURCE = 'Guidance_MTE.csv'
CATALOGUE = 'https://www.medtecheurope.org/resource-library/'
BUILTIN = 'mte-library-v2'
AGENT = 'StandardsSelectorCatalogueMonitor'
MAX_BYTES = 8_000_000
HOSTS = {'medtecheurope.org', 'www.medtecheurope.org'}
EXCLUDE = re.compile(r'\b(?:webinar|podcast|event invitation|conference registration|patient stor(?:y|ies)|infographic|press release|video|newsletter|manifesto)\b', re.I)
RELEVANT = re.compile(
    r'\b(?:guidance|guide|guidelines?|recommendations?|checklists?|Q\s*&\s*A|FAQ|regulat\w*|MDR|IVDR|IVD[\s-]|in vitro diagnostic\w*|medical devices?|conformity|notified bod\w*|technical documentation|clinical evaluation|clinical evidence|clinical investigation|performance stud\w*|post[- ]market|vigilance|UDI|EUDAMED|label(?:l)?ing|labelling|cybersecurity|artificial intelligence|AI[- ]enabled|interoperability|quality management|harmoni[sz]\w* standards?|reprocessing|sterili[sz]\w*|medical software|software as a medical device|risk management|safety|health technology assessment|HTA|data protection|anonymi[sz]\w*|data act|digital omnibus|digital framework)\b', re.I)
POSITION = re.compile(r'\b(?:position(?: paper)?|statement|joint letter|industry letter|responds? to|response to|welcomes?|reaction to|proposals?|revision:|consultation|views? on)\b',re.I)
GUIDANCE = re.compile(r'\b(?:guidance|guidelines?|technical guide|practical guide|implementation guide|checklists?|Q\s*&\s*A|FAQ|how to)\b',re.I)
CLASS = lambda name: "contains(concat(' ', normalize-space(@class), ' '), ' "+name+" ')"

def clean(text):
    return ' '.join(text.split())

def safe_host(url):
    p=urlsplit(url)
    return (p.scheme=='https' and p.hostname in HOSTS and not p.username and not p.password
            and p.port in (None,443))

def canonical(url):
    p=urlsplit(url)
    if p.scheme not in ('https','http') or p.hostname not in HOSTS or p.username or p.password or p.port not in (None,80,443):
        raise ValueError('Unexpected MTE link')
    if not re.fullmatch(r'/resource-library/[^/]+/?',p.path,re.I) or p.path.rstrip('/').endswith('/page'):
        raise ValueError('Expected an individual resource-library document link')
    return 'https://www.medtecheurope.org'+p.path.rstrip('/')+'/'

def listing_url(n):
    return CATALOGUE if n==1 else CATALOGUE+f'page/{n}/'

def parse_listing(content):
    root=html.fromstring(content)
    posts=root.xpath("//*[@id='js-posts']")
    if len(posts)!=1: raise ValueError('Expected resource listing container #js-posts')
    cards=posts[0].xpath(".//*["+CLASS('ressource-item')+"]")
    if not cards: raise ValueError('Resource cards missing: layout may have changed')
    rows={}; seen=set(); excluded=0; icons={}
    for card in cards:
        titles=card.xpath(".//h2["+CLASS('ressource-item__title')+"]")
        dates=card.xpath(".//p["+CLASS('ressource-item__small')+"]")
        links=card.xpath(".//*["+CLASS('ressource-item__button-hidden')+"]//a/@href")
        if len(titles)!=1 or len(dates)!=1 or len(links)!=1:
            raise ValueError('Resource card missing title, date or URL')
        title=clean(titles[0].text_content())
        if not title: raise ValueError('Empty document title')
        link=canonical(urljoin(CATALOGUE,links[0]))
        if link in seen: raise ValueError('Duplicate resource URL within page')
        seen.add(link)
        match=re.fullmatch(r'Posted on (\d{2}\.\d{2}\.\d{4})',clean(dates[0].text_content()),re.I)
        if not match: raise ValueError('Unknown resource date format')
        date=dt.datetime.strptime(match.group(1),'%d.%m.%Y').date().isoformat()
        icon_values=card.xpath(".//*[local-name()='use']/@*[local-name()='href' or name()='xlink:href']")
        icon=icon_values[0].rsplit('#',1)[-1] if icon_values else 'unknown'
        icons[icon]=icons.get(icon,0)+1
        # PDF-type resource cards + conservative title selection; do not visit PDFs.
        if icon!='icon-pdf' or EXCLUDE.search(title) or not RELEVANT.search(title):
            excluded+=1; continue
        designation=('Industry Position' if POSITION.search(title) else
                     'Industry Guidance' if GUIDANCE.search(title) else 'Industry Publication')
        # No article text / abstract copied; only a generated date and source label.
        abstract=f'Published: {date}. MedTech Europe industry association publication; not regulator-issued guidance.'
        rows[link]=dict(title=title,link=link,abstract=abstract,designation=designation)
    pagination=posts[0].xpath(".//nav["+CLASS('pagination')+"]//a/@href")
    numbers=[int(m.group(1)) for h in pagination if (m:=re.search(r'/resource-library/page/(\d+)/?$',urlsplit(urljoin(CATALOGUE,h)).path))]
    current=posts[0].xpath(".//nav["+CLASS('pagination')+"]//*[@aria-current='page']/text()")
    current_page=int(clean(current[0])) if current and clean(current[0]).isdigit() else 1
    last=max([current_page]+numbers)
    return rows,seen,excluded,last,current_page,icons

def fetch(session,url):
    if not safe_host(url): raise ValueError('Unsafe source URL')
    for _ in range(4):
        with session.get(url,timeout=(10,45),stream=True,allow_redirects=False) as r:
            if r.is_redirect:
                url=urljoin(url,r.headers.get('Location',''))
                if not safe_host(url): raise ValueError('Unexpected redirect outside MTE HTTPS host')
                continue
            if r.status_code==404 and urlsplit(url).path=='/robots.txt':
                return None,404
            r.raise_for_status()
            content=bytearray()
            for chunk in r.iter_content(65536):
                content.extend(chunk)
                if len(content)>MAX_BYTES: raise ValueError('Page exceeds size limit')
            return bytes(content),r.status_code
    raise ValueError('Too many redirects')

def extract(result,max_pages,html_dir=None):
    if html_dir is None:
        import requests
    docs={}; all_seen=set(); statuses=[]
    result['pages']=statuses
    result['coverage']='partial; title-filtered industry publications, no completeness claim'
    result['retrieval']='local-html' if html_dir is not None else 'online'
    with (requests.Session() if html_dir is None else nullcontext()) as session:
        if session is not None: session.headers.update({'User-Agent':AGENT+'/1.0','Accept':'text/html, text/plain;q=0.9'})
        robot=RobotFileParser()
        delay=1.0
        if html_dir is None:
            robots,status=fetch(session,'https://www.medtecheurope.org/robots.txt')
            robot.parse((robots or b'').decode('utf-8',errors='replace').splitlines())
            delay=max(1.0,float(robot.crawl_delay(AGENT) or robot.crawl_delay('*') or 0))
            rate=robot.request_rate(AGENT) or robot.request_rate('*')
            if rate and rate.requests: delay=max(delay,rate.seconds/rate.requests)
            if delay>60: raise ValueError('robots.txt requests a longer delay than supported; review manually')
        requested=max_pages; advertised=None; truncated=False
        for n in range(1,requested+1):
            if advertised is not None and n>advertised: break
            url=listing_url(n); status=dict(page=n,url=url); statuses.append(status)
            try:
                if html_dir is None:
                    if not robot.can_fetch(AGENT,url): raise ValueError('robots.txt disallows this listing')
                    time.sleep(delay)
                    try:
                        raw,http_status=fetch(session,url)
                    except (requests.RequestException, ValueError) as exc:
                        # Never follow an unsafe redirect. A failed later fetch
                        # does not invalidate a contiguous, already validated prefix.
                        if not docs:
                            raise
                        status.update(status='blocked; stopped',error=str(exc))
                        result['stop_reason']=f'Page {n}: {exc}'
                        truncated=True
                        break
                    status['http_status']=http_status
                else:
                    f=html_dir/f'page-{n}.html'
                    with f.open('rb') as stream: raw=stream.read(MAX_BYTES+1)
                    if len(raw)>MAX_BYTES: raise ValueError('Local page exceeds size limit')
                    status['local_file']=str(f)
                rows,seen,excluded,last,current,icons=parse_listing(raw)
                if current!=n: raise ValueError('Pagination returned the wrong page')
                if all_seen & seen: raise ValueError('Pagination overlaps an earlier page; rerun preview')
                if advertised is None: advertised=last
                elif last!=advertised: raise ValueError('Listing page count changed during capture')
                if n<advertised and len(seen)!=12: raise ValueError('Unexpected non-final page length')
                all_seen.update(seen); docs.update(rows)
                status.update(status='validated',cards=len(seen),found=len(rows),excluded=excluded,icons=icons)
            except Exception as exc:
                status.update(status='blocked',error=str(exc)); raise
    if not docs: raise ValueError('No selected industry publications: check filters and page layout')
    result.update(found=len(docs),cards_seen=len(all_seen),pages_scanned=len(statuses),
                  pages_validated=sum(p['status']=='validated' for p in statuses),
                  pages_advertised=advertised,pages_requested=max_pages,excluded=len(all_seen)-len(docs),
                  retrieval_truncated=truncated)
    if truncated:
        result['coverage']='partial; validated prefix only; later page unavailable; no completeness claim'
    return list(docs.values())
def prepare(dbpath,out,candidates,result):
    changes=[]; updates={}; additions=0
    with closing(sqlite3.connect(dbpath.resolve().as_uri()+'?mode=ro',uri=True)) as src, closing(sqlite3.connect(out/'public.sqlite3')) as db:
        if src.execute('PRAGMA integrity_check').fetchall()!=[('ok',)]: raise ValueError('Input integrity failed')
        src.backup(db)
        sql='SELECT id,acronym,designation,title,abstract,link,source FROM standards ORDER BY id'
        before=db.execute(sql).fetchall(); old=[r for r in before if r[6]==SOURCE]; result['existing']=len(old)
        links={canonical(r[5]):r for r in old}
        if len(links)!=len(old): raise ValueError('Duplicate existing MTE URLs')
        for c in candidates:
            r=links.get(c['link'])
            row=(NAME,c['designation'],c['title'],c['abstract'],c['link'],SOURCE)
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
    result.update(new=additions,updated=len(updates),removed=0,unchanged=len(old)-len(updates),
                  status=('validated; partial retrieval' if result.get('retrieval_truncated') else 'validated'))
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
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--db',type=Path,default=Path('public.sqlite3'))
    p.add_argument('--output',type=Path,required=True)
    p.add_argument('--verify-only',action='store_true')
    p.add_argument('--max-pages',type=int,default=3)
    p.add_argument('--html-dir',type=Path,help='Optional locally saved page-1.html, page-2.html, etc.')
    p.add_argument('--reuse-confirmed',action='store_true',help='Confirm permission for catalogue metadata reuse')
    args=p.parse_args()
    if args.verify_only: verify(args.output); return
    out=args.output; out.mkdir(parents=True,exist_ok=True)
    identity=hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
    result=dict(name=NAME,source=SOURCE,catalogue=CATALOGUE,mode=BUILTIN,existing=0,found=0)
    report=dict(eligible=False,changed=0,adapter_id=identity,sources=[result])
    try:
        if not args.reuse_confirmed: raise ValueError('Confirm publisher metadata reuse permission before extraction')
        if not 1<=args.max_pages<=100: raise ValueError('max-pages must be 1 through 100')
        with closing(sqlite3.connect(args.db.resolve().as_uri()+'?mode=ro',uri=True)) as db:
            result['existing']=db.execute('SELECT count(*) FROM standards WHERE source=?',(SOURCE,)).fetchone()[0]
        candidates=extract(result,args.max_pages,args.html_dir)
        changed=prepare(args.db,out,candidates,result)
        (out/'approval.json').write_text(json.dumps(dict(source=SOURCE,adapter_id=identity),sort_keys=True)+'\n')
        report.update(eligible=True,changed=changed)
    except Exception as exc:
        result.update(status='blocked; existing retained',error=str(exc))
        for n in ('public.sqlite3','search-index.json.gz','approval.json','catalogue-changes.json'):
            (out/n).unlink(missing_ok=True)
    (out/'update-report.json').write_text(json.dumps(report,ensure_ascii=False,indent=2))
    print(json.dumps(result,indent=2,ensure_ascii=False))
if __name__=='__main__': main()

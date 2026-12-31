"""SAHPRA incremental bibliographic catalogue: guidelines and industry communications.
Collects only listing metadata and official document landing-page URLs.
No document bodies, PDFs, or SharePoint links are downloaded or copied.
"""
from contextlib import closing
import argparse, datetime as dt, gzip, hashlib, json, re, sqlite3, time
from pathlib import Path
from urllib.parse import urljoin, urlsplit
from urllib.robotparser import RobotFileParser
from lxml import html

NAME='SAHPRA'
SOURCE='Guidance_SAHPRA.csv'
CATALOGUE='https://www.sahpra.org.za/'
BUILTIN='sahpra-tables-v1'
LISTINGS={
    'guidelines': ('https://www.sahpra.org.za/guidelines/','Guidelines','guideline'),
    'communications': ('https://www.sahpra.org.za/communication-to-industry/','Communication to Industry','communication-to-industry'),
}
AGENT='StandardsSelectorCatalogueMonitor'
HOSTS={'sahpra.org.za','www.sahpra.org.za'}
MAX_BYTES=8_000_000
HEADERS=['Document Number','Title','Categories','Date Updated','Version','Units','Link','doc_categories_hfilter','doc_tags_hfilter']
CLASS=lambda name:"contains(concat(' ', normalize-space(@class), ' '), ' "+name+" ')"

def clean(s): return ' '.join(s.split())

def safe_host(url):
    p=urlsplit(url)
    return p.scheme=='https' and p.hostname in HOSTS and not p.username and not p.password and p.port in (None,443)

def canonical(url):
    url=urljoin(CATALOGUE,url)
    p=urlsplit(url)
    if not safe_host(url) or not re.fullmatch(r'/document/[^/]+/?',p.path):
        raise ValueError('Invalid SAHPRA document landing-page URL')
    return 'https://www.sahpra.org.za'+p.path.rstrip('/')+'/'

def parse_listing(raw,name):
    url,heading,category=LISTINGS[name]
    root=html.fromstring(raw)
    headings=root.xpath('//h1')
    if len(headings)!=1 or clean(headings[0].text_content()).casefold()!=heading.casefold():
        raise ValueError('Wrong SAHPRA listing heading')
    tables=root.xpath("//table["+CLASS('posts-data-table')+"]")
    if len(tables)!=1: raise ValueError('Expected one SAHPRA metadata table')
    table=tables[0]
    if [clean(e.text_content()) for e in table.xpath('./thead//th')]!=HEADERS:
        raise ValueError('Unexpected table headings')
    rows=table.xpath('./tbody/tr')
    if not rows: raise ValueError('Empty SAHPRA table')
    docs={}; seen_links=set()
    for tr in rows:
        ident=re.fullmatch(r'post-row-(\d+)',tr.get('id',''))
        if not ident: raise ValueError('Missing persistent document ID')
        key=ident.group(1)
        cells=tr.xpath('./td')
        if len(cells)!=9: raise ValueError('Unexpected table row structure')
        fields=[clean(c.text_content()) for c in cells]
        number,title,categories,updated,version,units,_,category_keys,_=fields
        links=cells[1].xpath('./a/@href')
        if len(links)!=1 or not title or not categories or category not in category_keys.split():
            raise ValueError('Missing title, target category or document landing page')
        link=canonical(links[0])
        date=dt.datetime.strptime(updated,'%d/%m/%Y').date().isoformat()
        if not version.isdigit(): raise ValueError('Invalid document version')
        if key in docs or link in seen_links: raise ValueError('Duplicate row ID or URL within listing')
        seen_links.add(link)
        designation=number or ('Guideline' if 'guideline' in category_keys.split() else 'Communication')
        meta=f'Last updated: {date}. Version: {version}. Category: {categories}.'
        if units: meta+=f' Units: {units}.'
        meta+=f' SAHPRA document ID: {key}.'
        docs[key]=dict(key=key,title=title,designation=designation,abstract=meta,link=link,date=date,version=int(version))
    return docs

def fetch(session,url):
    if not safe_host(url): raise ValueError('Unsafe SAHPRA URL')
    for _ in range(4):
        with session.get(url,timeout=(10,45),stream=True,allow_redirects=False) as r:
            if r.is_redirect:
                url=urljoin(url,r.headers.get('Location',''))
                if not safe_host(url): raise ValueError('Unexpected redirect outside SAHPRA HTTPS host')
                continue
            r.raise_for_status()
            content=bytearray()
            for chunk in r.iter_content(65536):
                content.extend(chunk)
                if len(content)>MAX_BYTES: raise ValueError('Response exceeds size limit')
            return bytes(content),r.status_code
    raise ValueError('Too many redirects')

def extract(result,html_dir=None):
    from contextlib import nullcontext
    if html_dir is None: import requests
    result.update(retrieval='local-html' if html_dir else 'online',
                  coverage='partial; official guidelines and industry communications listings only; no completeness claim',
                  listings=[])
    docs={}; by_link={}; duplicate=0
    with (requests.Session() if html_dir is None else nullcontext()) as session:
        delay=1.0; policy=RobotFileParser()
        if session:
            session.headers.update({'User-Agent':AGENT+'/1.0','Accept':'text/html,text/plain;q=0.9'})
            robots,_=fetch(session,urljoin(CATALOGUE,'robots.txt'))
            policy.parse(robots.decode('utf-8',errors='replace').splitlines())
            delay=max(1.0,float(policy.crawl_delay(AGENT) or policy.crawl_delay('*') or 0))
            rate=policy.request_rate(AGENT) or policy.request_rate('*')
            if rate and rate.requests: delay=max(delay,rate.seconds/rate.requests)
            if delay>60: raise ValueError('robots.txt requires longer delay; review manually')
        for name,(url,_,_) in LISTINGS.items():
            status=dict(name=name,url=url); result['listings'].append(status)
            try:
                if html_dir:
                    with (html_dir/f'{name}.html').open('rb') as f: raw=f.read(MAX_BYTES+1)
                    if len(raw)>MAX_BYTES: raise ValueError('HTML exceeds size limit')
                else:
                    if not policy.can_fetch(AGENT,url): raise ValueError('robots.txt disallows listing')
                    time.sleep(delay)
                    raw,http=fetch(session,url);status['http_status']=http
                parsed=parse_listing(raw,name)
                for key,row in parsed.items():
                    if key in docs and docs[key]!=row: raise ValueError(f'Conflicting metadata for document {key}')
                    if row['link'] in by_link and by_link[row['link']]!=key: raise ValueError('Conflicting document IDs for landing page')
                duplicate+=len(docs.keys() & parsed.keys())
                docs.update(parsed); by_link.update({r['link']:k for k,r in parsed.items()})
                status.update(status='validated',found=len(parsed))
            except Exception as exc:
                status.update(status='blocked',error=str(exc))
    validated=sum(s['status']=='validated' for s in result['listings'])
    result.update(found=len(docs),duplicate_occurrences=duplicate,listings_validated=validated,
                  all_listings_validated=validated==len(LISTINGS))
    if not docs: raise ValueError('No validated SAHPRA records; inspect listing diagnostics')
    if validated<len(LISTINGS): result['coverage']='partial; at least one listing blocked; validated listings only'
    return list(docs.values())

def existing_key(row):
    m=re.search(r'SAHPRA document ID: (\d+)\.',row[4] or '')
    return m.group(1) if m else None

def prepare(dbpath,out,candidates,result):
    changes=[]; updates={}; additions=0
    with closing(sqlite3.connect(dbpath.resolve().as_uri()+'?mode=ro',uri=True)) as src, closing(sqlite3.connect(out/'public.sqlite3')) as db:
        if src.execute('PRAGMA integrity_check').fetchall()!=[('ok',)]: raise ValueError('Input integrity failed')
        src.backup(db)
        sql='SELECT id,acronym,designation,title,abstract,link,source FROM standards ORDER BY id'
        before=db.execute(sql).fetchall(); old=[r for r in before if r[6]==SOURCE]; result['existing']=len(old)
        ids={existing_key(r):r for r in old if existing_key(r)}
        links={canonical(r[5]):r for r in old}
        if len(ids)!=sum(bool(existing_key(r)) for r in old) or len(links)!=len(old):
            raise ValueError('Duplicate existing SAHPRA IDs or links')
        for c in candidates:
            r=ids.get(c['key']) or links.get(c['link'])
            other=links.get(c['link'])
            if other and existing_key(other) not in (None,c['key']):
                raise ValueError('Landing URL belongs to another stored SAHPRA document')
            if r and other and r[0]!=other[0]: raise ValueError('Existing ID and URL identify different rows')
            row=(NAME,c['designation'],c['title'],c['abstract'],c['link'],SOURCE)
            if r:
                previous_date=re.search(r'Last updated: (\d{4}-\d{2}-\d{2})',r[4] or '')
                if previous_date and previous_date.group(1)>c['date']: continue
                old_version=re.search(r'Version: (\d+)\.',r[4] or '')
                if previous_date and previous_date.group(1)==c['date'] and old_version and int(old_version.group(1))>c['version']: continue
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
    result.update(new=additions,updated=len(updates),removed=0,unchanged=len(old)-len(updates),status=('validated' if result.get('all_listings_validated') else 'validated; partial retrieval'))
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
    p.add_argument('--html-dir',type=Path,help='Optional folder containing guidelines.html and communications.html')
    args=p.parse_args()
    if args.verify_only: verify(args.output); return
    out=args.output; out.mkdir(parents=True,exist_ok=True)
    identity=hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
    result=dict(name=NAME,source=SOURCE,catalogue=CATALOGUE,mode=BUILTIN,existing=0,found=0)
    report=dict(eligible=False,changed=0,adapter_id=identity,sources=[result])
    try:
        with closing(sqlite3.connect(args.db.resolve().as_uri()+'?mode=ro',uri=True)) as db:
            result['existing']=db.execute('SELECT count(*) FROM standards WHERE source=?',(SOURCE,)).fetchone()[0]
        candidates=extract(result,args.html_dir)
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

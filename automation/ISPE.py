"""Incremental ISPE public publication metadata monitor; never deletes rows."""
import argparse, datetime as dt, gzip, hashlib, json, re, sqlite3, time, unicodedata
from contextlib import closing
from pathlib import Path
from urllib.parse import urljoin,urlsplit,urlunsplit
from urllib.request import Request,urlopen
from urllib.error import HTTPError
from urllib.robotparser import RobotFileParser
from lxml import html

NAME='ISPE'
SOURCE='Guidance_ISPE.csv'
CATALOGUE='https://ispe.org/publications/guidance-documents'
SOURCES=[(CATALOGUE,'guidance'),
         ('https://guidance-docs.ispe.org/action/showPublications?pubType=book','book'),
         ('https://ispe.org/white-papers','white-paper')]
FIELDS='id,acronym,designation,title,abstract,link,source'
AGENT='StandardsSelector-CatalogueMonitor'
ALLOWED={'ispe.org','www.ispe.org','guidance-docs.ispe.org','www.guidance-docs.ispe.org'}
SEED=[
 ('Good Practice Guide: Airflow Visualization Studies','https://ispe.org/publications/guidance-documents/good-practice-guide-airflow-visualization-studies'),
 ('Good Practice Guide: Sustainable Critical Utilities','https://ispe.org/publications/guidance-documents/good-practice-guide-sustainable-critical-utilities'),
 ('Guide: RNA-Based Therapeutics Manufacturing','https://ispe.org/publications/guidance-documents/guide-rna-based-therapeutics-manufacturing')]
INACTIVE=re.compile(r'\b(?:withdrawn|superseded|obsolete|archived|draft|coming soon|forthcoming|pre-order|consultation)\b',re.I)
GUIDE=re.compile(r'^(?:ISPE\s+)?(?:Good Practice Guide|GAMP\b|Baseline(?:[®™]\s*)?\s+Guide|Guide\s*:|APQ\b|PQLI\b|SOP Template|Handbook\s*:|Technical Report|White Paper|Report\s*:|\d{4}\s+ISPE\b)',re.I)

def clean(x): return ' '.join((x or '').split())
def dump(path,data): path.write_text(json.dumps(data,ensure_ascii=False,indent=2),encoding='utf-8')
def titlekey(title):
    title=unicodedata.normalize('NFKC',title).casefold().replace('®','').replace('™','')
    title=re.sub(r'^ispe\s+','',title)
    return re.sub(r'[^a-z0-9]+','',title)

def norm(url):
    p=urlsplit(url)
    return urlunsplit(('https',(p.hostname or '').lower().removeprefix('www.'),p.path.rstrip('/'),'',''))

def link_type(url):
    p=urlsplit(url)
    if p.scheme!='https' or p.hostname not in ALLOWED or p.username or p.password or p.port not in (None,443): return None
    path=p.path.rstrip('/')
    if p.hostname in ('ispe.org','www.ispe.org'):
        if re.fullmatch(r'/publications/guidance-documents/[a-z0-9][a-z0-9-]+',path,re.I):return 'guidance'
        if re.fullmatch(r'/(?:publications/)?white-papers/[a-z0-9][a-z0-9-]+',path,re.I):return 'white-paper'
    elif re.fullmatch(r'/doi/book/10\.\d{4,9}/[a-z0-9._-]+',path,re.I):return 'book'
    return None

def fetch(url,accept='text/html,application/xhtml+xml'):
    req=Request(url,headers={'User-Agent':AGENT+'/1.0','Accept':accept})
    with urlopen(req,timeout=55) as r:
        if urlsplit(r.geturl()).hostname not in ALLOWED: raise ValueError('Unexpected redirect')
        data=r.read(10_000_001)
        if len(data)>10_000_000: raise ValueError('Response too large')
        return data,r.geturl(),r.headers.get('Content-Type','').lower()

def allowed(url,cache):
    p=urlsplit(url); root=p.scheme+'://'+p.netloc
    if root not in cache:
        try:
            raw,final,ctype=fetch(root+'/robots.txt','text/plain')
        except HTTPError as e:
            if e.code in (404,410): cache[root]=None
            else: raise ValueError(f'robots.txt unavailable (HTTP {e.code}); no automated access') from None
        else:
            if urlsplit(final).hostname!=p.hostname or 'html' in ctype:
                raise ValueError('Unexpected robots.txt response')
            robot=RobotFileParser();robot.parse(raw.decode('utf-8',errors='replace').splitlines())
            cache[root]=robot
    if cache[root] is not None and not cache[root].can_fetch(AGENT,url):
        raise ValueError('robots.txt disallows this catalogue')
    return True

def public_card_date(anchor,base,link):
    for node in list(anchor.iterancestors())[:5]:
        urls={norm(urljoin(base,a.get('href'))) for a in node.xpath('.//a[@href]') if link_type(urljoin(base,a.get('href')))}
        if len(urls)>1: break
        if urls!={norm(link)}: continue
        dates=set()
        for el in node.xpath('.//*[@itemprop="datePublished"]'):
            raw=clean(el.get('datetime') or el.get('content') or el.text_content())
            m=re.fullmatch(r'((?:19|20)\d{2}-\d{2}-\d{2})(?:T[^\s]+)?',raw)
            if m:
                try: dates.add(dt.date.fromisoformat(m[1]).isoformat())
                except ValueError: pass
        if dates: return next(iter(dates)) if len(dates)==1 else ''
    return ''


def record(title,link,kind,date=""):
    designation='White Paper' if kind=='white-paper' else 'ISPE Guidance'
    return (NAME,designation,title,('Publication date: '+date+'; ' if date else '')+'Official ISPE publication metadata. See linked publication for details.',norm(link),SOURCE)

def parse(raw,base,expected):
    tree=html.fromstring(raw)
    # Use only actual publicly exposed links, never the hidden FUSE search endpoint.
    roots=tree.xpath('//main | //*[@role="main"]') or [tree]
    results={}; skipped=[]
    for root in roots:
        for a in root.xpath('.//a[@href]'):
            url=urljoin(base,a.get('href'));kind=link_type(url)
            if kind!=expected: continue
            title=clean(a.text_content())
            if not title or len(title)<10 or title.lower() in ('read more','learn more','view publication','view guide'):
                title=clean(a.get('title') or a.get('aria-label'))
            if not title or len(title)<10 or len(title)>300 or INACTIVE.search(title):
                skipped.append({'title':title,'link':url});continue
            # Require explicitly publication-like titles for the main catalogue;
            # the official book endpoint and white-paper paths identify type.
            if kind=='guidance' and not GUIDE.search(title):
                skipped.append({'title':title,'link':url});continue
            if re.search(r'^(?:download|buy|purchase|view|read|access|learn more|click here|guidance documents|all guidance documents|white papers|publications)\b',title,re.I):
                skipped.append({'title':title,'link':url});continue
            key=norm(url); row=record(title,url,kind,public_card_date(a,base,url))
            if key in results and titlekey(results[key][2])!=titlekey(title):
                skipped.append({'title':title,'link':url,'reason':'conflicting duplicate label'});continue
            if key not in results or (not results[key][3].startswith('Publication date:') and row[3].startswith('Publication date:')): results[key]=row
    if not results: raise ValueError('No validated public publication links')
    return list(results.values()),skipped

def extract(out,allow_seed=False,input_html=None):
    candidates=[];reports=[];cache={}
    if input_html:
        rows,skipped=parse(input_html.read_bytes(),CATALOGUE,'guidance')
        candidates.extend(rows);reports.append({'url':CATALOGUE,'found':len(rows),'status':'local HTML','skipped':skipped})
    else:
        for url,kind in SOURCES:
            try:
                allowed(url,cache)
                raw,base,ctype=fetch(url)
                if 'html' not in ctype: raise ValueError('Expected public HTML catalogue')
                rows,skipped=parse(raw,base,kind)
                candidates.extend(rows);reports.append({'url':url,'found':len(rows),'status':'validated public links','skipped':skipped})
            except Exception as e:
                reports.append({'url':url,'found':0,'status':'unavailable','error':str(e)})
            time.sleep(3)
    # The user provided these exact title/link pairs. Manual publication is
    # permitted for this verified reference even if live discovery is blocked.
    if allow_seed:
        candidates=[record(t,u,'guidance') for t,u in SEED]+candidates
    dump(out/'discovery-report.json',reports)
    if not candidates: raise ValueError('No public ISPE catalogue links accessible; existing database retained')
    unique={}
    for r in candidates:
        key=norm(r[4])
        if key not in unique or (not unique[key][3].startswith('Publication date:') and r[3].startswith('Publication date:')): unique[key]=r
    return list(unique.values()),reports

def validate_candidate(r):
    if len(r)!=6 or r[0]!=NAME or r[5]!=SOURCE or not link_type(r[4]) or not r[2].strip() or INACTIVE.search(r[2]):
        raise ValueError('Invalid candidate: '+str(r))

def payload(db):
    stamp=db.execute("SELECT value FROM metadata WHERE key='exported_utc'").fetchone()[0]
    return {'format':1,'exported':stamp,'rows':[list(r) for r in db.execute("SELECT id,acronym,designation,title,'',link,source FROM standards ORDER BY id")]}

def verify(out):
    for name in ('public.sqlite3','search-index.json.gz'):
        if (out/name).stat().st_size>=95_000_000: raise ValueError('File approaching GitHub size limit')
    with closing(sqlite3.connect((out/'public.sqlite3').resolve().as_uri()+'?mode=ro',uri=True)) as db:
        if db.execute('PRAGMA integrity_check').fetchall()!=[('ok',)]: raise ValueError('SQLite integrity failed')
        data=payload(db)
    with gzip.open(out/'search-index.json.gz','rt',encoding='utf-8') as f:
        if json.load(f)!=data: raise ValueError('Fast-load index mismatch')


def prepare(dbpath,out,rows):
    counts={'new':0,'updated':0,'removed':0,'unchanged':0};changes=[]
    with closing(sqlite3.connect(dbpath.resolve().as_uri()+'?mode=ro',uri=True)) as src, closing(sqlite3.connect(out/'public.sqlite3')) as db:
        if src.execute('PRAGMA integrity_check').fetchall()!=[('ok',)]: raise ValueError('Input SQLite integrity failed')
        src.backup(db)
        old=db.execute(f'SELECT {FIELDS} FROM standards WHERE source=? ORDER BY id',(SOURCE,)).fetchall()
        other=db.execute(f'SELECT {FIELDS} FROM standards WHERE source<>? ORDER BY id',(SOURCE,)).fetchall()
        links={norm(r[5]) for r in old};titles={titlekey(r[3]) for r in old}; updated={}
        exact={tuple(r[1:]) for r in old}
        maxid=db.execute('SELECT coalesce(max(id),0) FROM standards').fetchone()[0]
        for r in rows:
            r=tuple(r)
            if r in exact: continue
            validate_candidate(r)
            if norm(r[4]) in links or titlekey(r[2]) in titles:
                matches=[x for x in old if norm(x[5])==norm(r[4]) and titlekey(x[3])==titlekey(r[2])]
                date=re.match(r'^Publication date: (\d{4}-\d{2}-\d{2});',r[3])
                if len(matches)==1 and date:
                    prev=matches[0]
                    known=re.match(r'^Publication date: (\d{4}-\d{2}-\d{2});',prev[4])
                    if not known:
                        abstract=('Publication date: '+date[1]+'; '+prev[4]).strip()
                        db.execute('UPDATE standards SET abstract=? WHERE id=? AND source=?',(abstract,prev[0],SOURCE))
                        updated[prev[0]]=(*prev[:4],abstract,*prev[5:]);counts['updated']+=1
                        changes.append({'change':'publication date','id':prev[0],'date':date[1]})
                continue
            maxid+=1
            db.execute(f'INSERT INTO standards({FIELDS}) VALUES(?,?,?,?,?,?,?)',(maxid,*r))
            links.add(norm(r[4]));titles.add(titlekey(r[2]))
            counts['new']+=1;changes.append({'change':'new','after':list(r)})
        counts['unchanged']=len(old)-len(updated)
        if db.execute(f'SELECT {FIELDS} FROM standards WHERE source<>? ORDER BY id',(SOURCE,)).fetchall()!=other:
            raise ValueError('Other catalogues changed')
        after=db.execute(f'SELECT {FIELDS} FROM standards WHERE source=? ORDER BY id',(SOURCE,)).fetchall()
        if not {updated.get(r[0],r) for r in old}.issubset(set(after)) or len(after)!=len(old)+counts['new']:
            raise ValueError('Existing ISPE rows not preserved')
        if counts['new'] or counts['updated']: db.execute("INSERT OR REPLACE INTO metadata(key,value) VALUES('exported_utc',?)",(dt.datetime.now(dt.timezone.utc).isoformat(),))
        db.commit()
        (out/'search-index.json.gz').write_bytes(gzip.compress(json.dumps(payload(db),ensure_ascii=False,separators=(',',':')).encode(),mtime=0))
    verify(out);dump(out/'catalogue-changes.json',changes)
    counts['final_count']=len(after)
    return counts['new']+counts['updated'],counts

def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--db',type=Path,default=Path('public.sqlite3'))
    p.add_argument('--output',type=Path,required=True)
    p.add_argument('--verify-only',action='store_true')
    p.add_argument('--allow-seed',action='store_true')
    p.add_argument('--input-html',type=Path)
    p.add_argument('--seed-only',action='store_true',help='Import only the three exact user-provided references')
    a=p.parse_args();out=a.output
    if a.verify_only: verify(out);return
    out.mkdir(parents=True,exist_ok=True)
    adapter=hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
    result={'name':NAME,'source':SOURCE,'catalogue':CATALOGUE,'mode':'incremental-public-metadata','existing':0,'found':0}
    report={'eligible':False,'changed':0,'adapter_id':adapter,'sources':[result]}
    try:
        with closing(sqlite3.connect(a.db.resolve().as_uri()+'?mode=ro',uri=True)) as db:
            result['existing']=db.execute('SELECT count(*) FROM standards WHERE source=?',(SOURCE,)).fetchone()[0]
        if a.seed_only:
            rows=[record(t,u,'guidance') for t,u in SEED];reports=[{'status':'manual verified references only'}]
            dump(out/'discovery-report.json',reports)
        else: rows,reports=extract(out,a.allow_seed,a.input_html)
        result['found']=len(rows)
        result['discovery_sources']=reports
        changed,counts=prepare(a.db,out,rows);result.update(counts,status='validated')
        report.update(eligible=True,changed=changed)
        dump(out/'approval.json',{'source':SOURCE,'adapter_id':adapter})
    except Exception as exc:
        result.update(status='blocked; existing retained',error=str(exc))
        for n in ('public.sqlite3','search-index.json.gz','approval.json'): (out/n).unlink(missing_ok=True)
    dump(out/'update-report.json',report);print(json.dumps(report,ensure_ascii=False,indent=2),flush=True)

if __name__=='__main__': main()

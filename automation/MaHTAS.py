"""Independent catalogue adapter. Only official public metadata; never fetch PDF contents."""
from __future__ import annotations
import argparse, datetime as dt, gzip, hashlib, html, json, re, sqlite3, time
from pathlib import Path
from contextlib import closing
from urllib.parse import urljoin,urlsplit,urlunsplit,parse_qs
from urllib.request import Request,urlopen
from urllib.error import HTTPError,URLError
from urllib.robotparser import RobotFileParser
from bs4 import BeautifulSoup

FIELDS='id,acronym,designation,title,abstract,link,source'
UA='Standards-Selector metadata catalogue (+https://github.com/MartinCKing/Standards-Selector)'
INACTIVE=re.compile(r'\b(?:obsolete|withdrawn|superseded|revoked|repealed|cancelled|draft|public consultation|history of (?:minor )?revision|tracked changes)\b',re.I)
MONTHS={x.lower():i for i,x in enumerate('January February March April May June July August September October November December'.split(),1)}
MONTHS.update({k[:3]:v for k,v in list(MONTHS.items())})
MONTHS.update({'januari':1,'februari':2,'mac':3,'mei':5,'jun':6,'julai':7,'ogos':8,'oktober':10,'disember':12})
def inactive_status(title):
    return 'withdrawn' if re.search(r'\b(?:obsolete|withdrawn|superseded|revoked|repealed|cancelled)\b',title.replace("_"," "),re.I) else 'not current'
def clean(x):return ' '.join(str(x or '').replace('\xa0',' ').split())
def norm(x):return re.sub(r'[^a-z0-9]+','',clean(x).casefold())
def dump(p,x):p.write_text(json.dumps(x,ensure_ascii=False,indent=2),encoding='utf-8')
def date(raw):
    s=clean(raw).replace('.','')
    if not s or s in ('-','–','—','N/A'):return ''
    if re.fullmatch(r'(?:19|20)\d{2}',s):return s
    if re.fullmatch(r'\d{4}-\d{2}-\d{2}',s):return dt.date.fromisoformat(s).isoformat()
    if re.fullmatch(r'\d{4}-\d{2}',s):dt.date.fromisoformat(s+'-01');return s
    m=re.fullmatch(r'(?:(\d{1,2})\s+)?([A-Za-z]+)[ -]+(\d{2}|\d{4})',s)
    if m and m[2].lower() in MONTHS:
        year=int(m[3]);year=year+2000 if year<100 else year;mo=MONTHS[m[2].lower()]
        return dt.date(year,mo,int(m[1])).isoformat() if m[1] else f'{year:04d}-{mo:02d}'
    raise ValueError('Unrecognized date '+raw)
def allowed(u):
    h=urlsplit(u).hostname or ''
    return urlsplit(u).scheme=='https' and not urlsplit(u).username and not urlsplit(u).password and any(h==x or h.endswith('.'+x) for x in HOSTS)
def link(base,a):
    if a is None or not a.get('href'):return ''
    u=urljoin(base,a['href'].strip())
    if not allowed(u):return ''
    p=urlsplit(u)
    return urlunsplit((p.scheme,p.netloc,p.path,p.query,''))
def row(key,title,href,d,kind,role,status='published'):
    return dict(key=key,title=clean(title),link=href,date=d,kind=kind,role=role,status=status)
def tables(soup,needed):
    found=[]
    for t in soup.find_all('table'):
        for tr in t.find_all('tr'):
            if tr.find_parent('table') is not t:continue
            cs=tr.find_all(['th','td'],recursive=False);heads=[norm(c.get_text(' ',strip=True)) for c in cs]
            if all(h in heads for h in needed):
                found.append((t,{h:heads.index(h) for h in needed},tr));break
    return found
def data_rows(t,header):
    past=False
    for tr in t.find_all('tr'):
        if tr.find_parent('table') is not t:continue
        if tr is header:past=True;continue
        if not past:continue
        cs=tr.find_all(['td','th'],recursive=False)
        if not cs or not clean(tr.get_text(' ',strip=True)):continue
        if len(cs)==1 and cs[0].get('colspan'):continue
        yield cs
def cell(cs,i):
    if i>=len(cs):raise ValueError('Malformed catalogue row')
    return cs[i]
def txt(c):return clean(c.get_text(' ',strip=True))
def titlelink(c,base):
    links=[(txt(a),link(base,a)) for a in c.find_all('a',href=True) if link(base,a)]
    if len({u for _,u in links})!=1:raise ValueError('Expected exactly one official title link: '+txt(c))
    return links[0][1]
def keyurl(u):
    p=urlsplit(u);return p.path.replace('/~npraweb/','/').removesuffix('.html').rstrip('/')+('?' + p.query if p.query else '')

class Fetcher:
    def __init__(self,ref=None,out=None):self.ref=ref;self.out=out;self.robots={};self.last=0
    def request(self,u):
        if self.out:dump(self.out/'progress.json', {'phase':'request','url':u})
        print(f'MaHTAS request: {u}', flush=True)
        if not allowed(u):raise ValueError('Unexpected host: '+u)
        time.sleep(max(0,2.5-(time.monotonic()-self.last)))
        self.last=time.monotonic()
        with urlopen(Request(u,headers={'User-Agent':UA,'Accept':'text/html,application/xhtml+xml,text/plain'}),timeout=45) as r:
            if not allowed(r.geturl()):raise ValueError('Unexpected redirect: '+r.geturl())
            return r.read(12_000_001)
    def get(self,u,name):
        if self.ref:
            p=self.ref/(name+'.html')
            if not p.is_file():raise ValueError('Missing saved reference: '+str(p))
            raw=p.read_bytes()
        else:
            origin=urlsplit(u);origin=origin.scheme+'://'+origin.netloc
            if origin not in self.robots:
                try:r=self.request(origin+'/robots.txt');rp=RobotFileParser();rp.parse(r.decode('utf-8','replace').splitlines())
                except HTTPError as e:
                    if e.code not in (404,410):raise ValueError(f"Cannot read robots.txt: HTTP {e.code} {e.reason}; {origin}/robots.txt. Stopping live extraction; use a current browser-saved reference.") from e
                    rp=RobotFileParser();rp.allow_all=True
                self.robots[origin]=rp
            if not self.robots[origin].can_fetch(UA,u):raise ValueError('Robots rules disallow '+u)
            try: raw=self.request(u)
            except HTTPError as e:
                raise ValueError(f"Catalogue HTTP {e.code} {e.reason}; {u}; Retry-After={e.headers.get('Retry-After','not specified')}. No further requests; use a current browser-saved reference.") from e
        if len(raw)>12_000_000 or len(raw)<100:raise ValueError('Invalid page size '+u)
        soup=BeautifulSoup(raw,'html.parser')
        if soup.title and re.search(r'just a moment|access denied|verify you are human',txt(soup.title),re.I):raise ValueError('Access denied or human verification')
        if self.out:dump(self.out/'progress.json',{'phase':'parsed HTML','page':name,'url':u,'mode':'saved reference' if self.ref else 'live'})
        return soup

def pagination(soup,base):
    root=urlsplit(base);path=root.path.replace('/~npraweb/','/').removesuffix('.html').rstrip('/')
    urls=set()
    for a in soup.find_all('a',href=True):
        u=link(base,a)
        if not u:continue
        p=urlsplit(u)
        if p.path.replace('/~npraweb/','/').removesuffix('.html').rstrip('/')!=path:continue
        q=parse_qs(p.query)
        if not any(k in q for k in ('page','start','limitstart')):continue
        label=txt(a)
        classes=' '.join(a.get('class',[]))+' '+(' '.join(a.parent.get('class',[])) if a.parent else '')
        if re.fullmatch(r'\d+|next\s*[›»]?|last\s*[›»]?|previous\s*[‹«]?|[‹›«»]+',label,re.I) or re.search(r'pag(?:e|in)|pager',classes,re.I) or a.get('rel')==['next']:
            urls.add(u)
    return urls
def page_key(u):
    q=parse_qs(urlsplit(u).query)
    return next((int(q[k][0]) for k in ('page','start','limitstart') if k in q),0)
def paged(fetch,base,slug,parse,minimum,require_total=False,fullsize=None):
    queue={0:base};done=set();result=[];inactive=[];seen_keys=set();total=None;page_counts=[]
    while queue:
        i=min(queue);url=queue.pop(i)
        if i in done:continue
        if len(done)>=200:raise ValueError('Too many catalogue pages')
        soup=fetch.get(url,f'{slug}-{i}')
        rows,skip,count=parse(soup,url)
        if count<1:raise ValueError('Empty page '+url)
        for r in rows+skip:
            if r['key'] in seen_keys:raise ValueError('Repeated record across pages: '+r['key'])
            seen_keys.add(r['key'])
        result.extend(rows);inactive.extend(skip);done.add(i);page_counts.append(count)
        print(f'{NAME}: {slug} page offset {i}; {len(result)} accepted',flush=True)
        m=re.search(r'Results\s+\d+\s*[-–]\s*\d+\s+of\s+(\d+)',soup.get_text(' ',strip=True),re.I)
        if m:
            n=int(m[1])
            if total is not None and total!=n:raise ValueError('Catalogue total changed')
            total=n
        for nxt in pagination(soup,base):
            k=page_key(nxt)
            if k not in done:queue[k]=nxt
    if total is not None and sum(page_counts)!=total:raise ValueError(f'Incomplete catalogue: {sum(page_counts)} of {total}')
    if require_total and total is None:raise ValueError('Missing catalogue result count')
    if fullsize and total is None and page_counts[-1]>=fullsize:raise ValueError('Cannot prove final page is complete')
    if len(result)<minimum:raise ValueError(f'{slug}: only {len(result)} eligible rows; expected at least {minimum}')
    return result,inactive

def validate(rows,skip):
    if len(rows)<MINIMUM:raise ValueError('Incomplete catalogue')
    keys=set()
    for r in rows+skip:
        if not r['key'] or not r['title'] or not allowed(r['link']):raise ValueError('Invalid document record')
        if r['date'] and date(r['date'])!=r['date']:raise ValueError('Invalid date')
        if r['key'] in keys:raise ValueError('Duplicate record key '+r['key'])
        keys.add(r['key'])
    for r in rows:
        if INACTIVE.search(r['title']):raise ValueError('Inactive accepted title '+r['title'])

def digest(x):return hashlib.sha256(json.dumps(x,ensure_ascii=False,separators=(',',':')).encode()).hexdigest()
def stage(dbpath,out,rows,skip,expected=''):
    source='Guidance_'+NAME+'.csv';target=out/'public.sqlite3'
    with closing(sqlite3.connect(dbpath.resolve().as_uri()+'?mode=ro',uri=True)) as src, closing(sqlite3.connect(target)) as db:
        if src.execute('PRAGMA quick_check').fetchall()!=[('ok',)]:raise ValueError('Source database damaged')
        src.backup(db)
        old=db.execute(f'SELECT {FIELDS} FROM standards WHERE lower(source)=lower(?) ORDER BY id',(source,)).fetchall()
        before=digest(old)
        if expected and expected!=before:raise ValueError('Same authority changed during publication; rerun')
        unrelated=db.execute(f'SELECT {FIELDS} FROM standards WHERE lower(source)<>lower(?) OR source IS NULL ORDER BY id',(source,)).fetchall()
        existing={};manual={}
        for r in old:
            m=re.search(r'Catalogue key: ([^;]+);',r[4])
            if m:
                if m[1] in existing:raise ValueError('Duplicate existing catalogue key')
                existing[m[1]]=r
            else:manual.setdefault(norm(r[3]),[]).append(r)
        changed=0;removed=0;warnings=[];active={r['key'] for r in rows}
        for r in sorted(rows,key=lambda x:(x['date'],x['title']),reverse=True):
            key=r['key'];designation=(r['date']+' | ' if r['date'] else '')+r['kind']
            abstract=f"Catalogue key: {key}; {NAME} official catalogue; Status: {r['status']};"
            if r['date']:abstract+=f" {r['role']}: {r['date']};"
            data=(NAME,designation,r['title'],abstract,r['link'],source)
            prev=existing.get(key)
            if prev is None:
                matches=manual.get(norm(r['title']),[])
                if len(matches)>1:raise ValueError('Multiple legacy title matches')
                prev=matches[0] if matches else None
            if prev is None:db.execute('INSERT INTO standards(acronym,designation,title,abstract,link,source) VALUES(?,?,?,?,?,?)',data);changed+=1
            elif tuple(prev[1:])!=data:db.execute('UPDATE standards SET acronym=?,designation=?,title=?,abstract=?,link=?,source=? WHERE id=?',(*data,prev[0]));changed+=1
        for r in skip:
            prev=existing.get(r['key'])
            if prev and r['status']=='withdrawn' and r['key'] not in active:
                db.execute('DELETE FROM standards WHERE id=? AND source=?',(prev[0],source));removed+=1;changed+=1
        for key in existing.keys()-active:
            if not any(r['key']==key and r['status']=='withdrawn' for r in skip):warnings.append(key)
        if db.execute(f'SELECT {FIELDS} FROM standards WHERE lower(source)<>lower(?) OR source IS NULL ORDER BY id',(source,)).fetchall()!=unrelated:raise ValueError('Unrelated rows changed')
        if changed:db.execute("INSERT OR REPLACE INTO metadata(key,value) VALUES('exported_utc',?)",(dt.datetime.now(dt.timezone.utc).isoformat(),))
        db.commit()
        if db.execute('PRAGMA integrity_check').fetchall()!=[('ok',)]:raise ValueError('Invalid staged database')
        stamp=db.execute("SELECT value FROM metadata WHERE key='exported_utc'").fetchone()[0]
        index={'format':1,'exported':stamp,'rows':[list(r) for r in db.execute("SELECT id,acronym,designation,title,'',link,source FROM standards ORDER BY id")]}
        final=db.execute('SELECT count(*) FROM standards WHERE lower(source)=lower(?)',(source,)).fetchone()[0]
    (out/'search-index.json.gz').write_bytes(gzip.compress(json.dumps(index,ensure_ascii=False,separators=(',',':')).encode(),mtime=0))
    if json.loads(gzip.decompress((out/'search-index.json.gz').read_bytes()))!=index:raise ValueError('Index validation failed')
    if target.stat().st_size>=95_000_000 or (out/'search-index.json.gz').stat().st_size>=95_000_000:raise ValueError('Database exceeds safe GitHub limit')
    return dict(changed=changed,removed=removed,existing=len(old),final_count=final,source_before=before,missing_retained=warnings)
def main():
    p=argparse.ArgumentParser();p.add_argument('--db',type=Path,default=Path('public.sqlite3'));p.add_argument('--output',type=Path,required=True);p.add_argument('--reference-dir',type=Path);p.add_argument('--replay',type=Path);p.add_argument('--expected-source-hash',default='');a=p.parse_args()
    out=a.output;out.mkdir(parents=True,exist_ok=True);report={'eligible':False,'changed':0,'authority':NAME,'catalogues':CATALOGUES,'mode':'replay' if a.replay else ('saved-reference' if a.reference_dir else 'live')}
    try:
        if a.replay:
            d=json.loads(a.replay.read_text(encoding='utf-8'));assert d['authority']==NAME;rows,skip=d['rows'],d['excluded']
        else:rows,skip=extract(Fetcher(a.reference_dir,out))
        validate(rows,skip)
        dump(out/'records.json',dict(authority=NAME,rows=rows,excluded=skip))
        report.update(stage(a.db,out,rows,skip,a.expected_source_hash),eligible=True,found=len(rows),excluded=len(skip))
    except Exception as e:
        report['error']=str(e)
        for n in ('public.sqlite3','search-index.json.gz'):(out/n).unlink(missing_ok=True)
    dump(out/'update-report.json',report);print(json.dumps(report,ensure_ascii=False,indent=2))
    return 0 if report['eligible'] else 1

NAME='MaHTAS'
HOSTS=('moh.gov.my',)
MINIMUM=40
BASE='https://www.moh.gov.my/en/publications-and-reports/policies-act-policies-guide-lines/penerbitan-klinikal/mahtas/senarai-laporan-kajian-teknologi-kesihatan-tr'
CATALOGUES=[BASE]
def parse(soup,base):
    matches=tables(soup,['tajuk','tahun'])
    if len(matches)!=1:raise ValueError('Missing MaHTAS technology-review table')
    t,m,h=matches[0];rows=[];skip=[];count=0
    for cs in data_rows(t,h):
        c=cell(cs,m['tajuk']);title=txt(c);u=titlelink(c,base);d=date(txt(cell(cs,m['tahun'])));count+=1
        if not d:raise ValueError('Missing report year')
        r=row('review-'+keyurl(u),title,u,d,'Technology Review','Publication year',inactive_status(title) if INACTIVE.search(title.replace("_"," ")) else 'published')
        (skip if INACTIVE.search(title.replace("_"," ")) else rows).append(r)
    return rows,skip,count
def catalogue_range(soup):
    m=re.search(r'(?:Results|Keputusan)\s+(\d+)\s*[-–]\s*(\d+)\s+(?:of|daripada)\s+(\d+)',soup.get_text(' ',strip=True),re.I)
    if not m:raise ValueError('Missing official advertised catalogue range')
    first,last,total=map(int,m.groups())
    if not 1<=first<=last<=total:raise ValueError('Invalid catalogue range')
    return first,last,total

def next_page(soup,offset):
    # HTML entities in the catalogue pager can be double-encoded.
    # Normalize those entities only; do not alter the host or bypass access rules.
    for a in soup.find_all('a',href=True):
        href=html.unescape(a['href'])
        href=href.replace('%26amp%3B','&').replace('amp%3B','').replace('amp;','')
        u=link(BASE,{'href':href})
        if not u:continue
        p=urlsplit(u)
        if p.path.rstrip('/')!=urlsplit(BASE).path.rstrip('/'):continue
        if parse_qs(p.query).get('start')==[str(offset)]:return u
    raise ValueError(f'Official next-page link for offset {offset} missing')

def extract(f):
    offset=0;url=BASE;expected=None;seen=set();rows=[];skip=[]
    while True:
        if len(seen)>10000: raise ValueError('Catalogue exceeded safety limit')
        soup=f.get(url,f'reviews-{offset}')
        first,last,total=catalogue_range(soup)
        if expected is None:expected=total
        if total!=expected or first!=offset+1:raise ValueError(f'Wrong or changing page: expected offset {offset}, observed range {first}-{last} of {total}')
        batch,rejected,count=parse(soup,url)
        if count!=last-first+1:raise ValueError(f'Page {offset}: {count} parsed rows, expected {last-first+1}')
        for r in batch+rejected:
            if r['key'] in seen:raise ValueError('Duplicate record across pages: '+r['key'])
            seen.add(r['key'])
        rows.extend(batch);skip.extend(rejected)
        print(f'MaHTAS range {first}-{last} / {total}; {len(rows)} accepted',flush=True)
        if last==total:break
        offset=last
        # References are selected by the exact verified offset; no network request.
        if getattr(f,'ref',None):url=BASE+'?start='+str(offset)
        else:url=next_page(soup,offset)
    if len(seen)!=expected or len(rows)<MINIMUM:raise ValueError('Incomplete MaHTAS catalogue')
    return rows,skip

if __name__=='__main__': raise SystemExit(main())

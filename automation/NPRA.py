"""Independent catalogue adapter. Only official public metadata; never fetch PDF contents."""
from __future__ import annotations
import argparse, datetime as dt, gzip, hashlib, json, re, sqlite3, time
from pathlib import Path
from contextlib import closing
from urllib.parse import urljoin,urlsplit,urlunsplit,parse_qs
from urllib.request import Request,urlopen
from urllib.error import HTTPError,URLError
from urllib.robotparser import RobotFileParser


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
                    if e.code not in (404,410):raise
                    rp=RobotFileParser();rp.allow_all=True
                self.robots[origin]=rp
            if not self.robots[origin].can_fetch(UA,u):raise ValueError('Robots rules disallow '+u)
            raw=self.request(u)
        if len(raw)>12_000_000 or len(raw)<100:raise ValueError('Invalid page size '+u)
        from bs4 import BeautifulSoup
        soup=BeautifulSoup(raw,'html.parser')
        if soup.title and re.search(r'just a moment|access denied|verify you are human',txt(soup.title),re.I):raise ValueError('Access denied or human verification')
        if self.out:dump(self.out/'progress.json',{'page':name,'url':u})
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
    out=a.output;out.mkdir(parents=True,exist_ok=True);report={'eligible':False,'changed':0,'authority':NAME,'catalogues':([DRGD,COMPLIANCE,DIRECTIVES] if a.reference_dir else CATALOGUES)}
    try:
        if a.replay:
            d=json.loads(a.replay.read_text(encoding='utf-8'));assert d['authority']==NAME;rows,skip=d['rows'],d['excluded']
        elif a.reference_dir:rows,skip=extract_reference(a.reference_dir,out)
        else:rows,skip=extract(Fetcher(None,out))
        validate(rows,skip)
        dump(out/'records.json',dict(authority=NAME,rows=rows,excluded=skip))
        report.update(stage(a.db,out,rows,skip,a.expected_source_hash),eligible=True,found=len(rows),excluded=len(skip))
    except Exception as e:
        report['error']=str(e)
        for n in ('public.sqlite3','search-index.json.gz'):(out/n).unlink(missing_ok=True)
    dump(out/'update-report.json',report);print(json.dumps(report,ensure_ascii=False,indent=2))
    return 0 if report['eligible'] else 1

NAME='NPRA'
HOSTS=('npra.gov.my',)
MINIMUM=36
DRGD='https://www.npra.gov.my/index.php/en/component/sppagebuilder/925-drug-registration-guidance-document-drgd.html'
COMPLIANCE='https://www.npra.gov.my/index.php/en/guidelines-for-compliance-licensing.html'
VIGILANCE='https://www.npra.gov.my/index.php/en/guideline-for-pharmacovigilance.html'
GLP='https://www.npra.gov.my/index.php/en/npra-glp-compliance-programme-manual.html'
TRIAL='https://npra.gov.my/~npraweb/index.php/en/guideline-for-the-submission-of-product-samples-for-laboratory-testing/clinical-trial/clinical-trial-guidelines.html'
DIRECTIVES='https://www.npra.gov.my/index.php/en/directives-circulars'
CATALOGUES=[DRGD,COMPLIANCE,DIRECTIVES,VIGILANCE,GLP,TRIAL]
def parse_drgd(soup,base):
    matches=tables(soup,['documentname','updated']);rows=[];skip=[];nums=set()
    for t,m,h in matches:
        batch=[]
        for cs in data_rows(t,h):
            c=cell(cs,m['documentname']);title=txt(c)
            a=re.match(r'^Appendix\s+(\d+[A-Z]?)\s*[:–-]',title,re.I)
            main=re.match(r'^Drug Registration Guidance Document \(DRGD\).*Main body',title,re.I)
            if not a and not main:continue
            code='appendix-'+a[1].upper() if a else 'main'
            if a:nums.add(int(re.match(r'\d+',a[1])[0]))
            batch.append(row('drgd-'+code,title,titlelink(c,base),date(txt(cell(cs,m['updated']))),'DRGD','Updated date'))
        if len(batch)>20:rows.extend(batch)
    if not set(range(1,35))<=nums or not any(r['key']=='drgd-main' for r in rows):raise ValueError('Incomplete current DRGD appendices or main body')
    return rows,skip
def parse_list(soup,base):
    matches=tables(soup,['title','createddate'])
    if len(matches)!=1:raise ValueError('Expected one NPRA dated article table')
    t,m,h=matches[0];rows=[];skip=[];count=0
    for cs in data_rows(t,h):
        c=cell(cs,m['title']);title=txt(c);u=titlelink(c,base);d=date(txt(cell(cs,m['createddate'])));count+=1
        # Identity is the normalized title without explicit inactive prefix so status updates can match.
        clean_title=re.sub(r'^(?:obsolete|withdrawn|superseded|revoked|draft)[_ :–-]+','',title,flags=re.I)
        r=row('article-'+keyurl(u),clean_title,u,d,'Guidance','Catalogue created date',inactive_status(title) if INACTIVE.search(title.replace("_"," ")) else 'published')
        (skip if INACTIVE.search(title.replace("_"," ")) else rows).append(r)
    return rows,skip,count
def parse_other(soup,base,slug):
    matches=tables(soup,['documentname','updated']);rows=[];skip=[]
    if not matches:raise ValueError('Missing '+slug+' document table')
    for t,m,h in matches:
        for cs in data_rows(t,h):
            c=cell(cs,m['documentname']);title=txt(c)
            links=[link(base,a) for a in c.find_all('a',href=True) if link(base,a)]
            if len(set(links))!=1:
                # External OECD, headers and section navigation are not NPRA guidance.
                if not links or not txt(cell(cs,m['updated'])):continue
                raise ValueError('Ambiguous '+slug+' link '+title)
            d=date(txt(cell(cs,m['updated'])))
            if not d:continue
            r=row('other-'+keyurl(links[0]),title,links[0],d,'Guidance','Updated date',inactive_status(title) if INACTIVE.search(title.replace("_"," ")) else 'published')
            (skip if INACTIVE.search(title.replace("_"," ")) else rows).append(r)
    if not rows:raise ValueError('Empty '+slug+' catalogue')
    return rows,skip
def extract(f):
    r,s=parse_drgd(f.get(DRGD,'drgd'),DRGD)
    for base,slug,minimum in [(COMPLIANCE,'compliance',8),(VIGILANCE,'vigilance',3)]:
        a,b=paged(f,base,slug,parse_list,minimum,fullsize=10);r+=a;s+=b
    for base,slug in [(GLP,'glp'),(TRIAL,'trial')]:
        a,b=parse_other(f.get(base,slug),base,slug);r+=a;s+=b
    # The same exact link may be listed in multiple guidance sections; retain one.
    unique={}
    for x in r:
        if x['link'] in unique:
            if norm(x['title'])!=norm(unique[x['link']]['title']):raise ValueError('Conflicting titles for one NPRA link')
            continue
        unique[x['link']]=x
    return list(unique.values()),s


def extract_reference(ref,out):
    """Parse confirmed, public static tables from saved HTML; never access network."""
    from lxml import html
    def load(name, expected):
        path=ref/name
        with path.open('rb') as f: raw=f.read(12_000_001)
        if not 1000<=len(raw)<=12_000_000:raise ValueError('Invalid reference size '+name)
        doc=html.fromstring(raw,parser=html.HTMLParser(no_network=True,encoding='utf-8'))
        title=clean(' '.join(doc.xpath('//title/text()')))
        if expected.casefold() not in title.casefold():raise ValueError('Unexpected title '+name)
        return doc
    def table_rows(doc, headings):
        for table in doc.xpath('//table'):
            mapping=None;batch=[]
            for tr in table.xpath('.//tr'):
                parents=tr.xpath('ancestor::table[1]')
                if not parents or parents[0]!=table:continue
                cs=tr.xpath('./td|./th')
                if not cs:continue
                vals=[norm(c.text_content()) for c in cs]
                if all(h in vals for h in headings):
                    mapping={h:vals.index(h) for h in headings};continue
                if mapping is None:continue
                if len(cs)==1 and cs[0].get('colspan'):continue
                if len(cs)<=max(mapping.values()):
                    if not clean(tr.text_content()):continue
                    raise ValueError('Malformed reference row')
                batch.append({h:cs[i] for h,i in mapping.items()})
            if mapping is not None: yield batch
    def href(cell, base):
        links=set()
        for anchor in cell.xpath('.//a[@href]'):
            u=urljoin(base,anchor.get('href').strip())
            if allowed(u):
                p=urlsplit(u);links.add(urlunsplit((p.scheme,p.netloc,p.path,p.query,'')))
        if len(links)!=1:raise ValueError('Expected one official document link: '+clean(cell.text_content()))
        return links.pop()
    def text(cell):return clean(cell.text_content())
    rows=[];skip=[];nums=set()
    drgd=load('drgd.html','Drug Registration Guidance Document')
    for batch in table_rows(drgd,['documentname','updated']):
        for c in batch:
            title=text(c['documentname'])
            a=re.match(r'^Appendix\s+(\d+[A-Z]?)\s*[:–-]',title,re.I)
            main=re.match(r'^Drug Registration Guidance Document \(DRGD\).*Main body',title,re.I)
            if not a and not main:continue
            code='appendix-'+a[1].upper() if a else 'main'
            if a:nums.add(int(re.match(r'\d+',a[1])[0]))
            rows.append(row('drgd-'+code,title,href(c['documentname'],DRGD),date(text(c['updated'])),'DRGD','Updated date'))
    if not set(range(1,35))<=nums or not any(x['key']=='drgd-main' for x in rows):raise ValueError('Incomplete DRGD current appendices/main')
    expected_pages={0:'compliance-guidelines.html',10:'compliance-guidelines-10.html'}
    seen={};done=set()
    while set(expected_pages)-done:
        if len(done)>=25:raise ValueError('Compliance pagination limit')
        offset=min(set(expected_pages)-done);name=expected_pages[offset]
        doc=load(name,'Guidelines for Compliance & Licensing');done.add(offset)
        batches=list(table_rows(doc,['title','createddate']))
        if len(batches)!=1 or not batches[0]:raise ValueError('Missing dated compliance table '+name)
        added=0
        for c in batches[0]:
            title=text(c['title']);u=href(c['title'],COMPLIANCE)
            if '/guidelines-for-compliance-licensing/' not in urlsplit(u).path:raise ValueError('Unexpected compliance article '+u)
            d=date(text(c['createddate']))
            inactive=bool(INACTIVE.search(title.replace('_',' ')))
            clean_title=re.sub(r'^(?:obsolete|withdrawn|superseded|revoked|draft)[_ :–-]+','',title,flags=re.I)
            item=row('article-'+keyurl(u),clean_title,u,d,'Guidance','Catalogue created date',inactive_status(title) if inactive else 'published')
            key=item['key']
            if key in seen:
                if seen[key]!=item:raise ValueError('Conflicting compliance records '+key)
                continue
            seen[key]=item;added+=1
        if not added:raise ValueError('No novel compliance rows at offset '+str(offset))
        for anchor in doc.xpath('//a[@href]'):
            u=urljoin(COMPLIANCE,anchor.get('href'))
            if not allowed(u) or urlsplit(u).path!=urlsplit(COMPLIANCE).path:continue
            q=parse_qs(urlsplit(u).query)
            if len(q.get('start',[]))==1 and re.fullmatch(r'\d{1,5}',q['start'][0]):
                n=int(q['start'][0])
                if n:expected_pages[n]=f'compliance-guidelines-{n}.html'
    if len(seen)<16:raise ValueError('Incomplete compliance listing; expected at least 16 distinct entries')
    for item in seen.values():(skip if item['status']!='published' else rows).append(item)
    direct=load('directives-circulars.html','Directives & Circulars')
    n=0
    for batch in table_rows(direct,['documentname','updated']):
        for c in batch:
            title=text(c['documentname']);d=date(text(c['updated']))
            if not d:continue # navigation row with no publication date
            u=href(c['documentname'],DIRECTIVES)
            if not ('.pdf' in urlsplit(u).path.lower() or '/directive-general/' in urlsplit(u).path):raise ValueError('Unexpected directive link '+u)
            inactive=bool(INACTIVE.search(title.replace('_',' ')))
            item=row('other-'+keyurl(u),title,u,d,'Directive / Circular','Updated date',inactive_status(title) if inactive else 'published')
            (skip if inactive else rows).append(item);n+=1
    if n<6:raise ValueError('Incomplete directives list')
    unique={}
    for item in rows:
        key=item['key']
        if key in unique and unique[key]!=item:raise ValueError('Conflicting document key '+key)
        unique[key]=item
    dump(out/'reference-coverage.json',{'included':['DRGD','Compliance guidelines','GCP/GLP directives and circulars'],'compliance_pages':sorted(done),'not_refreshed':['Pharmacovigilance','GLP manual','Clinical trial catalogue','General circulars'],'note':'Previously imported missing records are retained; landing pages and administrative forms are not imported.'})
    return list(unique.values()),skip


if __name__=='__main__': raise SystemExit(main())

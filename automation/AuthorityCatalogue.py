"""Conservative, incremental official catalogue metadata import. No full-text download."""
from __future__ import annotations
import argparse, datetime as dt, gzip, hashlib, json, re, sqlite3, time, urllib.request, urllib.error, urllib.robotparser
from pathlib import Path
from urllib.parse import urljoin, urlsplit, urlunsplit
from bs4 import BeautifulSoup

UA = 'StandardsSelectorCatalogue/1.0 (public regulatory metadata; https://github.com/MartinCKing/Standards-Selector)'
MONTHS = {m.lower(): i for i,m in enumerate('January February March April May June July August September October November December'.split(),1)}
MONTHS.update({k[:3]:v for k,v in list(MONTHS.items())})
DATE_RE = re.compile(r'\b(?:20\d{2}|19\d{2})[-/.]\d{1,2}[-/.]\d{1,2}\b|\b\d{1,2}[-/.]\d{1,2}[-/.](?:19|20)\d{2}\b|\b(?:\d{1,2}\s+[A-Za-z]{3,9}\s+(?:19|20)\d{2}|(?:19|20)\d{2}[- ](?:[A-Za-z]{3,9})(?:[- ]\d{1,2})?|[A-Za-z]{3,9}\s+(?:19|20)\d{2})\b',re.I)
INACTIVE = re.compile(r'\b(?:withdrawn|superseded|repealed|obsolete|revoked|archived|draft|consultation draft|abrogé|abrogée|retiré|revogado|cancelado)\b',re.I)
NOISE = re.compile(r'\b(?:tracked changes|template|application form|letter of authorisation|declaration form|annex\s*\d+\s*$|privacy|cookie|contact us|subscribe|login|sign in|accessibility)\b',re.I)
FIELDS = 'id,acronym,designation,title,abstract,link,source'

def clean(s): return ' '.join(str(s or '').split())
def dump(p,x): p.write_text(json.dumps(x,ensure_ascii=False,indent=2),encoding='utf-8')
def digest(x): return hashlib.sha256(json.dumps(x,ensure_ascii=False,separators=(',',':')).encode()).hexdigest()
def canonical(url):
    u=urlsplit(url)
    return urlunsplit((u.scheme.lower(),u.netloc.lower(),u.path,u.query,''))

def dates(text):
    out=set()
    for m in DATE_RE.finditer(text):
        s=m.group(); parts=re.split(r'[-/. ]+',s)
        try:
            if len(parts)==3 and all(p.isdigit() for p in parts):
                a,b,c=map(int,parts); year,month,day=(a,b,c) if len(parts[0])==4 else (c,b,a)
                out.add(dt.date(year,month,day).isoformat())
            elif len(parts)==3:
                if len(parts[0])==4 and parts[0].isdigit(): y,mo,d=parts
                else: d,mo,y=parts
                out.add(dt.date(int(y),MONTHS[mo.lower()],int(d)).isoformat())
            elif len(parts)==2:
                y,mo=parts if parts[0].isdigit() else parts[::-1]
                out.add(f'{int(y):04d}-{MONTHS[mo.lower()]:02d}')
        except (ValueError,KeyError): pass
    return out

def document_date(text,context,timeval=''):
    # Prefer explicit per-item datetime; otherwise unique date in same title or row/card.
    for val in (timeval,text,context):
        found=dates(val)
        if len(found)==1: return next(iter(found))
        if len(found)>1: return ''
    return ''

class Fetcher:
    def __init__(self): self.robots={}; self.last=0
    def _get(self,url):
        delay=4-(time.monotonic()-self.last)
        if delay>0: time.sleep(delay)
        self.last=time.monotonic()
        req=urllib.request.Request(url,headers={'User-Agent':UA,'Accept':'text/html,application/xhtml+xml,text/plain;q=0.8'})
        with urllib.request.urlopen(req,timeout=45) as r:
            data=r.read(12_000_001)
            if len(data)>12_000_000: raise ValueError('Response too large')
            return data,r.geturl()
    def fetch(self,url):
        u=urlsplit(url); origin=f'{u.scheme}://{u.netloc}'
        if origin not in self.robots:
            rp=urllib.robotparser.RobotFileParser(); rp.set_url(origin+'/robots.txt')
            try: raw,_=self._get(rp.url); rp.parse(raw.decode('utf-8','replace').splitlines())
            except urllib.error.HTTPError as e:
                if e.code not in (404,410): raise
                rp.parse([])
            self.robots[origin]=rp
        rp=self.robots[origin]
        if not rp.can_fetch(UA,url): raise ValueError('robots.txt disallows catalogue requests: '+url)
        # Respect publisher denial; do not rotate hosts or evade throttling.
        for attempt in range(2):
            try:
                raw,final=self._get(url)
                if urlsplit(final).hostname!=u.hostname: raise ValueError('Unexpected catalogue redirect: '+final)
                return raw
            except urllib.error.HTTPError as e:
                if e.code in (401,403,429): raise ValueError(f'HTTP {e.code}; Retry-After={e.headers.get("Retry-After", "not specified")}; stopping') from e
                if e.code<500 or attempt: raise
                time.sleep(20)
            except (TimeoutError,urllib.error.URLError):
                if attempt: raise
                time.sleep(20)

def extract_page(raw,url,spec):
    soup=BeautifulSoup(raw,'html.parser')
    main=soup.select_one('main, [role=main], #main-content, #content, #contents') or soup.body or soup
    for el in main.select('nav,footer,header,script,style,aside'): el.decompose()
    rows={}; rejected=[]
    for a in main.find_all('a',href=True):
        link=canonical(urljoin(url,a['href']))
        u=urlsplit(link)
        if u.scheme!='https' or u.username or u.password or u.hostname not in spec['hosts'] or not re.search(spec['path'],u.path+('?' + u.query if u.query else ''),re.I): continue
        if link==canonical(url): continue
        title=clean(a.get_text(' ',strip=True))
        parent=a.find_parent(['tr','li','article'])
        if parent is None: parent=a.parent
        context=clean(parent.get_text(' ',strip=True)) if parent else title
        if len(context)>800: context=title
        if not title or re.fullmatch(r'(?i)(?:english\s*(?:\[[^]]+\])?|download(?:\s*pdf)?|pdf|more\.{0,3}|download preview|view)',title):
            if parent and parent.name=='tr':
                cs=[clean(c.get_text(' ',strip=True)) for c in parent.find_all('td',recursive=False)]
                cand=[x for x in cs if len(x)>20 and not re.search(r'\b(?:english|japanese)\s*\[',x,re.I)]
                title=max(cand,key=len,default='')
            elif re.fullmatch(r'(?i)more\.{0,3}',title) and 'medsafe.govt.nz' in u.hostname:
                heading=a.find_previous(['h2','h3','h4'])
                title=clean(heading.get_text(' ',strip=True)) if heading else ''
            else: continue
        title=re.sub(r'\s*\(opens in new tab\)\s*',' ',title,flags=re.I)
        title=re.sub(r'\s*\[PDF[^]]*\]\s*',' ',title,flags=re.I)
        title=re.sub(r'\s+PDF\s*:\s*[\d.,]+\s*(?:KB|MB)\s*\|.*$','',title,flags=re.I)
        title=clean(title)
        if len(title)<12 or len(title)>400 or not re.search(spec['title'],title,re.I): continue
        if NOISE.search(title) or INACTIVE.search(title) or INACTIVE.search(context):
            rejected.append({'title':title,'link':link,'reason':'non-guidance or explicitly inactive/draft wording'});continue
        t=parent.find('time') if parent else None
        date=document_date(clean(a.get_text(' ',strip=True)),context,clean(t.get('datetime','')) if t else '')
        code=re.search(r'\b(?:GN|GL|TR|MDS[- ](?:G|REQ))[- ]?\d{1,4}(?:[- ]?R\d{1,3})?\b',title,re.I)
        label=code.group() if code else ('Regulation' if re.search(r'\b(?:regulation|regulations|decree|law)\b',title,re.I) else 'Guidance')
        row={'title':title,'link':link,'date':date,'label':label,'catalogue':url}
        if link in rows and rows[link]['title']!=title:
            # Do not create multiple records for one link or select an ambiguous title.
            raise ValueError('Conflicting titles for '+link)
        rows[link]=row
    if len(rows)<spec.get('minimum',3): raise ValueError(f'Only {len(rows)} matched documents on {url}; inspection required')
    return list(rows.values()),rejected

def stage(dbpath,out,name,rows):
    source=f'Guidance_{name}.csv'; target=out/'public.sqlite3'
    src=sqlite3.connect(dbpath.resolve().as_uri()+'?mode=ro',uri=True)
    db=sqlite3.connect(target)
    try:
        if src.execute('PRAGMA quick_check').fetchall()!=[('ok',)]: raise ValueError('Input database invalid')
        src.backup(db)
        old=db.execute(f'SELECT {FIELDS} FROM standards WHERE lower(source)=lower(?) ORDER BY id',(source,)).fetchall()
        other=db.execute(f'SELECT {FIELDS} FROM standards WHERE lower(source)<>lower(?) OR source IS NULL ORDER BY id',(source,)).fetchall()
        bylink={canonical(r[5]):r for r in old}; bytitle={clean(r[3]).casefold():r for r in old}
        if len(bylink)!=len(old): raise ValueError('Existing duplicate links; review required')
        changes=[]; conflicts=[]
        for r in rows:
            prior=bylink.get(r['link']); same_title=bytitle.get(r['title'].casefold())
            if prior is None and same_title is not None:
                conflicts.append({'reason':'title exists with another link; retained for review','candidate':r});continue
            des=(r['date']+' | ' if r['date'] else '')+r['label']
            abstract='Official catalogue: '+r['catalogue']+'; '+('Catalogue date: '+r['date'] if r['date'] else 'Date not stated in observed listing')+'. Status limited to the sampled catalogue; verify latest edition with publisher.'
            if prior is None:
                db.execute('INSERT INTO standards(acronym,designation,title,abstract,link,source) VALUES(?,?,?,?,?,?)',(name,des,r['title'],abstract,r['link'],source));changes.append({'new':r})
            elif r['date']:
                prior_date=re.match(r'^(\d{4}-\d{2}(?:-\d{2})?)\s*\|\s*(.*)$',prior[2] or '')
                if prior_date is None or (r['date']>prior_date[1] and not prior_date[1].startswith(r['date'])):
                    # Preserve formal reference and existing metadata; only replace with a newer observed date.
                    old_designation=(prior_date[2] if prior_date else prior[2]) or r['label']
                    new_des=r['date']+' | '+old_designation
                    db.execute('UPDATE standards SET designation=? WHERE id=?',(new_des,prior[0]));changes.append({'date_update' if prior_date else 'date_backfill':r})
        if db.execute(f'SELECT {FIELDS} FROM standards WHERE lower(source)<>lower(?) OR source IS NULL ORDER BY id',(source,)).fetchall()!=other: raise ValueError('Unrelated rows changed')
        if changes: db.execute("INSERT OR REPLACE INTO metadata(key,value) VALUES('exported_utc',?)",(dt.datetime.now(dt.timezone.utc).isoformat(),))
        db.commit()
        if db.execute('PRAGMA integrity_check').fetchall()!=[('ok',)]: raise ValueError('Output database invalid')
        stamp=db.execute("SELECT value FROM metadata WHERE key='exported_utc'").fetchone()[0]
        index={'format':1,'exported':stamp,'rows':[list(r) for r in db.execute("SELECT id,acronym,designation,title,'',link,source FROM standards ORDER BY id")]}
        blob=gzip.compress(json.dumps(index,ensure_ascii=False,separators=(',',':')).encode(),mtime=0);(out/'search-index.json.gz').write_bytes(blob)
        if json.loads(gzip.decompress(blob))!=index: raise ValueError('Index roundtrip failed')
        if max(target.stat().st_size,len(blob))>=95_000_000: raise ValueError('GitHub file size safety limit')
        return {'existing':len(old),'changed':len(changes),'found':len(rows),'dated':sum(bool(r['date']) for r in rows),'changes':changes,'review':conflicts}
    finally: db.close();src.close()

def main(name,spec):
    p=argparse.ArgumentParser();p.add_argument('--db',type=Path,default=Path('public.sqlite3'));p.add_argument('--output',type=Path,required=True);p.add_argument('--reference-dir',type=Path);p.add_argument('--replay',type=Path);a=p.parse_args();out=a.output;out.mkdir(parents=True,exist_ok=True)
    report={'eligible':False,'changed':0,'authority':name,'mode':'incremental scoped public catalogue','catalogues':spec['urls']}
    try:
        if a.replay:
            rows=json.loads(a.replay.read_text(encoding='utf-8'))
            if not rows:raise ValueError('Empty staged records')
            for r in rows:
                u=urlsplit(r['link'])
                if r['catalogue'] not in spec['urls'] or u.scheme!='https' or u.hostname not in spec['hosts'] or not re.search(spec['path'],u.path+('?' + u.query if u.query else ''),re.I) or not re.search(spec['title'],r['title'],re.I) or INACTIVE.search(r['title']):raise ValueError('Invalid staged record')
        else:
            fetch=Fetcher(); found={}; excluded=[]
            for i,url in enumerate(spec['urls'],1):
                print(f'{name}: page {i}/{len(spec["urls"])} {url}',flush=True)
                raw=(a.reference_dir/f'page-{i}.html').read_bytes() if a.reference_dir else fetch.fetch(url)
                (out/f'page-{i}.html').write_bytes(raw)
                batch,skip=extract_page(raw,url,spec);excluded.extend(skip)
                for r in batch:
                    if r['link'] in found and found[r['link']]['title']!=r['title']: raise ValueError('Cross-page conflicting title: '+r['link'])
                    found.setdefault(r['link'],r)
                print(f'{name}: {len(batch)} matched, {len(found)} unique',flush=True)
            rows=list(found.values());dump(out/'excluded.json',excluded)
        dump(out/'records.json',rows)
        report.update(stage(a.db,out,name,rows));report['eligible']=True
    except Exception as e:
        report['error']=str(e)
        for file in ('public.sqlite3','search-index.json.gz'): (out/file).unlink(missing_ok=True)
    dump(out/'update-report.json',report);print(json.dumps({k:v for k,v in report.items() if k not in ('changes','review')},ensure_ascii=False,indent=2));return 0 if report['eligible'] else 1

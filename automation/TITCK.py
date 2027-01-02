#!/usr/bin/env python3
"""Bounded direct regulatory catalogue trial; no PDF or article-body downloads."""
from __future__ import annotations
import argparse, datetime as dt, gzip, hashlib, json, re, sqlite3, time, unicodedata
from pathlib import Path
from contextlib import closing
from urllib.parse import urljoin, urlsplit, urlunsplit, quote, unquote
from urllib.request import Request, build_opener, HTTPRedirectHandler
from urllib.error import HTTPError
from urllib.robotparser import RobotFileParser
from lxml import html

NAME='TITCK'
FIELDS="id,acronym,designation,title,abstract,link,source"
UA="Standards-Selector metadata catalogue (+https://github.com/MartinCKing/Standards-Selector)"
ROOTS={'legislation': 'https://www.titck.gov.tr/mevzuat', 'guidelines': 'https://www.titck.gov.tr/mevzuat/liste/k%C4%B1lavuz', 'regulations': 'https://www.titck.gov.tr/mevzuat/liste/y%C3%B6netmelik', 'circulars': 'https://www.titck.gov.tr/mevzuat/liste/genelge'}
ROOTS.update({
    'laws':'https://www.titck.gov.tr/mevzuat/liste/kanun',
    'communiques':'https://www.titck.gov.tr/mevzuat/liste/tebli%C4%9F',
    'procedures':'https://www.titck.gov.tr/mevzuat/liste/usulveesaslar',
    'directives':'https://www.titck.gov.tr/mevzuat/liste/y%C3%B6nerge',
    'drug-licensing':'https://www.titck.gov.tr/faaliyetalanlari/ilac/ilac-ruhsatlandirma',
    'drug-clinical-trials':'https://www.titck.gov.tr/faaliyetalanlari/ilac/klinik-arastirmalar',
    'pharmacovigilance':'https://www.titck.gov.tr/faaliyetalanlari/ilac/farmakovijilans',
    'device-legislation':'https://www.titck.gov.tr/faaliyetalanlari/tibbicihaz/tibbi-cihaz-mevzuati',
    'device-clinical-trials':'https://www.titck.gov.tr/faaliyetalanlari/tibbicihaz/tibbi-cihazda-klinik-arastirmalar',
    'cosmetics-legislation':'https://www.titck.gov.tr/faaliyetalanlari/kozmetik/kozmetik-mevzuati',
})
SECTOR={'drug-licensing','drug-clinical-trials','pharmacovigilance','device-legislation','device-clinical-trials','cosmetics-legislation'}
HOSTS={'www.titck.gov.tr','titck.gov.tr'}
LEGAL_HOSTS={'www.mevzuat.gov.tr','mevzuat.gov.tr','www.resmigazete.gov.tr','resmigazete.gov.tr'}
def catalogue_host(u):
    return urlsplit(u).hostname in HOSTS

DATE=re.compile(r'(?<!\d)(20\d{2}|19\d{2})[-/.](\d{1,2})[-/.](\d{1,2})(?!\d)')
def clean(x):return ' '.join(str(x or '').replace('\xa0',' ').split())
def norm(x):return ''.join(c for c in unicodedata.normalize('NFKC',clean(x)).casefold() if c.isalnum())
def dump(p,x):p.write_text(json.dumps(x,ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
def allowed(u):
    p=urlsplit(u)
    return p.scheme=='https' and p.hostname in HOSTS|LEGAL_HOSTS and not p.username and not p.password and p.port in (None,443)
def normalized_url(base,href):
    u=urljoin(base,href)
    if not allowed(u):return ''
    p=urlsplit(u);return urlunsplit((p.scheme,p.netloc,quote(p.path,safe='/%:@!$&()*+,;=-._~'),quote(p.query,safe='%=&?/:+;,[]@!$()*-._~'),''))
def date(s):return dt.date.fromisoformat(s).isoformat() if s else ''
def keyurl(u):
    p=urlsplit(u)
    return (p.hostname or '').removeprefix('www.')+p.path+('?' + p.query if p.query else '')
def listed_date(a):
    for parent in [a.getparent(), a.getparent().getparent() if a.getparent() is not None else None]:
        if parent is None:continue
        text=clean(parent.text_content())
        if len(text)>1200:continue
        dates=set()
        for m in DATE.finditer(text):
            try:dates.add(dt.date(*map(int,m.groups())).isoformat())
            except ValueError:pass
        if len(dates)==1:return dates.pop()
    return ''
class GuardedRedirect(HTTPRedirectHandler):
    def redirect_request(self,req,fp,code,msg,headers,newurl):
        if not allowed(newurl) or not catalogue_host(newurl):raise ValueError('Unexpected redirect host')
        return super().redirect_request(req,fp,code,msg,headers,newurl)
class Fetch:
    def __init__(self):self.opener=build_opener(GuardedRedirect());self.robots={};self.last=0
    def request(self,url):
        if not allowed(url) or not catalogue_host(url):raise ValueError('Unexpected URL')
        time.sleep(max(0,2.5-(time.monotonic()-self.last)));self.last=time.monotonic()
        with self.opener.open(Request(url,headers={'User-Agent':UA,'Accept':'text/html,application/xhtml+xml,text/plain'}),timeout=25) as r:
            if not allowed(r.geturl()) or not catalogue_host(r.geturl()):raise ValueError('Unexpected redirected host')
            data=r.read(8_000_001)
            if len(data)>8_000_000:raise ValueError('Response too large')
            return data,r.geturl()
    def get(self,url):
        origin='https://'+urlsplit(url).netloc
        if origin not in self.robots:
            robot=RobotFileParser()
            for attempt in range(1, 4):
                try:
                    raw,_=self.request(origin+'/robots.txt')
                    if len(raw)>250_000 or b'<html' in raw.lower():
                        raise ValueError('Unexpected robots.txt body')
                    robot.parse(raw.decode('utf-8','replace').splitlines())
                    print(f'robots.txt for {origin}: HTTP 200 after {attempt} attempt(s)', flush=True)
                    break
                except HTTPError as e:
                    if e.code in (404,410):
                        robot.allow_all=True
                        print(f'robots.txt for {origin}: HTTP {e.code}', flush=True)
                        break
                    if e.code not in (500,502,503,504) or attempt == 3:
                        raise ValueError(f'Cannot verify robots.txt: HTTP {e.code} after {attempt} attempt(s)') from e
                    print(f'robots.txt HTTP {e.code} for {origin}; retry {attempt}/2', flush=True)
                    time.sleep(3 * attempt)
            self.robots[origin]=robot
        if not self.robots[origin].can_fetch(UA,url):raise ValueError('robots.txt disallows access')
        raw,actual=self.request(url)
        if len(raw)<300:raise ValueError('Response too small')
        if unquote(urlsplit(actual).path).rstrip('/')!=unquote(urlsplit(url).path).rstrip('/'):raise ValueError('Unexpected catalogue redirect')
        return raw,actual



def fold_tr(t):
    return unicodedata.normalize('NFKC',t).translate(str.maketrans('İIı','iii')).lower()

def doc_type(t):
    t=fold_tr(t)
    if re.search(r'kılavuz|kilavuz|rehber|\bguidelines?\b|\bguidance\b',t):return 'Guidance'
    if re.search(r'yönetmeli[ğk]|\bregulations?\b|\bregulatory decree\b',t):return 'Regulation'
    if re.search(r'\bkanun|\blaw\b|\bact\b',t):return 'Law'
    if 'tebliğ' in t or 'communiqué' in t:return 'Communiqué'
    if 'genelge' in t or 'circular' in t:return 'Circular'
    if re.search(r'usul ve esas|\bprocedures?\b|yönerge|talimat|gereklilik|requirements?',t):return 'Regulatory procedure'
    return ''

def excluded(t):
    t=fold_tr(t)
    return bool(re.search(r'tasla[ğk]|mülga|\bdraft\b|\bwithdrawn\b|\bsuperseded\b|başvuru formu|bildirim formu|\bapplication form\b|\bnotification form\b|\bchecklist\b|kontrol listesi|sıkça sorulan',t))

def language_for(label):
    return 'en' if re.search(r'\b(regulation|guideline|guidance|law|requirements|marketing authori[sz]ation|medicinal products|medical devices|clinical trials|procedures|circular|communiqué)\b',label,re.I) and not (re.search(r'[çğıöşüİÇĞÖŞÜ]',label) or re.search(r'\b(ve|dair|ilişkin|hakkında)\b',label,re.I)) else 'tr'

def parse_page(raw,base,slug,root):
    doc=html.fromstring(raw,parser=html.HTMLParser(no_network=True))
    title=clean(' '.join(doc.xpath('//title/text()')))
    if not title or re.search(r'403|412|access denied|verify you are human|just a moment|captcha',title,re.I):
        raise ValueError('Access block or invalid HTML')
    rows={};nexts=set();skipped=0
    for a in doc.xpath('//a[@href]'):
        u=normalized_url(base,a.get('href',''))
        if not u:continue
        p=urlsplit(u);label=clean(a.text_content()) or clean(a.get('title'))
        if catalogue_host(u) and unquote(p.path).rstrip('/')==unquote(urlsplit(root).path).rstrip('/') and re.fullmatch(r'page=\d+',p.query):
            nexts.add(u);continue
        article=catalogue_host(u) and bool(re.fullmatch(r'/mevzuat/[^/]+/?',p.path,re.I)) and not p.path.startswith('/mevzuat/liste')
        d=listed_date(a)
        if slug in SECTOR:
            attachment=catalogue_host(u) and p.path.lower().startswith('/storage/') and bool(re.search(r'\.(pdf|docx?)$',p.path,re.I))
            legal=p.hostname in LEGAL_HOSTS
            if not (attachment or article or legal):continue
            # Include only identifiable regulatory documents; do not crawl external hosts.
            kind=doc_type(label)
            if not kind or excluded(label):skipped+=1;continue
        else:
            if not article:continue
            if not re.search(r'(?:Mevzuatı\s+İncele|Detaylı\s+İncele)',label,re.I) and not a.xpath('ancestor::h2|ancestor::h3|ancestor::h4|ancestor::h5'):continue
            m=re.search(r'\b(\d{2})[./-](\d{2})[./-](\d{4})\b',label)
            if m:
                try:d=dt.date(int(m[3]),int(m[2]),int(m[1])).isoformat();label=label[:m.start()]+label[m.end():]
                except ValueError:pass
            label=clean(re.sub(r'Mevzuatı\s+İncele|Detaylı\s+İncele','',label,flags=re.I))
            if slug!='legislation':label=clean(re.sub(r'^(Kılavuz|Yönetmelik|Genelge|Kanun|Tebliğ|Usul ve Esaslar|Yönerge)\s+','',label,flags=re.I))
            headings=a.xpath('.//h2|.//h3|.//h4|.//h5')
            if len(headings)==1:
                label=clean(headings[0].text_content())
            if excluded(label):skipped+=1;continue
            kind={'guidelines':'Guidance','regulations':'Regulation','circulars':'Circular','laws':'Law','communiques':'Communiqué','procedures':'Regulatory procedure','directives':'Regulatory procedure'}.get(slug,doc_type(label) or 'Legislation')
        if len(label)<8:continue
        key=keyurl(u)
        r=dict(key=key,title=label,link=u,date=d,kind=kind,role='Catalogue listed date',status='listed (legal status not verified)',language=language_for(label),catalogue=slug)
        if key not in rows or len(label)>len(rows[key]['title']):rows[key]=r
    if not rows and not nexts:raise ValueError('No recognizable catalogue records')
    return list(rows.values()),nexts,skipped


def catalogue_identity(url):
    if not allowed(url) or not catalogue_host(url):raise ValueError('Invalid TİTCK catalogue URL')
    p=urlsplit(url)
    path=unquote(p.path).rstrip('/')
    for slug,root in ROOTS.items():
        if path!=unquote(urlsplit(root).path).rstrip('/'):continue
        if not p.query:return slug,0
        m=re.fullmatch(r'page=([1-9]\d{0,3})',p.query)
        if m:return slug,int(m[1])
    raise ValueError('Not a configured TİTCK catalogue page')

def reference_name(url):
    slug,page=catalogue_identity(url)
    return slug+(f'-p{page}' if page else '')+'.html'

class ReferenceFetch:
    def __init__(self,folder):self.folder=Path(folder)
    def get(self,url):
        path=self.folder/reference_name(url)
        if not path.is_file():raise ValueError('Missing saved reference: '+path.name)
        with path.open('rb') as f:raw=f.read(8_000_001)
        if not 300<=len(raw)<=8_000_000:raise ValueError('Reference size invalid: '+path.name)
        doc=html.fromstring(raw,parser=html.HTMLParser(no_network=True))
        markers=doc.xpath('//meta[@name="titck-source-url"]/@content')
        saved=re.search(rb'saved from url=\(\d+\)([^\s]+)',raw,re.I)
        marker=markers[0] if len(markers)==1 else saved.group(1).decode('utf-8','replace') if not markers and saved else ''
        if not marker and not markers and not saved:
            og=doc.xpath('//meta[@property="og:url"]/@content')
            if len(og)==1:marker=og[0]
        if not marker or catalogue_identity(marker)!=catalogue_identity(url):
            raise ValueError('Missing or mismatched saved source URL: '+path.name)
        return raw,url

def extract(max_pages,fetch,out):
    rows={};reports={}
    for slug,root in ROOTS.items():
        queue=[root];seen=set();source_rows=set();errors=[];skipped=0
        while queue and len(seen)<max_pages:
            u=queue.pop(0)
            if u in seen:continue
            seen.add(u)
            try:
                raw,actual=fetch.get(u)
                records,links,n=parse_page(raw,actual,slug,root);skipped+=n
                for item in records:
                    key=item['key'];source_rows.add(key)
                    if key not in rows or (rows[key]['catalogue']=='legislation' and slug!='legislation') or (not rows[key]['date'] and item['date']):rows[key]=item
                for v in sorted(links):
                    if v not in seen and v not in queue:queue.append(v)
            except Exception as exc:errors.append({'url':u,'error':str(exc)})
        reports[slug]={'root':root,'pages_attempted':len(seen),'candidate_records':len(source_rows),'filtered_occurrences':skipped,'remaining_catalogue_links':len(queue),'errors':errors}
        if not source_rows:reports[slug]['errors'].append({'error':'No candidate regulatory records'})
        dump(out/'source-report.json',reports)
    # Deduplicate exact official URL only; never guess equivalence between languages.
    return list(rows.values()),reports


def validate(rows,skip):
    if not rows:raise ValueError('No records; original database unchanged')
    keys=set()
    for r in rows:
        if not r['key'] or not r['title'] or not allowed(r['link']) or r['key']!=keyurl(r['link']):raise ValueError('Invalid row')
        if r['date'] and date(r['date'])!=r['date']:raise ValueError('Invalid date')
        if r['key'] in keys:raise ValueError('Duplicate record key')
        keys.add(r['key'])
    if skip:raise ValueError('Never deletes existing documents')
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
        # Resolve exact identities globally before considering title-only legacy matches.
        # Never use one database row twice; never delete or arbitrarily overwrite
        # legacy records if the source returns competing URLs for one title.
        existing={};byurl={};bytitle={}
        for oldrow in old:
            match=re.search(r'Catalogue key: ([^;]+);',(oldrow[4] or ''))
            if match:existing.setdefault(match[1],[]).append(oldrow)
            if oldrow[5] and allowed(oldrow[5]):
                byurl.setdefault(keyurl(oldrow[5]),[]).append(oldrow)
            if oldrow[3]:bytitle.setdefault(norm(oldrow[3]),[]).append(oldrow)
        grouped={}
        for r in rows:grouped.setdefault(norm(r['title']),[]).append(r)
        planned={};held=set();used=set();conflicts=[]
        def hold(r,reason,matched=()):
            held.add(r['key'])
            conflicts.append({'reason':reason,'candidate':r,'existing_row_ids':[x[0] for x in matched]})
        def reserve(r,prev):
            if prev is not None:
                if prev[0] in used:
                    hold(r,'Existing row already matched by a different candidate',[prev])
                    return
                used.add(prev[0])
            planned[r['key']]=(r,prev)
        for r in sorted(rows,key=lambda x:x['key']):
            matches=existing.get(r['key'],[])
            if not matches:matches=byurl.get(r['key'],[])
            if len(matches)>1:hold(r,'Multiple existing rows have this identity',matches)
            elif matches:reserve(r,matches[0])
        for title,group in sorted(grouped.items()):
            pending=[r for r in group if r['key'] not in planned and r['key'] not in held]
            if not pending:continue
            oldmatches=bytitle.get(title,[])
            if len(group)==1 and len(oldmatches)==1:
                prev=oldmatches[0]
                # Title-only migration is safe only for a single, unused legacy
                # row. An already keyed record with another URL is not replaced.
                if not re.search(r'Catalogue key: ([^;]+);',prev[4] or '') and prev[0] not in used:
                    reserve(pending[0],prev);continue
            legacy=[x for x in oldmatches if not re.search(r'Catalogue key: ([^;]+);',x[4] or '')]
            if legacy:
                for r in pending:hold(r,'Ambiguous legacy title/URL; retained for review',legacy)
                continue
            for r in pending:reserve(r,None)
        changed=0;removed=0;warnings=[]
        for r,prev in sorted(planned.values(),key=lambda pair:(pair[0]['date'],pair[0]['title'],pair[0]['key']),reverse=True):
            key=r['key'];designation=(r['date']+' | ' if r['date'] else '')+r['kind']
            abstract=f"Catalogue key: {key}; {NAME} official catalogue; Candidate metadata; Language: {r.get('language','unknown')}; Status: {r['status']};"
            if r['date']:abstract+=f" {r['role']}: {r['date']};"
            data=(NAME,designation,r['title'],abstract,r['link'],source)
            if prev is None:
                db.execute('INSERT INTO standards(acronym,designation,title,abstract,link,source) VALUES(?,?,?,?,?,?)',data);changed+=1
            elif tuple(prev[1:])!=data:
                db.execute('UPDATE standards SET acronym=?,designation=?,title=?,abstract=?,link=?,source=? WHERE id=?',(*data,prev[0]));changed+=1
        active=set(planned)
        warnings=[key for key in existing if key not in active]
        if skip:raise ValueError('This trial never deletes existing records')
        dump(out/'matching-review.json',{'held_count':len(held),'held_candidates':conflicts,
             'strategy':'Exact URL/key first. Only unambiguous single-title legacy matches. Distinct official URLs retained independently.'})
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
    return dict(changed=changed,removed=removed,existing=len(old),final_count=final,source_before=before,missing_retained=warnings,matched_candidates=len(planned),held_for_review=len(held))

def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--db',type=Path,default=Path('public.sqlite3'))
    p.add_argument('--output',type=Path,required=True)
    p.add_argument('--reference-dir',type=Path,help='Use validated saved catalogue HTML instead of network')
    p.add_argument('--max-pages',type=int,default=5,help='Maximum actual linked catalogue pages per source')
    p.add_argument('--replay',type=Path)
    p.add_argument('--expected-source-hash',default='')
    a=p.parse_args()
    if not 1<=a.max_pages<=20:p.error('max-pages must be 1–20')
    out=a.output
    if (out/'public.sqlite3').resolve()==a.db.resolve():p.error('output must not contain the source database')
    out.mkdir(parents=True,exist_ok=True);report={'eligible':False,'changed':0,'authority':NAME}
    try:
        if a.replay:
            data=json.loads(a.replay.read_text(encoding='utf-8'))
            if data.get('authority')!=NAME:raise ValueError('Wrong replay authority')
            rows,skip=data['rows'],data['excluded'];sources=data['sources']
        else:
            rows,sources=extract(a.max_pages,ReferenceFetch(a.reference_dir) if a.reference_dir else Fetch(),out)
            skip=[]
        report['sources']=sources
        report['partial']=any(x['errors'] or x['remaining_catalogue_links'] for x in sources.values())
        if not a.replay and a.reference_dir and (a.reference_dir/'coverage.json').is_file():
            coverage=json.loads((a.reference_dir/'coverage.json').read_text(encoding='utf-8'))
            report['capture_partial']=bool(coverage.get('partial',True))
            report['partial']=report['partial'] or report['capture_partial']
        validate(rows,skip)
        dump(out/'records.json',dict(authority=NAME,rows=rows,excluded=skip,sources=sources))
        report.update(stage(a.db,out,rows,skip,a.expected_source_hash),eligible=True,found=len(rows),excluded=0)
        report['partial']=report['partial'] or bool(report['held_for_review'])
    except Exception as exc:
        report['error']=str(exc)
        for name in ('public.sqlite3','search-index.json.gz'):(out/name).unlink(missing_ok=True)
    dump(out/'update-report.json',report);print(json.dumps(report,ensure_ascii=False,indent=2))
    return 0 if report['eligible'] else 1
if __name__=='__main__':raise SystemExit(main())

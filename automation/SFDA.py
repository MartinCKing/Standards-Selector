#!/usr/bin/env python3
"""Saudi SFDA official regulation and guidance catalogue; metadata only."""
from __future__ import annotations
import argparse, datetime as dt, gzip, hashlib, json, re, sqlite3, time, unicodedata
from pathlib import Path
from contextlib import closing
from urllib.parse import urljoin, urlsplit, urlunsplit, quote, unquote, parse_qs
from urllib.request import Request, build_opener, HTTPRedirectHandler
from urllib.error import HTTPError
from urllib.robotparser import RobotFileParser
from lxml import html

NAME='SFDA'
FIELDS="id,acronym,designation,title,abstract,link,source"
UA="Standards-Selector metadata catalogue (+https://github.com/MartinCKing/Standards-Selector)"
HOSTS={'www.sfda.gov.sa','sfda.gov.sa'}
ROOTS={f'{kind}-{lang}':f'https://www.sfda.gov.sa/{lang}/{path}' for lang in ('en','ar') for kind,path in (('regulations','regulations'),('guidelines','guide'))}
DATE=re.compile(r'(?<!\d)(20\d{2}|19\d{2})[-/.](\d{1,2})[-/.](\d{1,2})(?!\d)')
def clean(x):return ' '.join(str(x or '').replace('\xa0',' ').split())
def norm(x):return ''.join(c for c in unicodedata.normalize('NFKC',clean(x)).casefold() if c.isalnum())
def dump(p,x):p.write_text(json.dumps(x,ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
def allowed(u):
    p=urlsplit(u)
    return p.scheme=='https' and p.hostname in HOSTS and not p.username and not p.password and p.port in (None,443)
def normalized_url(base,href):
    u=urljoin(base,href)
    if not allowed(u):return ''
    p=urlsplit(u);return urlunsplit((p.scheme,p.netloc,quote(p.path,safe='/%:@!$&()*+,;=-._~'),quote(p.query,safe='%=&?/:+;,[]@!$()*-._~'),''))
def date(s):return dt.date.fromisoformat(s).isoformat() if s else ''
def keyurl(u):
    p=urlsplit(u)
    return (p.hostname or '').removeprefix('www.')+p.path+('?' + p.query if p.query else '')

def catalogue_host(u):return urlsplit(u).hostname in HOSTS
class GuardedRedirect(HTTPRedirectHandler):
    def redirect_request(self,req,fp,code,msg,headers,newurl):
        if not allowed(newurl) or not catalogue_host(newurl):raise ValueError('Unexpected redirect host')
        return super().redirect_request(req,fp,code,msg,headers,newurl)
class Fetch:
    def __init__(self):self.opener=build_opener(GuardedRedirect());self.robots={};self.last=0;self.blocked=None
    def request(self,url):
        if self.blocked:raise ValueError(self.blocked)
        if not allowed(url) or not catalogue_host(url):raise ValueError('Unexpected URL')
        time.sleep(max(0,2.5-(time.monotonic()-self.last)));self.last=time.monotonic()
        try:
            with self.opener.open(Request(url,headers={'User-Agent':UA,'Accept':'text/html,application/xhtml+xml,text/plain'}),timeout=40) as r:
                if not allowed(r.geturl()) or not catalogue_host(r.geturl()):raise ValueError('Unexpected redirected host')
                data=r.read(8_000_001)
                if len(data)>8_000_000:raise ValueError('Response too large')
                return data,r.geturl()
        except HTTPError as exc:
            if exc.code in (401,403,412,429,503):
                self.blocked=f'HTTP {exc.code}; stopped further requests to SFDA for this run'
            raise
    def get(self,url):
        origin='https://'+urlsplit(url).netloc
        if origin not in self.robots:
            robot=RobotFileParser()
            try:raw,_=self.request(origin+'/robots.txt');robot.parse(raw.decode('utf-8','replace').splitlines())
            except HTTPError as e:
                if e.code not in (404,410):raise
                robot.allow_all=True
            self.robots[origin]=robot
        if not self.robots[origin].can_fetch(UA,url):raise ValueError('robots.txt disallows access')
        raw,actual=self.request(url)
        if len(raw)<300:raise ValueError('Response too small')
        if page_identity(actual)!=page_identity(url):raise ValueError('Unexpected catalogue redirect')
        return raw,actual



TARGET={'Drugs','Medical Devices','Cosmetics'}
TAGS={
 'drugs':'Drugs','drug':'Drugs','pharmaceuticals':'Drugs','دواء':'Drugs','الدواء':'Drugs','أدوية':'Drugs','الأدوية':'Drugs','ادوية':'Drugs','الادوية':'Drugs',
 'medical devices':'Medical Devices','أجهزة طبية':'Medical Devices','الأجهزة الطبية':'Medical Devices','اجهزة طبية':'Medical Devices','الاجهزة الطبية':'Medical Devices',
 'cosmetics':'Cosmetics','cosmetic':'Cosmetics','تجميل':'Cosmetics','التجميل':'Cosmetics','مستحضرات التجميل':'Cosmetics','مستحضرات تجميل':'Cosmetics',
 'food':'Food','غذاء':'Food','الغذاء':'Food','أغذية':'Food','الأغذية':'Food','اغذية':'Food','الاغذية':'Food',
 'feed':'Feed','أعلاف':'Feed','الأعلاف':'Feed','اعلاف':'Feed','الاعلاف':'Feed'
}

def page_identity(url):
    if not allowed(url):raise ValueError('Invalid catalogue URL')
    p=urlsplit(url)
    matches=[slug for slug,root in ROOTS.items() if p.path.rstrip('/')==urlsplit(root).path]
    if len(matches)!=1:raise ValueError('Not an SFDA regulation or guideline list')
    q=parse_qs(p.query,keep_blank_values=True)
    if not q:return matches[0],0
    if set(q)!={'page'} or len(q['page'])!=1 or not re.fullmatch(r'\d{1,4}',q['page'][0]):
        raise ValueError('Unexpected catalogue pagination')
    return matches[0],int(q['page'][0])

def page_url(slug,n):
    return ROOTS[slug]+(f'?page={n}' if n else '')

def detail_url(base,href,slug):
    url=normalized_url(base,href)
    if not url:return ''
    p=urlsplit(url)
    root=urlsplit(ROOTS[slug]).path
    if p.query or not re.fullmatch(re.escape(root)+r'/[^/]+/?',p.path):return ''
    return url

def class_xpath(name):
    return "contains(concat(' ', normalize-space(@class), ' '), ' "+name+" ')"

def parse_page(raw,base,slug,root):
    doc=html.fromstring(raw,parser=html.HTMLParser(no_network=True))
    title=clean(' '.join(doc.xpath('//title/text()')))
    if not title or re.search(r'access denied|verify you are human|just a moment|captcha|forbidden',title,re.I):
        raise ValueError('Access block or invalid HTML')
    if page_identity(base)[0]!=slug:raise ValueError('Wrong catalogue')
    lang=slug.rsplit('-',1)[1]
    links={};nexts=set()
    for a in doc.xpath('//a[@href]'):
        href=a.get('href')
        u=detail_url(base,href,slug)
        if u:links.setdefault(u,[]).append(a)
        v=normalized_url(base,href)
        if v:
            try:
                other,n=page_identity(v)
                if other==slug:nexts.add(page_url(slug,n))
            except ValueError:pass
    # Root catalogues currently all have pagination. Missing first-page
    # navigation flags incomplete layout, rather than claiming full coverage.
    if not links:raise ValueError('No recognizable SFDA detail links')
    if page_identity(base)[1]==0 and not any(page_identity(v)[1]>0 for v in nexts):
        raise ValueError('Expected catalogue pagination missing')
    rows=[];skipped=0;issues=[]
    for u,anchors in links.items():
        try:
            cards=[]
            for a in anchors:
                # Drupal teaser cards observed on the live SFDA catalogue.
                for parent in a.iterancestors():
                    if parent.tag in {'body','html'}:break
                    if parent.get('data-history-node-id') or 'card' in parent.get('class','').split():
                        titles=parent.xpath('.//*['+class_xpath('head-subtitle')+']')
                        if titles:
                            cards.append(parent);break
            if not cards:raise ValueError('Document card/title not found')
            card=cards[0]
            titles={clean(x.text_content()) for x in card.xpath('.//*['+class_xpath('head-subtitle')+']')}
            titles.discard('')
            if len(titles)!=1:raise ValueError('Missing or ambiguous card title')
            label=titles.pop()
            tags=[clean(x.text_content()).casefold() for x in card.xpath('.//*['+class_xpath('tag')+']')]
            sectors=sorted({TAGS[x] for x in tags if x in TAGS})
            if not tags or any(x not in TAGS for x in tags):
                raise ValueError('Unrecognized sector tags: '+', '.join(tags))
            if not set(sectors)&TARGET:
                skipped+=1;continue
            if re.search(r'^(?:draft\b|withdrawn\b|مسودة\b)',label,re.I):
                skipped+=1;continue
            dates=set()
            for text in card.xpath('.//span/text()'):
                for m in DATE.finditer(text):
                    try:dates.add(dt.date(*map(int,m.groups())).isoformat())
                    except ValueError:pass
            if len(dates)>1:raise ValueError('Ambiguous listed date')
            d=next(iter(dates),'')
            pdfs=set()
            for a in card.xpath('.//a[@href]'):
                v=normalized_url(base,a.get('href'))
                if v and urlsplit(v).path.startswith('/sites/default/files/') and urlsplit(v).path.lower().endswith('.pdf'):
                    pdfs.add(v)
            if len(pdfs)>1:raise ValueError('Multiple PDF links; review needed')
            rows.append(dict(key=keyurl(u),title=label,link=u,date=d,
                kind='Regulatory document' if slug.startswith('regulations') else 'Guidance',
                role='Catalogue listed date',status='listed (legal status not verified)',
                language=lang,catalogue=slug,sectors=sectors,pdf=next(iter(pdfs),'')))
        except Exception as exc:
            issues.append({'url':u,'error':str(exc)})
    nexts.discard(page_url(slug,page_identity(base)[1]))
    return rows,nexts,skipped,issues,tuple(sorted(links))

def extract(max_pages,fetch,out):
    rows={};reports={}
    for slug,root in ROOTS.items():
        queue=[root];seen=set();fingerprints=set();source_rows=set();errors=[];skipped=0
        while queue and len(seen)<max_pages:
            u=queue.pop(0)
            if u in seen:continue
            seen.add(u)
            try:
                raw,actual=fetch.get(u)
                records,links,n,issues,fingerprint=parse_page(raw,actual,slug,root)
                if fingerprint in fingerprints:raise ValueError('Pagination repeated the same document links')
                fingerprints.add(fingerprint);skipped+=n;errors.extend(issues)
                for r in records:
                    key=r['key'];source_rows.add(key)
                    if key in rows and rows[key]!=r:
                        errors.append({'url':r['link'],'error':'Conflicting repeated record metadata; first retained'})
                    else:rows[key]=r
                for v in sorted(links,key=lambda x:page_identity(x)[1]):
                    if v not in seen and v not in queue:queue.append(v)
            except Exception as exc:
                errors.append({'url':u,'error':str(exc)})
                # Avoid repeated requests after a site or network denial.
                if getattr(fetch,'blocked',None):break
        reports[slug]={'root':root,'pages_attempted':len(seen),'candidate_records':len(source_rows),
            'filtered_occurrences':skipped,'remaining_catalogue_links':len(queue),'errors':errors}
        if not source_rows:reports[slug]['errors'].append({'error':'No target-sector regulatory records'})
        dump(out/'source-report.json',reports)
    return list(rows.values()),reports

def validate(rows,skip):
    if not rows:raise ValueError('No records; original database unchanged')
    keys=set()
    for r in rows:
        if not r['key'] or not r['title'] or not allowed(r['link']) or r['key']!=keyurl(r['link']):raise ValueError('Invalid row')
        if r['date'] and date(r['date'])!=r['date']:raise ValueError('Invalid date')
        lang=r.get('language'); path=urlsplit(r['link']).path
        if lang not in {'en','ar'} or not re.fullmatch(r'/'+lang+r'/(?:regulations|guide)/[^/]+/?',path):raise ValueError('Mismatched detail URL or language')
        if not set(r.get('sectors',[])) & TARGET:raise ValueError('Missing target sector')
        if r.get('pdf') and not allowed(r['pdf']):raise ValueError('Invalid download URL')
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
            if r.get('sectors'):abstract+=' Sectors: '+', '.join(r['sectors'])+';'
            if r.get('pdf'):abstract+=' Document download: '+r['pdf']+';'
            data=(NAME,designation,r['title'],abstract,r['link'],source)
            if prev is None:
                db.execute('INSERT INTO standards(acronym,designation,title,abstract,link,source) VALUES(?,?,?,?,?,?)',data);changed+=1
            elif tuple(prev[1:])!=data:
                db.execute('UPDATE standards SET acronym=?,designation=?,title=?,abstract=?,link=?,source=? WHERE id=?',(*data,prev[0]));changed+=1
        active=set(planned)
        warnings=[key for key in existing if key not in active]
        if skip:raise ValueError('This trial never deletes existing records')
        dump(out/'matching-review.json',{'held_count':len(held),'held_candidates':conflicts,
             'strategy':'Exact URL/key first. No title-only legacy merges; ambiguous legacy rows held for review. Distinct official URLs retained independently.'})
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
    p.add_argument('--max-pages',type=int,default=50,help='Maximum actual linked catalogue pages per source')
    p.add_argument('--replay',type=Path)
    p.add_argument('--expected-source-hash',default='')
    a=p.parse_args()
    if not 1<=a.max_pages<=80:p.error('max-pages must be 1–80')
    out=a.output
    if (out/'public.sqlite3').resolve()==a.db.resolve():p.error('Output must not overwrite the input database')
    out.mkdir(parents=True,exist_ok=True);report={'eligible':False,'changed':0,'authority':NAME}
    try:
        if a.replay:
            data=json.loads(a.replay.read_text(encoding='utf-8'))
            if data.get('authority')!=NAME:raise ValueError('Wrong replay authority')
            rows,skip=data['rows'],data['excluded'];sources=data['sources']
        else:
            rows,sources=extract(a.max_pages,Fetch(),out)
            skip=[]
        report['sources']=sources
        report['partial']=any(x['errors'] or x['remaining_catalogue_links'] for x in sources.values())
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

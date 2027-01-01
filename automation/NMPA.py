#!/usr/bin/env python3
"""Bounded direct NMPA regulatory catalogue trial; no PDF or article-body downloads."""
from __future__ import annotations
import argparse, datetime as dt, gzip, hashlib, json, re, sqlite3, time, unicodedata
from pathlib import Path
from contextlib import closing
from urllib.parse import urljoin, urlsplit, urlunsplit
from urllib.request import Request, build_opener, HTTPRedirectHandler
from urllib.error import HTTPError
from urllib.robotparser import RobotFileParser
from lxml import html

NAME='NMPA'
FIELDS='id,acronym,designation,title,abstract,link,source'
UA='Standards-Selector metadata catalogue (+https://github.com/MartinCKing/Standards-Selector)'
ROOTS={
 'medical-devices-cn':'https://www.nmpa.gov.cn/ylqx/index.html',
 'pharmaceuticals-cn':'https://www.nmpa.gov.cn/yaopin/index.html',
 'cosmetics-cn':'https://www.nmpa.gov.cn/hzhp/index.html',
 'current-regulations-en':'https://english.nmpa.gov.cn/CurrentRegulations.html',
 'regulatory-information-en':'https://english.nmpa.gov.cn/regulatoryinformation.html',
 'medical-devices-en':'https://english.nmpa.gov.cn/medicaldevices.html',
 'pharmaceuticals-en':'https://english.nmpa.gov.cn/drugs.html',
 'cosmetics-en':'https://english.nmpa.gov.cn/cosmetics.html',
}
CN_PAGES={
 'medical-devices-cn':'https://www.nmpa.gov.cn/ylqx/index.html',
 'pharmaceuticals-cn':'https://www.nmpa.gov.cn/yaopin/index.html',
 'cosmetics-cn':'https://www.nmpa.gov.cn/hzhp/index.html',
 'devices-regulations-cn':'https://www.nmpa.gov.cn/ylqx/ylqxfgwj/index.html',
 'devices-notices-cn':'https://www.nmpa.gov.cn/ylqx/ylqxggtg/index.html',
 'drugs-regulations-cn':'https://www.nmpa.gov.cn/yaopin/ypfgwj/index.html',
 'drugs-notices-cn':'https://www.nmpa.gov.cn/yaopin/ypggtg/index.html',
 'cosmetics-regulations-cn':'https://www.nmpa.gov.cn/hzhp/hzhpfgwj/index.html',
 'cosmetics-notices-cn':'https://www.nmpa.gov.cn/hzhp/hzhpjmtg/index.html',
}
CN_EXTRA_REG=re.compile(r'目录|注册备案|临床试验(?:审批|方案)|审评审批程序|电子标签|试验数据保护|分类调整|分类界定|检验方法|监管改革|管理体系|质量管理|合规|实施方案|工作方案')
CN_EXCLUDE=re.compile(r'不符合规定|批次不合格|飞行检查|检查结果|抽检产品|抽检通告|召回|获批上市|批准上市|批准注册|注册\s*\d+|保护品种|品种保护|暂停进口|停止经营|检出禁用|图解海报|政策图解|调研|会议召开|标准立项|立项计划|说明书的公告|药品说明书|公示|征集|招聘|采购|招标|中标')
CN_CATEGORY={
 'ylqx':('ylqx','ylqxggtg','ylqxfgwj','ylqxzhcjd','gzwjylqx','zhcjdylqx'),
 'yaopin':('yaopin','ypggtg','ypfgwj','ypzhcjd','gzwjyp','zhcjdyp'),
 'hzhp':('hzhp','hzhpggtg','hzhpjmtg','hzhpfgwj','hzhpzcjd','gzwjhzhp','zhcjdhzhp','hzhpbzh'),
}
HOSTS={'www.nmpa.gov.cn','nmpa.gov.cn','english.nmpa.gov.cn'}
INACTIVE=re.compile(r'\b(?:obsolete|withdrawn|superseded|repealed|abolished|draft|public consultation)\b|征求意见|征求稿|废止|已失效|已撤销',re.I)
REG=re.compile(r'\b(?:guidance|guideline|guidelines|requirements?|regulations?|provisions?|rules?|standard[s]?|specifications?|procedures?|good manufacturing practice|good clinical practice|good laboratory practice|technical review|technical evaluation|pharmacopoeia|unique device identification)\b|指导原则|指南|技术要求|技术审评|管理办法|管理规定|条例|规范|标准|质量管理|实施细则|工作程序|药典|唯一标识',re.I)
NAV_CN=re.compile(r'^(?:药品|医疗器械|化妆品)?\s*(?:政策法规|法规文件|公告通告|公告|通告|指导原则|技术指导原则|标准|监管信息|部门规章|规范性文件|最新发布)(?:[>›»\s]*)$')
ADMIN=re.compile(r'招聘|人事任免|采购|中标|招标|获批上市|批准注册|注册证书|注册名单|注册信息|登记名单|名单公示|\b(?:recruitment|procurement|job vacancy|approval list|approved products)\b',re.I)
DATE=re.compile(r'(?<!\d)(20\d{2}|19\d{2})[-/.年](\d{1,2})[-/.月](\d{1,2})(?:日)?(?!\d)')
def clean(x):return ' '.join(str(x or '').replace('\xa0',' ').split())
def norm(x):return ''.join(c for c in unicodedata.normalize('NFKC',clean(x)).casefold() if c.isalnum())
def dump(p,x):p.write_text(json.dumps(x,ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
def allowed(u):
    p=urlsplit(u)
    return p.scheme=='https' and p.hostname in HOSTS and not p.username and not p.password and p.port in (None,443)
def normalized_url(base,href):
    u=urljoin(base,href)
    if not allowed(u):return ''
    p=urlsplit(u);return urlunsplit((p.scheme,p.netloc,p.path,p.query,''))
def date(s):return dt.date.fromisoformat(s).isoformat() if s else ''
def keyurl(u):
    p=urlsplit(u)
    return (p.hostname or '').removeprefix('www.')+p.path
def kind_for(title):
    if re.search(r'guidance|guideline|指导原则|指南',title,re.I):return 'Guidance'
    if re.search(r'标准|standard|specification',title,re.I):return 'Standard / specification'
    return 'Regulation / regulatory notice'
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
        if not allowed(newurl):raise ValueError('Unexpected redirect host')
        return super().redirect_request(req,fp,code,msg,headers,newurl)
class Fetch:
    def __init__(self):self.opener=build_opener(GuardedRedirect());self.robots={};self.last=0
    def request(self,url):
        if not allowed(url):raise ValueError('Unexpected URL')
        time.sleep(max(0,2.5-(time.monotonic()-self.last)));self.last=time.monotonic()
        with self.opener.open(Request(url,headers={'User-Agent':UA,'Accept':'text/html,application/xhtml+xml,text/plain'}),timeout=25) as r:
            if not allowed(r.geturl()):raise ValueError('Unexpected redirected host')
            data=r.read(8_000_001)
            if len(data)>8_000_000:raise ValueError('Response too large')
            return data,r.geturl()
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
        if urlsplit(actual).path.rstrip('/')!=urlsplit(url).path.rstrip('/'):raise ValueError('Unexpected catalogue redirect')
        return raw,actual

def parse_page(raw,base,slug,root):
    doc=html.fromstring(raw,parser=html.HTMLParser(no_network=True))
    title=clean(' '.join(doc.xpath('//title/text()')))
    if re.search(r'403|access denied|verify you are human|just a moment|验证码|访问受限|禁止访问',title,re.I):raise ValueError('Access block/challenge')
    if not title:raise ValueError('Missing HTML title')
    rootp=urlsplit(root);rootstem=Path(rootp.path).stem
    is_cn=slug.endswith('-cn'); rows={};nexts=set();skipped=0
    for a in doc.xpath('//a[@href]'):
        label=clean(a.text_content()) or clean(a.get('title'))
        u=normalized_url(base,a.get('href',''))
        if not u or not label:continue
        p=urlsplit(u);path=p.path
        if is_cn:
            same_category=p.hostname in {'www.nmpa.gov.cn','nmpa.gov.cn'} and path.startswith('/'+rootp.path.split('/')[1]+'/')
            if same_category and re.search(r'/index(?:_\d+)?\.html?$',path,re.I) and (NAV_CN.fullmatch(label) or re.fullmatch(r'\d+|下一页|下页|上一页|末页|首页|[<>›»«]+',label)):
                nexts.add(u);continue
            article=same_category and bool(re.search(r'/\d{8,}(?:\.html?|/|$)|/\d{4}[-/]\d{2}[/\-]\d{2}/|/\d{4,}\.html?$',path))
        else:
            if p.hostname=='english.nmpa.gov.cn' and re.fullmatch(r'/'+re.escape(rootstem)+r'(?:_\d+)?\.html',path,re.I) and re.fullmatch(r'\d+|next|previous|last|first|[<>›»«]+',label,re.I):
                nexts.add(u);continue
            article=p.hostname=='english.nmpa.gov.cn' and bool(re.search(r'/\d{4}-\d{2}/\d{2}/c_\d+\.html?$',path,re.I))
        if not article or len(label)<9:continue
        if INACTIVE.search(label) or ADMIN.search(label) or not REG.search(label):
            skipped+=1;continue
        d=listed_date(a)
        key=keyurl(u)
        record=dict(key=key,title=label,link=u,date=d,kind=kind_for(label),role='Catalogue listed date',status='published',language='zh' if is_cn else 'en',catalogue=slug)
        if key in rows and len(rows[key]['title'])>=len(label):continue
        rows[key]=record
    # The Chinese home pages can link to actual catalogue pages without listing documents.
    if not rows and not nexts:raise ValueError('No recognizable regulatory article or catalogue links')
    return list(rows.values()),nexts,skipped

def extract(scope,max_pages,fetch,out):
    rows={};reports={}
    for slug,root in ROOTS.items():
        if scope!='all' and not slug.endswith('-'+scope):continue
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
                    if key not in rows or (not rows[key]['date'] and item['date']):rows[key]=item
                for v in sorted(links):
                    if v not in seen and v not in queue:queue.append(v)
            except Exception as exc:errors.append({'url':u,'error':str(exc)})
        reports[slug]={'root':root,'pages_attempted':len(seen),'candidate_records':len(source_rows),'filtered_occurrences':skipped,'remaining_catalogue_links':len(queue),'errors':errors}
        if not source_rows:reports[slug]['errors'].append({'error':'No candidate regulatory records'})
        dump(out/'source-report.json',reports)
    # Deduplicate exact official URL only; never guess equivalence between languages.
    return list(rows.values()),reports

def cn_relevant(title):
    return bool((REG.search(title) or CN_EXTRA_REG.search(title)) and not
                (INACTIVE.search(title) or ADMIN.search(title) or CN_EXCLUDE.search(title)))

def cn_snapshot_source(raw,expected,require_source=True):
    """Verify a browser-captured source marker or our explicit metadata marker."""
    if not 300<=len(raw)<=8_000_000:raise ValueError('Invalid Chinese HTML size')
    doc=html.fromstring(raw,parser=html.HTMLParser(no_network=True))
    title=clean(' '.join(doc.xpath('//title/text()')))
    if not title or re.search(r'403|412|access denied|verify you are human|just a moment|验证码|访问受限|禁止访问',title,re.I):
        raise ValueError('Access block or invalid Chinese HTML title')
    saved=re.search(rb'saved from url=\(\d+\)([^\s]+)',raw,re.I)
    markers=doc.xpath('//meta[@name="nmpa-source-url"]/@content')
    marker=(markers[0] if markers else saved.group(1).decode('utf-8','replace') if saved else '')
    if require_source and not marker:raise ValueError('Missing saved-source URL; save from the actual browser page')
    if marker and (not allowed(marker) or urlsplit(marker).path!=urlsplit(expected).path or urlsplit(marker).hostname not in {'www.nmpa.gov.cn','nmpa.gov.cn'}):
        raise ValueError('Saved-from URL does not match expected Chinese page')
    return doc

def cn_page_offsets(doc,base):
    root=urlsplit(base)
    folder=root.path.rsplit('/',1)[0]
    offsets={}
    for a in doc.xpath('//a[@href]'):
        u=normalized_url(base,a.get('href',''))
        if not u:continue
        p=urlsplit(u)
        if p.hostname not in {'www.nmpa.gov.cn','nmpa.gov.cn'} or p.path.rsplit('/',1)[0]!=folder:continue
        m=re.fullmatch(r'index_(\d{1,4})\.html',p.path.rsplit('/',1)[-1],re.I)
        if m:offsets[int(m.group(1))]=u
    return offsets

def cn_parse(raw,base,slug,require_source=True):
    doc=cn_snapshot_source(raw,base,require_source)
    prefix=urlsplit(base).path.split('/')[1]
    rows={};skipped=0
    for a in doc.xpath('//a[@href]'):
        u=normalized_url(base,a.get('href',''))
        if not u:continue
        p=urlsplit(u);parts=p.path.strip('/').split('/')
        # The actual NMPA landing pages use both category routes and /xxgk/
        # official disclosure routes. Never follow unrelated regional sites.
        if p.hostname not in {'www.nmpa.gov.cn','nmpa.gov.cn'} or not re.fullmatch(r'\d{14,20}\.html',parts[-1]):continue
        if not any(x in CN_CATEGORY[prefix] for x in parts[:-1]):continue
        if parts[0] not in (prefix,'xxgk','bshff'):continue
        if any(x in p.path for x in ('/chpzhh/','/fxjzh/','/ylqxfxjc/','/ypchj/','/hzhpchjgg/','/ylqxpzhzhcchpgg/','/tjzhc/')):continue
        # title attributes are often untruncated compared with visible text.
        label=clean(a.get('title')) or clean(a.text_content())
        if len(label)<8 or not cn_relevant(label):skipped+=1;continue
        key=keyurl(u);d=listed_date(a)
        item=dict(key=key,title=label,link=u,date=d,kind=kind_for(label),role='Catalogue listed date',status='published',language='zh',catalogue=slug)
        if key not in rows or (not rows[key]['date'] and d):rows[key]=item
    return list(rows.values()),cn_page_offsets(doc,base),skipped

def extract_chinese_references(ref,out,max_pages):
    rows={};reports={}
    for slug,base in CN_PAGES.items():
        pending={None:base};seen=set();errors=[];count=set();filtered=0
        # Explicitly saved deeper pages are accepted only if their source
        # marker confirms the same catalogue route and numbered filename.
        for p in ref.glob(slug+'-p*.html'):
            match=re.fullmatch(re.escape(slug)+r'-p(\d{1,4})\.html',p.name)
            if match:
                n=int(match.group(1));pending[n]=base.rsplit('/',1)[0]+f'/index_{n}.html'
        while pending and len(seen)<max_pages:
            off=next(iter(pending));url=pending.pop(off)
            if off in seen:continue
            seen.add(off)
            name=slug+'.html' if off is None else f'{slug}-p{off}.html'
            try:
                with (ref/name).open('rb') as f:raw=f.read(8_000_001)
                items,offsets,skipped=cn_parse(raw,url,slug);filtered+=skipped
                for item in items:
                    key=item['key'];count.add(key)
                    if key not in rows or (not rows[key]['date'] and item['date']):rows[key]=item
                for n,u in offsets.items():
                    if n not in seen:pending[n]=u
            except Exception as exc:errors.append({'file':name,'error':str(exc)})
        reports[slug]={'root':base,'mode':'saved HTML','pages_attempted':len(seen),'candidate_records':len(count),'filtered_occurrences':filtered,'remaining_catalogue_links':len(pending),'errors':errors}
        if not count:reports[slug]['errors'].append({'error':'No candidate regulatory records in saved references'})
    dump(out/'chinese-reference-report.json',reports)
    return list(rows.values()),reports

def validate(rows,skip):
    if len(rows)<3:raise ValueError('Fewer than three distinct candidate records')
    keys=set()
    for r in rows:
        if not r['key'] or not r['title'] or not allowed(r['link']) or r['key']!=keyurl(r['link']):raise ValueError('Invalid row')
        if r['date'] and date(r['date'])!=r['date']:raise ValueError('Invalid date')
        if r['key'] in keys:raise ValueError('Duplicate record key')
        if r.get('language')=='zh':
            if not cn_relevant(r['title']):raise ValueError('Filtered Chinese title in accepted records')
        elif INACTIVE.search(r['title']) or ADMIN.search(r['title']) or not REG.search(r['title']):raise ValueError('Filtered title in accepted records')
        keys.add(r['key'])
    if skip:raise ValueError('This trial never deletes existing documents')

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
            if oldmatches or any(r['key'] in planned or r['key'] in held for r in group):
                for r in pending:hold(r,'Conflicting title/URL; retained existing record for review',oldmatches)
                continue
            if len(group)>1:
                # Unseen title repeated across URLs: retain all candidates in
                # records.json, but hold the competing versions for review
                # rather than inventing which one is authoritative.
                for r in pending:hold(r,'New title appears at multiple official URLs; review before import')
                continue
            reserve(pending[0],None)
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
             'strategy':'Exact URL/key first. Only unambiguous single-title legacy matches. Chinese and English titles retained independently.'})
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
    p.add_argument('--scope',choices=['all','en','cn'],default='all')
    p.add_argument('--reference-dir',type=Path,default=None,help='Read Chinese references offline; English stays live')
    p.add_argument('--max-pages',type=int,default=5,help='Maximum actual linked catalogue pages per source')
    p.add_argument('--replay',type=Path)
    p.add_argument('--expected-source-hash',default='')
    a=p.parse_args()
    if not 1<=a.max_pages<=20:p.error('max-pages must be 1–20')
    out=a.output;out.mkdir(parents=True,exist_ok=True);report={'eligible':False,'changed':0,'authority':NAME}
    try:
        if a.replay:
            data=json.loads(a.replay.read_text(encoding='utf-8'))
            if data.get('authority')!=NAME:raise ValueError('Wrong replay authority')
            rows,skip=data['rows'],data['excluded'];sources=data['sources']
        else:
            if a.reference_dir and a.scope in ('all','cn'):
                rows,sources=extract_chinese_references(a.reference_dir,out,a.max_pages)
                if a.scope=='all':
                    en,english=extract('en',a.max_pages,Fetch(),out);rows+=en;sources.update(english)
                dump(out/'source-report.json',sources)
            else:rows,sources=extract(a.scope,a.max_pages,Fetch(),out)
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

#!/usr/bin/env python3
"""Official catalogue metadata monitor. No document-body download or record deletion."""
from __future__ import annotations
import argparse,datetime as dt,gzip,hashlib,json,os,re,sqlite3,time,unicodedata
from pathlib import Path
from contextlib import closing
from urllib.parse import urljoin,urlsplit,urlunsplit,urlencode,parse_qs,quote,unquote
from urllib.request import Request,build_opener,HTTPRedirectHandler
from urllib.error import HTTPError
from urllib.robotparser import RobotFileParser
from lxml import html,etree
FIELDS='id,acronym,designation,title,abstract,link,source'
UA='Standards-Selector metadata catalogue (+https://github.com/MartinCKing/Standards-Selector)'
def clean(x):return ' '.join(str(x or '').split())
def norm(x):return ''.join(c for c in unicodedata.normalize('NFKC',clean(x)).casefold() if c.isalnum())
def dump(p,x):p.write_text(json.dumps(x,ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
def allowed(u):
    try:
        p=urlsplit(u)
        return p.scheme=='https' and p.hostname in HOSTS and not p.username and not p.password and p.port in (None,443)
    except (ValueError,TypeError):return False
def url(base,href):
    u=urljoin(base,href or '')
    if not allowed(u):return ''
    p=urlsplit(u)
    return urlunsplit((p.scheme,p.netloc,quote(p.path,safe='/%:@!$&()*+,;=-._~'),quote(p.query,safe='%=&?/:+;,[]@!$()*-._~'),'' ))
def keyurl(u):
    p=urlsplit(u);return (p.hostname or '').removeprefix('www.')+p.path+('?' + p.query if p.query else '')
def date(value):
    s=clean(value)
    for fmt in ('%Y-%m-%d','%Y%m%d','%d/%m/%Y','%d-%m-%Y','%Y/%m/%d','%Y.%m.%d'):
        try:return dt.datetime.strptime(s,fmt).date().isoformat()
        except ValueError:pass
    return ''
def nearby_date(a):
    for parent in list(a.iterancestors())[:4]:
        t=clean(parent.text_content())
        if len(t)>1200:break
        ds={date(m.group()) for m in re.finditer(r'\b(?:20\d\d[-/.]\d{1,2}[-/.]\d{1,2}|\d{1,2}[-/]\d{1,2}[-/]20\d\d)\b',t)}-{''}
        if len(ds)==1:return ds.pop()
    return ''
class Redirect(HTTPRedirectHandler):
    def redirect_request(self,req,fp,code,msg,headers,newurl):
        if not allowed(newurl) or urlsplit(newurl).hostname!=urlsplit(req.full_url).hostname:
            # www/base aliases permitted only on configured same service; never forward API credential.
            if not allowed(newurl) or urlsplit(newurl).hostname.removeprefix('www.')!=urlsplit(req.full_url).hostname.removeprefix('www.') or 'OC=' in req.full_url:
                raise ValueError('Unexpected redirect destination')
        return super().redirect_request(req,fp,code,msg,headers,newurl)
class Fetch:
    def __init__(self):self.opener=build_opener(Redirect());self.robots={};self.last=0;self.denied=set()
    def request(self,u):
        if not allowed(u):raise ValueError('Unapproved host')
        host=urlsplit(u).hostname.removeprefix('www.')
        if host in self.denied:raise ValueError('Source access blocked earlier in run')
        time.sleep(max(0,2-(time.monotonic()-self.last)));self.last=time.monotonic()
        try:
            with self.opener.open(Request(u,headers={'User-Agent':UA,'Accept':'application/json, application/xml, text/xml, text/html, text/csv, */*'}),timeout=40) as r:
                raw=r.read(60_000_001)
                if len(raw)>60_000_000:raise ValueError('Response exceeds 60 MB')
                if not allowed(r.geturl()):raise ValueError('Unexpected final host')
                return raw
        except HTTPError as e:
            if e.code in (401,403,412,429,451,503):self.denied.add(host)
            raise ValueError(f'HTTP {e.code}') from None
        except OSError:raise ValueError('Network request failed') from None
    def get(self,u):
        origin='https://'+urlsplit(u).netloc
        if origin not in self.robots:
            r=RobotFileParser()
            try:r.parse(self.request(origin+'/robots.txt').decode('utf-8','replace').splitlines())
            except ValueError as e:
                if str(e) not in ('HTTP 404','HTTP 410'):raise
                r.allow_all=True
            self.robots[origin]=r
        if not self.robots[origin].can_fetch(UA,u):raise ValueError('robots.txt disallows access')
        return self.request(u)
def tree(raw):
    d=html.fromstring(raw,parser=html.HTMLParser(no_network=True))
    if re.search(r'access denied|forbidden|just a moment|captcha|verify you are human',clean(' '.join(d.xpath('//title/text()'))),re.I):raise ValueError('Access denial page')
    return d
def xml(raw):return etree.fromstring(raw,parser=etree.XMLParser(resolve_entities=False,no_network=True,load_dtd=False))
def row(title,link,lang,kind,day='',ident='',note=''):
    if not allowed(link) or len(clean(title))<3:raise ValueError('Invalid title or official document URL')
    return {'key':ident or keyurl(link),'title':clean(title),'link':link,'language':lang,'kind':clean(kind),'date':date(day),'role':'Source listed date','status':'listed; current legal status not independently verified','note':clean(note)}
def source_report(root,records,errors=None,remaining=0,attempts=1,filtered=0):
    return {'root':root,'pages_attempted':attempts,'candidate_records':len(records),'errors':errors or [],'remaining_catalogue_links':remaining,'filtered_occurrences':filtered}
def paged(f,root,max_pages,parse):
    q=[root];seen=set();allrows={};errors=[];fingerprints=set()
    while q and len(seen)<max_pages:
        u=q.pop(0)
        if u in seen:continue
        seen.add(u)
        try:
            records,links=parse(f.get(u),u)
            sig=tuple(sorted(r['key'] for r in records))
            if not sig:raise ValueError('No recognized document entries')
            if sig in fingerprints:raise ValueError('Repeated page results')
            fingerprints.add(sig)
            for r in records:
                if r['key'] in allrows and allrows[r['key']]!=r:
                    errors.append({'url':r['link'],'error':'Conflicting metadata; first record retained'})
                else:allrows[r['key']]=r
            for link in sorted(links):
                if link not in seen and link not in q:q.append(link)
        except Exception as exc:
            errors.append({'url':u,'error':str(exc)})
            if urlsplit(u).hostname.removeprefix('www.') in f.denied:break
    return list(allrows.values()),source_report(root,allrows,errors,len(q),len(seen))
def once(f,root,parser):
    try:
        rows=parser(f.get(root),root)
        if not rows:raise ValueError('No recognized documents')
        return rows,source_report(root,rows)
    except Exception as exc:return [],source_report(root,[],[{'error':str(exc)}])
NAME='PMDA'
HOSTS={'laws.e-gov.go.jp','www.pmda.go.jp','pmda.go.jp','www.mhlw.go.jp','mhlw.go.jp'}
LANGUAGES={'ja','en'}
EGOV='https://laws.e-gov.go.jp/api/1/lawlists/1'
JAPAN_TERMS=re.compile(r'医薬品|医療機器|再生医療|化粧品|薬機法|薬事|薬局方|医薬部外品')
ROOTS=[
 ('pmda-devices-en','https://www.pmda.go.jp/english/review-services/regulatory-info/0021.html','en'),
 ('pmda-drugs-en','https://www.pmda.go.jp/english/review-services/regulatory-info/0017.html','en'),
 ('pmda-early-en','https://www.pmda.go.jp/english/review-services/regulatory-info/0005.html','en'),
 ('pmda-devices-ja','https://www.pmda.go.jp/review-services/drug-reviews/about-reviews/devices/0039.html','ja'),
 ('pmda-drugs-ja','https://www.pmda.go.jp/rs-std-jp/standards-development/guidance-guideline/0014.html','ja')]
def egov(raw,base):
    d=xml(raw)
    if clean(d.findtext('.//Result/Code'))!='0':raise ValueError('e-Gov returned unsuccessful result')
    nodes=d.findall('.//LawNameListInfo')
    if len(nodes)<100:raise ValueError('Unexpectedly small e-Gov list')
    out=[]
    for x in nodes:
        title=clean(x.findtext('LawName'));ident=clean(x.findtext('LawId'))
        if not JAPAN_TERMS.search(title):continue
        if not re.fullmatch(r'[A-Za-z0-9]+',ident):raise ValueError('Invalid law ID')
        out.append(row(title,'https://laws.e-gov.go.jp/law/'+ident,'ja','Law / ordinance',x.findtext('PromulgationDate'),note='e-Gov listed promulgation date; law number '+clean(x.findtext('LawNo'))))
    return out
def pmda(raw,base,lang):
    d=tree(raw);out={}
    for a in d.xpath('//a[@href]'):
        link=url(base,a.get('href'));title=clean(a.text_content())
        if not link or not urlsplit(link).path.lower().endswith('.pdf'):continue
        if a.xpath('ancestor::header|ancestor::footer|ancestor::nav'):continue
        title=re.sub(r'\s*[\[(（]\s*[\d.,]+\s*(?:KB|MB|GB)\s*[\])）]\s*$','',title,flags=re.I)
        if len(title)<7 or re.fullmatch(r'(?:PDF|Download|ダウンロード|こちら|資料)(?:\s*\d+)?',title,re.I):continue
        if re.search(r'^(draft\b|パブリックコメント|意見募集)',title,re.I):continue
        r=row(title,link,lang,'Guidance / notification',nearby_date(a),ident=lang+':'+keyurl(link),note='PMDA published list: '+base)
        out[r['key']]=r
    return list(out.values())
from email.utils import parsedate_to_datetime
from html import unescape
RSS_FEEDS=[
    ('rss-all-en','https://www.pmda.go.jp/rss_008.xml','en'),
    ('rss-all-ja','https://www.pmda.go.jp/rss_015.xml','ja'),
    ('rss-review-ja','https://www.pmda.go.jp/rss_021.xml','ja'),
    ('rss-science-ja','https://www.pmda.go.jp/rss_024.xml','ja'),
]
RSS_KIND='Regulatory update (RSS)'
INCLUDE_EN=re.compile(r'\b(?:guidelines?|guidance|regulations?|regulatory|notifications?|pharmacopoeia|standards?|questions?\s+(?:and|&)\s+answers?|Q\s*&\s*A|considerations\s+for|clinical\s+trial\s+consultations?|approval\s+procedures?|GMP|GCP|GVP|QMS)\b',re.I)
EXCLUDE_EN=re.compile(r'\b(?:seminars?|workshops?|webinars?|recruitment|vacancies|procurement|tenders?|events?|newsletter|recalls?|minutes|job\s+openings?)\b',re.I)
INCLUDE_JA=re.compile(r'ガイドライン|ガイダンス|通知|事務連絡|薬局方|規格|基準|指針|留意事項|取扱い|取り扱い|承認申請|審査.*(?:手続|要件|基本的考え方)|質疑応答|Q\s*&\s*A|GMP|GCP|GVP|QMS|治験相談|規制',re.I)
EXCLUDE_JA=re.compile(r'セミナー|研修会|講習会|イベント|入札|調達|採用|求人|会議.*議事録|回収情報|リコール|メールマガジン|広報誌')
def rss_day(value):
    s=clean(value)
    if not s:return ''
    d=date(s)
    if d:return d
    try:return dt.datetime.fromisoformat(s.replace('Z','+00:00')).date().isoformat()
    except ValueError:pass
    try:return parsedate_to_datetime(s).date().isoformat()
    except (ValueError,TypeError,OverflowError,AttributeError):raise ValueError('Unrecognized RSS publication date')
def local_text(node,names):
    for name in names:
        children=node.xpath('./*[local-name()=$n]',n=name)
        if children:
            s=clean(' '.join(children[0].itertext()))
            if s:return s
    return ''
def rss_parse(raw,root,lang):
    d=xml(raw)
    if d.getroottree().docinfo.doctype:raise ValueError('Unexpected XML DTD')
    if etree.QName(d).localname not in ('rss','RDF','feed'):raise ValueError('Not an RSS or Atom feed')
    nodes=d.xpath('//*[local-name()="item" or local-name()="entry"]')
    if not nodes:raise ValueError('Feed contains no items; verify live source')
    rows={};errors=[];filtered=0;overlaps=0
    for i,n in enumerate(nodes):
        try:
            title=clean(unescape(local_text(n,('title',))))
            if not title:raise ValueError('Missing RSS title')
            desc=clean(unescape(local_text(n,('description','summary'))))
            include=INCLUDE_EN if lang=='en' else INCLUDE_JA
            exclude=EXCLUDE_EN if lang=='en' else EXCLUDE_JA
            if exclude.search(title) or not include.search(title):
                filtered+=1;continue
            links=n.xpath('./*[local-name()="link"]')
            href=''
            for a in links:
                if a.get('href') and a.get('rel','alternate')=='alternate':href=a.get('href');break
                if clean(a.text):href=clean(a.text);break
            if not href:raise ValueError('Missing RSS item link')
            link=url(root,href)
            if not link or urlsplit(link).hostname not in HOSTS or urlsplit(link).path in ('','/','/english/'):
                raise ValueError('Unapproved or generic RSS item link')
            pub=rss_day(local_text(n,('pubDate','published','date','updated')))
            r=row(title,link,lang,RSS_KIND,pub,ident=lang+':'+keyurl(link),
                  note='PMDA RSS announcement; linked page metadata (not necessarily the underlying document)')
            r['role']='RSS publication/update date'
            if ';' in r['key']:raise ValueError('Unsupported URL identity delimiter')
            prev=rows.get(r['key'])
            if prev:
                overlaps+=1
                if (r['date'],r['title'])>(prev['date'],prev['title']):rows[r['key']]=r
            else:rows[r['key']]=r
        except (ValueError,TypeError,AttributeError) as e:
            errors.append({'item':i,'error':str(e)})
    rep=source_report(root,rows,errors,filtered=filtered)
    rep.update(total_feed_items=len(nodes),duplicate_occurrences=overlaps,language=lang,
               coverage='Recent feed window; not historical catalogue',sha256=hashlib.sha256(raw).hexdigest())
    return list(rows.values()),rep
def collect(f,max_pages):
    r,p=once(f,EGOV,egov);yield 'egov-laws-ja',r,p
    for slug,root,lang in ROOTS:
        r,p=once(f,root,lambda raw,b:pmda(raw,b,lang));yield slug,r,p
    for slug,root,lang in RSS_FEEDS:
        try:
            r,p=rss_parse(f.get(root),root,lang);yield slug,r,p
        except Exception as exc:
            yield slug,[],source_report(root,[],[{'error':str(exc)}])

def extract(max_pages,f,out):
    rows={};reports={}
    for slug,records,report in collect(f,max_pages):
        reports[slug]=report
        overlaps=0
        for r in records:
            old=rows.get(r['key'])
            if old is None:rows[r['key']]=r;continue
            overlaps+=1
            if r['kind']==RSS_KIND:
                # A catalogue document is higher-priority than an announcement that links to it.
                # Same-language RSS overlap is normal; newest date wins deterministically.
                if old['kind']==RSS_KIND and (r['date'],r['title'])>(old['date'],old['title']):
                    rows[r['key']]=r
            elif old['title']!=r['title']:
                report['errors'].append({'error':'Repeated catalogue identity with differing title','url':r['link']})
        report['overlapping_identities']=overlaps
        dump(out/'source-report.json',reports)
    return list(rows.values()),reports

def validate(rows,skip):
    if not rows:raise ValueError('No records; original database unchanged')
    keys=set()
    for r in rows:
        if not r['key'] or ';' in r['key'] or not r['title'] or not allowed(r['link']):raise ValueError('Invalid row')
        if r['date'] and date(r['date'])!=r['date']:raise ValueError('Invalid date')
        if r['language'] not in LANGUAGES:raise ValueError('Unknown language')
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
            if not matches and r['key']==keyurl(r['link']):matches=byurl.get(r['key'],[])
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
            if r.get('note'):abstract+=' '+r['note']+';'
            data=(NAME,designation,r['title'],abstract,r['link'],source)
            if prev is None:
                db.execute('INSERT INTO standards(acronym,designation,title,abstract,link,source) VALUES(?,?,?,?,?,?)',data);changed+=1
            elif re.search(r'Catalogue key: ([^;]+);',prev[4] or '') and tuple(prev[1:])!=data:
                if r['kind']==RSS_KIND:
                    if 'PMDA published list:' in (prev[4] or ''):
                        continue
                    if 'PMDA RSS announcement' in (prev[4] or ''):
                        old_date=re.match(r'^(\d{4}-\d{2}-\d{2})',prev[2] or '')
                        if old_date and (not r['date'] or r['date']<old_date.group(1)):
                            continue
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
    p.add_argument('--max-pages',type=int,default=30,help='Maximum actual linked catalogue pages per source')
    p.add_argument('--replay',type=Path)
    p.add_argument('--expected-source-hash',default='')
    a=p.parse_args()
    if not 1<=a.max_pages<=60:p.error('max-pages must be 1–60')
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
        report['partial']=any(x['errors'] or x['remaining_catalogue_links'] or x.get('scope_limited') for x in sources.values())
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

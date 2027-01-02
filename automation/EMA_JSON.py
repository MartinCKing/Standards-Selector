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
            with self.opener.open(Request(u,headers={'User-Agent':UA,'Accept':'application/json, application/xml, text/xml, text/html, text/csv, */*'}),timeout=120) as r:
                raw=r.read(350_000_001)
                if len(raw)>350_000_000:raise ValueError('Response exceeds 350 MB')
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
def extract(max_pages,f,out):
    rows={};reports={}
    for slug,records,report in collect(f,max_pages):
        reports[slug]=report
        for r in records:
            if r['key'] in rows and rows[r['key']]!=r:
                # Same official document in two lists: retain first and report conflicts.
                if rows[r['key']]['title']!=r['title']:report['errors'].append({'error':'Repeated identity with differing title','url':r['link']})
            else:rows[r['key']]=r
        dump(out/'source-report.json',reports)
    return list(rows.values()),reports
NAME='EMA'
HOSTS={'www.ema.europa.eu','ema.europa.eu'}
LANGUAGES={'en'}
EXISTING_URLS=set()
BASE='https://www.ema.europa.eu'
ROOTS={
 'scientific-guideline-pages':BASE+'/en/documents/report/scientific-guidelines-output-json-report_en.json',
 'english-guidance-documents':BASE+'/en/documents/report/documents-output-json-report_en.json',
 'general-regulatory-guidance':BASE+'/en/documents/report/general-json-report_en.json',
 'ema-news':BASE+'/en/documents/report/news-json-report_en.json',
 'safety-communications-dhpc':BASE+'/en/documents/report/dhpc-output-json-report_en.json',
}
DOC_PATHS={'scientific-guideline','regulatory-procedural-guideline'}
# Additional document categories are included only when their title/type indicates regulatory guidance.
GUIDANCE_WORDS=re.compile(r'\b(?:guidance|guideline[s]?|regulatory|questions\s+(?:and|&)\s+answers|Q&As?|recommendations?|good\s+(?:manufacturing|clinical|laboratory|pharmacovigilance|distribution)\s+practice)\b',re.I)

def report_data(raw):
    packet=json.loads(raw)
    if not isinstance(packet,dict) or not isinstance(packet.get('data'),list):
        raise ValueError('Unexpected JSON structure: expected data array')
    meta=packet.get('meta')
    if not isinstance(meta,dict):raise ValueError('Missing JSON metadata')
    expected=meta.get('total_records')
    if not isinstance(expected,(str,int)) or not str(expected).isdigit() or int(expected)!=len(packet['data']):
        raise ValueError('JSON record count does not match meta.total_records')
    if not packet['data']:raise ValueError('Empty JSON catalogue')
    return packet['data'],meta

def as_date(v):
    v=clean(v)
    if not v or v.casefold() in ('n/a','na','-','not available','null'):return ''
    d=date(v)
    if d:return d
    for fmt in ('%d %B %Y','%d %b %Y','%B %d, %Y','%d.%m.%Y'):
        try:return dt.datetime.strptime(v,fmt).date().isoformat()
        except ValueError:pass
    if re.match(r'^\d{4}-\d{2}-\d{2}T',v):
        try:return dt.datetime.fromisoformat(v.replace('Z','+00:00')).date().isoformat()
        except ValueError:pass
    raise ValueError('Invalid listed date')

def selected_document(item):
    link=item.get('document_url')
    if not isinstance(link,str):raise ValueError('Missing document_url')
    path=urlsplit(link).path.lower()
    match=re.match(r'^/en/documents/([^/]+)/',path)
    if not match:return False
    section=match.group(1)
    if section in DOC_PATHS:return True
    if section not in ('other','regulatory-procedural-guideline','template-form','recommendation','scientific-guideline'):
        return False
    # Exclude individual authorised product material from secondary categories.
    if clean(item.get('medicine_name')) or clean(item.get('ema_product_number')):return False
    return bool(GUIDANCE_WORDS.search(clean(item.get('name'))+' '+clean(item.get('type'))))

# Minimum expected size is a basic schema/completeness guard, not a historical date filter.
MINIMUM={'scientific-guideline-pages':100,'english-guidance-documents':100,
         'general-regulatory-guidance':100,'ema-news':100,'safety-communications-dhpc':50}
REGULATORY_PATHS=('/en/human-regulatory-overview','/en/veterinary-regulatory-overview',
                  '/en/herbal-regulatory-overview','/en/regulatory-and-procedural-guidelines',
                  '/en/inspections','/en/about-us/fees-payable-european-medicines-agency',
                  '/en/about-us/what-we-do/crisis-preparedness-management')
def is_general_regulatory(title,link):
    path=urlsplit(link).path.rstrip('/')
    if any(path==x or path.startswith(x+'/') for x in REGULATORY_PATHS):return True
    if path.startswith(('/en/about-us/','/en/partners-networks/','/en/news-events/','/en/news/')):return False
    return bool(GUIDANCE_WORDS.search(title))
def feed_link(item,key):
    value=item.get(key)
    if not isinstance(value,str) or not value.strip():raise ValueError('Missing '+key)
    link=url(BASE,value)
    if not link or not urlsplit(link).path.startswith('/en/'):raise ValueError('Unexpected official English URL for '+key)
    return link
def parse_ema(raw,slug,minimum=None):
    items,meta=report_data(raw)
    if minimum is None:minimum=MINIMUM[slug]
    if len(items)<minimum:raise ValueError('Unexpectedly small source catalogue')
    errors=[];bad=0;filtered=0;duplicates=0;records={};counts={};existing_outside_scope=0
    for i,item in enumerate(items):
        try:
            if not isinstance(item,dict):raise ValueError('Non-object record')
            scientific=slug=='scientific-guideline-pages'
            if scientific:
                title=clean(item.get('title'));link=url(BASE,item.get('url'))
                kind='Scientific guideline (web page)'
                if not link or not urlsplit(link).path.startswith('/en/scientific-guidelines/'):
                    raise ValueError('Unexpected scientific guideline URL')
            elif slug=='general-regulatory-guidance':
                title=clean(item.get('title'));link=feed_link(item,'general_url')
                if not is_general_regulatory(title,link):
                    if keyurl(link) not in EXISTING_URLS:
                        filtered+=1;continue
                    existing_outside_scope+=1
                kind='Regulatory guidance and information (web page)'
            elif slug=='ema-news':
                title=clean(item.get('title'));link=feed_link(item,'news_url')
                if not urlsplit(link).path.startswith('/en/news/'):raise ValueError('Unexpected news URL')
                kind='EMA press release' if clean(item.get('press_release')).casefold() in ('yes','true','1') else 'EMA news'
            elif slug=='safety-communications-dhpc':
                medicine=clean(item.get('name_of_medicine'));link=feed_link(item,'dhpc_url')
                if not medicine or not urlsplit(link).path.startswith('/en/medicines/dhpc/'):raise ValueError('Unexpected DHPC medicine or URL')
                title=medicine+' — '+(clean(item.get('dhpc_type')) or 'Direct healthcare professional communication')
                kind='Safety communication (DHPC)'
            elif slug=='english-guidance-documents':
                in_scope=selected_document(item)
                title=clean(item.get('name'));link=url(BASE,item.get('document_url'))
                if not in_scope:
                    if not link or keyurl(link) not in EXISTING_URLS:
                        filtered+=1;continue
                    existing_outside_scope+=1
                section=urlsplit(link).path.split('/')[3] if link else ''
                kind=clean(item.get('type')) or section.replace('-',' ').capitalize()
                if not link or not urlsplit(link).path.startswith('/en/documents/'):
                    raise ValueError('Unexpected English document URL')
            else:raise ValueError('Unknown source')
            if len(title)<3:raise ValueError('Missing title')
            first=as_date(item.get('first_published_date'));updated=as_date(item.get('last_updated_date'))
            if first and updated and updated<first:raise ValueError('Updated date precedes first publication')
            # Preserve the date's meaning, not an assumed effective date.
            bits=[]
            for label,key in [('Category','category'),('Categories','categories'),('Topics','topics'),('Reference','reference_number'),('EMA source status','status'),('Consultation date','consultation_date')]:
                if clean(item.get(key)):bits.append(label+': '+clean(item[key]))
            if slug=='ema-news':
                if clean(item.get('press_release')):bits.append('Press release: '+clean(item['press_release']))
                if clean(item.get('related_medicine_referral')):bits.append('Related medicine/referral: '+clean(item['related_medicine_referral']))
            if slug=='safety-communications-dhpc':
                for label,key in [('Procedure number','procedure_number'),('Type','dhpc_type'),('Regulatory outcome','regulatory_outcome'),('Active substances','active_substances')]:
                    if clean(item.get(key)):bits.append(label+': '+clean(item[key]))
                dissemination=as_date(item.get('dissemination_date'))
                if dissemination:bits.append('Dissemination date: '+dissemination)
            if first:bits.append('First published: '+first)
            if updated:bits.append('Last updated: '+updated)
            r=row(title,link,'en',kind,updated or first,note='; '.join(bits))
            # News and safety communications are not regulations or legal guidance.
            if slug=='ema-news':r['status']='EMA news or press release; not a regulatory instrument'
            elif slug=='safety-communications-dhpc':r['status']='Historical or current EMA safety communication; consult source for applicability'
            elif slug=='general-regulatory-guidance':r['status']='EMA regulatory information page; current legal status not independently verified'
            r['role']='Last updated date' if updated else 'First published date' 
            r.update(first_published_date=first,last_updated_date=updated)
            if ';' in r['key']:raise ValueError('Unsupported URL identity delimiter')
            if r['key'] in records:
                if records[r['key']]!=r:raise ValueError('Conflicting metadata for duplicate URL')
                duplicates+=1;continue
            records[r['key']]=r;counts[kind]=counts.get(kind,0)+1
        except (ValueError,TypeError,AttributeError,IndexError) as e:
            bad+=1
            if len(errors)<10:errors.append({'record_index':i,'error':str(e)})
    if not records:raise ValueError('No recognised EMA source records')
    if len(records)<minimum:raise ValueError('Unexpectedly small eligible source catalogue')
    report=source_report(ROOTS[slug],records,errors,filtered=filtered)
    report.update(total_listed=len(items),feed_timestamp=meta.get('timestamp'),invalid_occurrences=bad,duplicate_occurrences=duplicates,document_types=counts,
                  dated_candidates=sum(bool(r['date']) for r in records.values()),
                  undated_candidates=sum(not r['date'] for r in records.values()),
                  first_published_available=sum(bool(r['first_published_date']) for r in records.values()),
                  last_updated_available=sum(bool(r['last_updated_date']) for r in records.values()),
                  latest_first_published=max((r['first_published_date'] for r in records.values()),default=''),
                  latest_last_updated=max((r['last_updated_date'] for r in records.values()),default=''),
                  existing_outside_scope=existing_outside_scope)
    return list(records.values()),report

def collect(f,max_pages):
    for slug,root in ROOTS.items():
        try:
            raw=f.get(root)
            records,rep=parse_ema(raw,slug)
            rep.update(json_bytes=len(raw),sha256=hashlib.sha256(raw).hexdigest())
            yield slug,records,rep
        except Exception as e:
            yield slug,[],source_report(root,[],[{'error':str(e)}])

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
        changed=0;removed=0;warnings=[];legacy_dates_enriched=0
        for r,prev in sorted(planned.values(),key=lambda pair:(pair[0]['date'],pair[0]['title'],pair[0]['key']),reverse=True):
            key=r['key'];designation=(r['date']+' | ' if r['date'] else '')+r['kind']
            abstract=f"Catalogue key: {key}; {NAME} official catalogue; Candidate metadata; Language: {r.get('language','unknown')}; Status: {r['status']};"
            if r['date']:abstract+=f" {r['role']}: {r['date']};"
            if r.get('note'):abstract+=' '+r['note']+';'
            data=(NAME,designation,r['title'],abstract,r['link'],source)
            if prev is None:
                db.execute('INSERT INTO standards(acronym,designation,title,abstract,link,source) VALUES(?,?,?,?,?,?)',data);changed+=1
            elif re.search(r'Catalogue key: ([^;]+);',prev[4] or ''):
                if tuple(prev[1:])!=data:
                    db.execute('UPDATE standards SET acronym=?,designation=?,title=?,abstract=?,link=?,source=? WHERE id=?',(*data,prev[0]));changed+=1
            elif r['date'] and prev[5] and keyurl(prev[5])==keyurl(r['link']):
                # Existing unkeyed rows: an exact official URL permits date-only enrichment.
                # Do not replace the title, link, acronym, ID, source or existing abstract text.
                old_ref=prev[2] or '';old_abstract=prev[4] or ''
                marker=re.search(r'(?m)^EMA JSON dates: [^\n]*$',old_abstract)
                prefix=re.match(r'^(\d{4}-\d{2}-\d{2})(?:\s*\|\s*|$)',old_ref)
                if prefix and not marker:continue  # Respect an existing independently set date.
                if marker and prefix and prefix.group(1)>r['date']:continue  # No accidental date rollback.
                ref=old_ref[prefix.end():] if marker and prefix else old_ref
                new_ref=r['date']+' | '+(ref or r['kind'])
                metadata=('EMA JSON dates: '+r['role']+': '+r['date']+
                          '; First published: '+(r.get('first_published_date') or 'not listed')+
                          '; Last updated: '+(r.get('last_updated_date') or 'not listed')+';')
                if marker:new_abstract=old_abstract[:marker.start()]+metadata+old_abstract[marker.end():]
                else:new_abstract=old_abstract+('\n' if old_abstract and not old_abstract.endswith('\n') else '')+metadata
                if new_ref!=old_ref or new_abstract!=old_abstract:
                    db.execute('UPDATE standards SET designation=?,abstract=? WHERE id=?',(new_ref,new_abstract,prev[0]))
                    changed+=1;legacy_dates_enriched+=1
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
        final_dated=sum(bool(re.match(r'^\d{4}-\d{2}-\d{2}(?:\s*\||$)',r[0] or '')) for r in db.execute('SELECT designation FROM standards WHERE lower(source)=lower(?)',(source,)))
    (out/'search-index.json.gz').write_bytes(gzip.compress(json.dumps(index,ensure_ascii=False,separators=(',',':')).encode(),mtime=0))
    if json.loads(gzip.decompress((out/'search-index.json.gz').read_bytes()))!=index:raise ValueError('Index validation failed')
    if target.stat().st_size>=95_000_000 or (out/'search-index.json.gz').stat().st_size>=95_000_000:raise ValueError('Database exceeds safe GitHub limit')
    return dict(changed=changed,removed=removed,existing=len(old),final_count=final,source_before=before,missing_retained=warnings,matched_candidates=len(planned),held_for_review=len(held),legacy_dates_enriched=legacy_dates_enriched,candidate_with_date=sum(bool(r['date']) for r in rows),candidate_without_date=sum(not r['date'] for r in rows),final_dated_count=final_dated)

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
            with closing(sqlite3.connect(a.db.resolve().as_uri()+'?mode=ro',uri=True)) as current:
                EXISTING_URLS.clear()
                EXISTING_URLS.update(keyurl(r[0]) for r in current.execute("SELECT link FROM standards WHERE lower(source)=lower(?)",('Guidance_'+NAME+'.csv',)) if r[0] and allowed(r[0]))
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

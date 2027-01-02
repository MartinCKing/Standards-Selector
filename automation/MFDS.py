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

NAME='MFDS'
HOSTS={'www.mfds.go.kr','mfds.go.kr','www.law.go.kr','law.go.kr'}
LANGUAGES={'en','ko'}
from MFDS_Download import SOURCES,validated_capture

CAPTURE_ONLY={'en-innovative-devices','ko-draft-notices','ko-law-amendments'}
def keyurl(u):
    p=urlsplit(u)
    q=parse_qs(p.query)
    if p.hostname in ('www.mfds.go.kr','mfds.go.kr') and re.fullmatch(r'/(?:eng/)?brd/m_\d+/view\.do',p.path) and len(q.get('seq',[]))==1 and q['seq'][0].isdigit():
        return 'mfds.go.kr'+p.path+'?seq='+q['seq'][0]
    return (p.hostname or '').removeprefix('www.')+p.path+('?' + p.query if p.query else '')

def parse_board(raw,root,lang,label,slug):
    d=tree(raw);records={};filtered=0;conflicts=[]
    path=urlsplit(root).path.replace('/list.do','/view.do')
    for a in d.xpath('//a[@href]'):
        link=url(root,a.get('href'));title=clean(a.text_content())
        if not link or len(title)<3:continue
        p=urlsplit(link);q=parse_qs(p.query)
        if p.hostname in ('www.mfds.go.kr','mfds.go.kr') and p.path==path and len(q.get('seq',[]))==1 and q['seq'][0].isdigit():
            link='https://www.mfds.go.kr'+path+'?seq='+q['seq'][0]
        elif slug=='ko-laws' and p.hostname in ('www.law.go.kr','law.go.kr') and 'title' in (a.get('class') or '').split():
            pass
        else:continue
        if title in ('View','Details','상세보기','바로가기'):continue
        # Prefer the board row date, never a retrieval date or a date in a title.
        day=''
        for container in a.xpath('ancestor::li[1] | ancestor::tr[1]'):
            dates={date(clean(x.text_content())) for x in container.xpath('.//*[contains(concat(" ",normalize-space(@class)," ")," right_column ") or contains(concat(" ",normalize-space(@class)," ")," date ") or self::td]')}-{''}
            if len(dates)==1:day=dates.pop();break
        if not day:day=nearby_date(a)
        r=row(title,link,lang,label,day,note='MFDS catalogue: '+slug)
        old=records.get(r['key'])
        if old is None or (not old['date'] and day):records[r['key']]=r
        elif old['title']!=title:conflicts.append({'url':link,'error':'Conflicting titles for same official link'})
    return list(records.values()),filtered,conflicts

def extract_snapshots(root,out):
    capture,entries=validated_capture(root)
    files=dict(entries);reports={};allrows={}
    for slug,label,lang,path,board in SOURCES:
        item=capture['sources'].get(slug)
        rooturl='https://www.mfds.go.kr'+path
        if not item:
            reports[slug]=source_report(rooturl,[],[{'error':'Source not captured'}],attempts=0)
            continue
        errors=list(item['errors']);records={};filtered=0
        capture_only=not board or slug in CAPTURE_ONLY
        remaining=max(0,(item['total_catalogue_pages'] or 0)-len(item['files']))
        for entry in item['files']:
            if capture_only:continue
            try:
                rr,f,issues=parse_board(files[entry['file']],rooturl,lang,label,slug)
                errors.extend(issues);filtered+=f
                if not rr and item['total_listed']!=0:raise ValueError('No recognized records in validated listing')
                for r in rr:
                    key=r['key']
                    if key in records and records[key]['title']!=r['title']:errors.append({'url':r['link'],'error':'Conflicting titles across pages'})
                    else:records[key]=r
            except Exception as exc:errors.append({'file':entry['file'],'error':str(exc)})
        if not capture_only and not item['files']:errors.append({'error':'No validated HTML for source'})
        for key,r in records.items():
            if key in allrows and allrows[key]['title']!=r['title']:errors.append({'url':r['link'],'error':'Conflicting titles across sources'})
            elif key not in allrows:allrows[key]=r
        report=source_report(rooturl,records,errors,remaining,len(item['files']),filtered)
        report.update(capture_only=capture_only,dated_records=sum(bool(r['date']) for r in records.values()),scope_limited=not item['complete'])
        reports[slug]=report
    dump(out/'source-report.json',reports)
    return list(allrows.values()),reports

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
    p.add_argument('--html-dir',type=Path,default=Path('references/mfds'))
    p.add_argument('--replay',type=Path)
    p.add_argument('--expected-source-hash',default='')
    a=p.parse_args()
    out=a.output
    if (out/'public.sqlite3').resolve()==a.db.resolve():p.error('Output must not overwrite the input database')
    out.mkdir(parents=True,exist_ok=True);report={'eligible':False,'changed':0,'authority':NAME}
    try:
        if a.replay:
            data=json.loads(a.replay.read_text(encoding='utf-8'))
            if data.get('authority')!=NAME:raise ValueError('Wrong replay authority')
            rows,skip=data['rows'],data['excluded'];sources=data['sources']
        else:
            rows,sources=extract_snapshots(a.html_dir,out)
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

"""Import validated, user-saved public MDA Malaysia document catalogues (no network requests)."""
from __future__ import annotations
import argparse, datetime as dt, gzip, hashlib, json, re, sqlite3, sys
from pathlib import Path
from contextlib import closing
from urllib.parse import urljoin, urlsplit
from bs4 import BeautifulSoup

SOURCE = 'Guidance_MDA.csv'
NAME = 'MDA'
BASE = 'https://portal.mda.gov.my'
SPECS = {
    'guidance': (BASE+'/index.php/doc-list/guidance-document', 35),
    'guidelines': (BASE+'/index.php/doc-list/guideline', 10),
    'circular': (BASE+'/index.php/doc-list/circular-letter', 25),
    'directions': (BASE+'/index.php/ms/senarai-dokumen/general-directions', 1),
}
FIELDS = 'id,acronym,designation,title,abstract,link,source'
LABELS = {'guidance':'Guidance','guidelines':'Guideline','circular':'Circular Letter','directions':'General Direction'}
INACTIVE = re.compile(r'\b(?:has been|is|was|have been)\s+(?:withdrawn|revoked|superseded|cancelled|repealed|obsolete|replaced)\b|\b(?:withdrawn|revoked|superseded|cancelled|repealed|obsolete)\s+(?:and replaced|by|on|with)\b|^\s*(?:withdrawn|revoked|superseded|cancelled|obsolete|draft)(?:\s*[:(\-–]|\s*$)|\b(?:under public consultation|draft guidance document)\b',re.I)
MONTHS = {m.lower():i for i,m in enumerate(['January','February','March','April','May','June','July','August','September','October','November','December'],1)}
MONTHS.update({k[:3]:v for k,v in list(MONTHS.items())})
MONTHS.update({'januari':1,'februari':2,'mac':3,'mei':5,'jun':6,'julai':7,'ogos':8,'oktober':10,'disember':12})

def clean(x):
    return ' '.join(str(x or '').replace('\u00a0',' ').split())

def norm(x):
    return re.sub(r'[^a-z0-9]+','',clean(x).lower())

def jsonwrite(path,data):
    path.write_text(json.dumps(data,ensure_ascii=False,indent=2),encoding='utf-8')

def date_value(raw):
    s=clean(raw)
    if not s or s.lower() in {'n/a','na','-','–','—','not available','not specified','none'}:return '', ''
    # Keep precision. Never turn a month/year into an invented day.
    s=re.sub(r'\b(\d{1,2})(?:st|nd|rd|th)\b',r'\1',s,flags=re.I)
    s=re.sub(r'^rev(?:ision)?\s*\d+\s*:\s*','',s,flags=re.I)
    m=re.fullmatch(r'(\d{4})-(\d{2})-(\d{2})',s)
    if m: return dt.date(*map(int,m.groups())).isoformat(),'day'
    m=re.fullmatch(r'(\d{1,2})[./-](\d{1,2})[./-](\d{4})',s)
    if m:
        d,mo,y=map(int,m.groups());return dt.date(y,mo,d).isoformat(),'day'
    m=re.fullmatch(r'(?:(\d{1,2})\s+)?([A-Za-z]+)\.?\s+(\d{4})',s)
    if m and m[2].lower() in MONTHS:
        mo=MONTHS[m[2].lower()];y=int(m[3])
        return (dt.date(y,mo,int(m[1])).isoformat(),'day') if m[1] else (f'{y:04d}-{mo:02d}','month')
    if re.fullmatch(r'(?:19|20)\d{2}',s):return s,'year'
    # Multiple/annotated dates are reported, not guessed.
    return '', 'unparsed'

def cells(tr):
    return tr.find_all(['th','td'],recursive=False)

def header_map(tr,category):
    h=[norm(c.get_text(' ',strip=True)) for c in cells(tr)]
    def find(*options):
        return next((i for i,v in enumerate(h) if v in options),None)
    if category=='guidance':
        out={'title':find('title','documenttitle'),'code':find('code','documentcode','referenceno'),'edition':find('versionnumber','version','edition'),'date':find('publisheddate','publicationdate','datepublished')}
        return out if all(v is not None for v in out.values()) else None
    if category=='guidelines':
        out={'title':find('title','guideline','guidelinetitle'),'code':find('code','documentcode','referenceno')}
        return out if all(v is not None for v in out.values()) else None
    if category=='circular':
        out={'title':find('title','subject'),'code':find('circularletterno','circularletternumber','circularletter'),'date':find('effectivedate'),'download':find('download','version')}
        return out if all(out[k] is not None for k in ('title','code','date')) else None
    out={'title':find('generaldirections','generaldirection','title'),'code':find('referenceno','referencenumber'),'date':find('effectivedate'),'download':find('version','download')}
    return out if all(out[k] is not None for k in ('title','code','date')) else None

def published_link(category, title_cell, download_cell=None):
    fallback=SPECS[category][0]
    entries=[]
    for cell in [title_cell,download_cell]:
        if cell is None:continue
        for a in cell.find_all('a',href=True):
            href=urljoin(fallback,a['href'].strip());u=urlsplit(href)
            if u.scheme!='https' or u.hostname!='portal.mda.gov.my' or u.username or u.password or u.fragment and not u.path:continue
            if not u.path or href==fallback or '/doclink/' in u.path:continue # signed links may expire
            if re.search(r'\b(?:malay|bahasa melayu|bm)\b',clean(a.get_text(' ',strip=True)),re.I):continue
            score=3 if re.search(r'\b(?:english|eng)\b',clean(a.get_text(' ',strip=True)),re.I) else 2 if cell is title_cell else 1
            entries.append((score,href))
    if not entries:return fallback,'catalogue page (direct stable link not listed)'
    entries.sort(key=lambda x:-x[0])
    return entries[0][1],'official document link'

def code_value(category,raw,title):
    raw=clean(raw)
    if category in ('guidance','guidelines'):
        # Edition numbers and N/A are not document identifiers.
        if re.search(r'\bMDA\s*[/ ]\s*(?:GD|GL)\b',raw,re.I) and re.search(r'\d',raw):return raw
        return ''
    if category=='circular':
        m=re.search(r'\b(\d+)\s*/\s*((?:19|20)\d{2})\b',raw)
        return f'MDA Circular Letter {int(m[1])}/{m[2]}' if m else ''
    m=re.search(r'\b(?:bil\.?|no\.?)\s*(\d+)\s*/\s*((?:19|20)\d{2})\b',title,re.I)
    return f'MDA General Direction {int(m[1])}/{m[2]}' if m else ''

def identity(row):
    if norm(row['code'])=='mdaglno2':return 'code:mdaglno2:title:'+norm(row['title'])
    return 'code:'+norm(row['code']) if row['code'] else 'title:'+norm(row['title'])

def parse_reference(category,path):
    raw=path.read_bytes()
    if len(raw)<200:raise ValueError(f'{category}: empty or invalid HTML')
    soup=BeautifulSoup(raw,'html.parser')
    rows=[];matched_tables=0;unparsed=[];excluded=[]
    if category=='guidance':
        root=soup.select_one('#mdaGdContainer')
        if root is None: raise ValueError('Missing MDA guidance catalogue container')
        sections=root.find_all('details',recursive=False)
        names=[clean(d.find('summary',recursive=False).get_text(' ',strip=True)) for d in sections if d.find('summary',recursive=False)]
        expected=['PRE-MARKET MEDICAL DEVICE REGISTRATION (GENERAL MEDICAL DEVICE)','PRE-MARKET MEDICAL DEVICE REGISTRATION (IN-VITRO DIAGNOSTIC (IVD) MEDICAL DEVICE)','ESTABLISHMENT LICENSE','CONFORMITY ASSESSMENT PROCEDURE AND CONFORMITY ASSESSMENT BODY (CAB)','REFURBISHED MEDICAL DEVICE','ADVERTISEMENT','POST MARKET SURVEILLANCE AND VIGILANCE','MEDICAL DEVICE EXEMPTION','EXPORTATION OF MEDICAL DEVICE','GLOBAL HARMONIZATION REGULATORY DOCUMENTS']
        if sorted(names)!=sorted(expected):raise ValueError('Missing, repeated or changed guidance categories: '+str(names))
        if any(not d.select('table.doc-table tbody tr') for d in sections):raise ValueError('Empty guidance category')
        tables=root.select('table.doc-table')
    else: tables=soup.find_all('table')
    placeholders=0
    for table in tables:
        mapping=None;matched=False
        for tr in table.find_all('tr'):
            if tr.find_parent('table') is not table:continue
            cs=cells(tr)
            if not cs:continue
            header=header_map(tr,category)
            if header is not None:
                mapping=header;matched=True;continue
            if mapping is None:continue
            # A spanning group heading is not a data row. Unknown structured rows fail.
            if len(cs)==1 and int(cs[0].get('colspan','1'))>1:continue
            if len(cs)<=max(v for v in mapping.values() if v is not None):
                if not clean(tr.get_text(' ',strip=True)):continue
                raise ValueError(f'{category}: malformed row after verified header: {clean(tr.get_text(" ",strip=True))[:100]}')
            def value(k):
                idx=mapping.get(k)
                return clean(cs[idx].get_text(' ',strip=True)) if idx is not None else ''
            title=value('title');rawcode=value('code');edition=value('edition');rawdate=value('date')
            if not title:
                if not clean(tr.get_text(' ',strip=True)):continue
                raise ValueError(f'{category}: missing title in catalogue row')
            if title in {'-','–','—'} and rawcode in {'','-','–','—','N/A'} and rawdate in {'','-','–','—','N/A'}:
                placeholders+=1;continue
            # Separate explanatory notes from the title without removing edition text.
            note=''
            parts=re.split(r'\s+Note\s*:\s*',title,maxsplit=1,flags=re.I)
            if len(parts)==2:title,note=parts
            code=code_value(category,rawcode,title)
            date,precision=date_value(rawdate)
            role='publication' if category=='guidance' else 'effective' if category in ('circular','directions') else ''
            if precision=='unparsed':unparsed.append({'category':category,'title':title,'raw_date':rawdate})
            if not edition and re.search(r'\bedition\b',rawcode,re.I):edition=rawcode
            download=cs[mapping['download']] if mapping.get('download') is not None else None
            link,link_kind=published_link(category,cs[mapping['title']],download)
            status_text=' '.join((title,note,edition))
            # When columns separately say Revoked (not in title), include those markers.
            inactive=INACTIVE.search(title) or INACTIVE.search(note) or INACTIVE.search(edition)
            if re.search(r'\((?:withdrawn|revoked|superseded|obsolete|cancelled|draft|not effective)\)',status_text,re.I):inactive=True
            row=dict(category=category,title=title,code=code,edition=edition,date=date,date_precision=precision if date else '',date_role=role,raw_date=rawdate,link=link,link_kind=link_kind,note=note,reference=rawcode)
            if inactive:excluded.append(row)
            else:rows.append(row)
        if matched:matched_tables+=1
    if not matched_tables:raise ValueError(f'{category}: no expected official table headings found')
    total=len(rows)+len(excluded)
    if total<SPECS[category][1]:raise ValueError(f'{category}: only {total} rows, below safety minimum {SPECS[category][1]}; capture the complete official listing')
    if not rows:raise ValueError(f'{category}: no eligible rows')
    if category=='guidance' and sum(bool(r['date']) for r in rows)<10:raise ValueError('Guidance list does not contain enough recognized publication dates')
    return rows,excluded,{'listed':total,'included':len(rows),'excluded':len(excluded),'unparsed_dates':unparsed,'sha256':hashlib.sha256(raw).hexdigest(),'tables':matched_tables,'placeholders':placeholders,'categories':names if category=='guidance' else []}

def merge(rows):
    result={};duplicates=[]
    # Guidance listing takes precedence; the guideline catalogue can complement it.
    for row in rows:
        key=identity(row)
        if key not in result:result[key]=row;continue
        prev=result[key]
        if prev['category']==row['category'] and norm(prev['title'])!=norm(row['title']):
            raise ValueError('Conflicting titles for one document identifier: '+key)
        if prev['date'] and row['date'] and prev['date_role']==row['date_role'] and prev['date']!=row['date']:
            raise ValueError('Conflicting publication/effective dates for one identifier: '+key)
        if prev['category'] not in ('guidance','guidelines') or row['category'] not in ('guidance','guidelines'):
            if norm(prev['title'])!=norm(row['title']):raise ValueError('Conflicting rows for '+key)
        merged=dict(prev)
        if not merged['date'] and row['date']:merged.update(date=row['date'],date_precision=row['date_precision'],date_role=row['date_role'],raw_date=row['raw_date'])
        if merged['link_kind']!='official document link' and row['link_kind']=='official document link':merged.update(link=row['link'],link_kind=row['link_kind'])
        if not merged['edition'] and row['edition']:merged['edition']=row['edition']
        result[key]=merged;duplicates.append({'identity':key,'retained':prev['title'],'duplicate':row['title']})
    return result,duplicates

def formatted(row):
    designation=row['code'] or ((row['date']+' | ') if row['date'] and row['date_role']=='publication' else '')+LABELS[row['category']]
    notes=['MDA Malaysia', 'Catalogue category: '+LABELS[row['category']]]
    if row['edition']:notes.append('Edition: '+row['edition'])
    if row['date']:
        notes.extend([('Publication date: ' if row['date_role']=='publication' else 'Effective date: ')+row['date'],'Date precision: '+row['date_precision']])
    elif row['raw_date']:notes.append('Unparsed source date: '+row['raw_date'])
    if row['note']:notes.append('Publisher note: '+row['note'])
    if row['reference'] and not row['code']:notes.append('Source reference: '+row['reference'])
    notes.append('Link: '+row['link_kind'])
    return (NAME,designation,row['title'],'; '.join(notes)+'.',row['link'],SOURCE)

def existing_key(r):
    designation=r[2];title=r[3]
    code=designation if re.match(r'^MDA\s*[/ ]\s*(?:GD|GL|Circular Letter|General Direction)\b',designation,re.I) and re.search(r'\d',designation) else ''
    if norm(code)=='mdaglno2':return 'code:mdaglno2:title:'+norm(title)
    return 'code:'+norm(code) if code else 'title:'+norm(title)

def source_hash(rows):
    return hashlib.sha256(json.dumps(rows,ensure_ascii=False,separators=(',',':')).encode()).hexdigest()

def prepare(dbpath,out,allrows,excluded):
    target=out/'public.sqlite3';stats={'new':0,'updated':0,'removed':0,'unchanged':0,'missing_retained':0};changes=[];retained=[]
    current,duplicates=merge(allrows)
    inactive={identity(x):x for x in excluded}
    conflicts=set(current)&set(inactive)
    # If the same identifier has an explicitly inactive and a current edition,
    # do not remove the current record; report the edition/status conflict for review.
    for k in conflicts:inactive.pop(k)
    with closing(sqlite3.connect(dbpath.resolve().as_uri()+'?mode=ro',uri=True)) as src, closing(sqlite3.connect(target)) as db:
        if src.execute('PRAGMA quick_check').fetchall()!=[('ok',)]:raise ValueError('Source database failed integrity check')
        src.backup(db)
        old=db.execute(f'SELECT {FIELDS} FROM standards WHERE source=? ORDER BY id',(SOURCE,)).fetchall()
        other=db.execute(f'SELECT {FIELDS} FROM standards WHERE source<>? OR source IS NULL ORDER BY id',(SOURCE,)).fetchall()
        bykey={}
        for r in old:
            k=existing_key(r)
            if k in bykey:raise ValueError('Existing MDA duplicate: '+k)
            bykey[k]=r
        for key,row in current.items():
            data=formatted(row);prev=bykey.get(key)
            if prev is None:
                db.execute('INSERT INTO standards(acronym,designation,title,abstract,link,source) VALUES(?,?,?,?,?,?)',data)
                stats['new']+=1;changes.append({'change':'new','row':data})
            elif tuple(prev[1:])!=data:
                db.execute('UPDATE standards SET acronym=?,designation=?,title=?,abstract=?,link=?,source=? WHERE id=?',(*data,prev[0]))
                stats['updated']+=1;changes.append({'change':'updated','before':prev,'after':data})
            else:stats['unchanged']+=1
        for key,r in bykey.items():
            if key in current:continue
            if key in inactive:
                db.execute('DELETE FROM standards WHERE id=? AND source=?',(r[0],SOURCE))
                stats['removed']+=1;changes.append({'change':'explicitly inactive','row':r,'evidence':inactive[key]})
            else:
                stats['missing_retained']+=1;retained.append({'reason':'Not present in reference; no explicit withdrawal verified','row':r})
        if db.execute(f'SELECT {FIELDS} FROM standards WHERE source<>? OR source IS NULL ORDER BY id',(SOURCE,)).fetchall()!=other:raise ValueError('Unrelated catalogue rows changed')
        new=db.execute(f'SELECT {FIELDS} FROM standards WHERE source=? ORDER BY id',(SOURCE,)).fetchall()
        if len(new)!=len(old)+stats['new']-stats['removed']:raise ValueError('MDA row count mismatch')
        changed=stats['new']+stats['updated']+stats['removed']
        if changed:db.execute("INSERT OR REPLACE INTO metadata(key,value) VALUES('exported_utc',?)",(dt.datetime.now(dt.timezone.utc).isoformat(),))
        db.commit()
        if db.execute('PRAGMA integrity_check').fetchall()!=[('ok',)]:raise ValueError('Output database integrity check failed')
        stamp=db.execute("SELECT value FROM metadata WHERE key='exported_utc'").fetchone()[0]
        index={'format':1,'exported':stamp,'rows':[list(r) for r in db.execute("SELECT id,acronym,designation,title,'',link,source FROM standards ORDER BY id")]}
        (out/'search-index.json.gz').write_bytes(gzip.compress(json.dumps(index,ensure_ascii=False,separators=(',',':')).encode(),mtime=0))
    if json.loads(gzip.decompress((out/'search-index.json.gz').read_bytes()))!=index:raise ValueError('Fast index verification failed')
    for n in ('public.sqlite3','search-index.json.gz'):
        if (out/n).stat().st_size>=95_000_000:raise ValueError('Output approaches GitHub size limit')
    jsonwrite(out/'catalogue-changes.json',changes);jsonwrite(out/'retained-for-review.json',retained);jsonwrite(out/'duplicate-listings.json',duplicates)
    return changed,dict(stats,existing=len(old),found=len(current),final_count=len(new),source_before=source_hash(old),source_after=source_hash(new),status_conflicts=sorted(conflicts))

def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--db',type=Path,default=Path('public.sqlite3'));p.add_argument('--reference-dir',type=Path,default=Path('references/mda'));p.add_argument('--output',type=Path,required=True)
    p.add_argument('--expected-source-hash',default='')
    a=p.parse_args();out=a.output;out.mkdir(parents=True,exist_ok=True)
    report={'eligible':False,'changed':0,'source':SOURCE,'mode':'offline-current-catalogue-reference','catalogues':{}}
    try:
        if a.expected_source_hash:
            with closing(sqlite3.connect(a.db.resolve().as_uri()+'?mode=ro',uri=True)) as db:
                old=db.execute(f'SELECT {FIELDS} FROM standards WHERE source=? ORDER BY id',(SOURCE,)).fetchall()
            if source_hash(old)!=a.expected_source_hash:raise ValueError('MDA rows changed during publication; rerun workflow')
        allrows=[];excluded=[]
        for cat in ('guidance','guidelines'):
            path=a.reference_dir/('guideline.html' if cat=='guidelines' else cat+'.html')
            if not path.is_file():raise ValueError('Missing complete reference: '+str(path))
            rows,skip,info=parse_reference(cat,path);allrows.extend(rows);excluded.extend(skip);report['catalogues'][cat]=info
        jsonwrite(out/'mda-reference-rows.json',allrows);jsonwrite(out/'excluded-status.json',excluded)
        changed,stats=prepare(a.db,out,allrows,excluded)
        report.update(eligible=True,changed=changed,**stats)
    except Exception as e:
        report['error']=str(e)
        for n in ('public.sqlite3','search-index.json.gz'):(out/n).unlink(missing_ok=True)
    jsonwrite(out/'update-report.json',report);print(json.dumps(report,ensure_ascii=False,indent=2))
    return 0 if report['eligible'] else 1
if __name__=='__main__':sys.exit(main())

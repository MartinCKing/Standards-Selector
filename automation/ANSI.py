"""Import the official currently-approved ANS workbook into Standards Selector.
No automated requests to ANSI Webstore. Shop links are exact-designation searches.
"""
import argparse, datetime as dt, gzip, hashlib, io, json, re, sqlite3, time, unicodedata, zipfile
from collections import Counter
from contextlib import closing
from pathlib import Path
from urllib.parse import urlencode, quote, urlsplit
from urllib.request import Request, urlopen
from urllib.error import HTTPError
from openpyxl import load_workbook

NAME = 'ANSI'
SOURCE = 'Standards_ANSI.csv'
CATALOGUE = 'https://www.ansi.org/american-national-standards/info-for-standards-developers/ans-complete-lists'
WORKBOOK = 'https://share.ansi.org/Shared%20Documents/Standards%20Activities/American%20National%20Standards/Approved%20and%20Proposed%20ANS%20Lists/Approved%20ANS%20Data.xlsx'
SHOP = 'https://webstore.ansi.org/search/find'
FIELDS = 'id,acronym,designation,title,abstract,link,source'
MAX_BYTES = 60_000_000
MIN_FULL = 5000
MIN_SELECTED = 100
METADATA_KEY = 'ansi_approved_catalogue_count'
ALIASES = {
    'designation': {'designation','standarddesignation','ansdesignation','approvedansdesignation','standardnumber','stdnumber','standardno','ansnumber','documentnumber','standardid','ansno','standard','ans','standarddesignator','ansdesignator','standarddesignationnumber','ansstandarddesignation'},
    'title': {'title','standardtitle','anstitle','approvedanstitle','documenttitle','standardname','standarddescription','projecttitle','titleofstandard','titleofans','ansstandardtitle'},
    'developer': {'asd','asdacronym','developer','developername','developeracronym','standardsdeveloper','standardsdevelopername','sdo','sdoacronym','organization','organisation','accreditedstandardsdeveloper','sponsoringorganization','asdname','sponsor','asddesignation','ansiaccreditedstandardsdeveloper'},
    'status': {'status','standardstatus','ansstatus','finalactionstatus','actionstatus','approvalstatus','disposition','projectstatus'},
}
LIFE_DEVELOPER = re.compile(r'\b(?:AAMI|AABB|CLSI|PDA|ADA|AAO|AAOS|ASHP|HL7|NCPDP|HIMSS|HIMA|USP|AATB|AORN|AARC)\b|association for the advancement of medical instrumentation|clinical and laboratory standards institute|parenteral drug association|american dental association|health level seven|united states pharmacopeia', re.I)
LIFE_TITLE = re.compile(r'\b(?:medical|medtech|healthtech|healthcare|health care|health informatics|hospital|clinical|patient|pharma\w*|biopharma\w*|biotech\w*|biomed\w*|biologics?|biological evaluation|biocompatib\w*|in vitro|IVD|diagnostic\w*|sterili[sz]\w*|aseptic|cleanrooms?|clean rooms?|surgical|surgery|dental|dentistry|orthop[ae]\w*|implant\w*|prosthe\w*|orthos\w*|orthot\w*|anesthe\w*|anaesthe\w*|ventilator\w*|dialysis|catheter\w*|syringe\w*|infusion|injection|drug\w*|vaccine\w*|blood|transfusion|tissue bank\w*|cell therap\w*|gene therap\w*|cell culture|gene editing|genomic\w*|microbiolog\w*|molecular diagnos\w*|laboratory|lab equipment|pathology|radiotherapy|radiolog\w*|medical imaging|mammograph\w*|ophthalm\w*|hearing aid\w*|respirat\w*|respiratory protection|personal protective equipment|disinfect\w*|antimicrobial\w*|health information|medical software|medical device software|bioprocess\w*|biomanufactur\w*|regenerative medicine|combination products|quality management systems|risk management|usability engineering)\b', re.I)
INACTIVE = re.compile(r'\b(?:withdrawn|superseded|historical|cancelled|canceled|rescinded|proposed|draft|rejected|discontinued)\b', re.I)
ACTIVE = re.compile(r'\b(?:approved|active|current|reaffirmed|reaffirmation|reapproved|adopted)\b', re.I)

def clean(value):
    return ' '.join(str(value if value is not None else '').split())

def head(value):
    return re.sub(r'[^a-z0-9]', '', clean(value).casefold())

def key(designation):
    return re.sub(r'\s+', '', unicodedata.normalize('NFKC', clean(designation)).translate(str.maketrans('‐‑‒–—−','------')).casefold())

def shop_url(designation):
    return SHOP + '?' + urlencode({'cp':1,'st':designation,'v':50,'f1':'Standard'}, quote_via=quote)

def fetch():
    for attempt in range(3):
        try:
            req = Request(WORKBOOK, headers={'User-Agent':'StandardsSelector-CatalogueMonitor/1.0 (public metadata only)', 'Accept':'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet,application/octet-stream'})
            with urlopen(req, timeout=120) as response:
                u = urlsplit(response.geturl())
                if u.scheme != 'https' or u.hostname not in {'share.ansi.org','www.ansi.org','ansi.org'}:
                    raise ValueError('Unexpected workbook redirect: '+u.netloc)
                raw = response.read(MAX_BYTES+1)
                if len(raw)>MAX_BYTES: raise ValueError('Workbook too large')
                return raw
        except HTTPError as exc:
            if exc.code in (401,403,404) or attempt==2: raise
            retry = exc.headers.get('Retry-After','')
            delay = max(10*(attempt+1),min(int(retry),120) if retry.isdigit() else 0)
            print(f'Workbook HTTP {exc.code}; waiting {delay}s',flush=True)
            time.sleep(delay)
        except OSError:
            if attempt==2: raise
            time.sleep(10*(attempt+1))

def find_headers(values):
    normalized=[head(v) for v in values]
    mapping={}
    for field, options in ALIASES.items():
        matches=[i for i,v in enumerate(normalized) if v in options]
        if len(matches)==1: mapping[field]=matches[0]
    return mapping if 'designation' in mapping and 'title' in mapping else None

def read_workbook(raw, audit, old):
    if len(raw)>MAX_BYTES or not zipfile.is_zipfile(io.BytesIO(raw)):
        raise ValueError('Response is not an Excel .xlsx workbook; no database update')
    with zipfile.ZipFile(io.BytesIO(raw)) as z:
        if '[Content_Types].xml' not in z.namelist() or 'xl/workbook.xml' not in z.namelist():
            raise ValueError('Not a valid Excel workbook')
        if sum(i.file_size for i in z.infolist())>500_000_000:
            raise ValueError('Expanded workbook exceeds safe size')
    wb = load_workbook(io.BytesIO(raw),read_only=True,data_only=True,keep_links=False)
    all_rows={}; schemas=[]; duplicate=0; inactive=0; statuses=Counter(); invalid=[]; data_sheets=0
    known={key(r[2]) for r in old}
    def row_values(row,mapping):
        return {f:clean(row[i]) if i<len(row) else '' for f,i in mapping.items()}
    try:
        for ws in wb.worksheets:
            iterator=ws.iter_rows(values_only=True)
            mapping=None; headers_seen=[]
            for lineno,row in enumerate(iterator,1):
                headers_seen.append([clean(v)[:100] for v in row if v is not None][:30])
                mapping=find_headers(row)
                if mapping:break
                if lineno>=50:break
            if not mapping:
                schemas.append({'sheet':ws.title,'header_detected':False,'sample_rows':headers_seen[:15]})
                continue
            if re.search(r'\b(?:proposed|withdrawn|superseded|historical|draft)\b',ws.title,re.I):
                raise ValueError('Unexpected inactive/proposed sheet with catalogue headers: '+ws.title)
            data_sheets+=1
            schema={'sheet':ws.title,'header_row':lineno,'columns':{f:clean(row[i]) for f,i in mapping.items()},'data_rows':0}
            schemas.append(schema)
            for n,row in enumerate(iterator,lineno+1):
                if not any(v is not None and clean(v) for v in row):continue
                if find_headers(row):continue
                r=row_values(row,mapping);d=r.get('designation','');t=r.get('title','');s=r.get('status','')
                if not d and not t:continue
                if not (d and t and re.search(r'\d',d) and len(d)<=300 and len(t)<=3000):
                    invalid.append(f'{ws.title}:{n}');continue
                schema['data_rows']+=1
                if s:
                    statuses[s]+=1
                    if INACTIVE.search(s):inactive+=1;continue
                    if not ACTIVE.search(s):raise ValueError(f'Unrecognized status {s!r} at {ws.title}:{n}')
                k=key(d)
                record=(d,t,r.get('developer',''))
                if k in all_rows:
                    if all_rows[k][:2]!=record[:2]:raise ValueError('Conflicting approved designation: '+d)
                    duplicate+=1;continue
                all_rows[k]=record
    finally:
        wb.close()
        audit.update(workbook_sheets=schemas, source_rows=len(all_rows), skipped_inactive=inactive, duplicate_rows=duplicate, unrecognized_rows=len(invalid), invalid_examples=invalid[:30], status_counts=dict(statuses), source_sha256=hashlib.sha256(raw).hexdigest())
    if not data_sheets:raise ValueError('No recognizable designation/title table. See workbook_sheets in update-report.json')
    if invalid:raise ValueError(f'{len(invalid)} nonempty rows without a valid designation/title; review report')
    if len(all_rows)<MIN_FULL:raise ValueError(f'Only {len(all_rows)} approved standards; expected at least {MIN_FULL} in the national catalogue')
    chosen={}
    for k,(d,t,dev) in all_rows.items():
        if k in known or LIFE_DEVELOPER.search(d+' '+dev) or LIFE_TITLE.search(t):
            chosen[k]=(NAME,d,t,'',shop_url(d),SOURCE)
    if len(chosen)<MIN_SELECTED:raise ValueError(f'Only {len(chosen)} life-science matches; no database update')
    audit['current_found']=len(chosen)
    audit['existing_designations_matched']=len(known.intersection(all_rows))
    audit['scope']='Currently approved American National Standards; life-science title/developer filter; existing exact matches retained'
    return chosen

def payload(db):
    stamp=db.execute("SELECT value FROM metadata WHERE key='exported_utc'").fetchone()[0]
    return {'format':1,'exported':stamp,'rows':[list(r) for r in db.execute("SELECT id,acronym,designation,title,'',link,source FROM standards ORDER BY id")]}

def verify(out):
    for n in ('public.sqlite3','search-index.json.gz'):
        if not (out/n).is_file() or (out/n).stat().st_size>=95_000_000:raise ValueError('Missing/oversized output: '+n)
    with closing(sqlite3.connect((out/'public.sqlite3').resolve().as_uri()+'?mode=ro',uri=True)) as db:
        if db.execute('PRAGMA integrity_check').fetchall()!=[('ok',)]:raise ValueError('SQLite integrity failed')
        expected=payload(db)
        for d,link in db.execute('SELECT designation,link FROM standards WHERE source=?',(SOURCE,)):
            if link!=shop_url(d):raise ValueError('Unexpected shop link for '+d)
    with gzip.open(out/'search-index.json.gz','rt',encoding='utf-8') as f:
        if json.load(f)!=expected:raise ValueError('Fast-load index mismatch')

def prepare(dbpath,out,old,rows,audit):
    if len(rows)<max(MIN_SELECTED,len({key(r[2]) for r in old})*.65):
        raise ValueError('Unexpectedly large reduction in ANSI entries; no database update')
    changes=[];counts=Counter(new=0,updated=0,removed=0,unchanged=0)
    with closing(sqlite3.connect(dbpath.resolve().as_uri()+'?mode=ro',uri=True)) as src,closing(sqlite3.connect(out/'public.sqlite3')) as db:
        if src.execute('PRAGMA integrity_check').fetchall()!=[('ok',)]:raise ValueError('Input integrity failed')
        previous=src.execute('SELECT value FROM metadata WHERE key=?',(METADATA_KEY,)).fetchone()
        if previous and audit['source_rows']<.9*int(previous[0]):
            raise ValueError('Official catalogue count fell more than 10%; no database update')
        src.backup(db)
        other=db.execute('SELECT * FROM standards WHERE source IS NOT ? ORDER BY id',(SOURCE,)).fetchall()
        used=set()
        for r in old:
            k=key(r[2])
            if k not in rows or k in used:
                db.execute('DELETE FROM standards WHERE id=? AND source=?',(r[0],SOURCE))
                counts['removed']+=1
                changes.append({'change':'removed','reason':'duplicate designation' if k in used else 'not present in official approved ANS scope (not necessarily withdrawn)','before':list(r[1:])})
            else:
                used.add(k);row=rows[k]
                if tuple(r[1:])==row:counts['unchanged']+=1
                else:
                    db.execute('UPDATE standards SET acronym=?,designation=?,title=?,abstract=?,link=? WHERE id=? AND source=?',(*row[:5],r[0],SOURCE))
                    counts['updated']+=1;changes.append({'change':'updated','before':list(r[1:]),'after':list(row)})
        for k,row in sorted(rows.items()):
            if k not in used:
                db.execute('INSERT INTO standards(acronym,designation,title,abstract,link,source) VALUES(?,?,?,?,?,?)',row)
                counts['new']+=1;changes.append({'change':'new','after':list(row)})
        if db.execute('SELECT * FROM standards WHERE source IS NOT ? ORDER BY id',(SOURCE,)).fetchall()!=other:raise ValueError('Other catalogues changed')
        found=db.execute('SELECT acronym,designation,title,abstract,link,source FROM standards WHERE source=?',(SOURCE,)).fetchall()
        if len(found)!=len(rows) or {key(r[1]):r for r in found}!=rows:raise ValueError('ANSI reconciliation failed')
        changed=counts['new']+counts['updated']+counts['removed']
        if not previous or int(previous[0])!=audit['source_rows']:
            db.execute('INSERT OR REPLACE INTO metadata(key,value) VALUES(?,?)',(METADATA_KEY,str(audit['source_rows'])))
            changed=max(changed,1)
        if changed:db.execute("INSERT OR REPLACE INTO metadata(key,value) VALUES('exported_utc',?)",(dt.datetime.now(dt.timezone.utc).isoformat(),))
        db.commit()
        (out/'search-index.json.gz').write_bytes(gzip.compress(json.dumps(payload(db),ensure_ascii=False,separators=(',',':')).encode(),mtime=0))
    verify(out)
    (out/'catalogue-changes.json').write_text(json.dumps(changes,ensure_ascii=False,indent=2),encoding='utf-8')
    return changed,dict(counts)

def main():
    p=argparse.ArgumentParser(description='ANSI approved life-sciences catalogue updater')
    p.add_argument('--db',type=Path,default=Path('public.sqlite3'))
    p.add_argument('--output',type=Path,required=True)
    p.add_argument('--input-xlsx',type=Path,help='Optional official workbook for local testing; workflow downloads directly')
    p.add_argument('--verify-only',action='store_true')
    a=p.parse_args()
    if a.verify_only:verify(a.output);return
    out=a.output;out.mkdir(parents=True,exist_ok=True)
    if a.db.resolve()==(out/'public.sqlite3').resolve():raise ValueError('Output must be separate')
    identity=hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
    s={'name':NAME,'source':SOURCE,'catalogue':CATALOGUE,'workbook':WORKBOOK,'existing':0,'found':0}
    report={'eligible':False,'changed':0,'adapter_id':identity,'sources':[s]}
    try:
        with closing(sqlite3.connect(a.db.resolve().as_uri()+'?mode=ro',uri=True)) as db:
            old=db.execute(f'SELECT {FIELDS} FROM standards WHERE source=? ORDER BY id',(SOURCE,)).fetchall()
        if not old:raise ValueError('Existing ANSI source missing')
        s['existing']=len(old)
        print('Reading official approved ANS Excel catalogue...',flush=True)
        if a.input_xlsx:
            if a.input_xlsx.stat().st_size>MAX_BYTES:raise ValueError('Input workbook exceeds size limit')
            raw=a.input_xlsx.read_bytes()
        else:raw=fetch()
        rows=read_workbook(raw,s,old)
        s['found']=len(rows)
        print(f"Approved standards: {s['source_rows']}; selected: {s['found']}",flush=True)
        changed,counts=prepare(a.db,out,old,rows,s)
        s.update(counts,status='validated; official approved ANS life-science scope')
        report.update(eligible=True,changed=changed)
        (out/'approval.json').write_text(json.dumps({'source':SOURCE,'adapter_id':identity},sort_keys=True)+'\n',encoding='utf-8')
    except Exception as e:
        s.update(status='blocked; existing retained',error=str(e))
        for n in ('public.sqlite3','search-index.json.gz','approval.json','catalogue-changes.json'):(out/n).unlink(missing_ok=True)
    (out/'update-report.json').write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding='utf-8')
    print(json.dumps({k:v for k,v in s.items() if not isinstance(v,list)},ensure_ascii=False,indent=2),flush=True)

if __name__=='__main__':main()


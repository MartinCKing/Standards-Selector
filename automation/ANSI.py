"""ANSI Webstore life-sciences metadata updater; approval-gated, source-scoped."""
import argparse, datetime as dt, gzip, hashlib, json, re, sqlite3, time
from contextlib import closing
from pathlib import Path
from urllib.parse import urljoin, urlsplit, urlencode, parse_qs
from urllib.request import Request, urlopen
from urllib.error import HTTPError


NAME='ANSI'
SOURCE='Standards_ANSI_PDF.csv'
CATALOGUE='https://webstore.ansi.org/search/find'
HOST='webstore.ansi.org'
FIELDS='id,acronym,designation,title,abstract,link,source'
# The Webstore is a distributor of over 500,000 standards. Search the
# requested life-sciences scope rather than mirroring its entire shop.
TERMS=('medical devices','medical device','medical equipment','medical imaging',
       'in vitro diagnostic','clinical laboratory','pharmaceutical','biopharmaceutical',
       'biotechnology','healthcare','health care','sterilization',
       'biological evaluation','combination products','medical software',
       'cell therapy','gene therapy','diagnostic imaging')
PAGE_SIZE=50
MAX_PER_TERM=35
MAX_PAGES=220
DELAY=2.0

def clean(s):return ' '.join(s.split())

def key(designation):
    return norm(designation)

def search_url(designation):
    return CATALOGUE+'?'+urlencode({'in':1,'st':designation.strip().rstrip(',')})

PDF_URL='https://share.ansi.org/Shared%20Documents/Standards%20Activities/American%20National%20Standards/Approved%20and%20Proposed%20ANS%20Lists/Approved%20ANS.pdf'
EXCLUDED={'ISO','IEC','AAMI','AAM'}
RELEVANCE=re.compile(r'medical|clinical|health.?care|pharma|biotech|sterili[sz]|biocompatib|biological evaluation|in vitro diagnos|cell therapy|gene therapy|blood bank|transfusion|cleanroom|surgical|implant|prosthe|dental|laboratory|diagnostic|bioprocess|tissue engineer',re.I)
def norm(s):return re.sub(r'[^a-z0-9]','',s.lower())
def load_exclusions():
    data=json.loads(Path(__file__).with_name('ansi-exclusions.json').read_text(encoding='utf-8'))['excluded_standards']
    if not isinstance(data,dict) or not all(isinstance(k,str) and k.strip() and isinstance(v,str) and v.strip() for k,v in data.items()):
        raise ValueError('Invalid exclusion list')
    return {norm(k):v for k,v in data.items()}

DIRECT=re.compile(r'medical (?:device|equipment|imaging|software|electrical)|clinical (?:laborator|diagnos|trial|chemistry|microbiolog)|health.?care|pharma|biotech|biocompatib|biological evaluation|in vitro diagnos|cell (?:and gene )?therapy|gene therapy|blood bank|transfusion|surgical|dental|bioprocess|tissue engineer|sterili[sz]ation of health',re.I)
ROGUE=re.compile(r'nuclear (?:power|material|fuel)|paper pulp|pulp and paper|detection dogs|forensic|fire department|drinking.water treatment|jet fans',re.I)
SUPPORT=re.compile(r'clean.?room|laboratory fume hood|health.?care ventilation',re.I)
def approval_date(block):
    dates=set()
    for raw in re.findall(r'\bFinal Action:\s*([A-Za-z]{3,9} \d{1,2}, \d{4})\s+Approved\b',block,re.I):
        for fmt in ('%b %d, %Y','%B %d, %Y'):
            try: dates.add(dt.datetime.strptime(raw,fmt).date().isoformat());break
            except ValueError: pass
    return next(iter(dates)) if len(dates)==1 else ''


def pdf_records(raw,review=None):
    import fitz
    with fitz.open(stream=raw,filetype='pdf') as doc:
        first=doc[0].get_text()
        m=re.search(r'reported as of\s+\w+,\s+(\w+ \d+, \d{4})',first)
        if not m or 'Approved American National Standards' not in first or len(doc)<100:raise ValueError('Unexpected PDF catalogue')
        date=dt.datetime.strptime(m[1],'%B %d, %Y').date().isoformat()
        records={}; total=0
        for page in doc:
            for left,right in ((0,page.rect.width/2),(page.rect.width/2,page.rect.width)):
                text=page.get_text(clip=fitz.Rect(left,0,right,page.rect.height))
                for block in re.split(r'(?m)^\s*}\s*$',text)[1:]:
                    block=clean(block)
                    m=re.match(r'(ANSI[^,]+),\s*(.+?)(?:\s+PINS:|\s+Public Review:|\s+Final Action:)',block,re.I)
                    if not m or not re.search(r'Final Action:.*?Approved',block,re.I):continue
                    total+=1;d,t=m.groups();t=re.sub(r'\s*\((?:new standard|revision|reaffirm|identical national adoption|national adoption|supplement|withdrawal|addendum|amendment|correction).*','',t,flags=re.I);d=re.sub(r'\s+-','-',d)
                    if re.search(r'\b(?:ISO|IEC|AAMI|AAM)\b',d,re.I):continue
                    pub=re.match(r'ANSI/([A-Za-z0-9]+)',d)
                    pub=pub[1].upper() if pub else 'ANSI'
                    if ROGUE.search(t) or pub in {'TAPPI','ASB','AMCA'} or re.match(r'ANSI/NSF 401\b',d,re.I):
                        continue
                    if DIRECT.search(t) or SUPPORT.search(t) or pub in {'CLSI','AABB'}:
                        records[norm(d)]=(pub,d,t,approval_date(block))
                    elif RELEVANCE.search(t) and review is not None:
                        review[norm(d)]={'publisher':pub,'designation':d,'title':t,'reason':'Contextual relevance requires review'}
        if total<5000 or len(records)<50:raise ValueError(f'Incomplete PDF extraction: {total}, {len(records)}')
        return date,records,total

def download_pdf(audit):
    import subprocess, tempfile
    attempts=[]
    audit['download_attempts']=attempts
    fallback=Path(__file__).resolve().parent/'catalogues'/'Approved ANS.pdf'
    for i in range(3):
        if i:time.sleep((10,30)[i-1])
        with tempfile.TemporaryDirectory() as tmp:
            body=Path(tmp)/'catalogue.pdf'
            headers=Path(tmp)/'headers.txt'
            try:
                r=subprocess.run(['curl','--silent','--show-error','--location',
                    '--max-redirs','5','--proto','=https','--proto-redir','=https',
                    '--connect-timeout','20','--max-time','90','--max-filesize','40000000',
                    '--user-agent','Mozilla/5.0 (compatible; StandardsSelector/1.0)',
                    '--header','Accept: application/pdf, */*;q=0.8',
                    '--dump-header',str(headers),'--output',str(body),
                    '--write-out','%{http_code}',PDF_URL],capture_output=True,text=True,timeout=100)
                h=headers.read_text(errors='replace') if headers.exists() else ''
                entry={'attempt':i+1,'http_status':r.stdout.strip(),'curl_exit':r.returncode,
                       'response_headers':[line for line in h.splitlines() if line.lower().startswith(('http/','server:','content-type:','retry-after:','date:','via:'))],
                       'error':r.stderr.strip()[:500]}
                attempts.append(entry)
                if r.returncode==0 and r.stdout.strip()=='200' and body.exists():
                    raw=body.read_bytes()
                    if raw.startswith(b'%PDF-') and len(raw)<=40_000_000:
                        audit['download_source']='official PDF (curl)'
                        return raw
                    entry['error']='Invalid PDF response'
            except (OSError,subprocess.TimeoutExpired) as e:
                attempts.append({'attempt':i+1,'error':str(e)})
    if fallback.is_file():
        if fallback.stat().st_size>40_000_000:raise ValueError('Fallback PDF too large')
        raw=fallback.read_bytes()
        if not raw.startswith(b'%PDF-'):raise ValueError('Invalid fallback PDF')
        audit.update(download_source='repository fallback',download_warning='Live retrieval failed; catalogue freshness not confirmed')
        return raw
    raise ValueError('Official PDF download failed after three attempts; no repository fallback available')

def extract(audit,old,other,state,force,review):
    raw=download_pdf(audit)
    import fitz
    with fitz.open(stream=raw,filetype='pdf') as doc:
        first=doc[0].get_text()
        m=re.search(r'reported as of\s+\w+,\s+(\w+ \d+, \d{4})',first)
        if not m or 'Approved American National Standards' not in first or len(doc)<100:
            raise ValueError('Unexpected PDF catalogue')
        date=dt.datetime.strptime(m[1],'%B %d, %Y').date().isoformat()
    audit.update(catalogue_date=date,webstore_requests=0)
    if date<state.get('date','') or (not force and date==state.get('date','')):
        audit['skipped']=True
        return {},set(),state
    date,records,total=pdf_records(raw,review)
    audit.update(pdf_records=total,candidates=len(records))
    other_ids={norm(r[0]) for r in other if r[0]}
    current={}
    for ident,(pub,d,t,approved) in records.items():
        if ident in other_ids:continue
        current[ident]=(pub,d,t,('Approval date: '+approved+'; ANSI final action.' if approved else ''),search_url(d),SOURCE)
    from collections import Counter
    audit.update(publishers=dict(Counter(r[0] for r in current.values())),generated_links=len(current),cross_catalogue_matches=len(records)-len(current))
    return current,set(),{'date':date}

def merge(old,current,historical):
    """Unseen does not mean withdrawn. Use explicit status only, dedup exact URL."""
    result={};removed=0;duplicates=0;retained=0
    for r in old:
        k=key(r[2])
        if k in historical:
            removed+=1;continue
        if k in result:duplicates+=1;continue
        if k in current:
            new=current[k]
            result[k]=(new[0],new[1],new[2],r[4],r[5] if str(r[5]).startswith('https://webstore.ansi.org/standards/') else new[4],SOURCE)
        else:
            result[k]=tuple(r[1:]);retained+=1
    for k,r in current.items():
        if k not in result:result[k]=r
    return result,{'permanent_exclusions_removed':removed,'duplicate_legacy_rows':duplicates,'unseen_legacy_retained':retained}

def payload(db):
    stamp=db.execute("SELECT value FROM metadata WHERE key='exported_utc'").fetchone()[0]
    return {'format':1,'exported':stamp,'rows':[list(r) for r in db.execute("SELECT id,acronym,designation,title,'',link,source FROM standards ORDER BY id")]}

def verify(out):
    for n in ('public.sqlite3','search-index.json.gz'):
        if not (out/n).is_file() or (out/n).stat().st_size>=95_000_000:raise ValueError('Output missing or exceeds safe size')
    with closing(sqlite3.connect((out/'public.sqlite3').resolve().as_uri()+'?mode=ro',uri=True)) as db:
        if db.execute('PRAGMA integrity_check').fetchall()!=[('ok',)]:raise ValueError('SQLite integrity failed')
        expected=payload(db)
    with gzip.open(out/'search-index.json.gz','rt',encoding='utf-8') as f:
        if json.load(f)!=expected:raise ValueError('Fast-load index mismatch')

def prepare(dbpath,out,old,rows,historical):
    if not rows:raise ValueError('Empty ANSI reconciliation')
    if len(rows)<len({key(r[2]) for r in old})*.65:raise ValueError('Unexpectedly large catalogue reduction; review required')
    report={'new':0,'updated':0,'removed':0,'unchanged':0};changes=[]
    with closing(sqlite3.connect(dbpath.resolve().as_uri()+'?mode=ro',uri=True)) as src,closing(sqlite3.connect(out/'public.sqlite3')) as db:
        if src.execute('PRAGMA integrity_check').fetchall()!=[('ok',)]:raise ValueError('Input integrity failed')
        src.backup(db)
        other=db.execute('SELECT * FROM standards WHERE source IS NOT ? ORDER BY id',(SOURCE,)).fetchall()
        used=set()
        for r in old:
            k=key(r[2])
            if k not in rows or k in used:
                db.execute('DELETE FROM standards WHERE id=? AND source=?',(r[0],SOURCE))
                report['removed']+=1;changes.append({'change':'removed','reason':historical.get(k,'duplicate designation'),'before':list(r[1:])})
            else:
                used.add(k);row=rows[k]
                if tuple(r[1:])==row:report['unchanged']+=1
                else:
                    db.execute('UPDATE standards SET acronym=?,designation=?,title=?,abstract=?,link=? WHERE id=? AND source=?',(*row[:5],r[0],SOURCE))
                    report['updated']+=1;changes.append({'change':'updated','before':list(r[1:]),'after':list(row)})
        for k,row in rows.items():
            if k in used:continue
            db.execute('INSERT INTO standards(acronym,designation,title,abstract,link,source) VALUES(?,?,?,?,?,?)',row)
            report['new']+=1;changes.append({'change':'new','after':list(row)})
        if db.execute('SELECT * FROM standards WHERE source IS NOT ? ORDER BY id',(SOURCE,)).fetchall()!=other:raise ValueError('Other catalogue changed')
        found=db.execute('SELECT acronym,designation,title,abstract,link,source FROM standards WHERE source=?',(SOURCE,)).fetchall()
        if len(found)!=len(rows) or {key(r[1]):r for r in found}!=rows:raise ValueError('ANSI reconciliation failed')
        changed=sum(report[k] for k in ('new','updated','removed'))
        if changed:db.execute("INSERT OR REPLACE INTO metadata(key,value) VALUES('exported_utc',?)",(dt.datetime.now(dt.timezone.utc).isoformat(),))
        db.commit()
        (out/'search-index.json.gz').write_bytes(gzip.compress(json.dumps(payload(db),ensure_ascii=False,separators=(',',':')).encode(),mtime=0))
    verify(out)
    (out/'catalogue-changes.json').write_text(json.dumps(changes,ensure_ascii=False,indent=2),encoding='utf-8')
    return changed,report

def main():
    p=argparse.ArgumentParser(description='ANSI life-sciences Webstore metadata updater')
    p.add_argument('--db',type=Path,default=Path('public.sqlite3'))
    p.add_argument('--output',type=Path,required=True)
    p.add_argument('--force',action='store_true')
    p.add_argument('--state',type=Path,default=Path('.catalogue-approvals/ansi-state.json'))
    p.add_argument('--verify-only',action='store_true')
    a=p.parse_args()
    if a.verify_only:verify(a.output);return
    out=a.output;out.mkdir(parents=True,exist_ok=True)
    if a.db.resolve()==(out/'public.sqlite3').resolve():raise ValueError('Output must be separate')
    identity=hashlib.sha256(Path(__file__).read_bytes()+Path(__file__).with_name('ansi-exclusions.json').read_bytes()).hexdigest()
    s={'name':NAME,'source':SOURCE,'catalogue':PDF_URL,'existing':0,'found':0}
    report={'eligible':False,'changed':0,'adapter_id':identity,'sources':[s]}
    try:
        with closing(sqlite3.connect(a.db.resolve().as_uri()+'?mode=ro',uri=True)) as db:
            if db.execute("SELECT count(*) FROM standards WHERE source='Standards_ANSI.csv'").fetchone()[0]: raise ValueError('Legacy ANSI source still present; install reset database first')
            old=db.execute(f'SELECT {FIELDS} FROM standards WHERE source=? ORDER BY id',(SOURCE,)).fetchall()
            other=db.execute('SELECT designation,link FROM standards WHERE source IS NOT ?',(SOURCE,)).fetchall()
        
        s['existing']=len(old)
        state=json.loads(a.state.read_text()) if a.state.exists() else {}
        exclusions=load_exclusions()
        review={}
        current,_,newstate=extract(s,old,other,state,a.force or state.get('policy')!=identity,review)
        current={k:v for k,v in current.items() if k not in exclusions}
        historical={k:'Permanent relevance exclusion: '+v for k,v in exclusions.items()}
        s['excluded_existing']=sum(key(r[2]) in exclusions for r in old)
        s['review_candidates']=len(set(review)-set(exclusions))
        (out/'review-candidates.json').write_text(json.dumps([v for k,v in review.items() if k not in exclusions],ensure_ascii=False,indent=2))
        rows,stats=merge(old,current,historical);s.update(stats,found=len(rows))
        if s.get('skipped') and not s['excluded_existing']:
            import shutil
            shutil.copy2(a.db,out/'public.sqlite3')
            with closing(sqlite3.connect(a.db)) as db:
                (out/'search-index.json.gz').write_bytes(gzip.compress(json.dumps(payload(db),ensure_ascii=False,separators=(',',':')).encode(),mtime=0))
            changed,counts=0,{}
        else:changed,counts=prepare(a.db,out,old,rows,historical)
        if not s.get('skipped'):newstate['policy']=identity
        s.update(counts,status='no update required' if s.get('skipped') and not changed else 'validated; incremental scope')
        report.update(eligible=True,changed=changed or int(newstate!=state))
        (out/'ansi-state.json').write_text(json.dumps(newstate,sort_keys=True))
        (out/'approval.json').write_text(json.dumps({'source':SOURCE,'adapter_id':identity},sort_keys=True)+'\n',encoding='utf-8')
    except Exception as e:
        s.update(status='blocked; existing retained',error=str(e))
        for n in ('public.sqlite3','search-index.json.gz','approval.json','catalogue-changes.json'):(out/n).unlink(missing_ok=True)
    (out/'update-report.json').write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding='utf-8')
    print(json.dumps({k:v for k,v in s.items() if not isinstance(v,list)},ensure_ascii=False,indent=2),flush=True)

if __name__=='__main__':main()


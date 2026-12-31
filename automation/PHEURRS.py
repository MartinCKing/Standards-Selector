"""Ph. Eur. Reference Standards: official bulk metadata, not monograph full text."""
from pathlib import Path
from contextlib import closing
from urllib.request import Request,build_opener,HTTPRedirectHandler
from urllib.error import HTTPError
from urllib.robotparser import RobotFileParser
from zoneinfo import ZoneInfo
import argparse, datetime as dt, gzip, hashlib, io, json, re, sqlite3, time
from lxml import etree
NAME='PHEURRS'; SOURCE='Standards_PHEURRS.csv'
CATALOGUE='https://crs.edqm.eu/'
XML_URL=CATALOGUE+'db/4DCGI/web_catalog_XML.xml'
PDF_URL=CATALOGUE+'db/4DCGI/web_catalog_CRS'
LINK=CATALOGUE+'db/4DCGI/View='
AGENT='StandardsSelectorCatalogue/1.0 (+https://github.com/MartinCKing/Standards-Selector)'
FIELDS='id,acronym,designation,title,abstract,link,source'
CODE=re.compile(r'[A-Z][0-9]{7}')
MIN_ROWS=2000
def clean(s):return ' '.join((s or '').replace('\x02','-').split())
def dump(p,v):p.write_text(json.dumps(v,ensure_ascii=False,indent=2),encoding='utf-8')
def today():return dt.datetime.now(ZoneInfo('Europe/Zurich')).date()
def parse_date(s):
    s=clean(s)
    for f in ('%Y/%m/%d','%Y-%m-%d','%d/%m/%Y','%d-%m-%Y','%d %B %Y'):
        try:return dt.datetime.strptime(s,f).date()
        except ValueError:pass
    raise ValueError('Unrecognized effective date: '+s)
def fresh(date):
    if not -1<=(today()-date).days<=14:raise ValueError('Catalogue date not current: '+date.isoformat())
def raw_record(code,title,batch,monographs,info,flag=''):
    code=clean(code).upper(); title=clean(title);batch=clean(batch); monographs=re.sub(r'\s+','',monographs or '')
    if not CODE.fullmatch(code) or len(title)<2 or not batch:raise ValueError('Invalid reference standard code, name or batch: '+code)
    if monographs and not re.fullmatch(r'[0-9A-Za-z.,;/()\-]+',monographs):raise ValueError('Unexpected monograph field: '+code)
    return dict(code=code,title=title,batch=batch,monographs=monographs,info=clean(info),flag=clean(flag))

def lifecycle(x,date):
    n=x['info'].casefold();flag=x['flag'].casefold()
    if re.search(r'no longer be considered as official|non-regulatory purposes|no longer (?:been )?available for sale|no longer official|withdrawn from sale',n) or flag in ('withdrawn','obsolete','suppressed','deleted','inactive'):
        return 'exclude','No longer official or withdrawn'
    # Only whole-record withdrawal language, not ordinary batch expiry or shipment notes.
    if re.search(r'\b(?:reference standard|reference|product)\b.{0,100}\b(?:withdrawn|removed|suppressed|replaced)\b',n):
        m=re.search(r'\b(?:withdrawn|removed|suppressed|replaced)\b.{0,180}?\b(?:on|from|as of|effective)\s+(\d{1,2}/\d{1,2}/\d{4}|\d{4}-\d{2}-\d{2})\b',n)
        if m:
            when=parse_date(m[1])
            if when>date:return 'include','Announced withdrawal/replacement '+when.isoformat()
            return 'exclude','Withdrawal/replacement effective '+when.isoformat()
        return 'exclude','Withdrawal/replacement mentioned; status requires review'
    return 'include',''
def validated(raw,date,min_rows=MIN_ROWS):
    fresh(date)
    if len(raw)<min_rows:raise ValueError(f'Catalogue suspiciously small: {len(raw)} records')
    seen=set();items=[];excluded=[]
    for x in raw:
        if x['code'] in seen:raise ValueError('Duplicate order code: '+x['code'])
        seen.add(x['code']);action,status=lifecycle(x,date)
        r={k:x[k] for k in ('code','title','batch','monographs')};r['status']=status
        if action=='exclude':excluded.append(r)
        else:items.append(r)
    if len(items)<len(raw)*0.8:raise ValueError('Too many records excluded; investigation required')
    return items,excluded
def norm(s):return re.sub(r'[^a-z0-9]','',str(s).lower())
ALIASES={
 'code':{'ordercode','cataloguecode','catalogcode','referencecode','code','rscode'},
 'title':{'referencestandard','referencestandardname','name','title','designation','description','rsname'},
 'batch':{'batch','batchno','batchnumber','currentbatch','currentbatchnumber','batchn'},
 'monographs':{'monograph','monographs','monographnumber','monographnumbers','usedinmonographs','monographno'},
 'info':{'information','additionalinformation','remarks','comment','comments','note','notes'},
 'flag':{'status','flag','new','withdrawnstatus'}}
def xml_records(data):
    parser=etree.XMLParser(resolve_entities=False,no_network=True,load_dtd=False,recover=False)
    root=etree.fromstring(data,parser)
    if root.getroottree().docinfo.doctype:raise ValueError('Unexpected XML document type')
    if norm(etree.QName(root).localname) in ('html','error'):raise ValueError('Not an XML catalogue')
    dates=set();rows=[]
    for el in root.iter():
        if not isinstance(el.tag,str):continue
        fields={norm(etree.QName(k).localname):clean(v) for k,v in el.attrib.items()}
        for child in el:
            if not isinstance(child.tag,str) or len(child):continue
            key=norm(etree.QName(child).localname)
            value=clean(' '.join(child.itertext()))
            if key in fields and fields[key]!=value:
                if key in ALIASES['monographs']:value=fields[key]+','+value
                else:raise ValueError('Repeated XML field: '+key)
            fields[key]=value
        if el is root:
            for k,v in fields.items():
                if k in {'date','effectivedate','effectivefrom','cataloguedate','publicationdate','exportdate','generationdate'}:
                    try:dates.add(parse_date(v))
                    except ValueError:pass
        for k,v in el.attrib.items():
            if norm(k) in {'cataloguedate','effectivedate','effectivefrom','exportdate'}:
                dates.add(parse_date(v))
        if norm(etree.QName(el).localname) in {'cataloguedate','effectivedate','effectivefrom','publicationdate','exportdate'} and not len(el):
            dates.add(parse_date(el.text))
        def field(name):
            hits=[fields[k] for k in ALIASES[name] if k in fields]
            if len(set(hits))>1:raise ValueError('Ambiguous XML field: '+name)
            return hits[0] if hits else None
        code=field('code')
        if code is None or not CODE.fullmatch(code.upper()):continue
        parts=[field(k) for k in ('title','batch','monographs','info')]
        if any(v is None for v in parts):raise ValueError('XML records lack verified name, batch, monograph or lifecycle note fields')
        rows.append(raw_record(code,*parts,field('flag') or ''))
    if len(dates)!=1:raise ValueError('XML lacks a unique catalogue effective date')
    return rows,dates.pop()

def pdf_records(data,min_pages=80):
    import fitz
    if not data.startswith(b'%PDF-') or b'%%EOF' not in data[-4096:]:raise ValueError('Invalid or truncated PDF')
    rows=[];dates=set()
    with fitz.open(stream=data,filetype='pdf') as doc:
        if doc.is_encrypted or doc.page_count<min_pages:raise ValueError('Unexpected PDF page count or encryption')
        for i,page in enumerate(doc,1):
            text=page.get_text()
            if 'List of European Pharmacopoeia Reference Standards' not in clean(text):raise ValueError(f'Catalogue title missing on PDF page {i}')
            date=re.search(r'Effective\s+from\s+(\d{4}/\d{2}/\d{2})',text)
            if not date:raise ValueError(f'Date missing on PDF page {i}')
            dates.add(parse_date(date[1]))
            tables=page.find_tables(strategy='lines').tables
            matching=[]
            for table in tables:
                extracted=table.extract()
                if not extracted:continue
                header=[norm(v or '') for v in extracted[0]]
                if len(header)==11 and header[1]=='ordercode' and header[2]=='referencestandard' and header[6]=='information' and header[7]=='monograph':
                    matching.append((table,extracted))
            if len(matching)!=1:raise ValueError(f'Unexpected catalogue table on PDF page {i}')
            table,extracted=matching[0];page_rows=[]
            for line in extracted[1:]:
                if len(line)!=11:raise ValueError(f'Invalid row width on PDF page {i}')
                flag,code,title,batch,_,_,info,monographs,*_=line
                page_rows.append(raw_record(code,title,batch,monographs,info,flag))
            # Independently check the order-code column words so a silently lost row cannot publish.
            box=table.rows[0].cells[1]
            if not box:raise ValueError('Order code column missing')
            x0,_,x1,_=box
            y0=table.rows[0].bbox[3];y1=table.bbox[3]
            words=page.get_text('words',clip=fitz.Rect(x0,y0,x1,y1))
            independent=[w[4] for w in words if CODE.fullmatch(w[4])]
            if sorted(independent)!=sorted(r['code'] for r in page_rows):raise ValueError(f'Order-code coverage mismatch on PDF page {i}')
            if not page_rows:raise ValueError(f'Empty PDF page {i}')
            rows.extend(page_rows)
            print(f'CRS PDF page {i}/{doc.page_count}: {len(rows)} order codes',flush=True)
    if len(dates)!=1:raise ValueError('PDF pages disagree on effective date')
    return rows,dates.pop()

class AccessRefused(RuntimeError):pass
class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self,*args,**kwargs):raise AccessRefused('Unexpected redirect; no request made to redirected URL')
def fetch(url):
    with build_opener(NoRedirect()).open(Request(url,headers={'User-Agent':AGENT}),timeout=90) as response:
        data=response.read(50_000_001)
        if len(data)>50_000_000:raise AccessRefused('Oversized response')
        head=data[:5000].lower()
        if (b'<html' in head or b'<!doctype html' in head) and any(x in head for x in (b'access denied',b'forbidden',b'rate limit',b'captcha',b'authorization required',b'login required')):
            raise AccessRefused('Access restriction in response; stopping')
        return data
def extract(out,input_path=None):
    if input_path:
        data=input_path.read_bytes()
        raw,date=pdf_records(data) if data.startswith(b'%PDF-') else xml_records(data)
        items,excluded=validated(raw,date);method='manual official export'
    else:
        rp=RobotFileParser()
        try:rp.parse(fetch(CATALOGUE+'robots.txt').decode('utf-8').splitlines())
        except HTTPError as e:
            if e.code!=404:raise
            rp.parse(['User-agent: *','Disallow:'])
        if not rp.can_fetch(AGENT,XML_URL):raise ValueError('EDQM robots rules disallow XML request; no fallback to bypass restriction')
        rate=rp.request_rate(AGENT);delay=max(3,rp.crawl_delay(AGENT) or 0,rate.seconds/rate.requests if rate and rate.requests else 0)
        time.sleep(delay)
        try:
            data=fetch(XML_URL)
            raw,date=xml_records(data); items,excluded=validated(raw,date);method='official XML export'
        except HTTPError as e:
            if e.code not in (404,410):raise # access refusal or rate limit stops, not bypassed
            dump(out/'xml-diagnostic.json',{'error':str(e)})
            method=None
        except (ValueError,etree.XMLSyntaxError) as e:
            dump(out/'xml-diagnostic.json',{'error':str(e),'note':'XML schema unverified; testing official PDF export'})
            method=None
        if method is None:
            if not rp.can_fetch(AGENT,PDF_URL):raise ValueError('EDQM robots rules disallow PDF catalogue request')
            time.sleep(delay)
            data=fetch(PDF_URL);raw,date=pdf_records(data);items,excluded=validated(raw,date);method='official PDF export'
    dump(out/'crs-snapshot.json',items);dump(out/'excluded-reference-standards.json',excluded)
    report={'method':method,'effective_date':date.isoformat(),'raw_count':len(raw),'included':len(items),'excluded':len(excluded),'sha256':hashlib.sha256(data).hexdigest()}
    dump(out/'catalogue-report.json',report)
    return items,report

def formatted(x):
    code=x['code'];title=clean(x['title'])
    if not CODE.fullmatch(code) or not title or not x['batch']:raise ValueError('Invalid validated record')
    abstract='EDQM Ph. Eur. reference standard. Current catalogue batch: '+x['batch']+'.'
    if x['monographs']:abstract+=' Pharmacopoeia text number(s): '+x['monographs']+'.'
    if x['status']:abstract+=' '+x['status']+'.'
    abstract+=' Verify batch validity and applicability on the official detail page.'
    return NAME,code,title,abstract,LINK+code,SOURCE
def prepare(dbpath,out,items):
    if len(items)<MIN_ROWS:raise ValueError('Incomplete validated snapshot')
    out.mkdir(parents=True,exist_ok=True)
    new={x['code']:formatted(x) for x in items}
    if len(new)!=len(items):raise ValueError('Duplicate code')
    stats={'new':0,'updated':0,'removed':0,'unchanged':0};changes=[]
    with closing(sqlite3.connect(dbpath.resolve().as_uri()+'?mode=ro',uri=True)) as src,closing(sqlite3.connect(out/'public.sqlite3')) as db:
        if src.execute('PRAGMA integrity_check').fetchall()!=[('ok',)]:raise ValueError('Input integrity failed')
        src.backup(db);old=db.execute(f'SELECT {FIELDS} FROM standards WHERE source=? ORDER BY id',(SOURCE,)).fetchall()
        other=db.execute(f'SELECT {FIELDS} FROM standards WHERE source<>? ORDER BY id',(SOURCE,)).fetchall()
        if old and (len(new)<0.9*len(old) or sum(r[2] not in new for r in old)>max(20,.1*len(old))):raise ValueError('Unusually large reduction; publication blocked for review')
        used=set()
        for prev in old:
            code=prev[2]
            if code in used:raise ValueError('Duplicate existing reference standard code')
            used.add(code);row=new.get(code)
            if row is None:
                db.execute('DELETE FROM standards WHERE id=? AND source=?',(prev[0],SOURCE));stats['removed']+=1;changes.append(dict(change='removed',before=list(prev[1:])))
            elif tuple(prev[1:])!=row:
                db.execute('UPDATE standards SET acronym=?,designation=?,title=?,abstract=?,link=?,source=? WHERE id=?',(*row,prev[0]));stats['updated']+=1;changes.append(dict(change='updated',after=list(row)))
            else:stats['unchanged']+=1
        for code,row in new.items():
            if code not in used:
                db.execute('INSERT INTO standards(acronym,designation,title,abstract,link,source) VALUES(?,?,?,?,?,?)',row);stats['new']+=1;changes.append(dict(change='new',after=list(row)))
        actual=db.execute('SELECT acronym,designation,title,abstract,link,source FROM standards WHERE source=?',(SOURCE,)).fetchall()
        if len(actual)!=len(new) or {r[1]:r for r in actual}!=new:raise ValueError('Source reconciliation mismatch')
        if db.execute(f'SELECT {FIELDS} FROM standards WHERE source<>? ORDER BY id',(SOURCE,)).fetchall()!=other:raise ValueError('Other catalogues changed')
        stats['final_count']=len(actual);changed=stats['new']+stats['updated']+stats['removed']
        if changed:db.execute("INSERT OR REPLACE INTO metadata(key,value) VALUES('exported_utc',?)",(dt.datetime.now(dt.timezone.utc).isoformat(),))
        db.commit();(out/'search-index.json.gz').write_bytes(gzip.compress(json.dumps(payload(db),ensure_ascii=False,separators=(',',':')).encode(),mtime=0))
    verify(out);dump(out/'catalogue-changes.json',changes)
    return changed,stats

def payload(db):
    stamp=db.execute("SELECT value FROM metadata WHERE key='exported_utc'").fetchone()[0]
    return {'format':1,'exported':stamp,'rows':[list(r) for r in db.execute("SELECT id,acronym,designation,title,'',link,source FROM standards ORDER BY id")]}
def verify(out):
    for name in ('public.sqlite3','search-index.json.gz'):
        if (out/name).stat().st_size>=95_000_000:raise ValueError('File approaching GitHub size limit')
    with closing(sqlite3.connect((out/'public.sqlite3').resolve().as_uri()+'?mode=ro',uri=True)) as db:
        if db.execute('PRAGMA integrity_check').fetchall()!=[('ok',)]:raise ValueError('SQLite integrity failed')
        actual=payload(db)
    with gzip.open(out/'search-index.json.gz','rt',encoding='utf-8') as f:
        if json.load(f)!=actual:raise ValueError('Fast-load index mismatch')
def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--db',type=Path,default=Path('public.sqlite3'));p.add_argument('--output',type=Path,required=True);p.add_argument('--verify-only',action='store_true')
    p.add_argument('--input',type=Path,help='Manually downloaded official XML/PDF export');a=p.parse_args();out=a.output;out.mkdir(parents=True,exist_ok=True)
    if a.verify_only:verify(out);return
    adapter=hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
    result={'name':NAME,'source':SOURCE,'catalogue':CATALOGUE,'mode':'official-edqm-reference-standards-bulk-export','existing':0,'found':0}
    report={'eligible':False,'changed':0,'adapter_id':adapter,'sources':[result]}
    try:
        with closing(sqlite3.connect(a.db.resolve().as_uri()+'?mode=ro',uri=True)) as db:result['existing']=db.execute('SELECT count(*) FROM standards WHERE source=?',(SOURCE,)).fetchone()[0]
        items,reports=extract(out,a.input);result.update(found=len(items),catalogue_report=reports)
        changed,stats=prepare(a.db,out,items);result.update(stats,status='validated')
        report.update(eligible=True,changed=changed);dump(out/'approval.json',{'source':SOURCE,'adapter_id':adapter})
    except Exception as exc:
        result.update(status='blocked; existing retained',error=str(exc))
        for n in ('public.sqlite3','search-index.json.gz','approval.json'):(out/n).unlink(missing_ok=True)
    dump(out/'update-report.json',report);print(json.dumps(report,ensure_ascii=False,indent=2),flush=True)
if __name__=='__main__':main()


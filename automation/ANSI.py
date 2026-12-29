"""ANSI Webstore life-sciences metadata updater; approval-gated, source-scoped."""
import argparse, datetime as dt, gzip, hashlib, json, re, sqlite3, time
from contextlib import closing
from pathlib import Path
from urllib.parse import urljoin, urlsplit, urlencode, parse_qs
from urllib.request import Request, urlopen
from urllib.error import HTTPError
from lxml import html

NAME='ANSI'
SOURCE='Standards_ANSI.csv'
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

def product_url(url):
    u=urlsplit(urljoin(CATALOGUE,url))
    if u.scheme!='https' or u.hostname!=HOST or not re.fullmatch(r'/standards/[^/?#]+/(?:[^/?#]+/)*[^/?#]+/?',u.path,re.I):
        raise ValueError('Not an individual ANSI Webstore product URL: '+str(url))
    return 'https://'+HOST+u.path.rstrip('/')

def key(url):return product_url(url).lower()

def search_url(term):
    return CATALOGUE+'?'+urlencode([('st',term),('v',PAGE_SIZE),('cp',1),('f1','Standard'),('f2',2),('f2',4)])

def checked_query(url,term):
    p=urlsplit(url);q=parse_qs(p.query)
    if p.scheme!='https' or p.hostname!=HOST or p.path.lower()!='/search/find': raise ValueError('Unexpected search URL')
    statuses={v for item in q.get('f2',[]) for v in item.split(',')}
    types={v for item in q.get('f1',[]) for v in item.split(',')}
    if statuses!={'2','4'} or types!={'Standard'} or q.get('st')!=[term] or q.get('v')!=[str(PAGE_SIZE)]:
        raise ValueError('Search changed scope or filters')
    return int(q.get('cp',['1'])[0])

def fetch(url):
    for attempt in range(3):
        try:
            req=Request(url,headers={'User-Agent':'StandardsSelector-CatalogueMonitor/1.0 (public metadata only)','Accept':'text/html,application/xhtml+xml'})
            with urlopen(req,timeout=40) as response:
                if urlsplit(response.geturl()).hostname!=HOST: raise ValueError('Unexpected redirect')
                if 'html' not in response.headers.get('Content-Type','').lower():raise ValueError('Expected HTML')
                raw=response.read(15_000_001)
                if len(raw)>15_000_000:raise ValueError('Oversize HTML')
                return html.fromstring(raw),response.geturl()
        except HTTPError as e:
            if e.code in (401,403,404) or attempt==2:raise
            delay=15*(attempt+1) if e.code==429 else 5*(attempt+1)
            retry=e.headers.get('Retry-After','')
            if retry.isdigit():delay=max(delay,min(120,int(retry)))
            print(f'HTTP {e.code}; pausing {delay}s',flush=True);time.sleep(delay)
        except OSError:
            if attempt==2:raise
            time.sleep(5*(attempt+1))

def parse_page(tree,base,term):
    page=checked_query(base,term)
    types={x.get('value') for x in tree.xpath('//input[@name="f1" and @checked]')}
    status={x.get('value') for x in tree.xpath('//input[@name="f2" and @checked]')}
    if types!={'Standard'} or status!={'2','4'}:raise ValueError('Search filters were not applied')
    counts=[]
    for h in tree.xpath('//h5'):
        txt=clean(' '.join(h.itertext()))
        m=re.fullmatch(r'([\d,]+) items?',txt,re.I)
        if m:counts.append(int(m.group(1).replace(',','')))
    if not counts or len(set(counts))!=1:raise ValueError('Result count unavailable')
    total=counts[0]
    records=[]
    for card in tree.xpath('//article[contains(concat(" ",normalize-space(@class)," ")," search-result-info ")]'):
        stats=[clean(h.text_content()).lower() for h in card.xpath('./h5')]
        if len(stats)!=1 or stats[0] not in ('most recent','historical','withdrawn','superseded'):
            raise ValueError('Unrecognized card status')
        d=card.xpath('.//div[contains(concat(" ",normalize-space(@class)," ")," result-title-row ")]//a[@href]')
        t=card.xpath('.//h2/a[@href]')
        if len(d)!=1 or len(t)!=1:raise ValueError('Missing designation or title')
        designation=clean(d[0].text_content());title=clean(t[0].text_content())
        link=product_url(d[0].get('href'))
        if key(t[0].get('href'))!=key(link) or not designation or not title:raise ValueError('Product card identity mismatch')
        meta=d[0].get('data-product')
        if meta:
            product=json.loads(meta)
            if product.get('Category')!='Standard':raise ValueError('Non-standard item in filtered results')
        records.append((link,stats[0],designation,title))
    expected=max(0,min(PAGE_SIZE,total-(page-1)*PAGE_SIZE))
    if len(records)!=expected:raise ValueError(f'Page {page}: {len(records)} cards, expected {expected}')
    if len({key(r[0]) for r in records})!=len(records):raise ValueError('Duplicate product cards on a page')
    links={urljoin(base,x.get('href')) for x in tree.xpath('//nav[@aria-label="Page Navigation"]//a[@aria-label="Next" and @href]')}
    if len(links)>1:raise ValueError('Conflicting next-page links')
    next_url=next(iter(links),None)
    if next_url and checked_query(next_url,term)!=page+1:raise ValueError('Unexpected next page')
    if bool(next_url)!=(page*PAGE_SIZE<total):raise ValueError('Pagination does not match result count')
    return total,records,next_url

PDF_URL='https://share.ansi.org/Shared%20Documents/Standards%20Activities/American%20National%20Standards/Approved%20and%20Proposed%20ANS%20Lists/Approved%20ANS.pdf'
EXCLUDED={'ISO','IEC','AAMI','AAM'}
RELEVANCE=re.compile(r'medical|clinical|health.?care|pharma|biotech|sterili[sz]|biocompatib|biological evaluation|in vitro diagnos|cell therapy|gene therapy|blood bank|transfusion|cleanroom|surgical|implant|prosthe|dental|laboratory|diagnostic|bioprocess|tissue engineer',re.I)
def norm(s):return re.sub(r'[^a-z0-9]','',s.lower())
def pdf_records(raw):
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
                    if RELEVANCE.search(t) or pub in {'CLSI','AABB'}:records[norm(d)]=(pub,d,t)
        if total<5000 or len(records)<50:raise ValueError(f'Incomplete PDF extraction: {total}, {len(records)}')
        return date,records,total

def download_pdf():
    with urlopen(Request(PDF_URL,headers={'User-Agent':'StandardsSelector/1.0','Accept':'application/pdf'}),timeout=90) as r:
        raw=r.read(40_000_001)
    if not raw.startswith(b'%PDF-') or len(raw)>40_000_000:raise ValueError('Invalid PDF response')
    return raw

def match_product(pub,d,t):
    for slug in dict.fromkeys([norm(d),norm(d.removeprefix('ANSI/'))]):
        url=f'https://{HOST}/standards/{pub.lower()}/{slug}'
        time.sleep(DELAY)
        try:tree,base=fetch(url)
        except HTTPError as e:
            if e.code==404:continue
            raise
        try:link=product_url(base)
        except ValueError:continue
        headings=[clean(x.text_content()) for x in tree.xpath('//h1|//h2')]
        if not any(norm(h)==norm(d) for h in headings):continue
        statuses={clean(x.text_content()).lower() for x in tree.xpath('//h1|//h2|//h3|//h4|//h5|//span|//strong')}
        if 'most recent' in statuses and not statuses.intersection({'historical','withdrawn','superseded'}):return link
    return None

def extract(audit,old,other,state,force):
    date,records,total=pdf_records(download_pdf())
    audit.update(catalogue_date=date,pdf_records=total,candidates=len(records))
    if date<state.get('date','') or (not force and date==state.get('date','')):
        audit['skipped']=True;return {},set(),state
    cache=state.get('links',{}).copy();current={};unmatched=[];errors=[]
    other_ids={norm(r[0]) for r in other};other_links={str(r[1]).lower() for r in other}
    old_ids={norm(r[2]):r for r in old}
    for ident,(pub,d,t) in records.items():
        if ident in other_ids:continue
        try:
            link=cache.get(ident) if not force else None
            if not link:link=match_product(pub,d,t)
            if not link:unmatched.append(d);continue
            cache[ident]=link
            if link.lower() in other_links:continue
            current[key(link)]=(pub,d,t,'',link,SOURCE)
        except Exception as e:
            errors.append({'designation':d,'error':str(e)})
            if len(errors)>=3 or isinstance(e,HTTPError) and e.code in (401,403,429):break
    audit.update(current_found=len(current),unmatched=unmatched,errors=errors)
    if errors or not current:raise ValueError('Shop verification incomplete; no publication')
    return current,set(),{'date':date,'links':cache}

def merge(old,current,historical):
    """Unseen does not mean withdrawn. Use explicit status only, dedup exact URL."""
    result={};removed=0;duplicates=0;retained=0
    for r in old:
        k=key(r[5])
        if k in historical:
            removed+=1;continue
        if k in result:duplicates+=1;continue
        if k in current:
            new=current[k]
            result[k]=(new[0],new[1],new[2],r[4],new[4],SOURCE)
        else:
            result[k]=tuple(r[1:]);retained+=1
    for k,r in current.items():
        if k not in result:result[k]=r
    return result,{'explicit_historical_removed':removed,'duplicate_legacy_rows':duplicates,'unseen_legacy_retained':retained}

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
    if len(rows)<len({key(r[5]) for r in old})*.65:raise ValueError('Unexpectedly large catalogue reduction; review required')
    report={'new':0,'updated':0,'removed':0,'unchanged':0};changes=[]
    with closing(sqlite3.connect(dbpath.resolve().as_uri()+'?mode=ro',uri=True)) as src,closing(sqlite3.connect(out/'public.sqlite3')) as db:
        if src.execute('PRAGMA integrity_check').fetchall()!=[('ok',)]:raise ValueError('Input integrity failed')
        src.backup(db)
        other=db.execute('SELECT * FROM standards WHERE source IS NOT ? ORDER BY id',(SOURCE,)).fetchall()
        used=set()
        for r in old:
            k=key(r[5])
            if k not in rows or k in used:
                db.execute('DELETE FROM standards WHERE id=? AND source=?',(r[0],SOURCE))
                report['removed']+=1;changes.append({'change':'removed','reason':'explicit inactive status' if k in historical else 'duplicate URL','before':list(r[1:])})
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
        if len(found)!=len(rows) or {key(r[4]):r for r in found}!=rows:raise ValueError('ANSI reconciliation failed')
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
    identity=hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
    s={'name':NAME,'source':SOURCE,'catalogue':CATALOGUE,'existing':0,'found':0}
    report={'eligible':False,'changed':0,'adapter_id':identity,'sources':[s]}
    try:
        with closing(sqlite3.connect(a.db.resolve().as_uri()+'?mode=ro',uri=True)) as db:
            old=db.execute(f'SELECT {FIELDS} FROM standards WHERE source=? ORDER BY id',(SOURCE,)).fetchall()
            other=db.execute('SELECT designation,link FROM standards WHERE source IS NOT ?',(SOURCE,)).fetchall()
        if not old:raise ValueError('ANSI source missing')
        s['existing']=len(old)
        state=json.loads(a.state.read_text()) if a.state.exists() else {}
        current,historical,newstate=extract(s,old,other,state,a.force)
        rows,stats=merge(old,current,historical);s.update(stats,found=len(rows))
        if s.get('skipped'):
            import shutil
            shutil.copy2(a.db,out/'public.sqlite3')
            with closing(sqlite3.connect(a.db)) as db:
                (out/'search-index.json.gz').write_bytes(gzip.compress(json.dumps(payload(db),ensure_ascii=False,separators=(',',':')).encode(),mtime=0))
            changed,counts=0,{}
        else:changed,counts=prepare(a.db,out,old,rows,historical)
        s.update(counts,status='validated; incremental scope')
        report.update(eligible=True,changed=changed or int(newstate!=state))
        (out/'ansi-state.json').write_text(json.dumps(newstate,sort_keys=True))
        (out/'approval.json').write_text(json.dumps({'source':SOURCE,'adapter_id':identity},sort_keys=True)+'\n',encoding='utf-8')
    except Exception as e:
        s.update(status='blocked; existing retained',error=str(e))
        for n in ('public.sqlite3','search-index.json.gz','approval.json','catalogue-changes.json'):(out/n).unlink(missing_ok=True)
    (out/'update-report.json').write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding='utf-8')
    print(json.dumps({k:v for k,v in s.items() if not isinstance(v,list)},ensure_ascii=False,indent=2),flush=True)

if __name__=='__main__':main()


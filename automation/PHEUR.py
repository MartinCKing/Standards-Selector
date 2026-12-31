"""Rolling, status-verified public Ph. Eur. Knowledge catalogue metadata update."""
import argparse, datetime as dt, gzip, hashlib, json, re, sqlite3, time
from contextlib import closing
from pathlib import Path
from urllib.parse import urlencode, urljoin, urlsplit
from urllib.request import Request, urlopen
from urllib.error import HTTPError
from urllib.robotparser import RobotFileParser
from lxml import html

NAME='PHEUR'; SOURCE='Standards_PHEUR.csv'
ROOT='https://extranet.edqm.eu'
CATALOGUE=ROOT+'/publications/recherches_sw.shtml'
SEARCH=ROOT+'/4DLink1/4DCGI/Query_SW'
AGENT='StandardsSelector-PHEUR-MetadataMonitor/1.0'
STATE=Path('.catalogue-state/pheur.json')
APPROVAL=Path('.catalogue-approvals/pheur.json')
FIELDS='id,acronym,designation,title,abstract,link,source'
MARKER='EDQM Knowledge status: '
DETAIL=re.compile(r'^/4DLink1/4DCGI/Web_View/mono/(\d+)$',re.I)
INACTIVE={'elaboration','suppressed','withdrawn','deleted','no longer in use','not in use','obsolete'}
DELAY=5
PAGES_PER_RUN=2

def clean(s):return ' '.join((s or '').split())
def dump(p,v):p.parent.mkdir(parents=True,exist_ok=True);p.write_text(json.dumps(v,ensure_ascii=False,indent=2),encoding='utf-8')
def titlekey(s):return clean(s).casefold()
def official(u):
    p=urlsplit(u)
    return p.scheme=='https' and p.hostname=='extranet.edqm.eu' and not p.username and not p.password and p.port in (None,443)
def detail_id(url):
    p=urlsplit(url);m=DETAIL.fullmatch(p.path)
    if not official(url) or not m or p.query or p.fragment:raise ValueError('Unexpected monograph link: '+url)
    return int(m[1])
def search_url(prefix,page):
    return SEARCH+'?'+urlencode({'vSelectName':4,'vContains':3,'vtsubName':prefix,'SWTP':page,'OK':'Search'})
def raw(url,limit=5_000_000):
    if not official(url):raise ValueError('Unexpected host')
    req=Request(url,headers={'User-Agent':AGENT,'Accept':'text/html,text/plain;q=0.9'})
    with urlopen(req,timeout=60) as r:
        if not official(r.geturl()):raise ValueError('Redirect outside EDQM')
        b=r.read(limit+1)
        if len(b)>limit:raise ValueError('Oversized response')
        return b,r.geturl(),r.headers.get('Content-Type','')
def robots():
    rp=RobotFileParser();rp.set_url(ROOT+'/robots.txt')
    try:
        b,_,ct=raw(ROOT+'/robots.txt',250_000)
    except HTTPError as exc:
        if exc.code in (404,410):rp.parse(['User-agent: *','Disallow:']);return rp
        raise ValueError(f'EDQM robots HTTP {exc.code}; stopping') from exc
    if 'html' in ct.lower() or b.lstrip().lower().startswith(b'<'):raise ValueError('Unexpected robots response; stopping')
    rp.parse(b.decode('utf-8',errors='replace').splitlines())
    return rp
def fetch(url,rp):
    if not rp.can_fetch(AGENT,url):raise ValueError('EDQM robots rules disallow catalogue requests')
    delay=max(DELAY,rp.crawl_delay(AGENT) or rp.crawl_delay('*') or 0)
    rate=rp.request_rate(AGENT) or rp.request_rate('*')
    if rate:delay=max(delay,rate.seconds/rate.requests)
    time.sleep(delay)
    try:b,base,ct=raw(url)
    except HTTPError as exc:raise ValueError(f'EDQM HTTP {exc.code}; Retry-After={exc.headers.get("Retry-After","not specified")}; stopping') from exc
    if 'html' not in ct.lower():raise ValueError('Expected catalogue HTML')
    return html.fromstring(b),base

def parse_listing(tree,base,prefix,page):
    text=clean(tree.text_content())
    if 'No record found !' in text and 'No record matching your search query was found!' in text:
        if page!=1:raise ValueError('Empty non-first page')
        return 0,[]
    m=re.search(r'(\d[\d,]*)\s+records? matching your search string:\s*"'+str(prefix)+r'"',text,re.I)
    if not m:raise ValueError('Missing search-result total')
    total=int(m[1].replace(',',''))
    headers=[r for r in tree.xpath('//tr') if [clean(c.text_content()).casefold() for c in r.xpath('./td|./th')][:4]==['number','english name','french name','latin name']]
    if len(headers)!=1:raise ValueError('Missing unique monograph result table')
    table=headers[0].xpath('ancestor::table[1]')[0]
    rows=[];seen=set()
    for tr in table.xpath('./tr|./tbody/tr|./thead/tr'):
        cells=tr.xpath('./td|./th')
        if len(cells)!=4 or tr==headers[0]:continue
        anchors=cells[0].xpath('.//a[@href]')
        if not anchors:raise ValueError('Result without official record link')
        links={urljoin(base,a.get('href')) for a in anchors}
        if len(links)!=1:raise ValueError('Ambiguous record link')
        link=links.pop();number=detail_id(link);display=clean(cells[0].text_content())
        if not display.isdigit() or int(display)!=number or number in seen:raise ValueError('Invalid/duplicate monograph number')
        title=clean(cells[1].text_content())
        if not title:raise ValueError('Missing English name')
        seen.add(number);rows.append({'number':number,'title':title,'link':link})
    expected=min(50,max(0,total-(page-1)*50))
    if expected<=0 or len(rows)!=expected:raise ValueError(f'Incomplete page: found {len(rows)}, expected {expected}')
    return total,rows

def parse_detail(tree,item):
    fields={}
    labels={'status','monograph number','english name','last published in english'}
    for tr in tree.xpath('//tr'):
        cells=tr.xpath('./td|./th')
        if len(cells)!=2:continue
        label=clean(cells[0].text_content()).casefold().rstrip(':')
        if label not in labels:continue
        value=clean(cells[1].text_content())
        if label in fields and fields[label]!=value:raise ValueError('Conflicting detail field '+label)
        fields[label]=value
    if not {'status','monograph number','english name'}.issubset(fields):raise ValueError('Incomplete monograph detail')
    if not fields['monograph number'].isdigit() or int(fields['monograph number'])!=item['number'] or titlekey(fields['english name'])!=titlekey(item['title']):raise ValueError('Monograph listing/detail mismatch')
    state=fields['status'].casefold();published=fields.get('last published in english','')
    if state=='in use':
        if not re.fullmatch(r'\d{1,2}\.\d{1,2}',published):return {**item,'designation':fields['monograph number'],'status':'review','published':published,'reason':'Unrecognised English publication issue'}
    elif state not in INACTIVE:return {**item,'designation':fields['monograph number'],'status':'review','published':published,'reason':'Unrecognised status: '+fields['status']}
    return {**item,'designation':fields['monograph number'],'status':state,'published':published}

def state_read(path):
    s=json.loads(path.read_text(encoding='utf-8-sig')) if path.exists() else {'prefix':0,'page':1,'cycle':1,'total':None}
    if not isinstance(s,dict) or not (type(s.get('prefix')) is int and 0<=s['prefix']<=9 and type(s.get('page')) is int and 1<=s['page']<=1000 and type(s.get('cycle')) is int and s['cycle']>=1):raise ValueError('Invalid saved scan position')
    return s
def advance(s,total):
    new=dict(s)
    if s['page']*50<total:new.update(page=s['page']+1,total=total)
    else:new.update(prefix=(s['prefix']+1)%10,page=1,total=None,cycle=s['cycle']+(s['prefix']==9))
    return new

def extract(out,state):
    rp=robots();s=dict(state);batch=[];progress=[]
    for _ in range(PAGES_PER_RUN):
        print(f"Ph. Eur. cycle {s['cycle']}, number prefix {s['prefix']}, page {s['page']}",flush=True)
        tree,base=fetch(search_url(s['prefix'],s['page']),rp)
        total,items=parse_listing(tree,base,s['prefix'],s['page'])
        if s['prefix']==0 and total<800:raise ValueError('Unexpectedly small prefix-zero catalogue; review required')
        if s['page']>1 and s.get('total')!=total:
            s.update(page=1,total=None);progress.append({'restart':'prefix total changed'});break
        for i,item in enumerate(items):
            tree,base=fetch(item['link'],rp)
            if detail_id(base)!=item['number']:raise ValueError('Detail redirect mismatch')
            record=parse_detail(tree,item);batch.append(record)
            print(f"  {i+1}/{len(items)}: {record['designation']} {record['status']}",flush=True)
            dump(out/'progress.json',{'position':s,'verified':len(batch),'last':record})
        progress.append({'position':s,'total':total,'verified':len(items)})
        s=advance(s,total)
    return {'before':state,'after':s,'records':batch,'progress':progress}

def source_rows(db):
    return db.execute(f'SELECT {FIELDS} FROM standards WHERE source=? ORDER BY id',(SOURCE,)).fetchall()
def source_digest(path):
    with closing(sqlite3.connect(path.resolve().as_uri()+'?mode=ro',uri=True)) as db:
        return hashlib.sha256(json.dumps(source_rows(db),ensure_ascii=False,separators=(',',':')).encode()).hexdigest()
def managed(r):return (r[4] or '').startswith(MARKER)
def prepare(dbpath,out,batch):
    out.mkdir(parents=True,exist_ok=True)
    stats={'new':0,'updated':0,'removed':0,'unchanged':0,'excluded':0,'review':0};changes=[];seen=set()
    with closing(sqlite3.connect(dbpath.resolve().as_uri()+'?mode=ro',uri=True)) as src,closing(sqlite3.connect(out/'public.sqlite3')) as db:
        if src.execute('PRAGMA integrity_check').fetchall()!=[('ok',)]:raise ValueError('Input integrity failed')
        src.backup(db)
        before=db.execute(f'SELECT {FIELDS} FROM standards ORDER BY id').fetchall()
        old=[r for r in before if r[6]==SOURCE]; protected=[r for r in before if r[6]!=SOURCE or not managed(r)]
        links={detail_id(r[5]):r for r in old if managed(r)}
        maxid=max((r[0] for r in before),default=0)
        for x in batch['records']:
            key=detail_id(x['link'])
            if key!=x['number'] or not x['designation'].isdigit() or int(x['designation'])!=key or not x['title'] or key in seen:raise ValueError('Invalid/duplicate verified record')
            seen.add(key);prev=links.get(key)
            if x['status']=='review':
                stats['review']+=1;changes.append({'change':'review only; existing retained','record':x});continue
            if x['status'] in INACTIVE:
                stats['excluded']+=1
                if prev:
                    db.execute('DELETE FROM standards WHERE id=?',(prev[0],));stats['removed']+=1;changes.append({'change':'removed','record':x})
                continue
            if x['status']!='in use' or not re.fullmatch(r'\d{1,2}\.\d{1,2}',x['published']):raise ValueError('Invalid publication status')
            row=(NAME,'Ph. Eur. '+x['designation'],x['title'],MARKER+'In use; last published in English: '+x['published']+'. Verify applicable legally binding text in Ph. Eur. Online.',x['link'],SOURCE)
            if prev:
                if tuple(prev[1:])==row:stats['unchanged']+=1
                else:
                    db.execute('UPDATE standards SET acronym=?,designation=?,title=?,abstract=?,link=?,source=? WHERE id=?',(*row,prev[0]));stats['updated']+=1;changes.append({'change':'updated','record':x})
            else:
                if any(r[5]==row[4] for r in old):continue
                maxid+=1;db.execute(f'INSERT INTO standards({FIELDS}) VALUES(?,?,?,?,?,?,?)',(maxid,*row));stats['new']+=1;changes.append({'change':'new','record':x})
        after=db.execute(f'SELECT {FIELDS} FROM standards ORDER BY id').fetchall()
        if [r for r in after if r[6]!=SOURCE or not managed(r)]!=protected:raise ValueError('Unmanaged rows changed')
        changed=stats['new']+stats['updated']+stats['removed']
        stats['final_count']=len(source_rows(db))
        if stats['final_count']!=len(old)+stats['new']-stats['removed']:raise ValueError('Source count mismatch')
        if changed:db.execute("INSERT OR REPLACE INTO metadata(key,value) VALUES('exported_utc',?)",(dt.datetime.now(dt.timezone.utc).isoformat(),))
        db.commit()
        (out/'search-index.json.gz').write_bytes(gzip.compress(json.dumps(payload(db),ensure_ascii=False,separators=(',',':')).encode(),mtime=0))
    verify(out);dump(out/'catalogue-changes.json',changes);dump(out/'pheur-state.json',batch['after'])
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
def approval():return {'source':SOURCE,'adapter_id':hashlib.sha256(Path(__file__).read_bytes()).hexdigest()}
def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--db',type=Path,default=Path('public.sqlite3'));p.add_argument('--output',type=Path,required=True)
    p.add_argument('--state',type=Path,default=STATE);p.add_argument('--reconcile',type=Path);p.add_argument('--scheduled',action='store_true')
    a=p.parse_args();out=a.output;out.mkdir(parents=True,exist_ok=True)
    report={'eligible':False,'changed':0,'adapter_id':approval()['adapter_id'],'sources':[{'name':NAME,'source':SOURCE,'catalogue':CATALOGUE,'mode':'official-rolling-number-search','existing':0,'found':0}]}
    result=report['sources'][0]
    try:
        state=state_read(a.state);digest=source_digest(a.db)
        with closing(sqlite3.connect(a.db.resolve().as_uri()+'?mode=ro',uri=True)) as db:result['existing']=len(source_rows(db))
        if a.scheduled and (not APPROVAL.exists() or json.loads(APPROVAL.read_text())!=approval()):raise ValueError('Manual approval required')
        if a.reconcile:
            batch=json.loads(a.reconcile.read_text())
            if batch['approval']!=approval() or batch['before']!=state or batch['base_source_digest']!=digest:raise ValueError('Ph. Eur. source or scan position changed; rerun')
        else:
            batch=extract(out,state);batch.update(approval=approval(),base_source_digest=digest);dump(out/'batch.json',batch)
        if batch['before']==batch['after'] and not batch['records']:raise ValueError('Scan did not advance')
        changed,stats=prepare(a.db,out,batch)
        result.update(stats,found=len(batch['records']),status='validated',position=batch['after'])
        report.update(eligible=True,changed=changed);dump(out/'approval.json',approval())
    except Exception as exc:
        result.update(status='blocked; existing retained',error=str(exc))
        for n in ('public.sqlite3','search-index.json.gz','pheur-state.json','approval.json'):(out/n).unlink(missing_ok=True)
    dump(out/'update-report.json',report);print(json.dumps(report,ensure_ascii=False,indent=2),flush=True)
    if not report['eligible']:raise SystemExit(1)
if __name__=='__main__':main()


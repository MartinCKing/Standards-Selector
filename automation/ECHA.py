"""Incremental ECHA guidance monitor via the EU Publications Office CELLAR public API."""
import argparse, datetime as dt, gzip, hashlib, json, re, sqlite3, time
from contextlib import closing
from pathlib import Path
from urllib.parse import urlencode, urlsplit
from urllib.request import Request, urlopen
from urllib.error import HTTPError

NAME='ECHA'
SOURCE='Guidance_ECHA.csv'
ENDPOINT='https://publications.europa.eu/webapi/rdf/sparql'
CATALOGUE='https://op.europa.eu/en/web/eu-vocabularies/cellar'
MARKER='ECHA CELLAR publication metadata: '
FIELDS='id,acronym,designation,title,abstract,link,source'
START='2023-01-01' # Incremental monitoring, not a historical catalogue replacement.
LIMIT=500
WORK=re.compile(r'^http://publications\.europa\.eu/resource/cellar/([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})$',re.I)
INACTIVE=re.compile(r'\b(?:draft|withdrawn|superseded|obsolete|retracted|archived)\b',re.I)
PREFIX='PREFIX cdm: <http://publications.europa.eu/ontology/cdm#>'
BASE="""?w cdm:work_authored_by_agent <http://publications.europa.eu/resource/authority/corporate-body/ECHA>;
    cdm:work_has_resource-type <http://publications.europa.eu/resource/authority/resource-type/PUB_GEN>;
    cdm:work_date_document ?date .
    ?e cdm:expression_belongs_to_work ?w;
    cdm:expression_uses_language <http://publications.europa.eu/resource/authority/language/ENG>;
    cdm:expression_title ?title .
    FILTER(REGEX(STR(?title), "guidance|guidelines?", "i"))"""
CURRENT_QUERY=PREFIX+' SELECT DISTINCT ?w ?title ?date WHERE { '+BASE+' FILTER NOT EXISTS { ?new cdm:work_is_logical_successor_of_work ?w } } ORDER BY DESC(?date) ?w ?title LIMIT '+str(LIMIT)
SUPERSEDED_QUERY=PREFIX+' SELECT DISTINCT ?w ?title ?date ?new WHERE { '+BASE+' ?new cdm:work_is_logical_successor_of_work ?w . } ORDER BY ?w ?new ?title LIMIT '+str(LIMIT)

def dump(path,value): path.write_text(json.dumps(value,ensure_ascii=False,indent=2),encoding='utf-8')
def clean(s): return ' '.join((s or '').split())
def titlekey(s): return re.sub(r'[^\w]+',' ',clean(s).casefold()).strip()
def urlkey(s): return (s or '').strip().rstrip('/')
def workid(uri):
    m=WORK.fullmatch(uri)
    if not m: raise ValueError('Unexpected CELLAR work URI: '+uri)
    return m.group(1).lower()
def link(w): return 'https://op.europa.eu/en/publication-detail/-/publication/'+w+'/language-en'
def fetch(query):
    url=ENDPOINT+'?'+urlencode({'query':query,'format':'application/sparql-results+json'})
    req=Request(url,headers={'Accept':'application/sparql-results+json','User-Agent':'Standards-Selector ECHA catalogue metadata monitor'})
    try:
        with urlopen(req,timeout=120) as response:
            if urlsplit(response.geturl()).hostname!='publications.europa.eu': raise ValueError('Unexpected CELLAR redirect')
            raw=response.read(8_000_001)
            if len(raw)>8_000_000: raise ValueError('CELLAR result too large')
    except HTTPError as exc:
        raise ValueError(f'CELLAR HTTP {exc.code}; Retry-After={exc.headers.get("Retry-After","not specified")}; stopping') from exc
    return json.loads(raw)

def parse(payload,retired=False):
    fields={'w','title','date'}|({'new'} if retired else set())
    if not isinstance(payload,dict) or not fields.issubset(set(payload.get('head',{}).get('vars',[]))):
        raise ValueError('Unexpected SPARQL result schema')
    bindings=payload.get('results',{}).get('bindings')
    if not isinstance(bindings,list) or len(bindings)>=LIMIT: raise ValueError('Incomplete or truncated CELLAR response')
    items={}
    for row in bindings:
        w=workid(row['w']['value']); title=clean(row['title']['value']); date=row['date']['value']
        if row['w']['type']!='uri' or not title or not re.search(r'guidance|guidelines?',title,re.I): raise ValueError('Invalid publication metadata')
        if not re.fullmatch(r'\d{4}-\d{2}-\d{2}',date): raise ValueError('Invalid publication date: '+date)
        dt.date.fromisoformat(date)
        if retired:
            successor=row['new']['value']
            if row['new']['type']!='uri' or not successor.startswith('http://publications.europa.eu/resource/') or successor==row['w']['value']:
                raise ValueError('Invalid succession relation')
        item=items.setdefault(w,{'id':w,'title':title,'date':date,'link':link(w),'successors':[]})
        if item['title']!=title or item['date']!=date: raise ValueError('Conflicting English metadata for '+w)
        if retired and successor not in item['successors']: item['successors'].append(successor)
    return items

def extract(out):
    current=fetch(CURRENT_QUERY);dump(out/'cellar-current.json',current)
    time.sleep(3)
    superseded=fetch(SUPERSEDED_QUERY);dump(out/'cellar-superseded.json',superseded)
    return validate(current,superseded,out)

def validate(current,superseded,out):
    items=parse(current); retired=parse(superseded,True)
    if set(items)&set(retired): raise ValueError('Conflicting current and superseded results')
    # The tested official query returned 97 rows on 2026-12-31. Block apparent truncation.
    if len(items)<70 or not retired: raise ValueError('CELLAR result unexpectedly incomplete')
    candidates=[]; historical=[]; excluded=[]
    for x in items.values():
        if INACTIVE.search(x['title']): excluded.append(x);continue
        if x['date']<START:historical.append(x);continue
        candidates.append(x)
    if len(candidates)<10: raise ValueError('Too few recent guidance publications')
    dump(out/'echa-discovery.json',{'current_without_known_successor':len(items),'recent':candidates,'historical_review_only':historical,'excluded_title_status':excluded,'superseded':list(retired.values()),'coverage':'CELLAR publication metadata only; ECHA five-tab catalogue and withdrawal status not certified'})
    return candidates, set(retired),len(items)

def managed(row): return (row[4] or '').startswith(MARKER)
def row_for(x):
    return (NAME,x['date']+' | Guidance',x['title'],MARKER+'Publication date: '+x['date']+'; EU Publications Office; no logical successor recorded in CELLAR. Check ECHA for regulatory status.',x['link'],SOURCE)

def prepare(dbpath,out,candidates,retired):
    out.mkdir(parents=True,exist_ok=True)
    changes=[];stats={'new':0,'updated':0,'removed':0,'unchanged':0,'duplicate_skipped':0}
    with closing(sqlite3.connect(dbpath.resolve().as_uri()+'?mode=ro',uri=True)) as src, closing(sqlite3.connect(out/'public.sqlite3')) as db:
        if src.execute('PRAGMA integrity_check').fetchall()!=[('ok',)]:raise ValueError('Input SQLite integrity failed')
        src.backup(db)
        before=db.execute(f'SELECT {FIELDS} FROM standards ORDER BY id').fetchall()
        old=[r for r in before if r[6]==SOURCE]
        protected=[r for r in before if r[6]!=SOURCE or not managed(r)]
        # Only remove entries previously added by this adapter if an explicit successor is recorded.
        retired_urls={link(w) for w in retired}
        for r in old:
            if managed(r) and r[5] in retired_urls:
                db.execute('DELETE FROM standards WHERE id=?',(r[0],));stats['removed']+=1;changes.append({'change':'removed; successor recorded','before':list(r)})
        active=db.execute(f'SELECT {FIELDS} FROM standards WHERE source=? ORDER BY id',(SOURCE,)).fetchall()
        existing_links={urlkey(r[5]):r for r in active}; existing_titles={titlekey(r[3]) for r in active}
        maxid=max([r[0] for r in before],default=0)
        for x in sorted(candidates,key=lambda x:(x['date'],x['id'])):
            if x['id'] in retired or x['link']!=link(x['id']) or not re.fullmatch(r'[0-9a-f-]{36}',x['id']) or x['date']<START or INACTIVE.search(x['title']):raise ValueError('Invalid candidate')
            row=row_for(x); prev=existing_links.get(urlkey(row[4]))
            if prev:
                if managed(prev) and tuple(prev[1:])!=row:
                    db.execute('UPDATE standards SET acronym=?,designation=?,title=?,abstract=?,link=?,source=? WHERE id=?',(*row,prev[0]));stats['updated']+=1;changes.append({'change':'updated','before':list(prev),'after':list(row)})
                else:stats['duplicate_skipped']+=1
                continue
            if titlekey(row[2]) in existing_titles:stats['duplicate_skipped']+=1;continue
            maxid+=1;db.execute(f'INSERT INTO standards({FIELDS}) VALUES(?,?,?,?,?,?,?)',(maxid,*row));stats['new']+=1;changes.append({'change':'new','after':list(row)})
            existing_titles.add(titlekey(row[2]));existing_links[urlkey(row[4])]=None
        after=db.execute(f'SELECT {FIELDS} FROM standards ORDER BY id').fetchall()
        if [r for r in after if r[6]!=SOURCE or not managed(r)]!=protected:raise ValueError('Existing curated or other-catalogue records changed')
        actual=[r for r in after if r[6]==SOURCE]
        if len(actual)!=len(old)+stats['new']-stats['removed']:raise ValueError('ECHA count mismatch')
        stats['final_count']=len(actual);stats['unchanged']=len(old)-stats['removed']-stats['updated']
        changed=stats['new']+stats['updated']+stats['removed']
        if changed:db.execute("INSERT OR REPLACE INTO metadata(key,value) VALUES('exported_utc',?)",(dt.datetime.now(dt.timezone.utc).isoformat(),))
        db.commit()
        (out/'search-index.json.gz').write_bytes(gzip.compress(json.dumps(payload(db),ensure_ascii=False,separators=(',',':')).encode(),mtime=0))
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
    a=p.parse_args();out=a.output
    if a.verify_only:verify(out);return
    out.mkdir(parents=True,exist_ok=True)
    adapter=hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
    result={'name':NAME,'source':SOURCE,'catalogue':CATALOGUE,'mode':'official-cellar-incremental-guidance','existing':0,'found':0}
    report={'eligible':False,'changed':0,'adapter_id':adapter,'sources':[result]}
    try:
        with closing(sqlite3.connect(a.db.resolve().as_uri()+'?mode=ro',uri=True)) as db:
            result['existing']=db.execute('SELECT count(*) FROM standards WHERE source=?',(SOURCE,)).fetchone()[0]
        candidates,retired,total=extract(out);result.update(found=len(candidates),cellar_current_candidates=total,superseded=len(retired))
        changed,stats=prepare(a.db,out,candidates,retired);result.update(stats,status='validated')
        report.update(eligible=True,changed=changed)
        dump(out/'approval.json',{'source':SOURCE,'adapter_id':adapter})
    except Exception as exc:
        result.update(status='blocked; existing retained',error=str(exc))
        for n in ('public.sqlite3','search-index.json.gz','approval.json'):(out/n).unlink(missing_ok=True)
    dump(out/'update-report.json',report);print(json.dumps(report,ensure_ascii=False,indent=2),flush=True)
if __name__=='__main__':main()

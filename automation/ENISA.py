"""Independent ENISA updater; approval-gated publication."""
from contextlib import closing
import argparse, datetime as dt, gzip, hashlib, json, os, re, sqlite3, time, subprocess, tempfile
from pathlib import Path
from urllib.parse import urljoin, urlsplit, urlunsplit, urlencode, parse_qs
from urllib.request import Request, urlopen, build_opener, HTTPRedirectHandler
from urllib.error import HTTPError
from lxml import html
NAME = 'ENISA'
SOURCE = 'Guidance_ENISA.csv'
CATALOGUE = 'https://publications.europa.eu/webapi/rdf/sparql'
LINK_PATTERN = '/articles/|/uploads/|\\.pdf'
BUILTIN = 'enisa-cellar-v3'

EXCLUDE = re.compile(r"\b(?:withdrawn|superseded|obsolete|archived|draft|consultation|concept paper)\b", re.I)

def clean(s):
    return " ".join(s.split())

def norm(url):
    p = urlsplit(url)
    return urlunsplit((p.scheme.lower(), p.netloc.lower(), p.path.rstrip("/"), p.query, ""))

def work_id(url):
    p = urlsplit(url)
    if p.hostname == 'publications.europa.eu':
        pattern = r'/resource/cellar/([0-9a-fA-F-]{36})(?:\.\d+)?/?'
    elif p.hostname == 'op.europa.eu':
        pattern = r'/en/publication-detail/-/publication/([0-9a-fA-F-]{36})/language-en/?'
    else:
        return norm(url)
    m = re.fullmatch(pattern, p.path)
    return m.group(1).lower() if m else norm(url)

def viewer(url):
    key = work_id(url)
    if not re.fullmatch(r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}', key):
        raise ValueError('Unrecognised CELLAR work URL: '+url)
    return 'https://op.europa.eu/en/publication-detail/-/publication/'+key+'/language-en'

def abstract_text(value):
    if '<' in value and '>' in value:
        return clean(html.fragment_fromstring(value, create_parent=True).text_content())
    return clean(value)

def designation(title):
    for pattern, label in [(r'threat landscape','Threat Landscape'),(r'handbook','Handbook'),(r'overview','Overview'),(r'methodolog','Methodology'),(r'framework','Framework'),(r'toolkit','Toolkit'),(r'checklist','Checklist'),(r'guid(?:e|ance|eline)|(?:good|best) practices|playbook','Guidance'),(r'recommendation','Recommendation'),(r'report','Report'),(r'study','Study')]:
        if re.search(pattern,title,re.I): return label
    return 'Publication'

PREFIX = """PREFIX cdm: <http://publications.europa.eu/ontology/cdm#>
"""
AUTHOR = "?work cdm:work_created_by_agent <http://publications.europa.eu/resource/authority/corporate-body/ENISA> ."
ADMIN = re.compile(r"annual accounts|financial statements|financial report|budget|work programme|programming document|consolidated annual activity report|discharge|annual activity report|staff regulations", re.I)

def query(name, sparql, result):
    import requests
    folder = Path(result['diagnostics']); folder.mkdir(exist_ok=True)
    (folder/(name+'.rq')).write_text(sparql)
    for attempt in range(2):
        entry = dict(query=name, attempt=attempt+1); result.setdefault('retrieval_attempts', []).append(entry)
        try:
            r = requests.get(CATALOGUE, params={'query':sparql}, headers={'Accept':'application/sparql-results+json','User-Agent':'StandardsSelector/2.0'}, timeout=(15,120))
            entry['http_status']=r.status_code
            (folder/(name+'.response')).write_bytes(r.content)
            (folder/(name+'.headers.json')).write_text(json.dumps(dict(r.headers)))
            r.raise_for_status()
            return r.json()['results']['bindings']
        except Exception as exc:
            entry['error']=str(exc)
            if getattr(getattr(exc,'response',None),'status_code',None) in (401,403,429,451) or attempt==1: raise
            time.sleep(3)

def select_rows(rows, ids, result):
    grouped={}
    for r in rows:
        w=r['work']['value']; title=clean(r['title']['value'])
        if w not in ids: raise ValueError('Unexpected work identifier')
        if title: grouped.setdefault(w,[]).append((title,abstract_text(r.get('abstract',{}).get('value','')),r.get('date',{}).get('value','')))
    docs=[]; review=[]
    for w in sorted(ids):
        choices=grouped.get(w,[])
        titles={t for t,a,d in choices}
        if len(titles)!=1:
            review.append(dict(work=w,reason='missing or ambiguous English title',titles=sorted(titles))); continue
        title=next(iter(titles))
        if ADMIN.search(title) or EXCLUDE.search(title):
            review.append(dict(work=w,reason='administrative or excluded title',titles=[title])); continue
        abstracts={a for t,a,d in choices if a}
        dates=set()
        for _,_,value in choices:
            try:
                if re.fullmatch(r'\d{4}-\d{2}-\d{2}',value): dates.add(dt.date.fromisoformat(value).isoformat())
            except ValueError: pass
        date=next(iter(dates)) if len(dates)==1 else ''
        docs.append(dict(title=title,abstract=next(iter(abstracts)) if len(abstracts)==1 else '',link=viewer(w),date=date))
    result.update(found=len(docs),review=review,missing_abstracts=sum(not d['abstract'] for d in docs),coverage='partial CELLAR coverage; title-based exclusions')
    if not docs: raise ValueError('No eligible English publications')
    return docs

def extract(result):
    count=query('count',PREFIX+'SELECT (COUNT(DISTINCT ?work) AS ?count) WHERE { '+AUTHOR+' }',result)
    expected=int(count[0]['count']['value'])
    ids=set()
    for offset in range(0,expected,100):
        rows=query('ids-'+str(offset),PREFIX+'SELECT DISTINCT ?work WHERE { '+AUTHOR+' } ORDER BY ?work LIMIT 100 OFFSET '+str(offset),result)
        ids.update(r['work']['value'] for r in rows)
    if expected<1 or len(ids)!=expected: raise ValueError('Incomplete work inventory')
    if any(not re.fullmatch(r'http://publications\.europa\.eu/resource/cellar/[0-9a-fA-F-]{36}',w) for w in ids): raise ValueError('Unexpected CELLAR identifier')
    result['expected']=expected; result['inventory_count']=len(ids)
    rows=[]
    ordered=sorted(ids)
    for i in range(0,len(ordered),40):
        values=' '.join('<'+w+'>' for w in ordered[i:i+40])
        q=PREFIX+"SELECT DISTINCT ?work ?title ?abstract ?date WHERE { VALUES ?work { "+values+" } OPTIONAL { ?work cdm:work_date_document ?date . } ?expression cdm:expression_belongs_to_work ?work ; cdm:expression_uses_language <http://publications.europa.eu/resource/authority/language/ENG> ; cdm:expression_title ?title . OPTIONAL { ?expression cdm:expression_abstract ?abstract . FILTER(lang(?abstract) = '' || langMatches(lang(?abstract), 'en')) } }"
        rows.extend(query('english-'+str(i),q,result))
    docs=select_rows(rows,ids,result)
    result['candidates']=docs
    return docs

def prepare(dbpath,out,candidates,result):
    changes=[]; updates={}; additions=0
    with closing(sqlite3.connect(dbpath.resolve().as_uri()+'?mode=ro',uri=True)) as src, closing(sqlite3.connect(out/'public.sqlite3')) as db:
        if src.execute('PRAGMA integrity_check').fetchall()!=[('ok',)]: raise ValueError('Input integrity failed')
        src.backup(db)
        sql='SELECT id,acronym,designation,title,abstract,link,source FROM standards ORDER BY id'
        before=db.execute(sql).fetchall(); old=[r for r in before if r[6]==SOURCE]; result['existing']=len(old)
        links={work_id(r[5]):r for r in old}
        if len(links)!=len(old): raise ValueError('Duplicate existing ENISA URLs')
        for c in candidates:
            r=links.get(work_id(c['link']))
            previous=re.match(r'^((?:19|20)\d{2}-\d{2}-\d{2}) \| ',r[2]) if r else None
            date=c.get('date') or (previous[1] if previous else '')
            label=(date+' | ' if date else '')+designation(c['title'])
            abstract=c['abstract'] or (r[4] if r else '')
            abstract=re.sub(r'^Publication date: \d{4}-\d{2}-\d{2};\s*','',abstract)
            if date: abstract=('Publication date: '+date+'; '+abstract).strip()
            row=(NAME,label,c['title'],abstract,c['link'],SOURCE)
            if r:
                if r[1:]!=row:
                    db.execute('UPDATE standards SET acronym=?,designation=?,title=?,abstract=?,link=?,source=? WHERE id=? AND source=?',row+(r[0],SOURCE)); updates[r[0]]=(r[0],)+row; changes.append(dict(change='updated',id=r[0],before=r[1:],after=row))
            else:
                db.execute('INSERT INTO standards(acronym,designation,title,abstract,link,source) VALUES(?,?,?,?,?,?)',row); additions+=1; changes.append(dict(change='new',after=row))
        # Migrate existing records even if absent from the current catalogue.
        for r in old:
            if r[0] in updates: continue
            if urlsplit(r[5]).hostname != 'publications.europa.eu': continue
            new_link=viewer(r[5])
            row=r[:5]+(new_link,)+r[6:]
            if row != r:
                db.execute('UPDATE standards SET link=? WHERE id=? AND source=?',(new_link,r[0],SOURCE))
                updates[r[0]]=row
                changes.append(dict(change='link migrated',id=r[0],before=r[1:],after=row[1:]))
        after=db.execute(sql).fetchall(); byid={r[0]:r for r in after}
        if len(after)!=len(before)+additions or any(byid.get(r[0])!=updates.get(r[0],r) for r in before): raise ValueError('Unexpected database change')
        if changes: db.execute("INSERT OR REPLACE INTO metadata(key,value) VALUES('exported_utc',?)",(dt.datetime.now(dt.timezone.utc).isoformat(),))
        db.commit()
        (out/'search-index.json.gz').write_bytes(gzip.compress(json.dumps(payload(db),ensure_ascii=False,separators=(',',':')).encode(),mtime=0))
    verify(out)
    (out/'catalogue-changes.json').write_text(json.dumps(changes,ensure_ascii=False,indent=2))
    result.update(new=additions,updated=len(updates),removed=0,unchanged=len(old)-len(updates),status='validated')
    return len(changes)

def payload(db):
    stamp=db.execute("SELECT value FROM metadata WHERE key='exported_utc'").fetchone()[0]
    return {"format":1,"exported":stamp,"rows":[list(r) for r in db.execute("SELECT id,acronym,designation,title,'',link,source FROM standards ORDER BY id")]}

def verify(out):
    for name in ("public.sqlite3","search-index.json.gz"):
        if (out/name).stat().st_size>=95_000_000: raise ValueError("File approaching GitHub size limit")
    with closing(sqlite3.connect((out/"public.sqlite3").resolve().as_uri()+"?mode=ro",uri=True)) as db:
        if db.execute("PRAGMA integrity_check").fetchall()!=[("ok",)]: raise ValueError("SQLite integrity failed")
        expected=payload(db)
    with gzip.open(out/"search-index.json.gz","rt",encoding="utf-8") as f:
        if json.load(f)!=expected: raise ValueError("Fast-load index mismatch")


def main():
    p=argparse.ArgumentParser(); p.add_argument('--db',type=Path,default=Path('public.sqlite3')); p.add_argument('--output',type=Path,required=True); p.add_argument('--verify-only',action='store_true'); args=p.parse_args()
    if args.verify_only: verify(args.output); return
    out=args.output; out.mkdir(parents=True,exist_ok=True)
    identity=hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
    result=dict(name=NAME,source=SOURCE,catalogue=CATALOGUE,mode=BUILTIN,existing=0,found=0,diagnostics=str(out/'diagnostics'))
    report=dict(eligible=False,changed=0,adapter_id=identity,sources=[result])
    try:
        with closing(sqlite3.connect(args.db.resolve().as_uri()+'?mode=ro',uri=True)) as db: result['existing']=db.execute('SELECT count(*) FROM standards WHERE source=?',(SOURCE,)).fetchone()[0]
        candidates=extract(result); changed=prepare(args.db,out,candidates,result)
        (out/'approval.json').write_text(json.dumps(dict(source=SOURCE,adapter_id=identity),sort_keys=True)+'\n')
        report.update(eligible=True,changed=changed)
    except Exception as exc:
        result.update(status='blocked; existing retained',error=str(exc))
        for n in ('public.sqlite3','search-index.json.gz','approval.json','catalogue-changes.json'): (out/n).unlink(missing_ok=True)
    (out/'update-report.json').write_text(json.dumps(report,ensure_ascii=False,indent=2))
    print(json.dumps({k:v for k,v in result.items() if k!='candidates'},indent=2))
if __name__=='__main__': main()

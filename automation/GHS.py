"""Current official UNECE GHS and Manual of Tests and Criteria metadata."""
import argparse, datetime as dt, gzip, hashlib, json, re, sqlite3, time
from contextlib import closing
from pathlib import Path
from urllib.parse import urljoin, urlsplit
from urllib.request import Request, urlopen
from urllib.error import HTTPError
from lxml import html

NAME = 'GHS'
SOURCE = 'Guidance_GHS.csv'
CATALOGUE = 'https://unece.org/publications/transport/dangerous-goods'
FIELDS = 'id,acronym,designation,title,abstract,link,source'
HOSTS = {'unece.org', 'www.unece.org'}
BASELINE = {'GHS': (11, 0), 'Manual': (8, 1)}
EXCLUDED = re.compile(r'\b(?:draft|withdrawn|superseded|corrigendum|proposal|obsolete)\b', re.I)

def clean(value):
    return ' '.join((value or '').split())

def dump(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding='utf-8')

def official(url):
    p = urlsplit(url)
    return p.scheme == 'https' and p.hostname in HOSTS and not p.username and not p.password and p.port in (None, 443)

def publication(url):
    return official(url) and re.match(r'^/(?:info/Transport/Dangerous-Goods/pub/\d+/?$|transport/publications/[^/]+/?$|transport/(?:standards/transport/)?dangerous-goods/ghs-rev\d+-\d{4}/?$)', urlsplit(url).path, re.I)

def fetch(url):
    if not official(url):
        raise ValueError('Not an official UNECE URL')
    for trial in range(3):
        try:
            req = Request(url, headers={'User-Agent':'StandardsSelector-CatalogueMonitor/1.0','Accept':'text/html,application/xhtml+xml'})
            with urlopen(req, timeout=45) as response:
                if not official(response.geturl()) or 'html' not in response.headers.get('Content-Type','').lower():
                    raise ValueError('Unexpected UNECE response or redirect')
                raw = response.read(10_000_001)
                if len(raw)>10_000_000: raise ValueError('Response too large')
                return html.fromstring(raw), response.geturl()
        except HTTPError as exc:
            if exc.code in (401,403,429) or exc.code < 500: raise
            if trial==2: raise
        except OSError:
            if trial==2: raise
        time.sleep(10*(trial+1))

def classify(title):
    t=clean(title)
    if EXCLUDED.search(t): return None
    if re.search(r'Globally Harmonized System of Classification and Labelling of Chemicals', t, re.I):
        kind='GHS'
    elif re.search(r'Manual of Tests and Criteria',t,re.I):
        kind='Manual'
    else: return None
    rev=re.search(r'\brev(?:ision|ised edition)?\.?\s*(\d+)\b',t,re.I)
    if not rev: return None
    amend=re.search(r'\bamend(?:ment)?\.?\s*(\d+)\b',t,re.I)
    years=re.findall(r'\b(?:19|20)\d{2}\b',t)
    if not years: return None
    return kind,(int(rev[1]),int(amend[1]) if amend else 0),max(map(int,years))

def cards(tree, base):
    found=[]
    for a in tree.xpath('//a[@href]'):
        title=clean(a.text_content()) or clean(a.get('title'))
        url=urljoin(base,a.get('href'))
        info=classify(title)
        if info and publication(url):
            found.append((info,title,url))
    return found

def next_page(tree, base):
    for a in tree.xpath('//a[@href]'):
        rel=(a.get('rel') or '').lower().split()
        label=' '.join([clean(a.text_content()), a.get('title',''),a.get('aria-label','')]).lower()
        if 'next' not in rel and not re.search(r'\bnext(?: page)?\b',label): continue
        url=urljoin(base,a.get('href'))
        if official(url) and urlsplit(url).path.rstrip('/')==urlsplit(CATALOGUE).path and urlsplit(url).query:
            return url
    return None

def choose(found):
    selected={}
    for kind,minimum in BASELINE.items():
        group=[(info,title,url) for info,title,url in found if info[0]==kind]
        if not group: raise ValueError('Missing current '+kind+' publication')
        highest=max(info[1] for info,_,_ in group)
        if highest<minimum: raise ValueError('Catalogue returned outdated '+kind+' revision')
        choices=[x for x in group if x[0][1]==highest]
        # Prefer the official publication landing page, and combined amendment
        # edition. Equal revision labels can be language variants.
        choices.sort(key=lambda x: (x[0][2], '/info/Transport/' in x[2], len(x[1])),reverse=True)
        selected[kind]=choices[0]
    return selected

def extract(out):
    found=[]; seen=set(); url=CATALOGUE
    for page in range(1,16):
        if url in seen: raise ValueError('Repeated UNECE pagination link')
        seen.add(url); tree,base=fetch(url)
        if not any('dangerous goods publications' in clean(x.text_content()).lower() for x in tree.xpath('//h1|//h2|//title')):
            raise ValueError('Unexpected UNECE catalogue heading')
        batch=cards(tree,base); found.extend(batch)
        print(f'UNECE page {page}: {len(batch)} matching revision links',flush=True)
        dump(out/'unece-candidates.json',[{'family':x[0][0],'version':x[0][1],'title':x[1],'link':x[2]} for x in found])
        # Official catalogue is newest-first. Once both baseline editions are
        # found, older catalogue pages are not needed for current-only scope.
        try:
            selected=choose(found)
            break
        except ValueError:
            url=next_page(tree,base)
            if not url: raise
        time.sleep(4)
    else: raise ValueError('Current editions not located within 15 catalogue pages')
    rows=[]
    for kind,(info,title,url) in selected.items():
        time.sleep(4)
        detail,final=fetch(url)
        if not publication(final): raise ValueError('Unexpected publication redirect: '+final)
        headings=[classify(clean(h.text_content())) for h in detail.xpath('//h1|//h2|//title')]
        if not any(h and h[:2]==info[:2] for h in headings):
            raise ValueError('Publication page does not confirm edition: '+url)
        rev,amend=info[1]
        designation=('GHS' if kind=='GHS' else 'UN Manual of Tests and Criteria')+f' Rev. {rev}'
        if amend: designation+=f' + Amendment {amend}'
        abstract='Official UNECE publication. See the linked edition for the current text.'
        if kind=='GHS': abstract+=' Includes Annex 4: guidance on the preparation of Safety Data Sheets (SDS).'
        rows.append((NAME,designation,title,abstract,final,SOURCE))
    dump(out/'unece-selected.json', [dict(zip(FIELDS.split(',')[1:],r)) for r in rows])
    return rows

def payload(db):
    stamp=db.execute("SELECT value FROM metadata WHERE key='exported_utc'").fetchone()[0]
    return {'format':1,'exported':stamp,'rows':[list(r) for r in db.execute("SELECT id,acronym,designation,title,'',link,source FROM standards ORDER BY id")]}

def verify(out):
    for name in ('public.sqlite3','search-index.json.gz'):
        if (out/name).stat().st_size>=95_000_000: raise ValueError('File approaching GitHub size limit')
    with closing(sqlite3.connect((out/'public.sqlite3').resolve().as_uri()+'?mode=ro',uri=True)) as db:
        if db.execute('PRAGMA integrity_check').fetchall()!=[('ok',)]: raise ValueError('SQLite integrity failed')
        data=payload(db)
    with gzip.open(out/'search-index.json.gz','rt',encoding='utf-8') as f:
        if json.load(f)!=data: raise ValueError('Fast-load index mismatch')

def prepare(dbpath,out,rows):
    if len(rows)!=2 or len({r[4] for r in rows})!=2 or any(r[0]!=NAME or r[5]!=SOURCE or not publication(r[4]) for r in rows):
        raise ValueError('Exactly two verified official current publication records required')
    versions={classify(r[2])[0]:classify(r[2])[1] for r in rows}
    if set(versions)!=set(BASELINE) or any(versions[k]<v for k,v in BASELINE.items()):
        raise ValueError('Current editions not validated')
    counts={'new':0,'updated':0,'removed':0,'unchanged':0}; changes=[]
    with closing(sqlite3.connect(dbpath.resolve().as_uri()+'?mode=ro',uri=True)) as src, closing(sqlite3.connect(out/'public.sqlite3')) as db:
        if src.execute('PRAGMA integrity_check').fetchall()!=[('ok',)]: raise ValueError('Input SQLite integrity failed')
        src.backup(db)
        old=db.execute(f'SELECT {FIELDS} FROM standards WHERE source=? ORDER BY id',(SOURCE,)).fetchall()
        other=db.execute(f'SELECT {FIELDS} FROM standards WHERE source<>? ORDER BY id',(SOURCE,)).fetchall()
        for r in old:
            info=classify(r[3])
            if info and info[1]>versions[info[0]]:
                raise ValueError('Refusing to downgrade existing '+info[0]+' edition')
        maxid=db.execute('SELECT coalesce(max(id),0) FROM standards').fetchone()[0]
        pending={r[1]:r for r in rows}
        for prev in old:
            row=pending.pop(prev[2],None)
            if row is None:
                counts['removed']+=1; changes.append({'change':'removed','before':list(prev)})
                db.execute('DELETE FROM standards WHERE id=? AND source=?',(prev[0],SOURCE))
            elif tuple(prev[1:])==row:
                counts['unchanged']+=1
            else:
                counts['updated']+=1;changes.append({'change':'updated','before':list(prev),'after':list(row)})
                db.execute('UPDATE standards SET acronym=?,designation=?,title=?,abstract=?,link=?,source=? WHERE id=?',(*row,prev[0]))
        for row in pending.values():
            maxid+=1;counts['new']+=1;changes.append({'change':'new','after':list(row)})
            db.execute(f'INSERT INTO standards({FIELDS}) VALUES(?,?,?,?,?,?,?)',(maxid,*row))
        if db.execute(f'SELECT {FIELDS} FROM standards WHERE source<>? ORDER BY id',(SOURCE,)).fetchall()!=other:
            raise ValueError('Other catalogues changed')
        if set(db.execute('SELECT acronym,designation,title,abstract,link,source FROM standards WHERE source=?',(SOURCE,)))!=set(rows):
            raise ValueError('GHS reconciliation failed')
        changed=sum(counts[k] for k in ('new','updated','removed'))
        if changed: db.execute("INSERT OR REPLACE INTO metadata(key,value) VALUES('exported_utc',?)",(dt.datetime.now(dt.timezone.utc).isoformat(),))
        db.commit()
        (out/'search-index.json.gz').write_bytes(gzip.compress(json.dumps(payload(db),ensure_ascii=False,separators=(',',':')).encode(),mtime=0))
    verify(out);dump(out/'catalogue-changes.json',changes)
    return changed,counts

def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--db',type=Path,default=Path('public.sqlite3'))
    p.add_argument('--output',type=Path,required=True)
    p.add_argument('--verify-only',action='store_true')
    args=p.parse_args();out=args.output
    if args.verify_only: verify(out);return
    out.mkdir(parents=True,exist_ok=True)
    identifier=hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
    result={'name':NAME,'source':SOURCE,'catalogue':CATALOGUE,'mode':'official-current-unece-catalogue','existing':0,'found':0}
    report={'eligible':False,'changed':0,'adapter_id':identifier,'sources':[result]}
    try:
        with closing(sqlite3.connect(args.db.resolve().as_uri()+'?mode=ro',uri=True)) as db:
            result['existing']=db.execute('SELECT count(*) FROM standards WHERE source=?',(SOURCE,)).fetchone()[0]
        rows=extract(out);result['found']=len(rows)
        changed,stats=prepare(args.db,out,rows);result.update(stats,status='validated')
        report.update(eligible=True,changed=changed)
        dump(out/'approval.json',{'source':SOURCE,'adapter_id':identifier})
    except Exception as exc:
        result.update(status='blocked; existing retained',error=str(exc))
        for name in ('public.sqlite3','search-index.json.gz','approval.json'): (out/name).unlink(missing_ok=True)
    dump(out/'update-report.json',report);print(json.dumps(report,ensure_ascii=False,indent=2),flush=True)

if __name__=='__main__': main()

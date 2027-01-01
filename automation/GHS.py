"""Maintain the current English UN GHS and Manual of Tests and Criteria."""
import argparse, datetime as dt, gzip, hashlib, json, re, sqlite3, time
import xml.etree.ElementTree as ET
from contextlib import closing
from pathlib import Path
from urllib.parse import urlencode, urlsplit
from urllib.request import Request, urlopen
from urllib.error import HTTPError

NAME = 'GHS'
SOURCE = 'Guidance_GHS.csv'
CATALOGUE = 'https://digitallibrary.un.org/search'
FIELDS = 'id,acronym,designation,title,abstract,link,source'
NS = {'m':'http://www.loc.gov/MARC21/slim'}
SYMBOL = re.compile(r'^ST/SG/AC\.10/(30|11)/Rev\.(\d+)(?:/(Amend|Corr)\.(\d+))?$',re.I)
BASELINE = {'30':11,'11':8}
TITLES = {'30':'Globally Harmonized System of Classification and Labelling of Chemicals (GHS)',
          '11':'UN Manual of Tests and Criteria'}
# The UN Digital Library's wildcard symbol search currently omits the 2023
# base Manual. Verified separately from its official UN Geneva PDF title page.
PINNED = {'symbol':'ST/SG/AC.10/11/Rev.8','year':2023,
          'link':'https://ls-fts.unog.ch/sites/default/files/2024-04/ST_SG_AC.10_11_Rev.8e_WEB.pdf',
          'record':'official UN Geneva reference (not returned by wildcard search)'}

def clean(value): return ' '.join((value or '').split())
def dump(path,value): path.write_text(json.dumps(value,ensure_ascii=False,indent=2),encoding='utf-8')

def publication(url):
    p=urlsplit(url)
    if p.scheme!='https' or p.username or p.password or p.port not in (None,443): return False
    return url==PINNED['link'] or (p.hostname=='digitallibrary.un.org' and
        bool(re.fullmatch(r'/record/\d+(?:/files/[^/]+\.pdf)?',p.path,re.I)) and not p.query and not p.fragment)

def fetch(family):
    url=CATALOGUE+'?'+urlencode({'ln':'en','p':f'ST/SG/AC.10/{family}/Rev.*','f':'symbol','of':'xm','rg':50})
    for attempt in range(3):
        try:
            req=Request(url,headers={'User-Agent':'StandardsSelector-CatalogueMonitor/1.0','Accept':'application/xml,text/xml'})
            with urlopen(req,timeout=90) as response:
                if urlsplit(response.geturl()).hostname!='digitallibrary.un.org':
                    raise ValueError('Unexpected UN catalogue redirect')
                raw=response.read(12_000_001)
                if len(raw)>12_000_000: raise ValueError('UN response too large')
                return raw
        except HTTPError as exc:
            if exc.code<500 or attempt==2: raise
        except OSError:
            if attempt==2: raise
        time.sleep(15*(attempt+1))

def field(record,tag,code):
    return [clean(x.text) for x in record.findall(f"m:datafield[@tag='{tag}']/m:subfield[@code='{code}']",NS)]

def parse(raw,family):
    count=re.search(rb'Search-Engine-Total-Number-Of-Results:\s*(\d+)',raw)
    if not count: raise ValueError('Missing UN search result total')
    if re.search(rb'<!DOCTYPE|<!ENTITY',raw,re.I): raise ValueError('Unexpected XML declaration')
    root=ET.fromstring(raw)
    if root.tag!='{'+NS['m']+'}collection': raise ValueError('Unexpected UN MARCXML root')
    records=root.findall('m:record',NS)
    if not records or len(records)!=int(count[1]):
        raise ValueError(f'Incomplete UN MARCXML search: {len(records)} of {count[1].decode()} records')
    result=[]
    for r in records:
        symbols=[s for s in field(r,'191','a') if SYMBOL.fullmatch(s) and SYMBOL.fullmatch(s)[1]==family]
        if not symbols: continue
        id=clean(r.findtext("m:controlfield[@tag='001']",default='',namespaces=NS))
        if not id.isdigit(): raise ValueError('Missing or invalid UN record ID')
        years=re.findall(r'\b(?:19|20)\d{2}\b',' '.join(field(r,'269','a')+field(r,'260','c')+field(r,'264','c')))
        english=[]
        for f in r.findall("m:datafield[@tag='856']",NS):
            labels=' '.join(clean(s.text) for s in f.findall("m:subfield[@code='y']",NS))
            link=clean(f.findtext("m:subfield[@code='u']",default='',namespaces=NS))
            if re.search(r'\bEnglish\b',labels,re.I) and publication(link) and urlsplit(link).path.startswith(f'/record/{id}/files/'):
                english.append(link)
        english=sorted(set(english))
        link=english[0] if len(english)==1 else f'https://digitallibrary.un.org/record/{id}' if english else None
        for symbol in set(symbols):
            result.append({'symbol':symbol,'year':max(map(int,years)) if years else None,'link':link,'record':id,
                           'title':' '.join(field(r,'245','a')+field(r,'245','b'))})
    if not result: raise ValueError('No matching UN publication symbols for '+family)
    return result

def key(symbol):
    m=SYMBOL.fullmatch(symbol)
    if not m: raise ValueError('Invalid UN symbol: '+symbol)
    return m[1],int(m[2]),(m[3] or '').lower(),int(m[4] or 0)

def choose(candidates):
    records=list(candidates)
    # Only permit this known exception for the verified 2023 edition.
    if not any(key(r['symbol'])==('11',8,'',0) and r['link'] for r in records):
        records.append(PINNED.copy())
    final=[]
    for family,minimum in BASELINE.items():
        group=[r for r in records if key(r['symbol'])[0]==family]
        if not group: raise ValueError('Missing publication family '+family)
        rev=max(key(r['symbol'])[1] for r in group)
        if rev<minimum: raise ValueError('Outdated UN catalogue')
        keys={key(r['symbol']) for r in group if key(r['symbol'])[1]==rev}
        if (family,rev,'',0) not in keys: raise ValueError('Missing current base edition for family '+family)
        if family=='11' and rev==8 and (family,8,'amend',1) not in keys:
            raise ValueError('Known 2025 Manual amendment missing')
        amendments={k[3] for k in keys if k[2]=='amend'}
        if amendments and amendments!=set(range(1,max(amendments)+1)):
            raise ValueError('Non-contiguous current amendment sequence')
        for k in sorted(keys,key=lambda k:(k[2]!='',k[2],k[3])):
            choices=[r for r in group if key(r['symbol'])==k and r['link'] and r['year']]
            if not choices:
                if k[2]=='corr': continue # do not publish non-English corrigenda
                raise ValueError('No verified English publication for '+str(k))
            links={r['link'] for r in choices}
            if len(links)>1: raise ValueError('Ambiguous English publication for '+str(k))
            final.append(choices[0])
    rows=[]
    for r in final:
        family,rev,kind,num=key(r['symbol'])
        designation=r['symbol']
        suffix=f' – {"Amendment" if kind=="amend" else "Corrigendum"} {num}' if kind else ''
        title=f'{TITLES[family]} – Revision {rev}{suffix} ({r["year"]})'
        abstract=f'Publication date: {r["year"]}; Official United Nations publication. English edition.'
        if family=='30' and not kind: abstract+=' Includes Annex 4: guidance on the preparation of Safety Data Sheets (SDS).'
        rows.append((NAME,designation,title,abstract,r['link'],SOURCE))
    return rows

def extract(out):
    candidates=[]
    for family in ('30','11'):
        if candidates: time.sleep(5)
        raw=fetch(family)
        batch=parse(raw,family);candidates.extend(batch)
        print(f'UN document family {family}: {len(batch)} matching symbols',flush=True)
        dump(out/'un-candidates.json',candidates)
    rows=choose(candidates)
    dump(out/'un-selected.json',[dict(zip(FIELDS.split(',')[1:],r)) for r in rows])
    return rows

def validate(rows):
    if len(rows)<3 or len({r[1] for r in rows})!=len(rows) or len({r[4] for r in rows})!=len(rows):
        # Two base editions suffice after Manual Rev.9 supersedes Rev.8.
        if len(rows)!=2 or len({r[1] for r in rows})!=2 or len({r[4] for r in rows})!=2:
            raise ValueError('Incomplete or duplicate UN publication records')
    keys=[]
    for r in rows:
        if r[0]!=NAME or r[5]!=SOURCE or not publication(r[4]): raise ValueError('Unverified UN row')
        keys.append(key(r[1]))
    versions={}
    for family,minimum in BASELINE.items():
        ks=[k for k in keys if k[0]==family]
        if not ks or len({k[1] for k in ks})!=1: raise ValueError('Missing or mixed editions')
        rev=ks[0][1]
        if rev<minimum or (family,rev,'',0) not in ks: raise ValueError('Missing current base edition')
        am={k[3] for k in ks if k[2]=='amend'}
        if family=='11' and rev==8 and 1 not in am: raise ValueError('Missing current Manual amendment')
        if am and am!=set(range(1,max(am)+1)): raise ValueError('Missing current amendment')
        versions[family]=(rev,max(am,default=0))
    return versions

def legacy_version(row):
    m=SYMBOL.fullmatch(row[2])
    if m:
        k=key(row[2]);return k[0],(k[1],k[3] if k[2]=='amend' else 0)
    for family,pattern in [('30',r'\bGHS\b|Globally Harmonized System'),('11',r'Manual of Tests and Criteria')]:
        if re.search(pattern,row[2]+' '+row[3],re.I):
            t=row[2]+' '+row[3]
            rev=re.search(r'\brev(?:ision)?\.?\s*(\d+)\b',t,re.I)
            am=re.search(r'\bamend(?:ment)?\.?\s*(\d+)\b',t,re.I)
            if rev: return family,(int(rev[1]),int(am[1]) if am else 0)
    return None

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
    versions=validate(rows)
    counts={'new':0,'updated':0,'removed':0,'unchanged':0}; changes=[]
    with closing(sqlite3.connect(dbpath.resolve().as_uri()+'?mode=ro',uri=True)) as src, closing(sqlite3.connect(out/'public.sqlite3')) as db:
        if src.execute('PRAGMA integrity_check').fetchall()!=[('ok',)]: raise ValueError('Input SQLite integrity failed')
        src.backup(db)
        old=db.execute(f'SELECT {FIELDS} FROM standards WHERE source=? ORDER BY id',(SOURCE,)).fetchall()
        other=db.execute(f'SELECT {FIELDS} FROM standards WHERE source<>? ORDER BY id',(SOURCE,)).fetchall()
        for r in old:
            info=legacy_version(r)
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
    result={'name':NAME,'source':SOURCE,'catalogue':CATALOGUE,'mode':'official-un-digital-library-marcxml','existing':0,'found':0}
    report={'eligible':False,'changed':0,'adapter_id':identifier,'sources':[result]}
    try:
        with closing(sqlite3.connect(args.db.resolve().as_uri()+'?mode=ro',uri=True)) as db:
            result['existing']=db.execute('SELECT count(*) FROM standards WHERE source=?',(SOURCE,)).fetchone()[0]
        rows=extract(out);result['found']=len(rows)
        changed,stats=prepare(args.db,out,rows);result.update(stats,status='validated',final_count=len(rows))
        report.update(eligible=True,changed=changed)
        dump(out/'approval.json',{'source':SOURCE,'adapter_id':identifier})
    except Exception as exc:
        result.update(status='blocked; existing retained',error=str(exc))
        for name in ('public.sqlite3','search-index.json.gz','approval.json'): (out/name).unlink(missing_ok=True)
    dump(out/'update-report.json',report);print(json.dumps(report,ensure_ascii=False,indent=2),flush=True)

if __name__=='__main__': main()


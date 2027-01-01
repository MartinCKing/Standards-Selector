
"CSA active health care catalogue reference importer, public metadata only."
from contextlib import closing
import argparse, datetime as dt, gzip, hashlib, json, math, re, sqlite3
from pathlib import Path
from urllib.parse import urljoin,urlsplit,urlunsplit
NAME='CSA'
SOURCE='Standards_CSA.csv'
CATALOGUE='https://store.csastandards.org/store/health-care-and-well-being/'
FIELDS='id,acronym,designation,title,abstract,link,source'
PRODUCT_TYPES={'Codes and Standards','Amendments, Redlines, Supplementary'}
INACTIVE=re.compile(r'^(?:withdrawn|superseded|obsolete|draft|coming soon|forthcoming|pre[- ]?order|new work started)\b',re.I)
def clean(s): return ' '.join(s.split())
def norm(s):
    p=urlsplit(s)
    return urlunsplit((p.scheme.lower(),(p.hostname or '').lower(),p.path.rstrip('/'),p.query,''))
def product_url(link):
    p=urlsplit(link)
    return p.scheme=='https' and p.hostname in {'store.csastandards.org','www.csagroup.org','store.csagroup.org'} and not p.username and not p.password and bool(re.fullmatch(r'/store/product/[^/]+/?',p.path))

def read_reference(path,now=None):
    if not path.is_file(): raise ValueError('Fresh CSA-reference.json required; capture complete active catalogue in browser')
    if path.stat().st_size>5_000_000: raise ValueError('Reference unexpectedly large')
    data=json.loads(path.read_text(encoding='utf-8-sig'))
    if not isinstance(data,dict) or data.get('format')!=1 or data.get('source')!=SOURCE or data.get('source_url')!=CATALOGUE:
        raise ValueError('Incorrect CSA reference format or source')
    now=now or dt.datetime.now(dt.timezone.utc)
    def stamp(value):
        t=dt.datetime.fromisoformat(value.replace('Z','+00:00'))
        if t.tzinfo is None or not -dt.timedelta(minutes=10)<=now-t<=dt.timedelta(days=7):
            raise ValueError('CSA reference more than seven days old or invalid capture time; capture a fresh catalogue')
        return t
    captured=stamp(data['captured_at'])
    total=data.get('total'); size=data.get('page_size'); pages=data.get('pages')
    if type(total) is not int or not 50<=total<=10000 or size!=100 or not isinstance(pages,list) or len(pages)!=math.ceil(total/size):
        raise ValueError('Incomplete or invalid reference pagination')
    records=[]; seen=set(); last_time=None
    for n,p in enumerate(pages,1):
        if not isinstance(p,dict) or p.get('page')!=n or p.get('total')!=total or p.get('page_size')!=size or p.get('selected_filters')!=['status_en:Active'] or p.get('newest_only') is not False:
            raise ValueError(f'Incorrect filters or pagination on reference page {n}')
        t=stamp(p['captured_at'])
        if (last_time and t<last_time) or abs(captured-t)>dt.timedelta(hours=2):
            raise ValueError('Mixed capture sessions or page times out of order')
        last_time=t
        batch=p.get('records')
        if not isinstance(batch,list) or len(batch)!=min(size,total-(n-1)*size):
            raise ValueError(f'Incorrect record count on reference page {n}')
        for c in batch:
            if not isinstance(c,dict) or not all(isinstance(c.get(k),str) and clean(c[k]) for k in ('designation','title','link','type','status')):
                raise ValueError(f'Incomplete metadata on page {n}')
            if not product_url(c['link']) or c['status'] not in ('active','excluded'):
                raise ValueError(f'Invalid product URL or status on page {n}')
            if any(len(c[k])>5000 for k in ('designation','title','link','type','status')): raise ValueError('Oversized metadata')
            key=norm(c['link'])
            if key in seen: raise ValueError('Repeated product link in reference: '+key)
            seen.add(key)
            row={k:clean(c[k]) for k in ('designation','title','link','type','status')}
            raw_date=c.get('publication_date','')
            if isinstance(raw_date,str) and re.fullmatch(r'(?:18|19|20)\d{2}(?:-\d{2}(?:-\d{2})?)?',raw_date):
                try:
                    parts=raw_date.split('-');dt.date(int(parts[0]),int(parts[1]) if len(parts)>1 else 1,int(parts[2]) if len(parts)>2 else 1);row['publication_date']=raw_date
                except ValueError:pass
            if INACTIVE.search(row['designation']) or INACTIVE.search(row['title']): row['status']='excluded'
            records.append(row)
    if len(records)!=total or captured<last_time: raise ValueError('Incomplete catalogue reference')
    return records,len(pages),captured.isoformat()

def select_rows(cards):
    rows=[]
    for c in cards:
        if c['status']!='active' or c['type'] not in PRODUCT_TYPES: continue
        designation=c['designation']
        rows.append((designation.split()[0],designation,c['title'],('Publication date: '+c['publication_date']+'; ' if c.get('publication_date') else '')+'Visit the link for more information',c['link'],SOURCE))
    if len(rows)<50: raise ValueError('Unexpectedly few active standards and amendments')
    if len({clean(r[1]).casefold() for r in rows})!=len(rows): raise ValueError('Duplicate designation')
    return rows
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

def prepare(dbpath,out,old,rows,inactive,replace_scope=False):
    key=lambda row: clean(row[1]).casefold()
    if not rows or any(len(row)!=6 or row[5]!=SOURCE for row in rows): raise ValueError("Invalid catalogue records")
    new={key(r):r for r in rows}
    for prev in old:
        ident=key(prev[1:]);row=new.get(ident)
        if row and norm(row[4])==norm(prev[5]) and row[2]==prev[3] and not row[3].startswith('Publication date:') and prev[4].startswith('Publication date:'):
            new[ident]=(*row[:3],prev[4],*row[4:])
    if len(new)!=len(rows): raise ValueError("Duplicate current record identity")
    oldkeys={key(r[1:]) for r in old}
    removed=[r for r in old if key(r[1:]) not in new]
    unconfirmed=sum(norm(r[5]) not in inactive for r in removed)
    if not replace_scope and unconfirmed>max(3,int(len(old)*0.15)):
        raise ValueError(f"Too many unconfirmed removals: {unconfirmed}; review required")
    if not replace_scope and len(new)<max(1,int((len(old)-sum(norm(r[5]) in inactive for r in old))*0.80)):
        raise ValueError("Catalogue unexpectedly small")
    report={"new":0,"updated":0,"removed":0,"unchanged":0,"explicitly_inactive":len(inactive)}
    changes=[]
    with closing(sqlite3.connect(dbpath.resolve().as_uri()+"?mode=ro",uri=True)) as src, closing(sqlite3.connect(out/"public.sqlite3")) as db:
        if src.execute("PRAGMA integrity_check").fetchall()!=[("ok",)]: raise ValueError("Input integrity failed")
        src.backup(db)
        other=db.execute("SELECT * FROM standards WHERE source<>? ORDER BY id",(SOURCE,)).fetchall()
        # Keep stable IDs for matching current records; deduplicate legacy rows.
        used=set()
        for prev in old:
            ident=key(prev[1:])
            if ident not in new or ident in used:
                db.execute("DELETE FROM standards WHERE id=? AND source=?",(prev[0],SOURCE))
                report["removed"]+=1
                changes.append({"change":"removed","before":list(prev[1:])})
            else:
                used.add(ident); row=new[ident]
                if tuple(prev[1:])!=row:
                    db.execute("UPDATE standards SET acronym=?,designation=?,title=?,abstract=?,link=? WHERE id=? AND source=?",(*row[:5],prev[0],SOURCE))
                    report["updated"]+=1;changes.append({"change":"updated","before":list(prev[1:]),"after":list(row)})
                else: report["unchanged"]+=1
        for ident,row in new.items():
            if ident not in used:
                db.execute("INSERT INTO standards(acronym,designation,title,abstract,link,source) VALUES(?,?,?,?,?,?)",row)
                report["new"]+=1;changes.append({"change":"new","after":list(row)})
        if db.execute("SELECT * FROM standards WHERE source<>? ORDER BY id",(SOURCE,)).fetchall()!=other:
            raise ValueError("Another catalogue changed")
        active=db.execute("SELECT acronym,designation,title,abstract,link,source FROM standards WHERE source=?",(SOURCE,)).fetchall()
        if len(active)!=len(new) or {key(r):r for r in active}!=new: raise ValueError("Source reconciliation failed")
        changed=sum(report[x] for x in ("new","updated","removed"))
        if changed:
            db.execute("INSERT OR REPLACE INTO metadata(key,value) VALUES('exported_utc',?)",(dt.datetime.now(dt.timezone.utc).isoformat(),))
        db.commit()
        (out/"search-index.json.gz").write_bytes(gzip.compress(json.dumps(payload(db),ensure_ascii=False,separators=(",",":")).encode(),mtime=0))
    verify(out)
    (out/"catalogue-changes.json").write_text(json.dumps(changes,ensure_ascii=False,indent=2),encoding="utf-8")
    return changed,report


def main():
    p=argparse.ArgumentParser(description='CSA independent catalogue updater')
    p.add_argument('--db',type=Path,default=Path('public.sqlite3'))
    p.add_argument('--output',type=Path,required=True)
    p.add_argument('--verify-only',action='store_true')
    p.add_argument('--reference',type=Path,default=Path('CSA-reference.json'))
    p.add_argument('--replace-scope',action='store_true',help='Manually approved change of legacy source scope')
    a=p.parse_args()
    if a.verify_only: verify(a.output);return
    a.output.mkdir(parents=True,exist_ok=True)
    identity=hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
    result={'name':NAME,'source':SOURCE,'catalogue':CATALOGUE,'mode':'local-reference-active-health-care-and-well-being','existing':0,'found':0}
    report={'eligible':False,'changed':0,'adapter_id':identity,'sources':[result]}
    try:
        with closing(sqlite3.connect(a.db.resolve().as_uri()+'?mode=ro',uri=True)) as db:
            old=db.execute(f'SELECT {FIELDS} FROM standards WHERE source=? ORDER BY id',(SOURCE,)).fetchall()
        result['existing']=len(old)
        cards,pages,captured=read_reference(a.reference)
        rows=select_rows(cards)
        keys={clean(r[1]).casefold() for r in rows}
        missing=[dict(designation=r[2],title=r[3],link=r[5]) for r in old if clean(r[2]).casefold() not in keys]
        (a.output/'csa-active-products.json').write_text(json.dumps(cards,ensure_ascii=False,indent=2),encoding='utf-8')
        (a.output/'legacy-not-in-current-scope.json').write_text(json.dumps(missing,ensure_ascii=False,indent=2),encoding='utf-8')
        old_map={clean(r[2]).casefold():tuple(r[1:]) for r in old}
        proposed=[]
        for r in rows:
            k=clean(r[1]).casefold()
            if k not in old_map: proposed.append({'change':'new','after':list(r)})
            elif old_map[k]!=r: proposed.append({'change':'updated','before':list(old_map[k]),'after':list(r)})
        proposed.extend({'change':'absent_from_active_scope','before':list(r[1:])} for r in old if clean(r[2]).casefold() not in keys)
        (a.output/'proposed-changes.json').write_text(json.dumps(proposed,ensure_ascii=False,indent=2),encoding='utf-8')
        result.update(found=len(rows),raw_products=len(cards),pages=pages,reference_captured_utc=captured,legacy_not_in_scope=len(missing),manual_scope_replacement=a.replace_scope)
        changed,counts=prepare(a.db,a.output,old,rows,set(),a.replace_scope)
        result.update(counts,status='validated')
        report.update(eligible=True,changed=changed)
        (a.output/'approval.json').write_text(json.dumps({'source':SOURCE,'adapter_id':identity},sort_keys=True)+'\n',encoding='utf-8')
    except Exception as exc:
        result.update(status='blocked; existing retained',error=str(exc))
        for n in ('public.sqlite3','search-index.json.gz','approval.json'):
            (a.output/n).unlink(missing_ok=True)
    (a.output/'update-report.json').write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding='utf-8')
    print(json.dumps(result,ensure_ascii=False,indent=2))
if __name__=='__main__': main()

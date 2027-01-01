'''CIOMS official public catalogue updater (metadata only).'''
from contextlib import closing
import argparse, datetime as dt, gzip, hashlib, json, re, sqlite3, time
from pathlib import Path
from urllib.parse import urljoin, urlsplit, urlunsplit
from urllib.request import Request, urlopen
from urllib.error import HTTPError, URLError
from lxml import html

NAME = 'CIOMS'
SOURCE = 'Guidance_CIOMS.csv'
CATALOGUE = 'https://cioms.ch/publications/'
FIELDS = 'id,acronym,designation,title,abstract,link,source'
# Only explicit status labels, not mentions of drafts or withdrawals in a title.
INACTIVE = re.compile(r'^(?:coming soon|forthcoming|not yet published|withdrawn|superseded|obsolete|draft(?: for consultation)?|cancelled)(?:\b)|\((?:withdrawn|superseded|obsolete|draft|cancelled)\)\s*$', re.I)
PAGE = re.compile(r'^/publications/(?:page/(\d+)/?)?$')

def clean(s):
    return ' '.join(s.split())

def repair_link(url):
    # CIOMS has old WordPress links prefixed with /https/ciomsch/.
    # Repair only the observed, same-origin malformed prefix.
    p=urlsplit(url)
    if official(url) and p.path.startswith('/https/ciomsch/'):
        return urlunsplit(('https','cioms.ch','/'+p.path[len('/https/ciomsch/'):],p.query,p.fragment))
    return url

def norm(url):
    p = urlsplit(repair_link(url))
    host = p.hostname.lower() if p.hostname else ''
    if host == 'www.cioms.ch': host = 'cioms.ch'
    return urlunsplit(('https' if host=='cioms.ch' else p.scheme.lower(), host, p.path.rstrip('/'), p.query, ''))

def official(url):
    p=urlsplit(url)
    return p.scheme in ('http','https') and p.hostname in ('cioms.ch','www.cioms.ch') and not p.username and not p.password

def fetch(url):
    for attempt in range(3):
        try:
            req=Request(url,headers={'User-Agent':'StandardsSelector-CatalogueMonitor/1.0','Accept':'text/html,application/xhtml+xml'})
            with urlopen(req,timeout=45) as r:
                if not official(r.geturl()) or 'html' not in r.headers.get('Content-Type','').lower():
                    raise ValueError('Unexpected catalogue response')
                data=r.read(8_000_001)
                if len(data)>8_000_000: raise ValueError('Oversized catalogue page')
                return html.fromstring(data),r.geturl()
        except HTTPError as e:
            if e.code not in (429,500,502,503,504) or attempt==2: raise
            delay=e.headers.get('Retry-After','')
            time.sleep(max(15, min(120,int(delay))) if delay.isdigit() else 15*(attempt+1))
        except (URLError,TimeoutError):
            if attempt==2: raise
            time.sleep(10*(attempt+1))

def has_class(name):
    return "contains(concat(' ',normalize-space(@class),' '),' "+name+" ')"

def parse_page(tree,base,number):
    match=PAGE.fullmatch(urlsplit(base).path)
    if not official(base) or not match or int(match.group(1) or 1)!=number:
        raise ValueError(f'Unexpected catalogue page URL: {base}')
    current=tree.xpath('//*[@aria-current="page" and '+has_class('page-numbers')+']')
    if len(current)!=1 or clean(current[0].text_content())!=str(number):
        raise ValueError(f'Missing or incorrect pagination marker on page {number}')
    pages={number}
    for a in tree.xpath('//a[@href and '+has_class('page-numbers')+']'):
        link=urljoin(base,a.get('href'))
        m=PAGE.fullmatch(urlsplit(link).path)
        if official(link) and m: pages.add(int(m.group(1) or 1))
    cards=tree.xpath('//*['+has_class('recent-book-block')+']')
    if not cards: raise ValueError(f'No publication cards on page {number}')
    records=[]
    for c in cards:
        anchors=c.xpath('.//h3/a[@href]')
        if len(anchors)!=1: raise ValueError('Invalid CIOMS publication card')
        a=anchors[0]; title=clean(a.text_content()); original_link=urljoin(base,a.get('href')); link=repair_link(original_link)
        years=c.xpath('.//*['+has_class('year-home')+']//span')
        year=clean(years[0].text_content()) if years else ''
        if not title or not official(link) or not re.fullmatch(r'\d{4}',year):
            raise ValueError(f'Incomplete publication metadata on page {number}: {title}')
        statuses=[clean(x.text_content()) for x in c.xpath('.//*['+has_class('publication-status')+' or '+has_class('status')+']')]
        inactive=bool(INACTIVE.search(title) or any(INACTIVE.search(x) for x in statuses))
        if not inactive and ('/https/' in urlsplit(link).path or PAGE.fullmatch(urlsplit(link).path)):
            raise ValueError(f'Invalid published product link: {link}')
        record={'title':title,'year':year,'link':link,'status':'excluded' if inactive else 'listed'}
        if original_link!=link:
            record['original_link']=original_link
            print(f'Repaired catalogue link: {original_link} -> {link}',flush=True)
        records.append(record)
    return max(pages),records

def crawl():
    records=[]; seen=set(); count=None; total=None
    for n in range(1,101):
        if n>1: time.sleep(1.5)
        url=CATALOGUE if n==1 else CATALOGUE+f'page/{n}/'
        tree,base=fetch(url)
        last,batch=parse_page(tree,base,n)
        if n==1: total=last; count=len(batch)
        if total!=last or total>100: raise ValueError('Catalogue pagination changed during extraction')
        if (n<total and len(batch)!=count) or (n==total and not 1<=len(batch)<=count):
            raise ValueError(f'Unexpected card count on page {n}: {len(batch)}')
        for row in batch:
            key=(norm(row['link']),row['year'])
            if key in seen: raise ValueError(f'Repeated record across catalogue: {key}')
            seen.add(key); records.append(row)
        print(f"CIOMS page {n}/{total}: {len(batch)} cards; {len(records)} unique",flush=True)
        if n==total: return records,total
    raise ValueError('Catalogue page limit reached')

def extract():
    for attempt in range(2):
        try:
            cards,pages=crawl()
            break
        except ValueError:
            if attempt: raise
            print('Catalogue consistency check failed; retrying after 20 seconds',flush=True)
            time.sleep(20)
    active=[('CIOMS',r['year']+' | CIOMS Publication',r['title'],r['year'],r['link'],SOURCE) for r in cards if r['status']=='listed']
    inactive={(norm(r['link']),r['year']) for r in cards if r['status']=='excluded'}
    if not active: raise ValueError('No published publications')
    return active,inactive,cards,pages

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

def prepare(dbpath,out,old,rows,inactive):
    # The catalogue can list distinct publication years with the same product URL.
    key=lambda row: (norm(row[4]),row[3])
    if not rows or any(len(row)!=6 or row[5]!=SOURCE for row in rows): raise ValueError("Invalid catalogue records")
    new={key(r):r for r in rows}
    if len(new)!=len(rows): raise ValueError("Duplicate current record identity")
    oldkeys={key(r[1:]) for r in old}
    removed=[r for r in old if key(r[1:]) not in new]
    unconfirmed=sum(key(r[1:]) not in inactive for r in removed)
    if unconfirmed>max(3,int(len(old)*0.15)):
        raise ValueError(f"Too many unconfirmed removals: {unconfirmed}; review required")
    if len(new)<max(1,int((len(old)-sum(key(r[1:]) in inactive for r in old))*0.80)):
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
    p=argparse.ArgumentParser(description='CIOMS independent catalogue updater')
    p.add_argument('--db',type=Path,default=Path('public.sqlite3'))
    p.add_argument('--output',type=Path,required=True)
    p.add_argument('--verify-only',action='store_true')
    a=p.parse_args()
    if a.verify_only: verify(a.output);return
    a.output.mkdir(parents=True,exist_ok=True)
    identity=hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
    result={'name':NAME,'source':SOURCE,'catalogue':CATALOGUE,'mode':'official-public-catalogue','existing':0,'found':0}
    report={'eligible':False,'changed':0,'adapter_id':identity,'sources':[result]}
    try:
        with closing(sqlite3.connect(a.db.resolve().as_uri()+'?mode=ro',uri=True)) as db:
            old=db.execute(f'SELECT {FIELDS} FROM standards WHERE source=? ORDER BY id',(SOURCE,)).fetchall()
        result['existing']=len(old)
        if not old: raise ValueError('Existing database source not found')
        rows,inactive,cards,pages=extract()
        result.update(found=len(rows),pages=pages,raw_cards=len(cards),excluded=len(inactive),repaired_links=sum('original_link' in r for r in cards))
        (a.output/'cioms-catalogue.json').write_text(json.dumps(cards,ensure_ascii=False,indent=2),encoding='utf-8')
        changed,counts=prepare(a.db,a.output,old,rows,inactive)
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

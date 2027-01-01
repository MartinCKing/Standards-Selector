"""Read ICH's public guideline directory and update the existing public catalogue."""
from __future__ import annotations
import argparse, gzip, json, re, sqlite3, time, urllib.request
from collections import Counter
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urljoin, urlsplit, urlunsplit, unquote, quote
from bs4 import BeautifulSoup

BASE = 'https://ich.org/guidelines-products/guidelines-products-search-results-page/'
SOURCE = 'Guidance_ICH.csv'
# ICH announced that the November 2026 Q1 replaces these seven guidelines.
# https://ich.org/ich-publishes-new-q1-guideline-on-stability-testing-of-medicines/
KNOWN_SUPERSEDED = {f'https://ich.org/guidelines/{code}/' for code in ('q1a','q1b','q1c','q1d','q1e','q1f','q5c')}
HOSTS = {'ich.org','www.ich.org','database.ich.org','admin.ich.org'}
EXT = re.compile(r'\.(?:pdf|docx?|xlsx?|pptx?|zip|csv|xml|txt|mp4|webm|mp3|xsd|rtf|ods|odt|odp|xlsm|docm|pptm)$', re.I)
CODE = re.compile(r'\b[QSEM]\d+(?:[A-Z]\d*)?(?:\(R\d+\))?(?:/[QSEM]\d+[A-Z]?)?(?:\s+Annex\s+\d+)?',re.I)


def tidy(s): return ' '.join(str(s).split())


def canonical(raw, base=BASE):
    p=urlsplit(urljoin(base,raw))
    host=p.hostname or ''
    if host=='www.ich.org': host='ich.org'
    path=p.path or '/'
    if path.startswith(('/guidelines/','/guidelines-under-development/')) and not EXT.search(path): path=path.rstrip('/')+'/'
    # Keep file path case, query parameters and meaningful legacy anchors.
    return urlunsplit((p.scheme.lower(),host,path,p.query,p.fragment))


def fetch(url):
    for attempt in range(3):
        try:
            req=urllib.request.Request(url,headers={'User-Agent':'Standards-Selector ICH catalogue updater/1.0','Accept':'text/html','Cache-Control':'no-cache'})
            with urllib.request.urlopen(req,timeout=50) as r:
                if urlsplit(r.url).hostname not in HOSTS: raise ValueError('Unexpected redirect: '+r.url)
                return r.read()
        except (OSError,TimeoutError):
            if attempt==2: raise
            time.sleep(2**attempt)


def parse_index(html, url=BASE):
    soup=BeautifulSoup(html,'html.parser')
    m=re.search(r'Showing\s+([\d,]+)\s+results?',tidy(soup.get_text(' ',strip=True)),re.I)
    if not m: raise ValueError('ICH advertised result count not found')
    expected=int(m[1].replace(',',''))
    result={}
    # Harmonised and in-process entries have separate official URL prefixes.
    # There are repeated status-specific cards sharing the same URL. Do not infer statuses from these cards.
    for a in soup.select('h2 a[href],h3 a[href],h4 a[href],h5 a[href],a[href]'):
        href=canonical(a['href'],url); p=urlsplit(href)
        if p.hostname not in HOSTS or not re.fullmatch(r'/guidelines(?:-under-development)?/[^/]+/',p.path): continue
        title=tidy(a.get_text(' ',strip=True))
        if not title or title.lower()=='read more' or not CODE.search(title): continue
        result.setdefault(href,title)
    if not result: raise ValueError('No guideline cards extracted')
    return expected,result


def discover():
    found={}; expected=None
    for i in range(1,101):
        url=BASE if i==1 else f'{BASE}page/{i}/'
        count, rows=parse_index(fetch(url),url)
        if expected is None:
            expected=count
            if expected<50: raise ValueError('Unexpectedly small ICH directory')
        elif count!=expected: raise ValueError('Directory count changed while extracting')
        if set(found)&set(rows): raise ValueError('Repeated guideline links between pages; incomplete or changing directory')
        found.update(rows)
        print(f'ICH index page {i}: {len(found)}/{expected} unique links',flush=True)
        if len(found)==expected: break
        if len(found)>expected: raise ValueError('Too many unique guideline links')
        time.sleep(.6)
    if len(found)!=expected: raise ValueError('Incomplete directory')
    if not set('QSEM') <= {CODE.search(title).group()[0].upper() for title in found.values()}: raise ValueError('Not all four ICH topic categories were found')
    return found


def extract_code(text):
    m=CODE.search(text)
    return m.group(0).upper() if m else ''


def parse_detail(html,url,card_title):
    soup=BeautifulSoup(html,'html.parser')
    root=soup.find('main') or soup
    # Superseded pages may use H2 instead of H1. Match the actual indexed title
    # or guideline code rather than confusing related result cards with the page.
    headings=root.find_all(['h1','h2'])
    h=next((x for x in headings if norm(x.get_text(' ',strip=True))==norm(card_title)),None)
    if h is None:
        expected=re.sub(r'\(R\d+\)','',extract_code(card_title))
        h=next((x for x in headings if expected and re.sub(r'\(R\d+\)','',extract_code(x.get_text(' ',strip=True)))==expected),None)
    if h is None: raise ValueError('Missing guideline detail heading: '+url)
    title=tidy(h.get_text(' ',strip=True))
    if not extract_code(title): raise ValueError('Unexpected guideline detail heading: '+title)
    # The official superseded banner appears as the first following heading.
    # Never infer this from repeated status badges in related guideline cards.
    next_heading=h.find_next(['h1','h2','h3','h4'])
    if next_heading and tidy(next_heading.get_text(' ',strip=True)).casefold() in ('superseded','withdrawn'):
        return {}
    # Prefer the authoritative detail page labels, not the index card's repeated status text.
    body=tidy(root.get_text(' ',strip=True)); body=re.split(r'\bQ\+A number:',body,maxsplit=1,flags=re.I)[0]
    num=re.search(r'Guideline number:\s*([^:]{1,80}?)(?=\s+(?:Status:|Adopted|Draft|Step\s|$))',body,re.I)
    code=extract_code(num[1]) if num else extract_code(card_title)
    code=code or extract_code(title)
    status=re.search(r'\bStatus:\s*(.{1,100}?)(?=\s+(?:Adopted\s*\(|Draft\s|Endorsed\s|The\s|This\s|Guideline\s|Date:|Q\+A\s)|$)',body,re.I)
    # Only recognize known ICH step labels or explicit superseded status; avoid attaching later section statuses.
    sm=re.search(r'\b(?:Implementation|Harmonisation|Regulatory consultation|Public consultation|Adoption|Consensus building|Draft|Superseded|Withdrawn)(?:\s*\(Step\s*[^)]{1,12}\))?',status[1],re.I) if status else None
    adopted=re.search(r'Adopted\s*\(Step\s*4\):\s*(\d{1,2}\s+[A-Za-z]+\s+\d{4})',body,re.I)
    # Status metadata is page-level only. Never label every attachment as an approved guideline.
    if sm and sm[0].casefold() in ('superseded','withdrawn'): return {}
    info=[]
    if sm: info.append('ICH status: '+sm[0])
    if adopted:
        try: info.append('Adoption date: '+datetime.strptime(adopted[1],'%d %B %Y').date().isoformat())
        except ValueError: info.append('Adopted (Step 4): '+adopted[1])
    result={url:('ICH','ICH '+code,title,'; '.join(info) or 'Visit the ICH guideline page for details',url,SOURCE)}
    for a in root.select('a[href]'):
        link=canonical(a['href'],url); p=urlsplit(link)
        if p.scheme!='https' or p.hostname not in HOSTS or not EXT.search(unquote(p.path)): continue
        if not (p.path.startswith('/wp-content/uploads/') or p.path.startswith('/sites/default/files/')): continue
        label=tidy(a.get_text(' ',strip=True))
        if not label or label.lower() in ('download','click here','read more','view','file'):
            label=tidy(a.get('title') or a.get('aria-label') or unquote(p.path.rsplit('/',1)[-1]))
        section=a.find_previous(['h2','h3','h4','h5'])
        section_name=tidy(section.get_text(' ',strip=True)) if section else ''
        if not label or re.search(r'\b(?:superseded|withdrawn)\b',label,re.I) or re.match(r'^(?:superseded|withdrawn)\b',section_name,re.I): continue
        doc_code=extract_code(label) or code
        result.setdefault(link,('ICH','ICH '+doc_code,label,'Supporting document listed on '+title,link,SOURCE))
    return result


def read_detail(url,title):
    """Retry bad HTTP responses AND malformed detail HTML before declaring unavailable."""
    for attempt in range(3):
        try:
            return parse_detail(fetch(url),url,title)
        except (OSError,TimeoutError,ValueError) as exc:
            if attempt==2: raise
            print(f'Detail retry {attempt+1}/2 for {url}: {exc}',flush=True)
            time.sleep(3*(attempt+1))


def extract():
    pages=discover(); documents={}; attachment_count=0; failed=[]; superseded=[]
    # An occasional inaccessible historical page must not delete or block the rest
    # of the catalogue. A systemic outage still prevents publication.
    limit=min(5,max(1,len(pages)//20))
    for i,(url,title) in enumerate(pages.items(),1):
        if url in KNOWN_SUPERSEDED:
            superseded.append({'url':url,'title':title,'reason':'Official ICH Q1 replacement announcement'})
            print(f'ICH guideline {i}/{len(pages)} excluded: superseded by Q1: {url}',flush=True)
            continue
        try:
            rows=read_detail(url,title)
        except (OSError,TimeoutError,ValueError) as exc:
            failure={'url':url,'title':title,'error':str(exc)}
            failed.append(failure)
            print(f'::warning::ICH guideline {i}/{len(pages)} unavailable; historical data retained: {url}: {exc}',flush=True)
            if len(failed)>limit: raise ValueError(f'Too many inaccessible guideline detail pages ({len(failed)} > {limit}); no database update') from exc
            continue
        if not rows:
            superseded.append({'url':url,'title':title,'reason':'Official superseded or withdrawn status on detail page'})
            print(f'ICH guideline {i}/{len(pages)} excluded: superseded/withdrawn: {url}',flush=True)
            continue
        attachment_count+=len(rows)-1
        for link,row in rows.items(): documents.setdefault(link,row)
        print(f'ICH guideline {i}/{len(pages)}: {len(rows)-1} attachments; {len(documents)} unique records',flush=True)
        time.sleep(.75)
    if failed: raise ValueError(f'{len(failed)} current guideline detail pages could not be verified; refusing to prune or publish an incomplete catalogue')
    if attachment_count<150 or len(documents)<300: raise ValueError('Too few supporting documents; verify live extraction layout')
    print(f'ICH detail scan finished: {len(pages)-len(failed)-len(superseded)} eligible; {len(superseded)} superseded/withdrawn excluded; {len(failed)} unavailable',flush=True)
    return list(documents.values()),len(pages),failed,superseded


def norm(s): return re.sub(r'[^a-z0-9]','',tidy(s).lower())

def filename(url):
    return unquote(urlsplit(url).path.rsplit('/',1)[-1])


def migration_signature(url):
    return norm(filename(url))


def same_migrated_filename(old_url,new_url):
    # Compare old filename with new filename directly, or with its percent escapes
    # stripped of '%' (observed on the new site), without erasing any date digits.
    old=filename(old_url); new=filename(new_url)
    return old.casefold()==new.casefold() or quote(old,safe='._-').replace('%','').casefold()==new.casefold()


def verify_pair(out):
    with closing(sqlite3.connect((out/'public.sqlite3').resolve().as_uri()+'?mode=ro',uri=True)) as db:
        if db.execute('PRAGMA integrity_check').fetchall()!=[('ok',)]: raise ValueError('SQLite failed integrity check')
        rows=[list(r) for r in db.execute("SELECT id,acronym,designation,title,'',link,source FROM standards ORDER BY id")]
        stamp=db.execute("SELECT value FROM metadata WHERE key='exported_utc'").fetchone()[0]
    with gzip.open(out/'search-index.json.gz','rt',encoding='utf-8') as f: preview=json.load(f)
    if preview!={'format':1,'exported':stamp,'rows':rows}: raise ValueError('Fast-load index does not match SQLite')
    return len(rows)


def prepare(db_path,out,records,pages,failures=(),superseded=()):
    out.mkdir(parents=True,exist_ok=True); dbfile=out/'public.sqlite3'
    if dbfile.exists() or dbfile.resolve()==db_path.resolve(): raise ValueError('Use a fresh output directory')
    incoming={canonical(r[4]):tuple(r) for r in records}
    if not incoming or len(incoming)!=len(records) or any(r[0]!='ICH' or r[5]!=SOURCE for r in records): raise ValueError('Invalid extracted records')
    if failures: raise ValueError('Cannot synchronize current catalogue with unresolved detail failures')
    page_links={url for url in incoming if re.fullmatch(r'/guidelines(?:-under-development)?/[^/]+/',urlsplit(url).path)}
    if len(page_links)!=pages-len(superseded) or pages<50 or len(incoming)<300: raise ValueError('Incomplete current catalogue; no pruning allowed')
    if page_links & KNOWN_SUPERSEDED: raise ValueError('Superseded guideline found in current input')
    changes=[]; report=dict(guideline_pages=pages,detail_pages_verified=pages-len(failures)-len(superseded),detail_pages_unavailable=len(failures),superseded_excluded=len(superseded),extracted=len(records),new=0,updated=0,migrated=0,unchanged=0,removed=0,possible_duplicates=0)
    with closing(sqlite3.connect(db_path.resolve().as_uri()+'?mode=ro',uri=True)) as src, closing(sqlite3.connect(dbfile)) as db:
        if src.execute('PRAGMA quick_check').fetchall()!=[('ok',)]: raise ValueError('Invalid input database')
        src.backup(db)
        old=db.execute('SELECT id,acronym,designation,title,abstract,link,source FROM standards WHERE source=? ORDER BY id',(SOURCE,)).fetchall()
        if not old: raise ValueError('Existing ICH source not found')
        if len(incoming)<len(old)*0.75: raise ValueError('Catalogue shrank by more than 25%; review before replacing ICH records')
        previous={}
        for row in old: previous.setdefault(canonical(row[5]),[]).append(row)
        others=db.execute('SELECT * FROM standards WHERE source<>? ORDER BY id',(SOURCE,)).fetchall()
        report['total_before']=len(old)+len(others); matched=set()
        signatures=Counter((norm(r[2]),migration_signature(r[4])) for r in incoming.values())
        for link,r in incoming.items():
            hits=previous.get(link,[])
            # Keep the oldest row ID for duplicate existing URLs; prune the extras below.
            prior=hits[0] if hits else None; migrated=False
            if prior is None and '/wp-content/uploads/' in link:
                title_key=norm(r[2]); sig=migration_signature(link)
                candidates=[v for k,group in previous.items() for v in group if k not in incoming and v[0] not in matched and urlsplit(v[5]).hostname=='database.ich.org' and norm(v[3])==title_key]
                # Match only unique title AND filename, with no ambiguous old/new collisions.
                exact=[v for v in candidates if same_migrated_filename(v[5],link)]
                if len(exact)==1 and signatures[(title_key,sig)]==1:
                    prior=exact[0]; migrated=True
                elif candidates:
                    report['possible_duplicates']+=1
                    changes.append({'change':'possible_migration_replaced','incoming':r,'existing':[v[1:] for v in candidates]})
            if prior is None:
                db.execute('INSERT INTO standards(acronym,designation,title,abstract,link,source) VALUES(?,?,?,?,?,?)',r); report['new']+=1; changes.append({'change':'new','after':r})
            else:
                if prior[0] in matched: raise ValueError('Ambiguous existing record update')
                matched.add(prior[0])
                if tuple(prior[1:])!=r:
                    db.execute('UPDATE standards SET acronym=?,designation=?,title=?,abstract=?,link=? WHERE id=? AND source=?',(*r[:5],prior[0],SOURCE)); report['updated']+=1
                    if migrated: report['migrated']+=1
                    changes.append({'change':'migrated' if migrated else 'updated','before':prior[1:],'after':r})
                else: report['unchanged']+=1
        for v in old:
            if v[0] not in matched:
                db.execute('DELETE FROM standards WHERE id=? AND source=?',(v[0],SOURCE))
                report['removed']+=1; changes.append({'change':'removed_not_in_current_catalogue','record':v[1:]})
        if db.execute('SELECT * FROM standards WHERE source<>? ORDER BY id',(SOURCE,)).fetchall()!=others: raise ValueError('Other agency rows changed')
        report['total_after']=db.execute('SELECT count(*) FROM standards').fetchone()[0]
        if report['total_after']!=report['total_before']+report['new']-report['removed']: raise ValueError('Row count reconciliation failed')
        if report['new']+report['updated']+report['removed']:
            db.execute("INSERT OR REPLACE INTO metadata(key,value) VALUES('exported_utc',?)",(datetime.now(timezone.utc).isoformat(),))
        active=db.execute('SELECT acronym,designation,title,abstract,link,source FROM standards WHERE source=?',(SOURCE,)).fetchall()
        if len(active)!=len(incoming) or {canonical(r[4]):tuple(r) for r in active}!=incoming: raise ValueError('ICH records do not match official current extraction')
        stamp=db.execute("SELECT value FROM metadata WHERE key='exported_utc'").fetchone()[0]; db.commit()
        preview={'format':1,'exported':stamp,'rows':[list(r) for r in db.execute("SELECT id,acronym,designation,title,'',link,source FROM standards ORDER BY id")]}
    (out/'search-index.json.gz').write_bytes(gzip.compress(json.dumps(preview,ensure_ascii=False,separators=(',',':')).encode(),mtime=0)); verify_pair(out)
    (out/'update-report.json').write_text(json.dumps(report,indent=2),encoding='utf-8')
    (out/'ICH-changes.json').write_text(json.dumps(changes,ensure_ascii=False,indent=2),encoding='utf-8')
    (out/'ICH-unavailable.json').write_text(json.dumps(list(failures),ensure_ascii=False,indent=2),encoding='utf-8')
    (out/'ICH-superseded.json').write_text(json.dumps(list(superseded),ensure_ascii=False,indent=2),encoding='utf-8')
    return report


def main():
    p=argparse.ArgumentParser(description=__doc__); p.add_argument('--db',type=Path,default=Path('public.sqlite3')); p.add_argument('--output',type=Path,required=True); p.add_argument('--verify-only',action='store_true'); a=p.parse_args()
    if a.verify_only: verify_pair(a.output); return
    if not a.db.is_file(): raise FileNotFoundError(a.db)
    records,pages,failures,superseded=extract(); print(json.dumps(prepare(a.db,a.output,records,pages,failures,superseded),indent=2))

if __name__=='__main__': main()








"""AAMI public metadata catalogue. No login, private API or standards PDFs."""
from contextlib import closing
from collections import defaultdict
import argparse, datetime as dt, gzip, hashlib, io, json, re, sqlite3, time
from pathlib import Path
from urllib.parse import urljoin, urlsplit, parse_qs
from urllib.request import Request, urlopen
from urllib.error import HTTPError
from lxml import html
from pypdf import PdfReader

NAME = 'AAMI'
SOURCE = 'Standards_AAMI.csv'
CATALOGUE = 'https://esubscription.aami.org/GetDocumentList.aspx'
DIN = 'https://www.dinmedia.de/en/standards-products/aami/aami-standards'
SMO = 'https://aami.org/standards/standards-monitor-online/'
FIELDS = 'id,acronym,designation,title,abstract,link,source'
REDLINE = re.compile(r'\bred[ -]?line\b|\bprint\s*(?:version|edition)?\b', re.I)
REAFF = re.compile(r'/?\s*\(R\s*(\d{4})\)|/?\s*\(R\)\s*(\d{4})', re.I)
PREFIX = re.compile(r'^(?:ANSI\s*/\s*)?AAMI\s*/?\s*', re.I)
BASE_PATTERN = re.compile(r'^([A-Z]+(?:\s+[A-Z]+)?\s*\d+(?:-\d+)*|\d+(?:-\d+)*):\s*(\d{4})$', re.I)
ISSUE_SECTION = re.compile(r'(?im)^\s*(PUBLISHED|REAFFIRMED|WITHDRAWN|SUPERSEDED)\s*!\s*$')
NOTICE_ENTRY = re.compile(r'(?im)^\s*((?:ANSI/)?AAMI(?:/[A-Z]+)*\s+[A-Z0-9][^,;\n]{1,100}?[:\-]\s*\d{4}(?:[^,;\n]{0,50})?)[,;]\s*')
HOSTS = {'esubscription.aami.org','aami.org','www.aami.org','www.dinmedia.de','dinmedia.de'}

def clean(s):
    return ' '.join(s.replace('\u00ad','').replace('\xa0',' ').split())

def remove_reaff(s): return REAFF.sub('',s)

def reaffirmed(s):
    return max([int(a or b) for a,b in REAFF.findall(s)] or [0])

def key(designation, title=''):
    s = PREFIX.sub('', clean(designation).upper())
    # Preserve ISO/IEC/UL families for normative adoptions; normalize TIR aliases.
    s=re.sub(r'^(?:ISO|IEC)\s+(?=TIR\s*\d)', '', s)
    s=remove_reaff(s)
    s=re.sub(r'\s+AND\s+|\s*&\s*|\s*\+\s*','/',s)
    s=re.sub(r'\bAMD\s*(?=\d)','A',s)
    s=re.sub(r'\(CONSOLIDATED TEXT\)|\(PRINT\)|\(REDLINE[^)]*\)','',s)
    s=re.sub(r'\s*\((?:ISO|IEC)\s+[^)]*MOD[^)]*\)','',s)
    s=re.sub(r'(?<=\d)-(?=\d{4}(?:$|/))',':',s)
    s=re.sub(r'\s+','',s).strip('/')
    # Same listed identifier can denote a guide and the actual normative standard.
    if 'PRACTICAL GUIDE' in title.upper() and '13485' in s: s += '#GUIDE'
    return s

def base_id(designation,title=''):
    k=key(designation,title)
    m=re.fullmatch(r'([A-Z]*\d+(?:-\d+)*):(\d{4})',k)
    return (m.group(1),int(m.group(2))) if m else None

def fetch(url, pdf=False):
    if urlsplit(url).scheme!='https' or urlsplit(url).hostname not in HOSTS:
        raise ValueError('Unexpected source URL')
    for i in range(3):
        try:
            req=Request(url,headers={'User-Agent':'StandardsSelector-CatalogueMonitor/2.0 (metadata only)',
                      'Accept':'application/pdf' if pdf else 'text/html,application/xhtml+xml'})
            with urlopen(req,timeout=40) as r:
                if urlsplit(r.geturl()).hostname not in HOSTS: raise ValueError('Unexpected redirected host')
                raw=r.read(20_000_001)
                if len(raw)>20_000_000: raise ValueError('Oversize response')
                if pdf:
                    if not raw.startswith(b'%PDF'): raise ValueError('Expected public SMO PDF')
                    return raw,r.geturl()
                if 'html' not in r.headers.get('Content-Type','').lower(): raise ValueError('Expected HTML catalogue')
                return html.fromstring(raw),r.geturl()
        except HTTPError as e:
            if e.code in (401,403,404): raise
            if i==2: raise
            delay=15*(i+1) if e.code==429 else 5*(i+1)
        except (OSError,ValueError):
            if i==2: raise
            delay=5*(i+1)
        print(f'Retrying public source after {delay}s: {urlsplit(url).hostname}',flush=True)
        time.sleep(delay)

def parse_aami(tree):
    if 'list of active documents' not in clean(tree.text_content()).lower():
        raise ValueError('Official active-document heading absent')
    rows=[]; tables=0; excluded=[]
    for table in tree.xpath('//table'):
        group=[]
        for tr in table.xpath('./tr|./tbody/tr|./thead/tr'):
            cells=tr.xpath('./td')
            if len(cells)!=2: continue
            d,t=[clean(c.text_content()) for c in cells]
            if not re.match(r'^(?:ANSI/)?AAMI(?:[ /]|$)',d,re.I): continue
            if not t or not re.search(r'\d{4}',d): raise ValueError('Incomplete AAMI row: '+d)
            group.append((d,t))
        if group: tables+=1;rows.extend(group)
    if tables<8 or len(rows)<240: raise ValueError(f'Incomplete active list: {tables} categories, {len(rows)} rows')
    chosen={}
    for d,t in rows:
        if REDLINE.search(d) or re.search(r'\b(?:withdrawn|superseded|obsolete|draft)\b',d,re.I) or t.lower().endswith(' collection'):
            excluded.append(d);continue
        k=key(d,t)
        # Preserve the publisher's latest reaffirmation of the same edition.
        if k not in chosen or reaffirmed(d)>reaffirmed(chosen[k][0]): chosen[k]=(d,t)
    if len(chosen)<220: raise ValueError('Too few unique active entries')
    return chosen,{'raw_rows':len(rows),'category_tables':tables,'excluded_variants':excluded,
                   'duplicate_or_reaffirmation_rows':len(rows)-len(excluded)-len(chosen)}

def din_page(tree,base):
    txt=clean(' '.join(tree.itertext()))
    counts=re.findall(r'\b([\d,]+) search results\b',txt,re.I)
    if not counts: raise ValueError('DIN result count missing')
    total=int(counts[0].replace(',',''))
    rows=[]
    for h in tree.xpath('//h3'):
        d=clean(h.text_content())
        if not re.match(r'^AAMI(?:[ /]|$)',d,re.I): continue
        links=h.xpath('.//a[@href]')
        if not links: continue
        # nearest card containing an explicit current badge
        card=None
        for level in list(h.iterancestors())[:5]:
            c=clean(level.text_content())
            if '[CURRENT]' in c.upper() and len(c)<3500:
                card=level;break
        if card is None: raise ValueError('DIN card missing current status: '+d)
        url=urljoin(base,links[0].get('href')).split('?')[0]
        if urlsplit(url).hostname not in {'www.dinmedia.de','dinmedia.de'}: raise ValueError('Unexpected DIN link')
        rows.append((d,url))
    pages={}
    for a in tree.xpath('//a[@href]'):
        url=urljoin(base,a.get('href'))
        n=parse_qs(urlsplit(url).query).get('pageNum')
        if n and n[0].isdigit() and urlsplit(url).hostname in {'www.dinmedia.de','dinmedia.de'}:
            pages[int(n[0])]=url
    if not rows: raise ValueError('DIN current rows missing')
    return total,rows,pages

def extract_din():
    tree,base=fetch(DIN); expected,rows,links=din_page(tree,base)
    seen={url:d for d,url in rows}
    if expected<180 or expected>1000: raise ValueError('Unexpected DIN catalogue size')
    page=1
    while len(seen)<expected:
        next_url=links.get(page)
        if not next_url or page>100: raise ValueError('DIN pagination incomplete')
        time.sleep(2.0)
        tree,base=fetch(next_url); total,batch,more=din_page(tree,base)
        if total!=expected: raise ValueError('DIN count changed during extraction')
        before=len(seen);seen.update({url:d for d,url in batch});links.update(more)
        if len(seen)==before: raise ValueError('DIN repeated page')
        print(f'DIN page {page+1}: {len(seen)}/{expected}',flush=True)
        page+=1
    if len(seen)!=expected: raise ValueError('DIN row count mismatch')
    return {key(d): (d,url) for url,d in seen.items()},expected

def parse_notice(text):
    # Only final Publications section; never proposals or draft announcements.
    m=re.search(r'(?im)^\s*Publications\s*$',text)
    if not m: return []
    tail=text[m.end():]
    end=re.search(r'(?im)^\s*(?:NATIONAL STANDARDS|INTERNATIONAL STANDARDS|CALL FOR|PUBLIC REVIEW)\b',tail)
    if end: tail=tail[:end.start()]
    matches=list(ISSUE_SECTION.finditer(tail)); result=[]
    for i,section in enumerate(matches):
        chunk=tail[section.end():matches[i+1].start() if i+1<len(matches) else len(tail)]
        for item in NOTICE_ENTRY.finditer(chunk):
            d=clean(item.group(1))
            result.append((section.group(1).upper(),d))
    return result

def inspect_smo():
    tree,base=fetch(SMO)
    links=[urljoin(base,a.get('href')) for a in tree.xpath('//a[@href]')
           if 'DOWNLOAD THE LATEST SMO' in clean(a.text_content()).upper()]
    if not links: raise ValueError('Latest SMO link unavailable')
    raw,url=fetch(links[0],pdf=True)
    pdf=PdfReader(io.BytesIO(raw))
    if len(pdf.pages)>100: raise ValueError('Unexpected SMO document length')
    txt='\n'.join(p.extract_text() or '' for p in pdf.pages)
    if 'Standards Monitor Online' not in txt: raise ValueError('Unexpected SMO notice')
    return url,parse_notice(txt)

def assemble(primary,old,din,notices,audit,prior_exclusions=None):
    oldmap=defaultdict(list)
    for r in old:
        if not REDLINE.search(r[2]): oldmap[key(r[2],r[3])].append(r)
    # An explicit final withdrawal/supersession notice wins over a stale catalogue row.
    status={key(d):s for s,d in notices}
    exclusions=dict(prior_exclusions or {})
    for k,s in status.items():
        if s in {'WITHDRAWN','SUPERSEDED'}: exclusions[k]='explicit final SMO inactive notice'
        elif s in {'PUBLISHED','REAFFIRMED'}: exclusions.pop(k,None)
    # A complete newer DIN snapshot can reverse a previous DIN-only inference.
    for k in list(exclusions):
        if k in din and exclusions[k].startswith('newer AAMI edition'): exclusions.pop(k)
    removed=[]
    din_bases=defaultdict(set)
    for d,_ in din.values():
        b=base_id(d)
        if b: din_bases[b[0]].add(b[1])
    rows=[]
    for k,(d,t) in sorted(primary.items()):
        if k in exclusions:
            removed.append({'designation':d,'reason':exclusions[k]});continue
        b=base_id(d,t)
        if b and b[0] in din_bases and b[1] not in din_bases[b[0]] and any(y>b[1] for y in din_bases[b[0]]) and any(base_id(x[0],x[1]) in [(b[0],y) for y in din_bases[b[0]]] for x in primary.values()):
            # Both the AAMI catalogue and DIN contain the replacement. Only plain
            # base editions qualify, not separate amendments, guides or adoptions.
            exclusions[k]='newer AAMI edition confirmed by DIN current catalogue'
            removed.append({'designation':d,'reason':exclusions[k]});continue
        candidates=oldmap.get(k,[])
        # Prefer the most recent reaffirmation and a real direct URL.
        direct=[r for r in candidates if r[5] and r[5]!=CATALOGUE and urlsplit(r[5]).scheme in ('http','https')]
        prev=max(direct or candidates,key=lambda r:(reaffirmed(r[2]),-r[0]),default=None)
        link=prev[5] if prev and prev[5] and prev[5]!=CATALOGUE else (din[k][1] if k in din else CATALOGUE)
        # Preserve acronym/abstract from exact matched legacy rows, not old titles.
        acronym=prev[1] if prev else NAME
        abstract=prev[4] if prev else ''
        rows.append((acronym,d,t,abstract,link,SOURCE))
    # DIN-only results are an audit, not automatic additions: designations of
    # amendments and national adoptions differ. Never mislabel these as absent.
    audit['din_only_designations']=[d for k,(d,u) in sorted(din.items()) if k not in primary]
    audit['filtered_current_list_entries']=removed
    audit['confirmed_exclusions']=exclusions
    audit['notice_not_in_active_list']=[{'status':s,'designation':d} for s,d in notices if s in {'PUBLISHED','REAFFIRMED'} and key(d) not in primary]
    audit['legacy_not_in_active_list']=[r[2] for r in old if key(r[2],r[3]) not in primary]
    return rows

SHOP='https://store.aami.org/s/store'
SHOP_ROUTE=re.compile(r'^/store/browse/detail/[A-Za-z0-9]{15,18}$')
SHOP_INACTIVE=re.compile(r'\b(?:HISTORICAL|WITHDRAWN|SUPERSEDED|OBSOLETE|ARCHIVED)\b',re.I)
SHOP_FORMAT=re.compile(r'\s*\((?:PDF|DIGITAL|ELECTRONIC|DOWNLOAD|PRINT|PAPERBACK|HARDBACK|HARD BACK)\)\s*$',re.I)
SHOP_TAG=re.compile(r'\s*\[(?:CURRENT|HISTORICAL|WITHDRAWN|SUPERSEDED|OBSOLETE|ARCHIVED)\]\s*',re.I)
SHOP_TILE='#listing button.pfm-item-store-button[data-hash]'

def shop_url(route):
    if not SHOP_ROUTE.fullmatch(route or ''): return ''
    return SHOP+'#'+route

def shop_route(url):
    p=urlsplit(url or '')
    if p.hostname=='store.aami.org' and p.path.rstrip('/')=='/s/store' and SHOP_ROUTE.fullmatch(p.fragment):
        return p.fragment
    return ''

def shop_key(label):
    d=SHOP_TAG.sub(' ',clean(label))
    while SHOP_FORMAT.search(d): d=SHOP_FORMAT.sub('',d)
    d=clean(d)
    if re.search(r'13485\s*:\s*2016.*PRACTICAL GUIDE',d,re.I):
        d=re.split(r';',d,maxsplit=1)[0]
        return key(d,'Practical Guide')
    return key(d,d)

def match_shop(cards,primary):
    """Exact normalized bibliographic identity; never derive or guess Salesforce IDs."""
    current=defaultdict(list);historical=set()
    for label,route in cards:
        if not shop_url(route): continue
        if SHOP_INACTIVE.search(label): historical.add(route);continue
        if REDLINE.search(label): continue
        k=shop_key(label)
        if k not in primary: continue
        current[k].append((label,route))
    matches={}; ambiguous=[]
    for k,choices in current.items():
        # Prefer most recent reaffirmed version and PDF product format.
        best=max((reaffirmed(d),bool(re.search(r'\(PDF\)',d,re.I))) for d,r in choices)
        best_routes={r for d,r in choices if (reaffirmed(d),bool(re.search(r'\(PDF\)',d,re.I)))==best}
        if len(best_routes)==1: matches[k]=shop_url(best_routes.pop())
        else: ambiguous.append(primary[k][0])
    return matches,historical,ambiguous

def scrape_shop(audit):
    """Use the ordinary public JS catalogue; no authentication or hidden API."""
    from playwright.sync_api import sync_playwright
    cards={};complete=False
    try:
        with sync_playwright() as p:
            with closing(p.chromium.launch(headless=True)) as browser:
                page=browser.new_page(viewport={'width':1440,'height':1000})
                page.set_default_timeout(45000)
                page.goto(SHOP,wait_until='domcontentloaded',timeout=90000)
                page.locator(SHOP_TILE).first.wait_for(state='visible',timeout=90000)
                routes=set()
                for i in range(1,81):
                    # Wait for product cards rather than a network-idle state.
                    page.locator(SHOP_TILE).first.wait_for(state='visible')
                    batch=page.locator(SHOP_TILE).evaluate_all("""els=>els.map(e=>[e.querySelector('h3')?.textContent?.trim(),e.getAttribute('data-hash')]).filter(x=>x[0]&&x[1])""")
                    if not batch: raise ValueError('No visible shop tiles')
                    fresh=sum(r not in cards for d,r in batch)
                    if not fresh: raise ValueError('Repeated shop catalogue page')
                    cards.update({r:d for d,r in batch if SHOP_ROUTE.fullmatch(r)})
                    print(f'AAMI shop page {i}: {len(cards)} distinct public product links',flush=True)
                    nxt=page.locator('button[data-name="nextPage"]')
                    if not nxt.count() or not nxt.first.is_visible() or not nxt.first.is_enabled():
                        complete=True;break
                    route=nxt.first.get_attribute('data-route')
                    if not route or not re.fullmatch(r'/store/browse/tiles/\d+',route) or route in routes:
                        raise ValueError('Missing or repeated next-page route')
                    routes.add(route)
                    prior=batch[0][1]
                    time.sleep(2)
                    nxt.first.click()
                    page.wait_for_function("""args=>{const first=document.querySelector(args[0]);return first && first.getAttribute('data-hash')!==args[1]}""",arg=[SHOP_TILE,prior],timeout=60000)
                else: raise ValueError('Shop page limit exceeded')
    except Exception as e:
        audit['shop_error']=str(e)[:1000]
    audit['shop_status']='complete' if complete else ('partial' if cards else 'unavailable')
    audit['shop_products_seen']=len(cards)
    # Positive, exact product matches from partial pages remain valid. Absence never
    # proves inactivity and is not used to delete any catalogue row.
    return [(d,r) for r,d in cards.items()]

def apply_shop_links(rows,primary,shop_cards,audit,din=None):
    matches,historical,ambiguous=match_shop(shop_cards,primary)
    resolved=[];unresolved=[];historical_old=[]
    for r in rows:
        acr,d,t,abstract,link,source=r
        k=key(d,t);old_route=shop_route(link)
        if k in matches: link=matches[k]
        elif old_route in historical:
            # Never intentionally point a current record to a historical shop item.
            historical_old.append(d);link=(din or {}).get(k,('',CATALOGUE))[1]
        if not shop_route(link): unresolved.append({'designation':d,'fallback':link})
        resolved.append((acr,d,t,abstract,link,source))
    audit['shop_exact_matches']=len(matches)
    audit['shop_direct_links']=len(resolved)-len(unresolved)
    audit['shop_unresolved']=unresolved
    audit['shop_ambiguous']=ambiguous
    audit['shop_historical_links_rejected']=historical_old
    return resolved

def payload(db):
    stamp=db.execute("SELECT value FROM metadata WHERE key='exported_utc'").fetchone()[0]
    return {'format':1,'exported':stamp,'rows':[list(r) for r in db.execute("SELECT id,acronym,designation,title,'',link,source FROM standards ORDER BY id")]}

def verify(out):
    for name in ('public.sqlite3','search-index.json.gz'):
        if not (out/name).is_file() or (out/name).stat().st_size>=95_000_000: raise ValueError('Missing or oversize output')
    with closing(sqlite3.connect((out/'public.sqlite3').resolve().as_uri()+'?mode=ro',uri=True)) as db:
        if db.execute('PRAGMA integrity_check').fetchall()!=[('ok',)]: raise ValueError('SQLite integrity failed')
        expected=payload(db)
    with gzip.open(out/'search-index.json.gz','rt',encoding='utf-8') as f:
        if json.load(f)!=expected: raise ValueError('Fast-load index mismatch')

def prepare(dbpath,out,old,rows,exclusions=None):
    new={key(r[1],r[2]):r for r in rows}
    if len(rows)!=len(new) or len(new)<220 or len(new)<len(old)*0.80: raise ValueError('Invalid or reduced catalogue')
    # Guard against unexpected mass removals after the baseline migration.
    # Initial legacy list is smaller than the validated active catalogue.
    missing=sum(key(r[2],r[3]) not in new for r in old)
    if len(old)>=220 and missing>max(10,int(len(old)*0.15)): raise ValueError(f'Too many removed identities ({missing}); existing retained')
    info={'new':0,'updated':0,'removed':0,'unchanged':0}; changes=[]
    with closing(sqlite3.connect(dbpath.resolve().as_uri()+'?mode=ro',uri=True)) as src, closing(sqlite3.connect(out/'public.sqlite3')) as db:
        if src.execute('PRAGMA integrity_check').fetchall()!=[('ok',)]: raise ValueError('Input integrity failed')
        src.backup(db)
        other=db.execute('SELECT * FROM standards WHERE source IS NOT ? ORDER BY id',(SOURCE,)).fetchall()
        used=set()
        for prev in old:
            k=key(prev[2],prev[3])
            if k not in new or k in used:
                db.execute('DELETE FROM standards WHERE id=? AND source=?',(prev[0],SOURCE))
                info['removed']+=1;changes.append({'change':'removed','designation':prev[2],'before':list(prev[1:])})
                continue
            used.add(k); row=new[k]
            if tuple(prev[1:])==row: info['unchanged']+=1;continue
            db.execute('UPDATE standards SET acronym=?,designation=?,title=?,abstract=?,link=? WHERE id=? AND source=?',(*row[:5],prev[0],SOURCE))
            info['updated']+=1;changes.append({'change':'updated','before':list(prev[1:]),'after':list(row)})
        for k,row in new.items():
            if k in used: continue
            db.execute('INSERT INTO standards(acronym,designation,title,abstract,link,source) VALUES(?,?,?,?,?,?)',row)
            info['new']+=1;changes.append({'change':'new','after':list(row)})
        if db.execute('SELECT * FROM standards WHERE source IS NOT ? ORDER BY id',(SOURCE,)).fetchall()!=other: raise ValueError('Other catalogue changed')
        active=db.execute('SELECT acronym,designation,title,abstract,link,source FROM standards WHERE source=?',(SOURCE,)).fetchall()
        if len(active)!=len(new) or {key(r[1],r[2]):r for r in active}!=new: raise ValueError('Source reconciliation failed')
        changed=sum(info[k] for k in ('new','updated','removed'))
        if exclusions is not None:
            state=json.dumps(exclusions,sort_keys=True,separators=(',',':'))
            stored=db.execute("SELECT value FROM metadata WHERE key='aami_exclusions'").fetchone()
            if (stored[0] if stored else '{}')!=state:
                db.execute("INSERT OR REPLACE INTO metadata(key,value) VALUES('aami_exclusions',?)",(state,))
                info['metadata_changed']=1;changed+=1
        if changed: db.execute("INSERT OR REPLACE INTO metadata(key,value) VALUES('exported_utc',?)",(dt.datetime.now(dt.timezone.utc).isoformat(),))
        db.commit()
        (out/'search-index.json.gz').write_bytes(gzip.compress(json.dumps(payload(db),ensure_ascii=False,separators=(',',':')).encode(),mtime=0))
    verify(out)
    (out/'catalogue-changes.json').write_text(json.dumps(changes,ensure_ascii=False,indent=2),encoding='utf-8')
    return changed,info

def main():
    p=argparse.ArgumentParser(description='AAMI active-document catalogue updater')
    p.add_argument('--db',type=Path,default=Path('public.sqlite3'))
    p.add_argument('--output',type=Path,required=True)
    p.add_argument('--verify-only',action='store_true')
    a=p.parse_args()
    if a.verify_only: verify(a.output);return
    out=a.output;out.mkdir(parents=True,exist_ok=True)
    if a.db.resolve()==(out/'public.sqlite3').resolve(): raise ValueError('Output must be a separate directory')
    identity=hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
    result={'name':NAME,'source':SOURCE,'catalogue':CATALOGUE,'mode':'official-active-list','existing':0,'found':0}
    report={'eligible':False,'changed':0,'adapter_id':identity,'sources':[result]}
    try:
        with closing(sqlite3.connect(a.db.resolve().as_uri()+'?mode=ro',uri=True)) as db:
            old=db.execute(f'SELECT {FIELDS} FROM standards WHERE source=? ORDER BY id',(SOURCE,)).fetchall()
            prior=db.execute("SELECT value FROM metadata WHERE key='aami_exclusions'").fetchone()
            prior_exclusions=json.loads(prior[0]) if prior else {}
        if not old: raise ValueError('AAMI source not found')
        result['existing']=len(old)
        tree,_=fetch(CATALOGUE);primary,stats=parse_aami(tree);result.update(stats)
        print(f"Official AAMI: {stats['raw_rows']} rows, {len(primary)} normalized entries",flush=True)
        # Secondary checks are best effort. A failed partial DIN walk is never used.
        din={};notices=[]
        try:
            din,count=extract_din();result['din_status']='complete';result['din_count']=count
        except Exception as e:
            result['din_status']='unavailable; primary catalogue used';result['din_error']=str(e)
        try:
            url,notices=inspect_smo();result['smo_url']=url;result['smo_notice_count']=len(notices)
            result['smo_status']='checked' if notices else 'no parseable final notices'
        except Exception as e:
            result['smo_status']='unavailable; primary catalogue used';result['smo_error']=str(e)
        rows=assemble(primary,old,din,notices,result,prior_exclusions)
        shop_cards=scrape_shop(result)
        rows=apply_shop_links(rows,primary,shop_cards,result,din)
        print(f"Official AAMI direct shop links: {result['shop_direct_links']}/{len(rows)}",flush=True)
        result['found']=len(rows)
        changed,counts=prepare(a.db,out,old,rows,result['confirmed_exclusions'])
        result.update(counts,status='validated')
        report.update(eligible=True,changed=changed)
        (out/'approval.json').write_text(json.dumps({'source':SOURCE,'adapter_id':identity},sort_keys=True)+'\n',encoding='utf-8')
    except Exception as e:
        result.update(status='blocked; existing retained',error=str(e))
        for n in ('public.sqlite3','search-index.json.gz','approval.json','catalogue-changes.json'):
            (out/n).unlink(missing_ok=True)
    (out/'update-report.json').write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding='utf-8')
    print(json.dumps({k:v for k,v in result.items() if not isinstance(v,list)},indent=2,ensure_ascii=False),flush=True)

if __name__=='__main__': main()





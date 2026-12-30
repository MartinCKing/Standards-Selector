"""ECHA: monitor the five public English current-guidance catalogue tabs."""
import argparse, datetime as dt, gzip, hashlib, json, re, sqlite3, time
from contextlib import closing
from pathlib import Path
from urllib.parse import urljoin,urlsplit,urlunsplit,parse_qsl,urlencode
from lxml import html

NAME='ECHA'
SOURCE='Guidance_ECHA.csv'
CATALOGUE='https://echa.europa.eu/en/guidance-documents'
ROOT='https://echa.europa.eu'
PAGES={'REACH':'guidance-on-reach','CLP':'guidance-on-clp','BPR':'guidance-on-biocides-legislation','PIC':'guidance-on-pic','DWD':'guidance-on-dwd'}
# Counts observed in the official English UI on 30 December 2026.
MINIMUM={'REACH':21,'CLP':6,'BPR':16,'PIC':1,'DWD':5}
FIELDS='id,acronym,designation,title,abstract,link,source'
MARKER='ECHA current guidance catalogue: '
CLS=lambda n: 'contains(concat(" ",normalize-space(@class)," ")," '+n+' ")'
OFFICIAL={'echa.europa.eu','www.echa.europa.eu'}
EXTERNAL={'efsa.onlinelibrary.wiley.com','data.jrc.ec.europa.eu','www.efsa.europa.eu','efsa.europa.eu','doi.org'}
STOP=re.compile(r'(?:this\s+(?:guidance\s+)?document\s+has\s+been\s+(?:withdrawn|made obsolete|superseded)|this\s+guidance\s+has\s+been\s+(?:withdrawn|superseded)|^\s*(?:withdrawn|obsolete|superseded|draft)\b)', re.I)
GENERIC=re.compile(r'^(?:download\s+(?:the\s+)?(?:full\s+)?(?:pdf\s+)?(?:guidance\s+)?(?:document)?|download guidance|link to the guidance)(?:\s*\[pdf\])?$',re.I)

def clean(v): return ' '.join((v or '').split())
def dump(p,v): p.write_text(json.dumps(v,ensure_ascii=False,indent=2),encoding='utf-8')
def official(u):
    p=urlsplit(u)
    return p.scheme=='https' and p.hostname in OFFICIAL and not p.username and not p.password and p.port in (None,443)
def norm(u):
    p=urlsplit(u)
    return urlunsplit((p.scheme,p.netloc,p.path.rstrip('/'),urlencode([(k,v) for k,v in parse_qsl(p.query) if k!='t']),''))
def linked_document(u, label):
    p=urlsplit(u); path=p.path
    if p.scheme!='https' or p.username or p.password or p.port not in (None,443): return False
    if p.hostname in OFFICIAL:
        if '/documents/' in path:
            # English primary links have meaningful anchor text; translations
            # in the catalogue are empty flag links or have language suffixes.
            if not label: return False
            if re.search(r'_(?:bg|cs|da|de|el|es|et|fi|fr|hr|hu|it|lt|lv|mt|nl|pl|pt|ro|sk|sl|sv)(?:\.|/|$)',path,re.I): return False
            return bool(re.search(r'\.(?:pdf|xlsx|docx)(?:/|$)',path,re.I) or re.search(r'/documents/d/guest/[^/]+_en/?$',path,re.I))
        return path.rstrip('/')=='/guidance-documents/guidance-on-information-requirements-and-chemical-safety-assessment' and label.lower()=='more'
    return p.hostname in EXTERNAL and bool(re.search(r'guidance|supporting publication|full PDF document from the Joint Research Centre catalogue',label,re.I))

def section(a):
    dd=a.xpath('ancestor::dd[1]')
    if not dd: return ''
    prev=dd[0].xpath('preceding-sibling::*[1][self::dt]')
    return clean(prev[0].text_content()) if prev else ''

def extract_card(cat, title, pid, inner, base):
    body=clean(inner.text_content())
    if STOP.search(body) or STOP.search(title): return [],'withdrawn/obsolete/draft'
    if cat=='BPR' and 'bpr-guidance-vol-' in pid and re.match(r'^Parts?\s',title,re.I):
        m=re.search(r'bpr-guidance-vol-(i{1,3}|iv|v)(?:-|$)',pid)
        if m: title='BPR Volume '+m[1].upper()+' – '+title
    result=[]
    for a in inner.xpath('.//a[@href]'):
        label=clean(a.text_content())
        u=urljoin(base,a.get('href').strip())
        if not linked_document(u,label): continue
        if re.search(r'\b(?:superseded|obsolete|withdrawn|draft)\b',label,re.I): continue
        sec=section(a)
        # Shared introductory PDF is one publication, not one per volume.
        if label.lower()=='download introduction to guidance':
            name='Introduction to BPR guidance – information requirements (Part A)'
        elif label.lower()=='more':
            name=title
        elif GENERIC.fullmatch(label) or label.lower().startswith('download full pdf document') or label.lower().startswith('download the full pdf document from'):
            name=title
            if sec and re.search(r'nutshell|appendix|annex|part\s+[a-z0-9]',sec,re.I): name+=' – '+sec
        elif label.lower() in ('download guidance document from efsa website','link to the guidance'):
            name=title
        else:
            name=title+' – '+label
        date=''
        # Only a date adjacent to the actual link, not from another document.
        adjacent=clean(a.tail)
        m=re.search(r'\((\d{1,2}/\d{1,2}/\d{4}|\d{1,2}/\d{4}|\d{4})\)',adjacent)
        if m: date=m[1]
        result.append({'category':cat,'panel':pid,'title':name,'link':u,'date':date})
    if not result: raise ValueError('Unrecognised current guidance panel: '+cat+' / '+title)
    return result,'current'

def parse_page(tree,cat,base):
    path=urlsplit(base).path.rstrip('/')
    if not official(base) or not path.endswith('/'+PAGES[cat]):
        raise ValueError('Unexpected category URL: '+base)
    main=tree.xpath('//main')
    if len(main)!=1: raise ValueError('Missing ECHA main content')
    main=main[0]
    tabs={clean(a.text_content()) for a in main.xpath('.//a[@href]')}
    if not set(PAGES).issubset(tabs): raise ValueError('Missing ECHA guidance tabs')
    selected=tree.xpath('//select[@id="languageId"]/option[@selected]')
    if selected and not clean(selected[0].text_content()).startswith('English'):
        raise ValueError('Unexpected non-English catalogue')
    cards=main.xpath('.//*['+CLS('echa-panel')+' and @id]')
    parsed=[]; report=[]
    if cat=='PIC' and not cards:
        # PIC is rendered as a single heading and definition list, not an accordion.
        heads=[h for h in main.xpath('.//h4') if clean(h.text_content()).startswith('Guidance for implementation of Regulation')]
        if len(heads)!=1: raise ValueError('Missing unique PIC guidance heading')
        dls=heads[0].xpath('following::dl[1]')
        if not dls: raise ValueError('Missing PIC guidance definition list')
        docs,state=extract_card(cat,clean(heads[0].text_content()),'pic-guidance',dls[0],base)
        parsed+=docs;report.append({'id':'pic-guidance','title':clean(heads[0].text_content()),'status':state,'documents':len(docs)})
    else:
        if len(cards)<MINIMUM[cat]: raise ValueError(f'{cat} catalogue incomplete ({len(cards)} < {MINIMUM[cat]})')
        seen=set()
        for card in cards:
            pid=card.get('id'); headings=card.xpath('.//*['+CLS('title-text')+']')
            inner=card.xpath('.//*['+CLS('accordion-inner')+']')
            if not pid or pid in seen or len(headings)!=1 or len(inner)!=1: raise ValueError('Unexpected or duplicate ECHA panel: '+str(pid))
            seen.add(pid);title=clean(headings[0].text_content())
            if not title: raise ValueError('Empty ECHA title')
            docs,state=extract_card(cat,title,pid,inner[0],base)
            parsed+=docs;report.append({'id':pid,'title':title,'status':state,'documents':len(docs)})
    if len(report)<MINIMUM[cat] or not parsed: raise ValueError('Incomplete '+cat+' catalogue')
    return parsed,report

def consolidate(items):
    result={}
    for doc in items:
        key=norm(doc['link'])
        if key not in result: result[key]={'doc':doc,'cats':set(),'titles':set(),'dates':set()}
        group=result[key];group['cats'].add(doc['category']);group['titles'].add(doc['title'])
        if doc['date']:group['dates'].add(doc['date'])
    rows=[]
    for key,x in sorted(result.items()):
        cats=' + '.join(c for c in PAGES if c in x['cats'])
        title=sorted(x['titles'],key=lambda t:(len(t),t.casefold()))[0]
        date='; '.join(sorted(x['dates']))
        abstract=MARKER+cats+'. Official publication link.'
        if date:abstract+=' Catalogue date: '+date+'.'
        rows.append((NAME,cats+' | Guidance',title,abstract,x['doc']['link'],SOURCE))
    return rows

def fetch_all(out):
    from playwright.sync_api import sync_playwright
    items=[];completed={}
    with sync_playwright() as pw:
        browser=pw.chromium.launch(headless=True)
        try:
            context=browser.new_context(locale='en-US')
            page=context.new_page()
            # Only five category pages; a deliberate pause between navigations.
            # No parallel workers, stealth, proxy switching or challenge solving.
            for i,(cat,slug) in enumerate(PAGES.items()):
                if i: time.sleep(30)
                url=ROOT+'/en/guidance-documents/'+slug
                dump(out/'echa-progress.json',{'phase':'category','category':cat,'url':url,'completed':completed})
                print(f'ECHA {cat} ({i+1}/5): loading public guidance list',flush=True)
                response=page.goto(url,wait_until='domcontentloaded',timeout=90000)
                if response and response.status>=400:
                    wait=response.headers.get('retry-after','not specified')
                    raise ValueError(f'ECHA HTTP {response.status}; Retry-After={wait}; stopping this run')
                try:
                    page.wait_for_function("""n=>{const m=document.querySelector('main');if(!m)return false;return m.querySelectorAll('.echa-panel[id]').length>=n || (n===1&&[...m.querySelectorAll('h4')].some(x=>x.textContent.includes('Guidance for implementation of Regulation')))}""",arg=MINIMUM[cat],timeout=90000)
                except Exception as exc:
                    raise ValueError(f'{cat}: catalogue unavailable, challenge, or incomplete; stopping; page title={page.title()}') from exc
                docs,panels=parse_page(html.fromstring(page.content()),cat,page.url)
                completed[cat]={'panels':len(panels),'documents':len(docs),'excluded':[x for x in panels if x['status']!='current']}
                items+=docs
                dump(out/'echa-documents.json',items)
                dump(out/'echa-progress.json',{'phase':'category-complete','category':cat,'completed':completed})
                print(f'ECHA {cat}: {len(panels)} panels, {len(docs)} published document links',flush=True)
        finally:browser.close()
    if set(completed)!=set(PAGES): raise ValueError('Not all five official categories completed')
    rows=consolidate(items)
    dump(out/'echa-progress.json',{'phase':'complete','completed':completed,'unique_documents':len(rows)})
    return rows,completed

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
    fresh={norm(r[4]):r for r in rows}
    if len(fresh)!=len(rows) or not rows or any(r[0]!=NAME or r[5]!=SOURCE or not r[3].startswith(MARKER) for r in rows):
        raise ValueError('Invalid current ECHA snapshot')
    stats={'new':0,'updated':0,'removed':0,'unchanged':0};changes=[]
    with closing(sqlite3.connect(dbpath.resolve().as_uri()+'?mode=ro',uri=True)) as src, closing(sqlite3.connect(out/'public.sqlite3')) as db:
        if src.execute('PRAGMA integrity_check').fetchall()!=[('ok',)]: raise ValueError('Input SQLite integrity failed')
        src.backup(db)
        old=db.execute(f'SELECT {FIELDS} FROM standards WHERE source=? AND abstract LIKE ? ORDER BY id',(SOURCE,MARKER+'%')).fetchall()
        leave=db.execute(f'SELECT {FIELDS} FROM standards WHERE source<>? OR abstract IS NULL OR abstract NOT LIKE ? ORDER BY id',(SOURCE,MARKER+'%')).fetchall()
        if old and len(rows)<len(old)*.8: raise ValueError('Managed catalogue shrank by over 20%; review required')
        # Existing regulatory landing pages, registers and tools are intentional
        # curated resources; do not overwrite or delete them.
        existing_urls={norm(r[5]) for r in leave if r[6]==SOURCE}
        pending={k:r for k,r in fresh.items() if k not in existing_urls}
        maxid=db.execute('SELECT coalesce(max(id),0) FROM standards').fetchone()[0]
        for prev in old:
            row=pending.pop(norm(prev[5]),None)
            if row is None:
                stats['removed']+=1;changes.append({'change':'removed','before':list(prev)})
                db.execute('DELETE FROM standards WHERE id=? AND source=?',(prev[0],SOURCE))
            elif tuple(prev[1:])==row:stats['unchanged']+=1
            else:
                stats['updated']+=1;changes.append({'change':'updated','before':list(prev),'after':list(row)})
                db.execute('UPDATE standards SET acronym=?,designation=?,title=?,abstract=?,link=?,source=? WHERE id=?',(*row,prev[0]))
        for row in pending.values():
            maxid+=1;stats['new']+=1;changes.append({'change':'new','after':list(row)})
            db.execute(f'INSERT INTO standards({FIELDS}) VALUES(?,?,?,?,?,?,?)',(maxid,*row))
        if db.execute(f'SELECT {FIELDS} FROM standards WHERE source<>? OR abstract IS NULL OR abstract NOT LIKE ? ORDER BY id',(SOURCE,MARKER+'%')).fetchall()!=leave:
            raise ValueError('Non-managed entries changed')
        expected={v for k,v in fresh.items() if k not in existing_urls}
        actual=set(db.execute('SELECT acronym,designation,title,abstract,link,source FROM standards WHERE source=? AND abstract LIKE ?',(SOURCE,MARKER+'%')))
        if expected!=actual:raise ValueError('ECHA reconciliation failed')
        changed=sum(stats[k] for k in ('new','updated','removed'))
        if changed:db.execute("INSERT OR REPLACE INTO metadata(key,value) VALUES('exported_utc',?)",(dt.datetime.now(dt.timezone.utc).isoformat(),))
        db.commit()
        (out/'search-index.json.gz').write_bytes(gzip.compress(json.dumps(payload(db),ensure_ascii=False,separators=(',',':')).encode(),mtime=0))
    verify(out);dump(out/'catalogue-changes.json',changes)
    return changed,stats

def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--db',type=Path,default=Path('public.sqlite3'));p.add_argument('--output',type=Path,required=True);p.add_argument('--verify-only',action='store_true')
    a=p.parse_args();out=a.output
    if a.verify_only:verify(out);return
    out.mkdir(parents=True,exist_ok=True)
    identifier=hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
    result={'name':NAME,'source':SOURCE,'catalogue':CATALOGUE,'mode':'official-five-english-guidance-tabs','existing':0,'found':0}
    report={'eligible':False,'changed':0,'adapter_id':identifier,'sources':[result]}
    try:
        with closing(sqlite3.connect(a.db.resolve().as_uri()+'?mode=ro',uri=True)) as db:
            result['existing']=db.execute('SELECT count(*) FROM standards WHERE source=?',(SOURCE,)).fetchone()[0]
        rows,completed=fetch_all(out);result.update(found=len(rows),categories=completed)
        changed,stats=prepare(a.db,out,rows);result.update(stats,status='validated');report.update(eligible=True,changed=changed)
        dump(out/'approval.json',{'source':SOURCE,'adapter_id':identifier})
    except Exception as exc:
        result.update(status='blocked; existing retained',error=str(exc))
        for name in ('public.sqlite3','search-index.json.gz','approval.json'):(out/name).unlink(missing_ok=True)
    dump(out/'update-report.json',report);print(json.dumps(report,ensure_ascii=False,indent=2),flush=True)
if __name__=='__main__':main()



"CSA active health care catalogue, public metadata only."
from contextlib import closing
import argparse, datetime as dt, gzip, hashlib, json, math, re, sqlite3
from pathlib import Path
from urllib.parse import urljoin,urlsplit,urlunsplit
from lxml import html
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
def has_class(name): return "contains(concat(' ',normalize-space(@class),' '),' "+name+" ')"
def product_url(link):
    p=urlsplit(link)
    return p.scheme=='https' and p.hostname in {'store.csastandards.org','www.csagroup.org','store.csagroup.org'} and not p.username and not p.password and bool(re.fullmatch(r'/store/product/[^/]+/?',p.path))
def parse_cards(source,base):
    records=[]
    for card in html.fromstring(source).xpath('//*['+has_class('filter-product-card')+']'):
        a=card.xpath('.//h2/a[@href and starts-with(@id,"card_title")]')
        t=card.xpath('.//*['+has_class('filter-product-disc')+']')
        k=card.xpath('.//*['+has_class('filter-black-box')+']//span')
        if len(a)!=1 or len(t)!=1 or len(k)!=1: raise ValueError('Unexpected CSA product card structure')
        designation,title,kind=map(lambda x:clean(x[0].text_content()),(a,t,k))
        link=urljoin(base,a[0].get('href'))
        if not designation or not title or not kind or not product_url(link): raise ValueError('Invalid product metadata: '+designation)
        excluded=bool(INACTIVE.search(designation) or INACTIVE.search(title))
        for x in card.xpath('.//*[not(*)]'):
            if re.fullmatch(r'(?:withdrawn|superseded|obsolete|draft|coming soon|forthcoming|pre[- ]?order|new work started)',clean(x.text_content()),re.I): excluded=True
        records.append({'designation':designation,'title':title,'link':link,'type':kind,'status':'excluded' if excluded else 'active'})
    if not records: raise ValueError('No catalogue cards')
    return records
def gather():
    from playwright.sync_api import sync_playwright
    with sync_playwright() as pw:
        browser=pw.chromium.launch(headless=True)
        try:
            page=browser.new_page(locale='en-US')
            response=page.goto(CATALOGUE,wait_until='domcontentloaded',timeout=120000)
            if not response or response.status>=400: raise ValueError('CSA catalogue unavailable: '+str(response.status if response else 'unknown'))
            if urlsplit(page.url).hostname!='store.csastandards.org': raise ValueError('Unexpected CSA redirect')
            page.locator('.filter-product-card').first.wait_for(timeout=60000)
            reject=page.get_by_role('button',name='Reject non-essential',exact=True)
            if reject.count() and reject.is_visible(): reject.click(timeout=10000)
            active=page.locator('input[id="Active"]')
            active.wait_for(state='visible',timeout=30000)
            expected=page.evaluate(r"""() => {
              const a=document.querySelector('input[id="Active"]');
              for(let p=a?.parentElement,i=0;p&&i<4;p=p.parentElement,i++){
                const m=p.innerText?.match(/(?:^|\s)Active\s*\(([\d,]+)\)/i);
                if(m)return Number(m[1].replace(/,/g,''));
              }
              return 0;
            }""")
            if not isinstance(expected,int) or expected<50: raise ValueError(f'Invalid active catalogue count: {expected}')
            active.check(timeout=30000)
            page.wait_for_function("""n => document.querySelector('input[id="Active"]')?.checked &&
            Number(document.querySelector('.nonsearchcount')?.textContent.replace(/[^0-9]/g,''))===n &&
            Number(document.querySelector('#pstol')?.getAttribute('data-total'))===n""",arg=expected,timeout=60000)
            page.locator('#perpage-sel').click(timeout=30000)
            page.get_by_role('option',name='100',exact=True).click(timeout=30000)
            records=[]; seen=set(); previous=''
            pages=math.ceil(expected/100)
            for n in range(1,pages+1):
                wanted=min(100,expected-(n-1)*100)
                if n>1:
                    page.wait_for_timeout(1500)
                    page.locator('#nstpg').click(timeout=30000)
                page.wait_for_function("""a => {
                    const root=document.querySelector('.nonsearchcount');
                    const cards=document.querySelectorAll('.filter-product-card');
                    const first=document.querySelector('#card_title1');
                    return document.querySelector('input[id="Active"]')?.checked &&
                        !document.querySelector('input[id="Withdrawn"]')?.checked &&
                        Number(root?.textContent.replace(/[^0-9]/g,''))===a.total &&
                        Number(document.querySelector('#pstol')?.getAttribute('data-total'))===a.total &&
                        Number(document.querySelector('#pstol')?.getAttribute('data-page'))===a.pages &&
                        Number(document.querySelector('#perpage-sel')?.getAttribute('data-id'))===100 &&
                        Number(document.querySelector('#psnumInput')?.value)===a.page &&
                        cards.length===a.wanted && first?.getAttribute('href')!==a.previous;
                }""",arg={'total':expected,'pages':pages,'page':n,'wanted':wanted,'previous':previous},timeout=60000)
                page.wait_for_timeout(800)
                batch=parse_cards(page.content(),page.url)
                if len(batch)!=wanted: raise ValueError('CSA page count changed')
                previous=page.locator('#card_title1').get_attribute('href')
                for c in batch:
                    key=norm(c['link'])
                    if key in seen: raise ValueError('Repeated product during pagination: '+key)
                    seen.add(key);records.append(c)
                print(f'CSA active catalogue page {n}/{pages}: {len(records)}/{expected} unique products',flush=True)
            if len(records)!=expected: raise ValueError('CSA catalogue count mismatch')
            return records,pages
        finally: browser.close()
def select_rows(cards):
    rows=[]
    for c in cards:
        if c['status']!='active' or c['type'] not in PRODUCT_TYPES: continue
        designation=c['designation']
        rows.append((designation.split()[0],designation,c['title'],'Visit the link for more information',c['link'],SOURCE))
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
    p.add_argument('--replace-scope',action='store_true',help='Manually approved change of legacy source scope')
    a=p.parse_args()
    if a.verify_only: verify(a.output);return
    a.output.mkdir(parents=True,exist_ok=True)
    identity=hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
    result={'name':NAME,'source':SOURCE,'catalogue':CATALOGUE,'mode':'official-active-health-care-and-well-being','existing':0,'found':0}
    report={'eligible':False,'changed':0,'adapter_id':identity,'sources':[result]}
    try:
        with closing(sqlite3.connect(a.db.resolve().as_uri()+'?mode=ro',uri=True)) as db:
            old=db.execute(f'SELECT {FIELDS} FROM standards WHERE source=? ORDER BY id',(SOURCE,)).fetchall()
        result['existing']=len(old)
        cards,pages=gather()
        rows=select_rows(cards)
        keys={clean(r[1]).casefold() for r in rows}
        missing=[dict(designation=r[2],title=r[3],link=r[5]) for r in old if clean(r[2]).casefold() not in keys]
        (a.output/'csa-active-products.json').write_text(json.dumps(cards,ensure_ascii=False,indent=2),encoding='utf-8')
        (a.output/'legacy-not-in-current-scope.json').write_text(json.dumps(missing,ensure_ascii=False,indent=2),encoding='utf-8')
        result.update(found=len(rows),raw_products=len(cards),pages=pages,legacy_not_in_scope=len(missing),manual_scope_replacement=a.replace_scope)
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

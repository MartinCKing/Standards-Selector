"""Swissmedic metadata-only incremental catalogue updater.

Reads the German updated-guidance listing, not the linked document contents.
No records are removed as the rolling six-month listing advances.
"""
from contextlib import closing
from collections import Counter
import argparse, datetime as dt, gzip, hashlib, json, re, sqlite3
from pathlib import Path
from urllib.parse import urljoin, urlsplit
from urllib.robotparser import RobotFileParser
from lxml import html

NAME = 'SWISSMEDIC'
SOURCE = 'Guidance_Swissmedic.csv'
CATALOGUE = 'https://www.swissmedic.ch/de/news-reference/news/updated-guidance-documents.html'
BUILTIN = 'swissmedic-guidance-v1'
AGENT = 'StandardsSelectorCatalogueMonitor'
MAX_BYTES = 8_000_000
HOSTS = {'swissmedic.ch','www.swissmedic.ch'}
CLASS = lambda name: "contains(concat(' ', normalize-space(@class), ' '), ' "+name+" ')"
CODE = re.compile(r'^([A-Z]{2}\d{3})[_-](\d{2})[_-](\d{3}[a-z]{1,4})[_\s-]+(WL|MB|HB|VZ|FO|VL|CL|PU|SD|TB)(?=[_\s-]|$)', re.I)
BASE = re.compile(r'^([A-Z]{2}\d{3})[_-](\d{2})[_-](\d{3}[a-z]{1,4})[_\s-]+', re.I)
LEGACY = re.compile(r'^(I-[A-Z0-9.-]+[a-z])(?=\s)', re.I)
INCLUDE = {'WL','MB','HB','VZ'}
TITLE_KIND = [
    ('WL',re.compile(r'^(?:WL\s+)?(?:Wegleitung|Leitfaden|Guidance|Guideline|Positionspapier)\b',re.I)),
    ('MB',re.compile(r'^(?:Merkblatt|Informationsblatt|Information sheet|FAQ)\b',re.I)),
    ('HB',re.compile(r'^(?:Benutzerhandbuch|Handbuch|Manual)\b',re.I)),
    ('VZ',re.compile(r'^(?:Verzeichnis|Directory|Liste)\b',re.I)),
]
ASSET = re.compile(r'^/dam/jcr:([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})/[^/]+\.(pdf|docx?|xlsx?)$',re.I)
LABELS={'WL':'Guidance','MB':'Information sheet','HB':'Manual','VZ':'Directory'}

def clean(text):
    return ' '.join(text.split())

def safe_host(url):
    p=urlsplit(url)
    return p.scheme=='https' and p.hostname in HOSTS and not p.username and not p.password and p.port in (None,443)

def asset_url(href):
    url=urljoin(CATALOGUE,href)
    p=urlsplit(url)
    if not safe_host(url) or not (m:=ASSET.fullmatch(p.path)):
        raise ValueError('Unexpected Swissmedic document link')
    return 'https://www.swissmedic.ch'+p.path,m.group(1).lower(),m.group(2).upper()

def classify(title):
    m=CODE.match(title)
    if m:
        kind=m.group(4).upper()
        code=f'{m.group(1).upper()}_{m.group(2)}_{m.group(3).lower()}_{kind}'
        return kind,code,title[m.end():].lstrip(' _-')
    # Some genuine records use a full type word instead of a suffix,
    # or older inspectorate designations.
    prefix=BASE.match(title)
    legacy=LEGACY.match(title) if not prefix else None
    remainder=title[(prefix or legacy).end():].lstrip(' _-') if prefix or legacy else title
    for kind,regex in TITLE_KIND:
        if regex.search(remainder):
            if prefix:
                code=f'{prefix.group(1).upper()}_{prefix.group(2)}_{prefix.group(3).lower()}_{kind}'
            elif legacy: code=legacy.group(1)
            else: code=None
            return kind,code,remainder
    return None,None,title

def parse_listing(raw,result):
    root=html.fromstring(raw)
    heading=root.xpath("//main//h1")
    if len(heading)!=1 or clean(heading[0].text_content())!='Aktualisierte Vorgabedokumente':
        raise ValueError('Expected German Swissmedic guidance listing heading')
    sections=root.xpath("//main//section["+CLASS('download-element-container')+"]")
    cards=root.xpath("//main//a["+CLASS('download-element')+"]")
    if not sections or not cards: raise ValueError('Missing download sections or cards')
    docs={}; kinds=Counter(); duplicates=0; excluded=0
    seen_cards=0
    for section in sections:
        headers=section.xpath("./h2["+CLASS('download-element-container__title')+"]")
        if len(headers)!=1: raise ValueError('Missing dated update section')
        dt.datetime.strptime(clean(headers[0].text_content()),'%d.%m.%Y')
        for a in section.xpath(".//a["+CLASS('download-element')+"]"):
            seen_cards+=1
            titles=a.xpath(".//*["+CLASS('download-element__title')+"]")
            metas=a.xpath(".//*["+CLASS('download-element__meta')+"]")
            if len(titles)!=1 or len(metas)!=3 or not a.get('href'):
                raise ValueError('Download card lacks title, link or metadata')
            title=clean(titles[0].text_content())
            fmt=clean(metas[0].text_content()).upper()
            date=dt.datetime.strptime(clean(metas[2].text_content()),'%d.%m.%Y').date().isoformat()
            kind,code,label=classify(title)
            kinds[kind or 'other']+=1
            if kind not in INCLUDE:
                excluded+=1; continue
            link,uid,ext=asset_url(a.get('href'))
            if fmt!=ext or not label: raise ValueError('Invalid document format or empty title')
            key='code:'+code.casefold() if code else 'asset:'+uid
            row=dict(key=key,designation=code or LABELS[kind],title=label,link=link,
                     abstract=f'Last updated: {date}. Swissmedic; {LABELS[kind]}.',date=date)
            old=docs.get(key)
            if old:
                duplicates+=1
                if old['date']>date: continue
                if old['date']==date and old!=row:
                    raise ValueError(f'Conflicting records for {key} on {date}')
            docs[key]=row
    if seen_cards!=len(cards): raise ValueError('Unrecognised download card placement')
    if not docs: raise ValueError('No validated guidance records')
    result.update(found=len(docs),cards_seen=seen_cards,excluded=excluded,duplicate_occurrences=duplicates,
                  document_types=dict(kinds),sections=len(sections))
    return list(docs.values())

def fetch(session,url):
    if not safe_host(url): raise ValueError('Unsafe Swissmedic URL')
    for _ in range(4):
        with session.get(url,timeout=(10,45),stream=True,allow_redirects=False) as r:
            if r.is_redirect:
                url=urljoin(url,r.headers.get('Location',''))
                if not safe_host(url): raise ValueError('Unexpected redirect outside Swissmedic HTTPS host')
                continue
            r.raise_for_status()
            content=bytearray()
            for chunk in r.iter_content(65536):
                content.extend(chunk)
                if len(content)>MAX_BYTES: raise ValueError('Response exceeds size limit')
            return bytes(content),r.status_code
    raise ValueError('Too many redirects')

def extract(result,html_file=None):
    result['coverage']='partial; rolling six-month update listing; selected document categories only'
    result['retrieval']='local-html' if html_file else 'online'
    if html_file:
        with html_file.open('rb') as f: raw=f.read(MAX_BYTES+1)
        if len(raw)>MAX_BYTES: raise ValueError('HTML exceeds size limit')
    else:
        import requests,time
        with requests.Session() as session:
            session.headers.update({'User-Agent':AGENT+'/1.0','Accept':'text/html,text/plain;q=0.9'})
            robots,_=fetch(session,'https://www.swissmedic.ch/robots.txt')
            policy=RobotFileParser()
            policy.parse(robots.decode('utf-8',errors='replace').splitlines())
            if not policy.can_fetch(AGENT,CATALOGUE): raise ValueError('robots.txt disallows listing')
            delay=max(1.0,float(policy.crawl_delay(AGENT) or policy.crawl_delay('*') or 0))
            rate=policy.request_rate(AGENT) or policy.request_rate('*')
            if rate and rate.requests: delay=max(delay,rate.seconds/rate.requests)
            if delay>60: raise ValueError('robots.txt requires longer delay; review manually')
            time.sleep(delay)
            raw,status=fetch(session,CATALOGUE)
            result['http_status']=status
    return parse_listing(raw,result)

def existing_key(row):
    designation=row[2]
    if CODE.fullmatch(designation) or (m:=LEGACY.match(designation+' ')) and m.group(1)==designation:
        return 'code:'+designation.casefold()
    return 'asset:'+asset_url(row[5])[1]
def prepare(dbpath,out,candidates,result):
    changes=[]; updates={}; additions=0
    with closing(sqlite3.connect(dbpath.resolve().as_uri()+'?mode=ro',uri=True)) as src, closing(sqlite3.connect(out/'public.sqlite3')) as db:
        if src.execute('PRAGMA integrity_check').fetchall()!=[('ok',)]: raise ValueError('Input integrity failed')
        src.backup(db)
        sql='SELECT id,acronym,designation,title,abstract,link,source FROM standards ORDER BY id'
        before=db.execute(sql).fetchall(); old=[r for r in before if r[6]==SOURCE]; result['existing']=len(old)
        links={existing_key(r):r for r in old}
        if len(links)!=len(old): raise ValueError('Duplicate existing Swissmedic keys')
        for c in candidates:
            r=links.get(c['key'])
            row=(NAME,c['designation'],c['title'],c['abstract'],c['link'],SOURCE)
            if r:
                previous_date=re.search(r'Last updated: (\d{4}-\d{2}-\d{2})',r[4] or '')
                if previous_date and previous_date.group(1)>c['date']: continue
                if r[1:]!=row:
                    db.execute('UPDATE standards SET acronym=?,designation=?,title=?,abstract=?,link=?,source=? WHERE id=? AND source=?',row+(r[0],SOURCE)); updates[r[0]]=(r[0],)+row; changes.append(dict(change='updated',id=r[0],before=r[1:],after=row))
            else:
                db.execute('INSERT INTO standards(acronym,designation,title,abstract,link,source) VALUES(?,?,?,?,?,?)',row); additions+=1; changes.append(dict(change='new',after=row))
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
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--db',type=Path,default=Path('public.sqlite3'))
    p.add_argument('--output',type=Path,required=True)
    p.add_argument('--verify-only',action='store_true')
    p.add_argument('--html-file',type=Path,help='Optional locally saved German guidance HTML')
    args=p.parse_args()
    if args.verify_only: verify(args.output); return
    out=args.output; out.mkdir(parents=True,exist_ok=True)
    identity=hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
    result=dict(name=NAME,source=SOURCE,catalogue=CATALOGUE,mode=BUILTIN,existing=0,found=0)
    report=dict(eligible=False,changed=0,adapter_id=identity,sources=[result])
    try:
        with closing(sqlite3.connect(args.db.resolve().as_uri()+'?mode=ro',uri=True)) as db:
            result['existing']=db.execute('SELECT count(*) FROM standards WHERE source=?',(SOURCE,)).fetchone()[0]
        candidates=extract(result,args.html_file)
        changed=prepare(args.db,out,candidates,result)
        (out/'approval.json').write_text(json.dumps(dict(source=SOURCE,adapter_id=identity),sort_keys=True)+'\n')
        report.update(eligible=True,changed=changed)
    except Exception as exc:
        result.update(status='blocked; existing retained',error=str(exc))
        for n in ('public.sqlite3','search-index.json.gz','approval.json','catalogue-changes.json'):
            (out/n).unlink(missing_ok=True)
    (out/'update-report.json').write_text(json.dumps(report,ensure_ascii=False,indent=2))
    print(json.dumps(result,indent=2,ensure_ascii=False))
if __name__=='__main__': main()

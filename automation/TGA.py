"""Independent TGA updater; approval-gated publication."""
from contextlib import closing
from email.utils import parsedate_to_datetime
import argparse, datetime as dt, gzip, hashlib, json, os, re, sqlite3, time, subprocess, tempfile
from pathlib import Path
from urllib.parse import urljoin, urlsplit, urlunsplit, urlencode, parse_qs
from urllib.request import Request, urlopen, build_opener, HTTPRedirectHandler
from urllib.error import HTTPError
from lxml import html
NAME = 'TGA'
SOURCE = 'Guidance_TGA.csv'
CATALOGUE = 'https://www.tga.gov.au/resources/guidance'
LINK_PATTERN = '/articles/|/uploads/|\\.pdf'
BUILTIN = 'tga-rss-v6-publisher-dates'

EXCLUDE = re.compile(r"\b(?:withdrawn|superseded|obsolete|archived|draft|consultation|concept paper)\b", re.I)

def clean(s):
    return " ".join(s.split())

def norm(url):
    p = urlsplit(url)
    return urlunsplit((p.scheme.lower(), p.netloc.lower(), p.path.rstrip("/"), p.query, ""))

FEEDS = {
    'guidance': ('https://tga.gov.au/feeds/guidance.xml', 'Guidance'),
    'international': ('https://tga.gov.au/feeds/resource/international-scientific-guidelines.xml', 'Guidance'),
    'compositional': ('https://tga.gov.au/feeds/resource/compositional-guidelines.xml', 'Guidance'),
    'legislation': ('https://www.tga.gov.au/feeds/legislation.xml', 'Legislation'),
}

def canonical(url):
    p=urlsplit(url)
    if p.scheme not in ('http','https') or p.hostname not in ('tga.gov.au','www.tga.gov.au') or p.username or p.password or p.port not in (None,80,443):
        raise ValueError('Unexpected TGA link')
    return urlunsplit(('https','www.tga.gov.au',p.path.rstrip('/'),p.query,''))

def parse_feed(content, designation):
    from lxml import etree
    root=etree.fromstring(content, parser=etree.XMLParser(resolve_entities=False,no_network=True,load_dtd=False))
    if root.tag != 'rss' or root.find('channel') is None: raise ValueError('Expected RSS channel')
    rows={}
    for item in root.findall('channel/item'):
        title=clean(item.findtext('title') or '')
        link=canonical(clean(item.findtext('link') or ''))
        if not title or not urlsplit(link).path: raise ValueError('Missing publication title or link')
        desc=item.findtext('description') or ''
        abstract=clean(html.fromstring('<div>'+desc+'</div>').text_content()) if desc else ''
        # Preserve the calendar date in the original publisher's timezone.
        # Converting Australian midnight to UTC would move it to the prior date.
        raw_date=clean(item.findtext('pubDate') or '')
        published=''
        if raw_date:
            value=parsedate_to_datetime(raw_date)
            if value.tzinfo is None: raise ValueError('TGA RSS date has no timezone: '+raw_date)
            published=value.date().isoformat()
        row=dict(title=title,link=link,abstract=abstract,designation=designation,published=published)
        if link in rows and rows[link]!=row: raise ValueError('Conflicting duplicate feed item')
        rows[link]=row
    if not rows: raise ValueError('Empty feed')
    return rows

def extract(result, debug, feed_dir=None):
    if feed_dir is None:
        import requests
    debug.mkdir(parents=True,exist_ok=True)
    docs={}; statuses=[]
    result['feeds']=statuses
    result['retrieval']='local' if feed_dir is not None else 'online'
    result['coverage']='partial; RSS updates only; no completeness claim'
    for name,(url,designation) in FEEDS.items():
        status=dict(name=name,url=url,retrieval=result['retrieval']); statuses.append(status)
        try:
            if feed_dir is not None:
                path=feed_dir/(name+'.xml')
                status['local_file']=str(path)
                if not path.is_file(): raise ValueError('Local feed not provided')
                with path.open('rb') as f: content=f.read(12_000_001)
                if len(content)>12_000_000: raise ValueError('Feed too large')
            else:
                with requests.get(url,headers={'User-Agent':'StandardsSelector-CatalogueMonitor/3.0','Accept':'application/rss+xml, application/xml, text/xml'},timeout=(10,45),stream=True) as r:
                    status['http_status']=r.status_code
                    status['final_url']=r.url
                    status['content_type']=r.headers.get('Content-Type','')
                    canonical(r.url)
                    r.raise_for_status()
                    content=bytearray()
                    for chunk in r.iter_content(65536):
                        content.extend(chunk)
                        if len(content)>12_000_000: raise ValueError('Feed too large')
            (debug/(name+'.xml')).write_bytes(content)
            rows=parse_feed(bytes(content),designation)
            if any(k in docs and docs[k]!=v for k,v in rows.items()): raise ValueError('Conflicting cross-feed records')
            docs.update(rows); status.update(status='validated',found=len(rows))
        except Exception as exc:
            status.update(status='blocked',error=str(exc))
    result['feeds_validated']=sum(s['status']=='validated' for s in statuses)
    result['feeds_blocked']=sum(s['status']=='blocked' for s in statuses)
    result['all_feeds_validated']=result['feeds_blocked']==0
    if not docs: raise ValueError('No validated RSS records; existing retained')
    result['found']=len(docs)
    return list(docs.values())

def prepare(dbpath,out,candidates,result):
    changes=[]; updates={}; additions=0
    with closing(sqlite3.connect(dbpath.resolve().as_uri()+'?mode=ro',uri=True)) as src, closing(sqlite3.connect(out/'public.sqlite3')) as db:
        if src.execute('PRAGMA integrity_check').fetchall()!=[('ok',)]: raise ValueError('Input integrity failed')
        src.backup(db)
        sql='SELECT id,acronym,designation,title,abstract,link,source FROM standards ORDER BY id'
        before=db.execute(sql).fetchall(); old=[r for r in before if r[6]==SOURCE]; result['existing']=len(old)
        links={canonical(r[5]):r for r in old}
        if len(links)!=len(old): raise ValueError('Duplicate existing TGA URLs')
        for c in candidates:
            r=links.get(c['link'])
            date=c['published']
            previous=re.match(r'^((?:19|20)\d{2}-\d{2}-\d{2})\s*\|',r[2]) if r else None
            prior_date=previous[1] if previous else ''
            if prior_date and date and date<prior_date:
                # An older local feed must not replace a fresher dated record.
                continue
            date=date or prior_date
            designation=(date+' | ' if date else '')+c['designation']
            abstract=c['abstract'] or (r[4] if r else '')
            abstract=re.sub(r'^TGA RSS publication date: \d{4}-\d{2}-\d{2}\.\s*','',abstract)
            if date: abstract=('TGA RSS publication date: '+date+'. '+abstract).strip()
            row=(NAME,designation,c['title'],abstract,c['link'],SOURCE)
            if r:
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
    tga_rows=[r for r in after if r[6]==SOURCE]
    dated=sum(bool(re.match(r'^\d{4}-\d{2}-\d{2}\s*\|',r[2])) for r in tga_rows)
    result.update(new=additions,updated=len(updates),removed=0,unchanged=len(old)-len(updates),dated=dated,undated=len(tga_rows)-dated,status='validated')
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
    p=argparse.ArgumentParser(); p.add_argument('--db',type=Path,default=Path('public.sqlite3')); p.add_argument('--output',type=Path,required=True); p.add_argument('--verify-only',action='store_true'); p.add_argument('--feed-dir',type=Path,help='Import local XML files only; no TGA network requests'); args=p.parse_args()
    if args.verify_only: verify(args.output); return
    out=args.output; out.mkdir(parents=True,exist_ok=True)
    identity=hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
    result=dict(name=NAME,source=SOURCE,catalogue=CATALOGUE,mode=BUILTIN,existing=0,found=0)
    report=dict(eligible=False,changed=0,adapter_id=identity,sources=[result])
    try:
        with closing(sqlite3.connect(args.db.resolve().as_uri()+'?mode=ro',uri=True)) as db: result['existing']=db.execute('SELECT count(*) FROM standards WHERE source=?',(SOURCE,)).fetchone()[0]
        candidates=extract(result,out/"diagnostics",args.feed_dir); changed=prepare(args.db,out,candidates,result)
        (out/'approval.json').write_text(json.dumps(dict(source=SOURCE,adapter_id=identity),sort_keys=True)+'\n')
        report.update(eligible=True,changed=changed)
    except Exception as exc:
        result.update(status='blocked; existing retained',error=str(exc))
        for n in ('public.sqlite3','search-index.json.gz','approval.json','catalogue-changes.json'): (out/n).unlink(missing_ok=True)
    (out/'update-report.json').write_text(json.dumps(report,ensure_ascii=False,indent=2))
    print(json.dumps({k:v for k,v in result.items() if k!='candidates'},indent=2))
if __name__=='__main__': main()

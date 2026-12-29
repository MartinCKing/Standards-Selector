"""Synchronize current IMDRF library documents and their current attachments."""
from __future__ import annotations
import argparse,gzip,json,re,sqlite3,time,urllib.request
from collections import Counter
from contextlib import closing
from datetime import datetime,timezone
from pathlib import Path
from urllib.parse import urljoin,urlsplit,urlunsplit,unquote,quote,parse_qs

from lxml import html as lh

URL='https://www.imdrf.org/documents/library'
SOURCE='Guidance_IMDRF.csv'
DB,INDEX='public.sqlite3','search-index.json.gz'
COLS='acronym,designation,title,abstract,link,source'
CATEGORIES={'Technical document','Information document','Outcome statement','Procedural document'}
MIN_PAGES=100
FORMATS=['pdf','xlsx','xls','xlsm','csv','json','xml','docx','doc','pptx','ppt','txt','zip','rtf','ods','odt','xltx','pptm']


def tidy(s): return ' '.join(str(s or '').split())
def text(node): return tidy(' '.join(node.itertext())) if node is not None else ''
def first(nodes): return nodes[0] if nodes else None
def cls(name): return "contains(concat(' ',normalize-space(@class),' '),' "+name+" ')"
def nodes(root,name): return root.xpath('.//*['+cls(name)+']')


def canonical(raw,base=URL):
    p=urlsplit(urljoin(base,raw))
    if p.scheme not in ('http','https') or p.hostname not in ('www.imdrf.org','imdrf.org'): raise ValueError('Non-IMDRF URL: '+raw)
    path=quote(unquote(p.path),safe='/:-._~!$&()*+,;=@')
    return urlunsplit(('https','www.imdrf.org',path,p.query,''))


def fetch(url):
    for attempt in range(3):
        try:
            req=urllib.request.Request(url,headers={'User-Agent':'Mozilla/5.0 StandardsSelector IMDRF catalogue updater','Accept':'text/html','Cache-Control':'no-cache'})
            with urllib.request.urlopen(req,timeout=60) as r:
                canonical(r.geturl()); data=r.read(15_000_001)
                if len(data)>15_000_000: raise ValueError('IMDRF HTML too large')
                return data
        except (OSError,TimeoutError):
            if attempt==2: raise
            time.sleep(2**attempt)


def parse_index(data):
    doc=lh.fromstring(data)
    if text(first(doc.xpath('//h1')))!='IMDRF documents': raise ValueError('IMDRF library heading missing')
    counts={}
    for a in doc.xpath('//*[@id="block-documenttypefacet"]//a[@data-drupal-facet-item-count]'):
        label=text(first(nodes(a,'facet-item__value'))); num=int(a.get('data-drupal-facet-item-count'))
        if label in counts: raise ValueError('Duplicate IMDRF type count')
        counts[label]=num
    if set(counts)!=CATEGORIES or sum(counts.values())<MIN_PAGES: raise ValueError('Unexpected IMDRF category counts: '+str(counts))
    cards=[]
    for article in doc.xpath('//main//article['+cls('node--view-mode-teaser-small')+']'):
        a=first(article.xpath('.//h3//a[@href]'))
        if a is None: raise ValueError('IMDRF missing document card link')
        url=canonical(a.get('href'));title=text(a)
        category=text(first(nodes(article,'field--name-type')));published=text(first(article.xpath('.//time')))
        if not re.fullmatch(r'/documents/[^/]+',urlsplit(url).path) or urlsplit(url).query or category not in CATEGORIES or not title:
            raise ValueError('Invalid IMDRF library card: '+url)
        cards.append((url,title,category,published))
    next_links=doc.xpath('//nav[@aria-labelledby="pagination-heading"]//a[@rel="next"]/@href')
    if len(next_links)>1: raise ValueError('Ambiguous next page')
    next_url=canonical(next_links[0]) if next_links else ''
    if next_url and (urlsplit(next_url).path!=urlsplit(URL).path or set(parse_qs(urlsplit(next_url).query))!={'page'}): raise ValueError('Unexpected IMDRF pagination')
    if not cards: raise ValueError('No IMDRF document cards')
    return counts,cards,next_url


def discover():
    seen=set();pages=set();cards=[];expected=None;url=URL
    while url:
        if url in pages or len(pages)>=80: raise ValueError('IMDRF pagination loop')
        pages.add(url);counts,batch,next_url=parse_index(fetch(url))
        if expected is None: expected=counts
        if counts!=expected: raise ValueError('IMDRF facet totals changed during extraction')
        for row in batch:
            if row[0] in seen: raise ValueError('Duplicate IMDRF library card: '+row[0])
            seen.add(row[0]);cards.append(row)
        print(f'IMDRF library page {len(pages)}: {len(cards)}/{sum(expected.values())} document pages',flush=True)
        url=next_url
    actual=Counter(r[2] for r in cards)
    if actual!=expected: raise ValueError(f'IMDRF catalogue incomplete: expected {expected}; got {dict(actual)}')
    return cards,len(pages),expected


def archived(node):
    return any('archived' in ((a.get('id') or '')+' '+(a.get('class') or '')).casefold() for a in node.iterancestors())


def field(root,name):
    elem=first(nodes(root,name));return text(first(nodes(elem,'field__item'))) if elem is not None else ''


def release_info(collection):
    release=first(collection.xpath('ancestor::*['+cls('file-collections--release')+'][1]'))
    if release is None: return '', ''
    code=text(first(nodes(release,'file-collections__code')))
    code=re.sub(r'^IMDRF\s+code\s*:\s*','',code,flags=re.I)
    published=text(first(release.xpath('.//*[contains(@class,"file-collections__published-date")]//time')))
    return code,published


def parse_detail(data,card):
    url,listed_title,category,listed_date=card;doc=lh.fromstring(data)
    article=first(doc.xpath('//main//article['+cls('node--view-mode-full')+']'))
    if article is None: raise ValueError('Missing IMDRF document article: '+url)
    title=text(first(article.xpath('.//h1')))
    if not title or title.casefold()!=listed_title.casefold(): raise ValueError('IMDRF detail title mismatch: '+url)
    code=field(article,'field--name-field-doc-code');published=field(article,'field--name-field-published-date') or listed_date
    status=field(article,'field--name-field-technical-document-status')
    if status and status.casefold() not in ('final','published','current'):
        if any(word in status.casefold() for word in ('draft','archived','obsolete','superseded','withdrawn','consultation')):return [],dict(excluded_status=1)
        raise ValueError('Unknown IMDRF status: '+status+' '+url)
    collections=nodes(article,'file-collection');current=[];archive_count=0;skip=0
    for c in collections:
        if archived(c): archive_count+=1;continue
        if any('translation' in ((a.get('class') or '')+' '+(a.get('id') or '')).casefold() for a in [c,*c.iterancestors()]):skip+=1;continue
        release_code,release_date=release_info(c)
        if re.search(r'\b(?:DRAFT|SUPERSEDED|WITHDRAWN|OBSOLETE|ARCHIVED)\b',release_code,re.I):skip+=1;continue
        file_title=text(first(nodes(c,'file-collection__header'))) or title
        links=[]
        for a in c.xpath('.//a['+cls('file')+'][@href]'):
            try:target=canonical(a.get('href'),url)
            except ValueError:continue  # Keep official landing links, not unverified external files.
            path=urlsplit(target).path
            ext=Path(path).suffix.lower().lstrip('.')
            if '/archive/' in path.casefold() or '/archived/' in path.casefold():skip+=1;continue
            if ext in FORMATS: links.append((FORMATS.index(ext),target,ext))
        if not links:continue
        unique=sorted(set(links));primary=unique[0][1]
        info=['IMDRF document type: '+category,'Status: '+(status or 'Listed in IMDRF document library')]
        if release_date or published:info.append('Published: '+(release_date or published))
        if release_code or code:info.append('IMDRF code: '+(release_code or code))
        info.append('Official document page: '+url)
        if len(unique)>1:info.extend('Alternate '+ext.upper()+': '+link for _,link,ext in unique[1:])
        current.append(('IMDRF',release_code or code or category,file_title,'\n'.join(info),primary,SOURCE))
    if not current:
        if archive_count or skip: return [],dict(archive_collections=archive_count,excluded_status=1)
        info='IMDRF document type: '+category+'\nPublished: '+published+'\nOfficial document page: '+url
        current=[('IMDRF',code or category,title,info,url,SOURCE)]
    return current,dict(archive_collections=archive_count,excluded_collections=skip)


def extract():
    cards,pages,counts=discover();items={};stats=Counter()
    for i,card in enumerate(cards,1):
        rows,local=parse_detail(fetch(card[0]),card);stats.update(local)
        if rows:stats['current_pages']+=1
        for row in rows:
            if row[4] in items:stats['duplicate_links']+=1
            else:items[row[4]]=row
        print(f'IMDRF document {i}/{len(cards)}: {len(rows)} current entries; {len(items)} unique links',flush=True)
        if i<len(cards):time.sleep(.25)
    if stats['current_pages']<max(MIN_PAGES,len(cards)*.9) or len(items)<MIN_PAGES:
        raise ValueError('Too few current IMDRF pages; no publication')
    return items,dict(stats,library_pages=len(cards),index_pages=pages,category_counts=counts,records=len(items))


def ro(p):return sqlite3.connect(p.resolve().as_uri()+'?mode=ro',uri=True)
def payload(db):
    stamp=db.execute("SELECT value FROM metadata WHERE key='exported_utc'").fetchone()[0]
    return {'format':1,'exported':stamp,'rows':[list(r) for r in db.execute("SELECT id,acronym,designation,title,'',link,source FROM standards ORDER BY id")]}


def verify(out):
    if any((out/name).stat().st_size>=95_000_000 for name in (DB,INDEX)):raise ValueError('File approaches GitHub limit')
    with closing(ro(out/DB)) as db:
        if db.execute('PRAGMA integrity_check').fetchall()!=[('ok',)]:raise ValueError('SQLite integrity failed')
        expected=payload(db)
    with gzip.open(out/INDEX,'rt',encoding='utf-8') as f:
        if json.load(f)!=expected:raise ValueError('Fast-load index mismatch')


def prepare(dbpath,out,records,stats):
    if len(records)<MIN_PAGES or any(k!=r[4] or r[5]!=SOURCE for k,r in records.items()):raise ValueError('Invalid IMDRF catalogue')
    if out.exists():raise ValueError('Use a new output directory')
    out.mkdir(parents=True);report=dict(stats,new=0,updated=0,removed=0,unchanged=0);changes=[]
    with closing(ro(dbpath)) as src,closing(sqlite3.connect(out/DB)) as db:
        if src.execute('PRAGMA integrity_check').fetchall()!=[('ok',)]:raise ValueError('Input SQLite integrity failed')
        src.backup(db)
        old=db.execute(f'SELECT id,{COLS} FROM standards WHERE source=? ORDER BY id',(SOURCE,)).fetchall()
        other=db.execute('SELECT * FROM standards WHERE source<>? ORDER BY id',(SOURCE,)).fetchall()
        previous=db.execute("SELECT value FROM metadata WHERE key='imdrf_library_pages'").fetchone()
        # First run intentionally replaces legacy broad PDF scraping with the
        # complete current library; subsequent runs also check shrinkage.
        if not old or (previous and (stats['library_pages']<int(previous[0])*.8 or len(records)<len(old)*.75)):
            raise ValueError('IMDRF source absent or unexpectedly reduced; review manually')
        lookup={}
        for r in old:
            try:lookup.setdefault(canonical(r[5]),r)
            except ValueError:pass
        matched=set()
        for k,r in sorted(records.items()):
            prior=lookup.get(k)
            if prior is None:
                db.execute(f'INSERT INTO standards({COLS}) VALUES(?,?,?,?,?,?)',r);report['new']+=1;changes.append({'change':'new','row':r})
            else:
                matched.add(prior[0])
                if tuple(prior[1:])!=r:
                    db.execute('UPDATE standards SET acronym=?,designation=?,title=?,abstract=?,link=? WHERE id=? AND source=?',(*r[:5],prior[0],SOURCE));report['updated']+=1;changes.append({'change':'updated','before':prior[1:],'after':r})
                else:report['unchanged']+=1
        for r in old:
            if r[0] not in matched:
                db.execute('DELETE FROM standards WHERE id=? AND source=?',(r[0],SOURCE));report['removed']+=1;changes.append({'change':'not_in_current_IMDRF_library','row':r[1:]})
        if db.execute('SELECT * FROM standards WHERE source<>? ORDER BY id',(SOURCE,)).fetchall()!=other:raise ValueError('Non-IMDRF rows changed')
        active=db.execute(f'SELECT {COLS} FROM standards WHERE source=?',(SOURCE,)).fetchall()
        if len(active)!=len(records) or {r[4]:tuple(r) for r in active}!=records:raise ValueError('IMDRF source reconciliation failed')
        report.update(total_before=len(old)+len(other),total_after=len(active)+len(other))
        if report['total_after']!=report['total_before']+report['new']-report['removed']:raise ValueError('Total reconciliation failed')
        if report['new']+report['updated']+report['removed']:
            db.execute("INSERT OR REPLACE INTO metadata VALUES('exported_utc',?)",(datetime.now(timezone.utc).isoformat(),))
            db.execute("INSERT OR REPLACE INTO metadata VALUES('imdrf_library_pages',?)",(str(stats['library_pages']),))
        db.commit();data=payload(db)
    (out/INDEX).write_bytes(gzip.compress(json.dumps(data,ensure_ascii=False,separators=(',',':')).encode(),mtime=0));verify(out)
    (out/'update-report.json').write_text(json.dumps(report,indent=2),encoding='utf-8')
    (out/'IMDRF-changes.json').write_text(json.dumps(changes,ensure_ascii=False,indent=2),encoding='utf-8')
    return report


def main():
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('--db',type=Path,default=Path(DB));p.add_argument('--output',type=Path,required=True);p.add_argument('--verify-only',action='store_true');a=p.parse_args()
    if a.verify_only:verify(a.output);return
    records,stats=extract();print(json.dumps(prepare(a.db,a.output,records,stats),indent=2))


if __name__=='__main__':main()

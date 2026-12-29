"""Synchronize current IMDRF library documents and their current attachments."""
from __future__ import annotations
import argparse,gzip,json,re,sqlite3,time,urllib.request
from collections import Counter
from contextlib import closing
from datetime import datetime,timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.parse import urljoin,urlsplit,urlunsplit,unquote,quote,parse_qs,urlencode

from lxml import html as lh, etree
from urllib.error import HTTPError

URL='https://www.imdrf.org/documents/library'
ALL_TYPES=URL+'?f%5B0%5D=type%3Ainformation_document&f%5B1%5D=type%3Aoutcome_statement&f%5B2%5D=type%3Aprocedural_document&f%5B3%5D=type%3Atechnical_document'
SOURCE='Guidance_IMDRF.csv'
DB,INDEX='public.sqlite3','search-index.json.gz'
COLS='acronym,designation,title,abstract,link,source'
CATEGORIES={'Technical document','Information document','Outcome statement','Procedural document'}
MIN_PAGES=100
REQUEST_INTERVAL=1.5   # minimum seconds between completed request and next request
MAX_REQUEST_INTERVAL=5.0
DETAIL_RETRY_DELAYS=(5,15)
MAX_DETAIL_FAILURES=3
_last_request_finished=None
_request_interval=REQUEST_INTERVAL
_healthy_requests=0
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


def slow_down(reason):
    global _request_interval,_healthy_requests
    _healthy_requests=0
    _request_interval=min(MAX_REQUEST_INTERVAL,max(3.0,_request_interval*1.5))
    print(f'IMDRF adaptive throttle: {_request_interval:.1f}s between requests ({reason})',flush=True)


def healthy():
    global _request_interval,_healthy_requests
    _healthy_requests+=1
    if _healthy_requests>=20:
        _healthy_requests=0
        _request_interval=max(REQUEST_INTERVAL,_request_interval-.5)


def fetch(url,accept='text/html'):
    global _last_request_finished
    for attempt in range(3):
        try:
            if _last_request_finished is not None:
                delay=_request_interval-(time.monotonic()-_last_request_finished)
                if delay>0:time.sleep(delay)
            req=urllib.request.Request(url,headers={'User-Agent':'Mozilla/5.0 StandardsSelector IMDRF catalogue updater','Accept':accept,'Cache-Control':'no-cache'})
            try:
                with urllib.request.urlopen(req,timeout=60) as r:
                    canonical(r.geturl()); data=r.read(15_000_001)
                    if len(data)>15_000_000: raise ValueError('IMDRF HTML too large')
                    healthy();return data
            finally:_last_request_finished=time.monotonic()
        except HTTPError as exc:
            if exc.code in (401,403): raise ValueError(f'IMDRF access denied ({exc.code}) for {url}') from exc
            if exc.code in (429,500,502,503,504):slow_down(f'HTTP {exc.code}')
            if attempt==2 or exc.code not in (429,500,502,503,504): raise
            wait=10*(2**attempt)
            retry_after=exc.headers.get('Retry-After','') if exc.headers else ''
            if retry_after:
                try:wait=max(wait,int(retry_after))
                except ValueError:
                    try:wait=max(wait,(parsedate_to_datetime(retry_after)-datetime.now(timezone.utc)).total_seconds())
                    except (ValueError,TypeError):pass
            # If the server requests a long cooldown, stop rather than overload it.
            if wait>120:raise RuntimeError(f'IMDRF requested a long cooldown ({wait:.0f} seconds); no publication') from exc
            print(f'IMDRF HTTP {exc.code}; waiting {wait:.0f}s before retry',flush=True)
            time.sleep(wait)
        except (OSError,TimeoutError):
            slow_down('network error')
            if attempt==2: raise
            time.sleep(5*(2**attempt))


def parse_index(data, category_filter=None):
    doc=lh.fromstring(data)
    if text(first(doc.xpath('//h1')))!='IMDRF documents': raise ValueError('IMDRF library heading missing')
    counts={}
    for a in doc.xpath('//*[@id="block-documenttypefacet"]//a[@data-drupal-facet-item-count]'):
        label=text(first(nodes(a,'facet-item__value'))); num=int(a.get('data-drupal-facet-item-count'))
        if label in counts: raise ValueError('Duplicate IMDRF type count')
        counts[label]=num
    if category_filter is None and (set(counts)!=CATEGORIES or sum(counts.values())<MIN_PAGES):
        raise ValueError('Unexpected IMDRF category counts: '+str(counts))
    cards=[]
    for article in doc.xpath('//main//article['+cls('node--view-mode-teaser-small')+']'):
        a=first(article.xpath('.//h3//a[@href]'))
        if a is None: raise ValueError('IMDRF missing document card link')
        url=canonical(a.get('href'));title=text(a)
        category=text(first(nodes(article,'field--name-type')));published=text(first(article.xpath('.//time')))
        if not re.fullmatch(r'/documents/[^/]+',urlsplit(url).path) or urlsplit(url).query or category not in CATEGORIES or not title:
            raise ValueError('Invalid IMDRF library card: '+url)
        if category_filter is not None and category!=category_filter:
            raise ValueError('IMDRF filtered catalogue returned unexpected category: '+url)
        cards.append((url,title,category,published))
    next_links=doc.xpath('//nav[@aria-labelledby="pagination-heading"]//a[@rel="next"]/@href')
    if len(next_links)>1: raise ValueError('Ambiguous next page')
    next_url=canonical(next_links[0]) if next_links else ''
    if next_url:
        query=parse_qs(urlsplit(next_url).query,keep_blank_values=True)
        selected={k:v for k,v in query.items() if k.startswith('f[')}
        all_selected=parse_qs(urlsplit(ALL_TYPES).query)
        if (urlsplit(next_url).path!=urlsplit(URL).path or
                set(query)-{'page','keys',*all_selected} or
                (selected and selected!=all_selected) or
                ('keys' in query and query['keys']!=['']) or
                len(query.get('page',[]))!=1 or not query['page'][0].isdigit()):
            raise ValueError('Unexpected IMDRF pagination: '+next_url)
    if not cards: raise ValueError('No IMDRF document cards')
    return counts,cards,next_url


def complete_rss_snapshot(expected,seen):
    """Use the explicitly linked official RSS feed only when it lists every document."""
    raw=fetch('https://www.imdrf.org/documents.xml','application/rss+xml, application/xml, text/xml')
    root=etree.fromstring(raw,parser=etree.XMLParser(resolve_entities=False,no_network=True))
    urls=set()
    for item in root.xpath("//*[local-name()='item']"):
        link=first(item.xpath("./*[local-name()='link']/text()"))
        if not link:continue
        try:url=canonical(link)
        except ValueError:continue
        if re.fullmatch(r'/documents/[^/]+',urlsplit(url).path) and not urlsplit(url).query:urls.add(url)
    if len(urls)!=sum(expected.values()) or not set(seen).issubset(urls):
        raise ValueError(f'Official RSS does not contain the entire catalogue ({len(urls)} links)')
    rows=dict(seen)
    for url in sorted(urls-set(seen)):
        doc=lh.fromstring(fetch(url))
        article=first(doc.xpath('//main//article['+cls('node--view-mode-full')+']'))
        if article is None:raise ValueError('RSS detail article missing: '+url)
        title=text(first(article.xpath('.//h1')))
        category=text(first(nodes(article,'field--name-type')))
        published=field(article,'field--name-field-published-date')
        if not title or category not in CATEGORIES:raise ValueError('RSS detail category not verified: '+url)
        rows[url]=(url,title,category,published)
    if Counter(r[2] for r in rows.values())!=expected:raise ValueError('RSS category totals do not match public library')
    return rows


def discover():
    """Recover pagination overlap without treating missing documents as withdrawn."""
    seen={};expected=None;page_count=0;duplicate_count=0
    def traverse(start_url,category_filter=None):
        nonlocal expected,page_count,duplicate_count
        visited=set();url=start_url
        while url:
            if url in visited or len(visited)>=80:
                raise ValueError('IMDRF pagination loop')
            visited.add(url)
            counts,batch,next_url=parse_index(fetch(url),category_filter)
            page_count+=1
            if category_filter is None:
                if expected is None: expected=counts
                if counts!=expected:
                    raise ValueError('IMDRF facet totals changed during extraction')
            for row in batch:
                prior=seen.get(row[0])
                if prior is not None:
                    if prior!=row:
                        raise ValueError('IMDRF card metadata changed during extraction: '+row[0])
                    duplicate_count+=1
                    continue
                seen[row[0]]=row
            actual=Counter(r[2] for r in seen.values())
            if any(actual[k]>expected[k] for k in actual):
                raise ValueError('IMDRF catalogue exceeded advertised category totals')
            label=category_filter or 'all'
            print(f'IMDRF library {label} page {len(visited)}: '
                  f'{len(seen)}/{sum(expected.values())} unique document pages; '
                  f'{duplicate_count} repeated cards skipped',flush=True)
            url=next_url

    # Public views only: plain listing, the user's all-four-types selection,
    # and ordinary empty-keyword search. Do not request single-type filters.
    for attempt,start in enumerate((URL,ALL_TYPES,URL+'?keys='),1):
        try:traverse(start)
        except ValueError as exc:
            if start!=URL and 'access denied' in str(exc):
                print(f'IMDRF optional public view unavailable: {exc}',flush=True)
                continue
            raise
        actual=Counter(r[2] for r in seen.values())
        if actual==expected: break
        print(f'IMDRF catalogue pass {attempt} incomplete: {dict(actual)}',flush=True)
        time.sleep(1)
    if Counter(r[2] for r in seen.values())!=expected:
        try:seen=complete_rss_snapshot(expected,seen)
        except (ValueError,OSError,etree.XMLSyntaxError) as exc:
            print(f'IMDRF RSS recovery unavailable/incomplete: {exc}',flush=True)
    actual=Counter(r[2] for r in seen.values())
    if actual!=expected:
        if len(seen)<MIN_PAGES or len(seen)*100<sum(expected.values())*95 or any(actual[k]*100<expected[k]*90 for k in expected):
            raise ValueError(f'IMDRF catalogue coverage below safe incremental threshold: expected {expected}; got {dict(actual)}. SQLite unchanged.')
        print(f'::warning::IMDRF partial catalogue: {len(seen)}/{sum(expected.values())}. Verified records only; unmatched historical records retained.',flush=True)
    # Recheck totals after recovery before any detail processing or database update.
    counts,_,_=parse_index(fetch(URL))
    if counts!=expected:
        raise ValueError('IMDRF facet totals changed during recovery; SQLite unchanged')
    print(f'IMDRF discovery: {len(seen)}/{sum(expected.values())} unique pages, {duplicate_count} repeated cards skipped',flush=True)
    return list(seen.values()),page_count,expected


def archived(node):
    return any('archived' in ((a.get('id') or '')+' '+(a.get('class') or '')).casefold() for a in [node,*node.iterancestors()])


def collection_links(collection,url):
    result=set()
    for a in collection.xpath('.//a['+cls('file')+'][@href]'):
        try:target=canonical(a.get('href'),url)
        except ValueError:continue
        if Path(urlsplit(target).path).suffix.lower().lstrip('.') in FORMATS:result.add(target)
    return result


def field(root,name):
    elem=first(nodes(root,name));return text(first(nodes(elem,'field__item'))) if elem is not None else ''


def release_info(collection):
    release=first(collection.xpath('ancestor::*['+cls('file-collections--release')+'][1]'))
    if release is None: return '', ''
    code=text(first(nodes(release,'file-collections__code')))
    code=re.sub(r'^IMDRF\s+code\s*:\s*','',code,flags=re.I)
    published=text(first(release.xpath('.//*[contains(@class,"file-collections__published-date")]//time')))
    return code,published


def detail_article(doc,listed_title,category):
    article=first(doc.xpath('//main//article['+cls('node--view-mode-full')+']'))
    if article is not None:return article
    # Some older documents may use a different article class. Accept only an
    # unambiguous main/article with matching title and document-specific markers.
    candidates=doc.xpath('//main//article') or doc.xpath('//main')
    matches=[]
    for candidate in candidates:
        titles=candidate.xpath('.//h1')
        if len(titles)!=1 or text(titles[0]).casefold()!=listed_title.casefold():continue
        doc_type=text(first(nodes(candidate,'field--name-type')))
        if doc_type and doc_type!=category:continue
        if not (nodes(candidate,'file-collection') or nodes(candidate,'field--name-field-doc-code')):continue
        matches.append(candidate)
    return matches[0] if len(matches)==1 else None


def parse_detail(data,card):
    url,listed_title,category,listed_date=card;doc=lh.fromstring(data)
    article=detail_article(doc,listed_title,category)
    if article is None: raise ValueError('Missing IMDRF document article: '+url)
    title=text(first(article.xpath('.//h1')))
    if not title or title.casefold()!=listed_title.casefold(): raise ValueError('IMDRF detail title mismatch: '+url)
    code=field(article,'field--name-field-doc-code');published=field(article,'field--name-field-published-date') or listed_date
    status=field(article,'field--name-field-technical-document-status')
    if status and status.casefold() not in ('final','published','current'):
        if any(word in status.casefold() for word in ('draft','archived','obsolete','superseded','withdrawn','consultation')):
            return [],dict(excluded_status=1,_noncurrent_links=sorted(collection_links(article,url)|{url}),_noncurrent_pages=[url],_current_links=[])
        raise ValueError('Unknown IMDRF status: '+status+' '+url)
    collections=nodes(article,'file-collection');current=[];archive_count=0;skip=0;noncurrent=set();current_links=set()
    for c in collections:
        if archived(c): archive_count+=1;noncurrent.update(collection_links(c,url));continue
        if any('translation' in ((a.get('class') or '')+' '+(a.get('id') or '')).casefold() for a in [c,*c.iterancestors()]):skip+=1;continue
        release_code,release_date=release_info(c)
        if re.search(r'\b(?:DRAFT|SUPERSEDED|WITHDRAWN|OBSOLETE|ARCHIVED)\b',release_code,re.I):skip+=1;noncurrent.update(collection_links(c,url));continue
        file_title=text(first(nodes(c,'file-collection__header'))) or title
        links=[]
        for a in c.xpath('.//a['+cls('file')+'][@href]'):
            try:target=canonical(a.get('href'),url)
            except ValueError:continue  # Keep official landing links, not unverified external files.
            path=urlsplit(target).path
            ext=Path(path).suffix.lower().lstrip('.')
            if '/archive/' in path.casefold() or '/archived/' in path.casefold():skip+=1;noncurrent.add(target);continue
            if ext in FORMATS: links.append((FORMATS.index(ext),target,ext))
        if not links:continue
        unique=sorted(set(links));primary=unique[0][1];current_links.update(link for _,link,_ in unique)
        info=['IMDRF document type: '+category,'Status: '+(status or 'Listed in IMDRF document library')]
        if release_date or published:info.append('Published: '+(release_date or published))
        if release_code or code:info.append('IMDRF code: '+(release_code or code))
        info.append('Official document page: '+url)
        if len(unique)>1:info.extend('Alternate '+ext.upper()+': '+link for _,link,ext in unique[1:])
        current.append(('IMDRF',release_code or code or category,file_title,'\n'.join(info),primary,SOURCE))
    if not current:
        if archive_count or skip: return [],dict(archive_collections=archive_count,excluded_status=1,_noncurrent_links=sorted(noncurrent),_noncurrent_pages=[],_current_links=[])
        info='IMDRF document type: '+category+'\nPublished: '+published+'\nOfficial document page: '+url
        current=[('IMDRF',code or category,title,info,url,SOURCE)];current_links.add(url)
    return current,dict(archive_collections=archive_count,excluded_collections=skip,_noncurrent_links=sorted(noncurrent-current_links),_noncurrent_pages=[],_current_links=sorted(current_links))


def read_detail(card):
    for attempt in range(len(DETAIL_RETRY_DELAYS)+1):
        try:return parse_detail(fetch(card[0]),card)
        except HTTPError:
            # HTTP retries handled by fetch(); do not repeat rejected requests here.
            raise
        except (ValueError,OSError,etree.LxmlError) as exc:
            if 'access denied' in str(exc) or attempt==len(DETAIL_RETRY_DELAYS):raise
            slow_down('incomplete document response')
            delay=DETAIL_RETRY_DELAYS[attempt]
            print(f'IMDRF detail retry {attempt+1}/{len(DETAIL_RETRY_DELAYS)} after {delay}s: {card[0]}: {exc}',flush=True)
            time.sleep(delay)


def extract():
    cards,pages,counts=discover();items={};stats=Counter();noncurrent=set();noncurrent_pages=set();current_links=set();failed=[]
    for i,card in enumerate(cards,1):
        try:rows,local=read_detail(card)
        except (ValueError,OSError,etree.LxmlError) as exc:
            if isinstance(exc,HTTPError) and exc.code in (429,503):raise
            failed.append({'url':card[0],'category':card[2],'error':str(exc)})
            print(f'::warning::IMDRF document {i}/{len(cards)} unavailable after retries; historical records retained: {card[0]}: {exc}',flush=True)
            if len(failed)>min(MAX_DETAIL_FAILURES,max(1,int(len(cards)*.03))):
                raise ValueError('Too many unavailable IMDRF detail pages; no publication') from exc
            continue
        noncurrent.update(local.pop('_noncurrent_links',[]));noncurrent_pages.update(local.pop('_noncurrent_pages',[]));current_links.update(local.pop('_current_links',[]));stats.update(local)
        if rows:stats['current_pages']+=1
        for row in rows:
            if row[4] in items:stats['duplicate_links']+=1
            else:items[row[4]]=row
        print(f'IMDRF document {i}/{len(cards)}: {len(rows)} current entries; {len(items)} unique links',flush=True)
    if stats['current_pages']<max(MIN_PAGES,len(cards)*.9) or len(items)<MIN_PAGES:
        raise ValueError('Too few current IMDRF pages; no publication')
    found=dict(Counter(r[2] for r in cards))
    return items,dict(stats,library_pages=len(cards),advertised_pages=sum(counts.values()),missing_pages=sum(counts.values())-len(cards),detail_pages_verified=len(cards)-len(failed),detail_failures=len(failed),failed_detail_pages=failed,unverified_pages_total=sum(counts.values())-len(cards)+len(failed),catalogue_complete=found==counts and not failed,index_pages=pages,category_counts=counts,observed_category_counts=found,records=len(items),_noncurrent_links=sorted(noncurrent-current_links-set(items)),_noncurrent_pages=sorted(noncurrent_pages))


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
    stats=dict(stats)
    complete=stats.get('catalogue_complete') is True
    noncurrent=set(stats.pop('_noncurrent_links',[]))-set(records)
    noncurrent_pages=set(stats.pop('_noncurrent_pages',[]))
    if not complete:
        observed=stats['observed_category_counts'];expected=stats['category_counts']
        if stats['library_pages']*100<sum(expected.values())*95 or any(observed.get(k,0)*100<v*90 for k,v in expected.items()):
            raise ValueError('Coverage below incremental safety threshold')
    if out.exists():raise ValueError('Use a new output directory')
    out.mkdir(parents=True);report=dict(stats,new=0,updated=0,removed=0,unchanged=0,retained_unverified=0,explicit_noncurrent_links=len(noncurrent),explicit_noncurrent_pages=len(noncurrent_pages));changes=[]
    with closing(ro(dbpath)) as src,closing(sqlite3.connect(out/DB)) as db:
        if src.execute('PRAGMA integrity_check').fetchall()!=[('ok',)]:raise ValueError('Input SQLite integrity failed')
        src.backup(db)
        old=db.execute(f'SELECT id,{COLS} FROM standards WHERE source=? ORDER BY id',(SOURCE,)).fetchall()
        other=db.execute('SELECT * FROM standards WHERE source<>? ORDER BY id',(SOURCE,)).fetchall()
        previous=db.execute("SELECT value FROM metadata WHERE key='imdrf_library_pages'").fetchone()
        # First run intentionally replaces legacy broad PDF scraping with the
        # complete current library; subsequent runs also check shrinkage.
        if not old or (complete and previous and (stats['library_pages']<int(previous[0])*.8 or len(records)<len(old)*.75)):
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
                try:key=canonical(r[5])
                except ValueError:key=''
                parent=first(re.findall(r'^Official document page: (https?://\S+)\s*$',r[4] or '',re.M))
                try:parent=canonical(parent) if parent else ''
                except ValueError:parent=''
                reason=None
                if key in records:reason='duplicate_current_link'
                elif key in noncurrent or parent in noncurrent_pages:reason='explicitly_noncurrent'
                elif complete:reason='not_in_current_IMDRF_library'
                if reason:
                    db.execute('DELETE FROM standards WHERE id=? AND source=?',(r[0],SOURCE));report['removed']+=1;changes.append({'change':reason,'row':r[1:]})
                else:
                    report['retained_unverified']+=1
        if db.execute('SELECT * FROM standards WHERE source<>? ORDER BY id',(SOURCE,)).fetchall()!=other:raise ValueError('Non-IMDRF rows changed')
        active=db.execute(f'SELECT {COLS} FROM standards WHERE source=?',(SOURCE,)).fetchall()
        active_records={r[4]:tuple(r) for r in active}
        if any(active_records.get(k)!=v for k,v in records.items()) or (complete and (len(active)!=len(records) or active_records!=records)):
            raise ValueError('IMDRF source reconciliation failed')
        if not complete and len(active)!=len(records)+report['retained_unverified']:
            raise ValueError('IMDRF incremental reconciliation failed')
        report.update(total_before=len(old)+len(other),total_after=len(active)+len(other))
        if report['total_after']!=report['total_before']+report['new']-report['removed']:raise ValueError('Total reconciliation failed')
        if report['new']+report['updated']+report['removed']:
            db.execute("INSERT OR REPLACE INTO metadata VALUES('exported_utc',?)",(datetime.now(timezone.utc).isoformat(),))
            if complete:db.execute("INSERT OR REPLACE INTO metadata VALUES('imdrf_library_pages',?)",(str(stats['library_pages']),))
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

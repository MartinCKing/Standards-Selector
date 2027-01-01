"""HKMDD issued documents: all four official tabs, plus optional dated update notices."""
from __future__ import annotations
import argparse, datetime as dt, json, re, time
from pathlib import Path
from urllib.parse import urljoin, urlsplit
from bs4 import BeautifulSoup
from AuthorityCatalogue import Fetcher, UA, clean, canonical, dump, stage, INACTIVE

NAME='HKMDD'
BASE='https://www.mdd.gov.hk'
CAT=BASE+'/en/information-publication/index.html?tab=guidance-notes'
NEWS=BASE+'/en/whats-new/index.html'
TABS={'guidance-notes':('GN',5),'technical-references':('TR',5),'code-of-practice':('COP',3),'other-documents':('',1)}
CODE=re.compile(r'\b(GN|TR|COP|RS)[- ]?(\d{1,4})\b',re.I)
FILE=re.compile(r'^/filemanager/common/mdacs/((?:(?:GN|TR|COP|RS)-?\d+-?E)|ExpSch-Notes-E)\.pdf$',re.I)
NOTICE=re.compile(r'^/en/whats-new/documents-forms-updates/index-id-(\d+)\.html$')
CHANGE=re.compile(r'\b(?:updated|revised|issued|amended|published)\b',re.I)

def code(m):return m[1].upper()+'-'+m[2].zfill(3 if m[1].upper()=='TR' else 2)
def link_id(link):
    u=urlsplit(link)
    if u.scheme!='https' or u.netloc!='www.mdd.gov.hk' or u.query or u.fragment:raise ValueError('Unexpected document URL: '+link)
    m=FILE.fullmatch(u.path)
    if not m:raise ValueError('Unexpected document path: '+link)
    c=re.match(r'^(GN|TR|COP|RS)-?(\d+)',m[1],re.I)
    return code(c) if c else 'Guidance'
def notice_id(link):
    u=urlsplit(link);m=NOTICE.fullmatch(u.path)
    if u.scheme!='https' or u.netloc!='www.mdd.gov.hk' or u.query or u.fragment or not m:raise ValueError('Unexpected notice URL: '+link)
    return m[1]

def soup(raw):
    if isinstance(raw,bytes):
        try:raw=raw.decode('utf-8-sig')
        except UnicodeDecodeError:pass
    return BeautifulSoup(raw,'html.parser')

def parse_catalogue(raw):
    s=soup(raw);root=s.select_one('section#issued-documents')
    if root is None:raise ValueError('Official Issued Documents section missing')
    result=[];excluded=[];counts={};seen=set()
    for tab,(prefix,minimum) in TABS.items():
        panel=root.select_one(f'div.tab-content#{tab} ul.document-list')
        if panel is None:raise ValueError('Missing official tab: '+tab)
        n=0
        for li in panel.find_all('li',recursive=False):
            a=li.find('a',href=True)
            if not a:raise ValueError('Missing document anchor in '+tab)
            title=clean(a.get_text(' ',strip=True));link=canonical(urljoin(CAT,a['href']))
            if INACTIVE.search(title):
                excluded.append({'title':title,'link':link,'reason':'inactive or draft'});continue
            label=link_id(link);m=CODE.search(title)
            if m and code(m)!=label:raise ValueError('Document designation and PDF filename disagree: '+title)
            if prefix and (not m or not label.startswith(prefix+'-')):raise ValueError('Wrong document category: '+title)
            if not m and label!='Guidance':raise ValueError('Missing coded title: '+title)
            title=re.sub(r'^\[(?:GN|TR|COP|RS)[- ]?\d+\]\s*','',title,flags=re.I)
            if not title or link in seen:raise ValueError('Empty title or duplicate document link')
            seen.add(link);n+=1
            result.append({'title':title,'link':link,'label':label,'date':'','catalogue':CAT,'category':tab})
        if n<minimum:raise ValueError(f'Incomplete {tab}: {n} valid documents')
        counts[tab]=n
    return result,excluded,counts

def date_text(s):
    s=clean(s)
    for f in ('%d %b %Y','%d %B %Y'):
        try:return dt.datetime.strptime(s.title(),f).date().isoformat()
        except ValueError:pass
    raise ValueError('Unexpected notice date: '+s)

def news_cards(raw):
    s=soup(raw);section=s.select_one('#recent-updates')
    if not section:raise ValueError('Recent Updates section missing')
    result=[]
    for a in section.select('a.update-card.type-documents-forms[href]'):
        url=canonical(urljoin(NEWS,a['href']));notice_id(url)
        date=a.select_one('.card-date');title=a.select_one('.card-title')
        if not date or not title:raise ValueError('Incomplete dated news card')
        result.append({'url':url,'date':date_text(date.get_text(' ',strip=True)),'title':clean(title.get_text(' ',strip=True))})
    return result

def extract_notice(raw,card):
    s=soup(raw);head=s.select_one('.md-header-right')
    if not head or not head.select_one('h1.md-title') or not head.select_one('h3'):raise ValueError('Missing document update notice content')
    if date_text(head.select_one('h3').get_text(' ',strip=True))!=card['date']:raise ValueError('Notice date mismatch')
    body=head.select_one('.newsContent')
    if body is None:raise ValueError('Missing update body')
    found=set()
    if CHANGE.search(card['title']) and not INACTIVE.search(card['title']):
        found.update(code(m) for m in CODE.finditer(card['title']))
    # Only take codes from specifically announced update lists, not incidental references.
    for lst in body.find_all(['ul','ol']):
        prev=lst.find_previous_sibling()
        if prev and CHANGE.search(clean(prev.get_text(' ',strip=True))) and not INACTIVE.search(clean(prev.get_text(' ',strip=True))):
            for li in lst.find_all('li',recursive=False):
                found.update(code(m) for m in CODE.finditer(clean(li.get_text(' ',strip=True))))
    return found

def render_catalogue(fetch):
    # Called only after a permitted successful HTTP response that did not contain the catalogue.
    from playwright.sync_api import sync_playwright
    with sync_playwright() as pw:
        browser=pw.chromium.launch(headless=True)
        try:
            page=browser.new_page(user_agent=UA)
            response=page.goto(CAT,wait_until='domcontentloaded',timeout=60000)
            if response is None or response.status>=400 or urlsplit(page.url).hostname!='www.mdd.gov.hk':raise ValueError('Browser catalogue response denied or redirected')
            page.locator('section#issued-documents #guidance-notes ul.document-list a').first.wait_for(state='attached',timeout=30000)
            return page.content().encode('utf8')
        finally:browser.close()

def render_news(fetch,out):
    # Check robots/access with the ordinary fetcher before rendering the public page.
    fetch.fetch(NEWS)
    from playwright.sync_api import sync_playwright
    with sync_playwright() as pw:
        browser=pw.chromium.launch(headless=True)
        try:
            page=browser.new_page(user_agent=UA)
            response=page.goto(NEWS,wait_until='domcontentloaded',timeout=60000)
            if response is None or response.status>=400 or urlsplit(page.url).hostname!='www.mdd.gov.hk':raise ValueError('News access denied or redirected')
            page.locator('#recent-updates a.update-card').first.wait_for(state='attached',timeout=30000)
            page.locator('#recent-updates .type-filter .select-selected').click()
            page.locator('#recent-updates .type-filter [data-value="documents-forms"]').click()
            page.wait_for_function("""() => document.querySelector('#typeFilter')?.value === 'documents-forms' && [...document.querySelectorAll('#recent-updates a.update-card')].every(a => a.classList.contains('type-documents-forms'))""",timeout=30000)
            page.locator('#recent-updates .pagination-selected').click()
            page.locator('#recent-updates .pagination-items [data-value="50"]').click()
            page.wait_for_function("""() => document.querySelector('#resultsPerPage')?.value === '50'""",timeout=30000)
            all_cards={}
            for i in range(1,11):
                data=page.content().encode('utf8');(out/f'news-{i}.html').write_bytes(data)
                batch=news_cards(data)
                if not batch:
                    # Do not silently claim that an unrendered or blocked table was empty.
                    raise ValueError('No document revision cards available after filtering')
                for card in batch:
                    if card['url'] in all_cards:raise ValueError('Repeated document update card during pagination')
                    all_cards[card['url']]=card
                nxt=page.locator('#updates-pagination .jp-next')
                if not nxt.count() or 'disabled' in (nxt.get_attribute('class') or ''):return list(all_cards.values())
                old=page.locator('#updates-pagination .jp-current').get_attribute('data-page')
                nxt.click()
                page.wait_for_function("(old) => document.querySelector('#updates-pagination .jp-current')?.getAttribute('data-page') !== old",arg=old,timeout=30000)
                time.sleep(4)
            raise ValueError('News pagination exceeded conservative limit')
        finally:browser.close()

def enrich(rows,cards,read_notice,out):
    evidence={};warnings=[]
    for card in sorted(cards,key=lambda c:c['date'],reverse=True):
        # Explicit title codes are useful even when an optional detail is unavailable.
        codes=set(code(m) for m in CODE.finditer(card['title'])) if CHANGE.search(card['title']) and not INACTIVE.search(card['title']) else set()
        try:
            raw=read_notice(card['url'],notice_id(card['url']));(out/f'notice-{notice_id(card["url"])}.html').write_bytes(raw)
            codes.update(extract_notice(raw,card))
        except Exception as e:
            warnings.append({'url':card['url'],'error':str(e)})
            # A publisher denial must not trigger further detail requests.
            if re.search(r'HTTP (?:401|403|429)|robots.txt disallows',str(e),re.I):
                for c in codes:evidence.setdefault(c,card)
                break
        for c in codes:evidence.setdefault(c,card)
    for r in rows:
        if r['label'] in evidence:r['date']=evidence[r['label']]['date']
    return evidence,warnings

def validate(rows):
    if len({r['link'] for r in rows})!=len(rows):raise ValueError('Duplicate staged document links')
    for tab,(_,minimum) in TABS.items():
        if sum(r['category']==tab for r in rows)<minimum:raise ValueError('Incomplete staged '+tab)
    for r in rows:
        if r['catalogue']!=CAT or r['category'] not in TABS or link_id(r['link'])!=r['label'] or not r['title'] or INACTIVE.search(r['title']):raise ValueError('Invalid staged document')
        if r['date'] and dt.date.fromisoformat(r['date']).isoformat()!=r['date']:raise ValueError('Invalid staged date')

def main():
    p=argparse.ArgumentParser();p.add_argument('--db',type=Path,default=Path('public.sqlite3'));p.add_argument('--output',type=Path,required=True);p.add_argument('--reference-dir',type=Path);p.add_argument('--replay',type=Path);a=p.parse_args()
    out=a.output;out.mkdir(parents=True,exist_ok=True)
    report={'eligible':False,'changed':0,'authority':NAME,'mode':'official four issued-document tabs + optional dated update notices','catalogues':[CAT]}
    try:
        if a.replay:rows=json.loads(a.replay.read_text(encoding='utf8'))
        else:
            fetch=Fetcher()
            raw=(a.reference_dir/'page-1.html').read_bytes() if a.reference_dir else fetch.fetch(CAT)
            if not a.reference_dir and not soup(raw).select_one('section#issued-documents #guidance-notes ul.document-list a'):
                raw=render_catalogue(fetch)
            (out/'page-1.html').write_bytes(raw)
            rows,excluded,counts=parse_catalogue(raw);report['tabs']=counts
            dump(out/'excluded.json',excluded)
            print('HKMDD four-tab inventory: '+json.dumps(counts),flush=True)
            try:
                if a.reference_dir:
                    cards=[]
                    for f in sorted(a.reference_dir.glob('news-*.html')):cards.extend(news_cards(f.read_bytes()))
                    def read_notice(url,num):return (a.reference_dir/f'notice-{num}.html').read_bytes()
                else:
                    cards=render_news(fetch,out)
                    def read_notice(url,num):return fetch.fetch(url)
                evidence,warnings=enrich(rows,cards,read_notice,out)
                dump(out/'date-evidence.json',evidence);dump(out/'notice-warnings.json',warnings)
                report['news']={'notices':len(cards),'dated':sum(bool(r['date']) for r in rows),'detail_warnings':len(warnings)}
            except Exception as e:
                report['news']={'status':'unavailable; existing dates retained','error':str(e)}
                print('HKMDD optional revision monitoring: '+str(e),flush=True)
        validate(rows);dump(out/'records.json',rows)
        report.update(stage(a.db,out,NAME,rows));report['eligible']=True
    except Exception as e:
        report['error']=str(e)
        for f in ('public.sqlite3','search-index.json.gz'):(out/f).unlink(missing_ok=True)
    dump(out/'update-report.json',report);print(json.dumps({k:v for k,v in report.items() if k not in ('changes','review')},ensure_ascii=False,indent=2));return 0 if report['eligible'] else 1

if __name__=='__main__':raise SystemExit(main())

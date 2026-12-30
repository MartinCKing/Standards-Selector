"""Mirror the official GHWP Final guidance catalogue via its public UI."""
import argparse
import datetime as dt
import gzip
import hashlib
import json
import math
import re
import sqlite3
import time
from contextlib import closing
from pathlib import Path
from urllib.parse import urlsplit, urljoin

from lxml import html

NAME = 'GHWP'
SOURCE = 'Guidance_GHWP.csv'
CATALOGUE = 'https://ghwp.org/guidance-documents'
FIELDS = 'id,acronym,designation,title,abstract,link,source'
CARD = 'main [role="button"][aria-label="Click to view more details"]'
FINAL = 'main [aria-label="Click to view Final"]'
TITLE = '[class*="__result__text__title"]'
SITE = {'ghwp.org', 'www.ghwp.org'}
FILES = SITE | {'ghwp-org-s3.s3.ap-east-1.amazonaws.com'}


def clean(s):
    return ' '.join((s or '').split())


def textkey(s):
    return clean(s).casefold()


def dump(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding='utf-8')


def date_value(s):
    s = re.sub(r'\bSept\b', 'Sep', clean(s))
    for fmt in ('%d %b %Y', '%d %B %Y', '%Y-%m-%d', '%b %Y', '%B %Y'):
        try:
            date = dt.datetime.strptime(s, fmt)
            return date.strftime('%Y-%m') if fmt in ('%b %Y', '%B %Y') else date.date().isoformat()
        except ValueError:
            pass
    raise ValueError('Invalid GHWP publication date: ' + s)


def document_page(url):
    p = urlsplit(url)
    return (p.scheme == 'https' and p.hostname in SITE and not p.username and not p.password
            and bool(re.fullmatch(r'/guidance-documents/[^/]+/?', p.path)))


def parse_list(tree):
    main = tree.xpath('//main')
    if len(main) != 1:
        raise ValueError('Missing GHWP catalogue main section')
    main = main[0]
    counts = {int(x) for x in re.findall(r'Total\s*(\d+)\s*results', clean(main.text_content()), re.I)}
    final = main.xpath('.//*[@aria-label="Click to view Final"]')
    if len(counts) != 1 or len(final) != 1:
        raise ValueError('Missing/ambiguous total or Final count')
    numbers = re.findall(r'\d+', final[0].text_content())
    if len(numbers) != 1:
        raise ValueError('Invalid Final count')
    total, final_count = counts.pop(), int(numbers[0])
    cards = []
    for card in main.xpath('.//*[@aria-label="Click to view more details" and @role="button"]'):
        title = card.xpath('.//*[contains(@class,"__result__text__title")]')
        dates = card.xpath('.//*[contains(@class,"__result__text__subtitle")]')
        labels = [clean(s.text_content()) for s in card.xpath('.//label')]
        # Older records include authoring-group badges beside the status.
        # A Final badge is mandatory; only known non-status group labels
        # are allowed in addition to it. Verify Status again on the detail page.
        groups = {'Others', 'Capacity Building', 'Secretariat'}
        unexpected = [label for label in labels if label != 'Final' and label not in groups
                      and not re.fullmatch(r'Work Group\s+\d+', label, re.I)]
        if len(title) != 1 or len(dates) != 1 or labels.count('Final') != 1 or unexpected:
            caption = clean(title[0].text_content()) if title else '(missing title)'
            raise ValueError(f'Unexpected GHWP card metadata or non-Final result: {caption}; labels={labels}; title nodes={len(title)}; date nodes={len(dates)}')
        name = clean(title[0].text_content())
        day = clean(dates[0].text_content())
        if not name or not day.startswith('Publish Date:'):
            raise ValueError('Invalid GHWP title/date')
        cards.append((name, date_value(day.split(':', 1)[1])))
    if not cards:
        raise ValueError('Empty catalogue card batch')
    return total, final_count, cards


def parse_detail(tree, url, card):
    if not document_page(url):
        raise ValueError('Unexpected GHWP detail URL: ' + url)
    main = tree.xpath('//main')
    if len(main) != 1:
        raise ValueError('Missing GHWP detail main')
    main = main[0]
    headings = main.xpath('.//h1')
    if len(headings) != 1 or textkey(headings[0].text_content()) != textkey(card[0]):
        raise ValueError('Catalogue and detail title mismatch: ' + card[0])
    values = {}
    for term in main.xpath('.//dt'):
        label = clean(term.text_content()).rstrip(':').casefold()
        nxt = term.getnext()
        if nxt is not None and nxt.tag == 'dd':
            value = clean(nxt.text_content())
            if label in values and values[label] != value:
                raise ValueError('Conflicting GHWP detail field: ' + label)
            values[label] = value
    if values.get('status', '').casefold() != 'final':
        raise ValueError('Final catalogue/detail status mismatch: ' + card[0])
    day = date_value(values.get('publication date') or values.get('publish date') or '')
    if day != card[1]:
        raise ValueError('Catalogue/detail publication date mismatch: ' + card[0])
    designation = values.get('number', '')
    if designation.casefold() in ('', '-', 'n/a', 'not applicable'):
        designation = 'Guidance (number not listed)'
    link_candidates = []
    for link in main.xpath('.//a[@href]'):
        if textkey(link.text_content()) != 'view document':
            continue
        absolute = urljoin(url, link.get('href'))
        p = urlsplit(absolute)
        if (p.scheme == 'https' and p.hostname in FILES and not p.username and not p.password
                and p.path.lower().endswith('.pdf')):
            link_candidates.append(absolute)
    links = sorted(set(link_candidates))
    # Prefer an official direct PDF URL. Where not uniquely available,
    # link to the verified official detail page rather than guessing a file.
    selected = links[0] if len(links) == 1 else url
    info = ['Status: Final', 'Publication date: ' + day]
    if values.get('authoring group'):
        info.append('Authoring group: ' + values['authoring group'])
    if values.get('number of pages'):
        info.append('Pages: ' + values['number of pages'])
    row = (NAME, designation, card[0], '; '.join(info), selected, SOURCE)
    return row, {'detail': url, 'designation': designation, 'title': card[0], 'publication_date': day,
                 'link': selected, 'link_type': 'direct PDF' if selected != url else 'official detail page'}


def check_site(url):
    p = urlsplit(url)
    if p.scheme != 'https' or p.hostname not in SITE:
        raise ValueError('Unexpected GHWP site redirect: ' + url)


def wait_list(page, number, count=None, expected=None, previous=None):
    # The React UI changes URL and active pagination state asynchronously.
    # Wait for actual card count and (on returning) the exact original batch.
    page.wait_for_function('''({number,count,expected,previous})=>{
      const main=document.querySelector('main'); if(!main)return false;
      const final=main.querySelector('[aria-label="Click to view Final"]');
      const active=main.querySelector('button[class*="page-button--active"]');
      const cards=[...main.querySelectorAll('[aria-label="Click to view more details"]')];
      if(!final||!active||active.textContent.trim()!==String(number)||!cards.length)return false;
      if(!/Total\\s*\\d+\\s*results/i.test(main.innerText))return false;
      if(count!==null&&cards.length!==count)return false;
      const titles=cards.map(e=>e.querySelector('[class*="__result__text__title"]')?.textContent.trim().replace(/\\s+/g,' '));
      if(expected!==null&&JSON.stringify(titles)!==JSON.stringify(expected))return false;
      if(previous!==null&&JSON.stringify(titles)===JSON.stringify(previous))return false;
      return true;
    }''', arg={'number': number, 'count': count, 'expected': expected, 'previous': previous}, timeout=60000)
    check_site(page.url)
    return parse_list(html.fromstring(page.content()))


def navigate_start(page):
    response = page.goto(CATALOGUE, wait_until='domcontentloaded', timeout=60000)
    if response and response.status >= 400:
        raise ValueError(f'GHWP HTTP {response.status}')
    page.locator(FINAL).wait_for(state='visible', timeout=60000)
    # Only click the Final filter if other statuses are present.
    page.wait_for_function('''()=>{const m=document.querySelector('main');return m&&/Total\\s*\\d+\\s*results/i.test(m.innerText)&&m.querySelector('[aria-label="Click to view more details"]')}''', timeout=60000)
    total = re.search(r'Total\s*(\d+)\s*results', page.locator('main').inner_text(), re.I)
    final = re.search(r'\d+', page.locator(FINAL).inner_text())
    if not total or not final:
        raise ValueError('Missing GHWP catalogue counts')
    if total[1] != final[0]:
        page.locator(FINAL).click()
        page.wait_for_function('''n=>new RegExp('Total\\\\s*'+n+'\\\\s*results','i').test(document.querySelector('main')?.innerText||'')''', arg=final[0], timeout=60000)
    return wait_list(page, 1)


def catalogue_pass(page, out, detail=True, audit=None, delay=3.0):
    total, final, cards = navigate_start(page)
    if total != final or total < 60:
        raise ValueError(f'Unexpected Final catalogue count {total}/{final}')
    per_page = len(cards)
    pages = math.ceil(total / per_page)
    if pages > 100 or per_page < 1:
        raise ValueError('Unexpected pagination size')
    seen_pages, snapshots, details, rows, detail_urls = set(), [], [], [], set()
    listed = 0
    for n in range(1, pages + 1):
        dump(out/'ghwp-progress.json', {'phase':'listing','page':n,'pages':pages,'verified':len(rows),'listed':listed,'expected':total})
        size = min(per_page, total - (n-1)*per_page)
        previous = [c[0] for c in snapshots[-1]] if snapshots else None
        reported, final_count, cards = wait_list(page, n, size, previous=previous)
        if (reported, final_count) != (total, final):
            raise ValueError('Catalogue counts changed during extraction')
        # GHWP publishes multiple distinct documents with identical titles
        # and publication dates. Count card positions and check uniqueness
        # by actual detail URL, rather than falsely rejecting them here.
        signature = tuple(cards)
        if signature in seen_pages:
            raise ValueError(f'Repeated entire catalogue page {n}; no update')
        seen_pages.add(signature)
        listed += len(cards)
        snapshots.append(cards)
        print(f'GHWP page {n}/{pages}: {listed}/{total} final listings', flush=True)
        if detail:
            for i, card in enumerate(cards):
                dump(out/'ghwp-progress.json', {'phase':'detail','page':n,'pages':pages,'card':i+1,'title':card[0],'verified':len(rows),'expected':total})
                if delay: time.sleep(delay)
                loc = page.locator(CARD).nth(i)
                actual = clean(loc.locator(TITLE).inner_text())
                if actual != card[0]:
                    raise ValueError('GHWP card changed before click')
                loc.click(timeout=30000)
                page.wait_for_url(re.compile(r'https://(?:www\.)?ghwp\.org/guidance-documents/[^/?#]+/?(?:[?#].*)?$'), timeout=60000)
                page.get_by_role('heading', name='General Information', exact=True).wait_for(timeout=60000)
                page.wait_for_function('''title=>document.querySelector('main h1')?.textContent.trim().replace(/\\s+/g,' ')===title''', arg=card[0], timeout=60000)
                row, report = parse_detail(html.fromstring(page.content()), page.url, card)
                if report['detail'] in detail_urls:
                    raise ValueError('Duplicate GHWP detail page: ' + report['detail'])
                detail_urls.add(report['detail'])
                rows.append(row); details.append(report)
                if audit: audit()
                dump(out/'ghwp-documents.json', details)
                dump(out/'ghwp-progress.json', {'phase':'return-to-list','page':n,'pages':pages,'card':i+1,'title':card[0],'verified':len(rows),'expected':total})
                if delay: time.sleep(delay)
                page.go_back(wait_until='domcontentloaded', timeout=60000)
                r, f, same = wait_list(page, n, size, [c[0] for c in cards])
                if (r,f,same) != (total,final,cards):
                    raise ValueError('Catalogue batch changed after returning from detail')
        if audit: audit()
        if n < pages:
            if delay: time.sleep(delay)
            button = page.get_by_role('button', name='Next', exact=True)
            if not button.is_enabled():
                raise ValueError(f'Next button disabled at page {n}/{pages}')
            button.click(timeout=30000)
    if listed != total or (detail and (len(rows) != total or len(detail_urls) != total)):
        raise ValueError('Catalogue incomplete')
    return snapshots, rows, details


def extract(out):
    from playwright.sync_api import sync_playwright
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        try:
            page = browser.new_page(locale='en-US')
            blocked = []
            def response(r):
                if urlsplit(r.url).hostname in SITE and r.status in (401,403,429):
                    blocked.append(f'HTTP {r.status}: {urlsplit(r.url).path}')
            page.on('response', response)
            def audit():
                if blocked: raise ValueError('GHWP access/rate limit response; stopping: ' + blocked[0])
            first, rows, details = catalogue_pass(page, out, audit=audit)
            second, _, _ = catalogue_pass(page, out, detail=False, audit=audit)
            if first != second:
                raise ValueError('Final catalogue changed between passes; no update')
            # Distinct official details can share the same file (e.g. combined
            # publications). Keep both verified records, using detail links.
            link_counts = {}
            for r in rows: link_counts[r[4]] = link_counts.get(r[4],0)+1
            for i, row in enumerate(rows):
                if link_counts[row[4]] > 1:
                    rows[i] = (*row[:4], details[i]['detail'], row[5])
                    details[i].update(link=details[i]['detail'], link_type='official detail page (shared PDF)')
            dump(out/'ghwp-documents.json', details)
            dump(out/'ghwp-progress.json', {'phase':'complete','verified':len(rows),'pages':len(first)})
            return rows, {'pages':len(first),'final_count':len(rows),'detail_page_links':sum(x['link_type']!='direct PDF' for x in details)}
        finally:
            browser.close()


def payload(db):
    stamp = db.execute("SELECT value FROM metadata WHERE key='exported_utc'").fetchone()[0]
    return {'format':1,'exported':stamp,'rows':[list(r) for r in db.execute("SELECT id,acronym,designation,title,'',link,source FROM standards ORDER BY id")]}


def verify(out):
    for name in ('public.sqlite3','search-index.json.gz'):
        if (out/name).stat().st_size >= 95_000_000: raise ValueError('File approaching GitHub size limit')
    with closing(sqlite3.connect((out/'public.sqlite3').resolve().as_uri()+'?mode=ro',uri=True)) as db:
        if db.execute('PRAGMA integrity_check').fetchall() != [('ok',)]: raise ValueError('SQLite integrity failed')
        data = payload(db)
    with gzip.open(out/'search-index.json.gz','rt',encoding='utf-8') as f:
        if json.load(f) != data: raise ValueError('Fast-load index mismatch')


def prepare(dbpath,out,rows):
    # Legacy records may have duplicate/incorrect links. Use designation+title
    # (not just URL) to preserve IDs only when identity is unambiguous.
    identity = lambda row: (textkey(row[1]),textkey(row[2]))
    new = {identity(r):r for r in rows}
    if len(new)!=len(rows) or len({r[4] for r in rows})!=len(rows) or len(rows)<60 or any(r[5]!=SOURCE for r in rows):
        raise ValueError('Duplicate or incomplete verified Final catalogue')
    stats = {'new':0,'updated':0,'removed':0,'unchanged':0}; changes=[]
    with closing(sqlite3.connect(dbpath.resolve().as_uri()+'?mode=ro',uri=True)) as src, closing(sqlite3.connect(out/'public.sqlite3')) as db:
        if src.execute('PRAGMA integrity_check').fetchall()!=[('ok',)]: raise ValueError('Input SQLite integrity failed')
        src.backup(db)
        old=db.execute(f'SELECT {FIELDS} FROM standards WHERE source=? ORDER BY id',(SOURCE,)).fetchall()
        if len(new)<int(len(old)*.80): raise ValueError('Catalogue shrank by over 20%; review required')
        other=db.execute(f'SELECT {FIELDS} FROM standards WHERE source<>? ORDER BY id',(SOURCE,)).fetchall()
        max_id=db.execute('SELECT coalesce(max(id),0) FROM standards').fetchone()[0]
        not_used=dict(new)
        for prev in old:
            row=not_used.pop(identity(prev[1:]),None)
            if row is None:
                stats['removed']+=1;changes.append({'change':'removed','before':list(prev)})
                db.execute('DELETE FROM standards WHERE id=? AND source=?',(prev[0],SOURCE))
            elif tuple(prev[1:])==row: stats['unchanged']+=1
            else:
                stats['updated']+=1;changes.append({'change':'updated','before':list(prev),'after':list(row)})
                db.execute('UPDATE standards SET acronym=?,designation=?,title=?,abstract=?,link=?,source=? WHERE id=?',(*row,prev[0]))
        for row in not_used.values():
            max_id+=1;stats['new']+=1;changes.append({'change':'new','after':list(row)})
            db.execute(f'INSERT INTO standards({FIELDS}) VALUES(?,?,?,?,?,?,?)',(max_id,*row))
        if db.execute(f'SELECT {FIELDS} FROM standards WHERE source<>? ORDER BY id',(SOURCE,)).fetchall()!=other:
            raise ValueError('Non-GHWP catalogue changed')
        active=db.execute('SELECT acronym,designation,title,abstract,link,source FROM standards WHERE source=?',(SOURCE,)).fetchall()
        if len(active)!=len(new) or {identity(r):r for r in active}!=new: raise ValueError('GHWP reconciliation failed')
        changed=sum(stats[k] for k in ('new','updated','removed'))
        if changed: db.execute("INSERT OR REPLACE INTO metadata(key,value) VALUES('exported_utc',?)",(dt.datetime.now(dt.timezone.utc).isoformat(),))
        db.commit()
        (out/'search-index.json.gz').write_bytes(gzip.compress(json.dumps(payload(db),ensure_ascii=False,separators=(',',':')).encode(),mtime=0))
    verify(out);dump(out/'catalogue-changes.json',changes)
    return changed,stats


def main():
    p=argparse.ArgumentParser(description='GHWP official Final catalogue updater')
    p.add_argument('--db',type=Path,default=Path('public.sqlite3'));p.add_argument('--output',type=Path,required=True);p.add_argument('--verify-only',action='store_true')
    args=p.parse_args()
    if args.verify_only: verify(args.output);return
    out=args.output;out.mkdir(parents=True,exist_ok=True)
    identifier=hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
    result={'name':NAME,'source':SOURCE,'catalogue':CATALOGUE,'mode':'official-final-guidance-catalogue','existing':0,'found':0}
    report={'eligible':False,'changed':0,'adapter_id':identifier,'sources':[result]}
    try:
        with closing(sqlite3.connect(args.db.resolve().as_uri()+'?mode=ro',uri=True)) as db:
            result['existing']=db.execute('SELECT count(*) FROM standards WHERE source=?',(SOURCE,)).fetchone()[0]
        rows,evidence=extract(out);result.update(evidence,found=len(rows))
        changed,stats=prepare(args.db,out,rows);result.update(stats,status='validated');report.update(eligible=True,changed=changed)
        dump(out/'approval.json',{'source':SOURCE,'adapter_id':identifier})
    except Exception as exc:
        result.update(status='blocked; existing retained',error=str(exc))
        for name in ('public.sqlite3','search-index.json.gz','approval.json'): (out/name).unlink(missing_ok=True)
    dump(out/'update-report.json',report);print(json.dumps(report,ensure_ascii=False,indent=2),flush=True)


if __name__=='__main__':main()

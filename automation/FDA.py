"""Download all FDA guidance and safely prepare a Standards Selector update."""
from __future__ import annotations

import argparse
import csv
import gzip
import hashlib
import json
import re
import sqlite3
import sys
import tempfile
import time
import zipfile
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit, urljoin
from xml.etree import ElementTree as ET

URL = 'https://www.fda.gov/regulatory-information/search-fda-guidance-documents'
SOURCE = 'Guidance_FDA.csv'
ABSTRACT = 'Visit the link for more information'
TABLE = '#DataTables_Table_0'
INFO = '#DataTables_Table_0_info'
FIELDS = ['ASD Acronym', 'Designation', 'Title of Standard', 'Abstract', 'Link']


def tidy(value):
    return ' '.join(str(value or '').split())


def url_key(value):
    u = urlsplit(value.strip())
    host = (u.hostname or '').lower()
    if u.scheme.lower() not in ('http', 'https') or host not in ('www.fda.gov', 'fda.gov') or not u.path:
        raise ValueError(f'Unexpected FDA guidance URL: {value!r}')
    return 'www.fda.gov' + u.path.rstrip('/')


def parse_count(info):
    m = re.fullmatch(r'Showing\s+([\d,]+)\s+to\s+([\d,]+)\s+of\s+([\d,]+)\s+entries', tidy(info), re.I)
    if not m:
        raise ValueError(f'Unexpected or filtered FDA table: {info!r}')
    return tuple(int(x.replace(',', '')) for x in m.groups())


def verify_fda_excel(path, expected):
    # Check the actual FDA export is an XLSX, with enough rows for ALL entries.
    ns = {'s': 'http://schemas.openxmlformats.org/spreadsheetml/2006/main'}
    with zipfile.ZipFile(path) as z:
        if z.testzip() is not None:
            raise ValueError('FDA Excel export failed its ZIP integrity check')
        sheets = [n for n in z.namelist() if re.fullmatch(r'xl/worksheets/sheet\d+\.xml', n)]
        counts = [len(ET.fromstring(z.read(n)).findall('.//s:sheetData/s:row', ns)) for n in sheets]
    if not any(expected + 1 <= count <= expected + 10 for count in counts):
        raise ValueError(f'FDA Excel export has unexpected row counts {counts}; expected {expected} data rows plus headers.')


TABLE_READY = r"""expected => {
    // Discover the catalogue by its actual headings, not a generated table ID.
    const matches = [...document.querySelectorAll('table')].filter(t => {
        const h = [...t.querySelectorAll('thead th')].map(x => x.innerText.trim());
        return h.includes('Summary') && h.includes('Document') &&
               h.includes('Issue Date') && h.includes('Guidance Status');
    });
    if (matches.length !== 1) return false;
    const t = matches[0];
    const w = t.closest('.dataTables_wrapper,.dt-container') ||
              document.getElementById(t.id + '_wrapper');
    if (!w || !t.id || !w.id) return false;
    const info = document.getElementById(t.id + '_info') ||
                 w.querySelector('.dataTables_info,.dt-info');
    const m = (info?.innerText || '').trim().match(/^Showing\s+([\d,]+)\s+to\s+([\d,]+)\s+of\s+([\d,]+)\s+entries$/i);
    if (!m) return false;
    const [first,last,total] = m.slice(1).map(x => Number(x.replace(/,/g,'')));
    // The FDA initially renders "Showing 0 to 0 of 0 entries" and "Loading...".
    // Only proceed when actual guidance links and a positive count are present.
    const rows = [...t.querySelectorAll('tbody tr')];
    const column = [...t.querySelectorAll('thead th')].findIndex(x => x.innerText.trim()==='Summary');
    const control = [...w.querySelectorAll('select')].find(x => [...x.options].some(o => o.text.trim()==='All'));
    if (!control || !control.name || first !== 1 || total < 1 || last < 1 ||
        rows.length !== last || !rows[0]?.cells[column]?.querySelector('a[href]')) return false;
    if (expected !== null && (total !== expected || last !== expected ||
        control.selectedOptions[0]?.text.trim() !== 'All')) return false;
    return {table_id:t.id, wrapper_id:w.id, length_name:control.name, first,last,total};
}"""


def wait_for_table(page, expected=None, timeout=180_000):
    return page.wait_for_function(TABLE_READY, arg=expected, timeout=timeout).json_value()


def table_diagnostics(page, messages):
    try:
        state = page.evaluate("""() => ({
            title: document.title,
            count_text: [...document.querySelectorAll('[id$="_info"],.dataTables_info,.dt-info')].map(x=>x.innerText.trim()),
            tables: [...document.querySelectorAll('table')].map(t=>({id:t.id,rows:t.tBodies[0]?.rows.length||0})),
            body_start: (document.body?.innerText||'').slice(0,350)
        })""")
    except Exception as e:
        state = {'diagnostic_error': str(e)}
    return {'url':page.url,'page':state,'browser_errors':messages[-10:]}


def extract(output, headless=False):
    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=headless)
        diagnostics = []
        try:
            for attempt in range(1,4):
                page = browser.new_page(accept_downloads=True)
                messages = []
                page.on('pageerror',lambda exc: messages.append(str(exc)[:300]))
                page.on('requestfailed',lambda req: messages.append(f'{req.resource_type}: {req.failure}'))
                blocked = False
                try:
                    print(f'FDA attempt {attempt}/3: waiting for actual guidance rows...', flush=True)
                    response = page.goto(URL, wait_until='domcontentloaded', timeout=90_000)
                    if response and response.status >= 400:
                        blocked = response.status in (401,403,429)
                        raise ValueError(f'FDA returned HTTP {response.status}')
                    initial = wait_for_table(page)
                    expected = initial['total']
                    print(f'FDA reports {expected:,} guidance entries. Selecting All...', flush=True)
                    page.locator(f'select[name={json.dumps(initial["length_name"])}]').select_option(label='All',timeout=30_000)
                    full = wait_for_table(page,expected)
                    print(f'FDA table fully loaded: {full["last"]:,}/{expected:,} rows.',flush=True)
                    rows = page.locator(f'table[id={json.dumps(full["table_id"])}]').evaluate("""table => {
                const headings = Array.from(table.querySelectorAll('thead th'), th => th.innerText.trim());
                const summary = headings.indexOf('Summary');
                const issue = headings.indexOf('Issue Date');
                if (summary < 0 || issue < 0) throw Error('FDA Summary or Issue Date column not found');
                return Array.from(table.querySelectorAll('tbody tr'), tr => {
                    const a = tr.cells[summary]?.querySelector('a[href]');
                    return {title: a?.innerText, link: a?.href, issue_date: tr.cells[issue]?.innerText.trim()};
                });
            }""")
                    if len(rows) != expected:
                        raise ValueError(f'Incomplete HTML extraction: expected {expected}, got {len(rows)}')
                    records = validate_records(rows)
                    print('Downloading the FDA Export Excel file...', flush=True)
                    with page.expect_download(timeout=120_000) as download:
                        page.get_by_role('button', name='Export Excel', exact=True).click(timeout=30_000)
                    workbook = output / 'FDA-original.xlsx'
                    download.value.save_as(str(workbook))
                    verify_fda_excel(workbook, expected)
                    wait_for_table(page,expected,timeout=15_000)
                    print(f'Excel verified; captured {len(records):,} guidance links.', flush=True)
                    return records
                except Exception as exc:
                    snapshot=table_diagnostics(page,messages)
                    diagnostics.append({'attempt':attempt,'error':str(exc),**snapshot})
                    (output/'fda-loading-report.json').write_text(json.dumps(diagnostics,indent=2),encoding='utf-8')
                    print(f'FDA attempt {attempt} failed: {exc}\n{json.dumps(snapshot,ensure_ascii=False)}',flush=True)
                    (output/'FDA-original.xlsx').unlink(missing_ok=True)
                    if blocked or attempt==3: raise
                finally:
                    page.close()
                time.sleep(20*attempt)
        finally:
            browser.close()


def normalize_issue(value):
    value = tidy(value)
    if not value:
        return ''
    for pattern in ('%m/%d/%Y', '%Y-%m-%d'):
        try:
            return datetime.strptime(value, pattern).date().isoformat()
        except ValueError:
            continue
    raise ValueError(f'Unexpected FDA Issue Date: {value!r}')


def validate_records(rows):
    result = []
    seen = set()
    day_counts = {}
    last_date = '9999-12-31'
    for row in rows:
        title, link = tidy(row.get('title')), (row.get('link') or '').strip()
        if not title or not link or 'issue_date' not in row:
            raise ValueError('FDA row missing title, link or Issue Date column')
        key = url_key(link)
        if key in seen:
            raise ValueError(f'Duplicate FDA guidance link: {link}')
        seen.add(key)
        issued = normalize_issue(row['issue_date'])
        if issued > last_date:
            raise ValueError('FDA table is not in descending Issue Date order')
        last_date = issued
        day_counts[issued] = day_counts.get(issued, 0) + 1
        result.append((title, link, issued, day_counts[issued]))
    if not result or not any(r[2] for r in result):
        raise ValueError('No dated FDA guidance extracted')
    return result


def fields_for(issued, order, abstract=''):
    designation = issued + ' | Guidance' if issued else 'Guidance'
    # Keep other notes (e.g. Federal Register source) but do not confuse those with issue dates.
    abstract = re.sub(r'^FDA Issue Date: [^;]+; FDA same-day order: \d+\.\s*', '', abstract or '')
    metadata = f'FDA Issue Date: {issued or "Not listed"}; FDA same-day order: {order}.'
    return designation, metadata + ' ' + (abstract or ABSTRACT)


def write_csv(records, path):
    with path.open('w', encoding='utf-8-sig', newline='') as f:
        writer = csv.writer(f)
        writer.writerow(FIELDS)
        for title, link, issued, order in records:
            designation, abstract = fields_for(issued, order)
            writer.writerow(('FDA', designation, title, abstract, link))


def extract_saved_html(path):
    from bs4 import BeautifulSoup
    raw=path.read_bytes()
    soup=BeautifulSoup(raw,'html.parser')
    tables=[]
    for table in soup.find_all('table'):
        head=table.find('thead')
        if not head: continue
        headers=[tidy(th.get_text(' ',strip=True)) for th in head.find_all('th')]
        if all(x in headers for x in ('Summary','Document','Issue Date','Guidance Status')):
            tables.append((table,headers))
    if len(tables)!=1:
        raise ValueError('Expected one rendered FDA guidance catalogue table. Save the page after it finishes loading.')
    table,headers=tables[0]
    table_id=table.get('id','')
    info=soup.find(id=table_id+'_info') if table_id else None
    if info is None:
        wrapper=table.find_parent(class_=lambda x:x and ('dataTables_wrapper' in x.split() or 'dt-container' in x.split()))
        infos=wrapper.select('.dataTables_info,.dt-info') if wrapper else []
        if len(infos)!=1: raise ValueError('Cannot verify the FDA displayed record count')
        info=infos[0]
    first,last,total=parse_count(info.get_text(' ',strip=True))
    if first!=1 or last<1 or last>total:
        raise ValueError('Save the first page (latest entries) or select All before saving.')
    mode='full' if last==total else 'recent'
    if mode!='full':
        raise ValueError('Select All before saving: a complete FDA catalogue is required for the date backfill.')
    summary=headers.index('Summary'); issue=headers.index('Issue Date')
    body=table.find('tbody')
    if not body: raise ValueError('FDA table body is missing')
    data=[]; dates=[]
    for i,row in enumerate(body.find_all('tr',recursive=False),1):
        cells=row.find_all('td',recursive=False)
        if len(cells)<=max(summary,issue): raise ValueError(f'Malformed FDA row {i}')
        anchors=cells[summary].find_all('a',href=True)
        if len(anchors)!=1: raise ValueError(f'Expected exactly one Summary link in row {i}')
        a=anchors[0]
        link=urljoin(URL,a['href'].strip())
        url_key(link)
        value=tidy(cells[issue].get_text(' ',strip=True))
        data.append({'title':a.get_text(' ',strip=True),'link':link,'issue_date':value})
    if len(data)!=last: raise ValueError(f'Incomplete saved HTML: displayed {last} records, extracted {len(data)}')
    records=validate_records(data)
    meta={'capture_mode':mode,'catalogue_total':total,'captured_rows':len(records),'source_sha256':hashlib.sha256(raw).hexdigest()}
    dates=[r[2] for r in records if r[2]]
    if dates: meta.update(newest_issue_date=dates[0],oldest_issue_date=dates[-1])
    return records,meta


def prepare_update(db_path, output, records):
    """Never change the input database; stage and validate both publication files."""
    records = validate_records([{'title': t, 'link': l, 'issue_date': d} for t, l, d, _ in records])
    now = datetime.now(timezone.utc).isoformat()
    diff = {'new': 0, 'updated': 0, 'unchanged': 0, 'missing_retained': 0}
    changes = []
    with tempfile.TemporaryDirectory(dir=output) as temp:
        staging = Path(temp)
        newdb = staging / 'public.sqlite3'
        with closing(sqlite3.connect(db_path.resolve().as_uri() + '?mode=ro', uri=True)) as src, closing(sqlite3.connect(newdb)) as con:
            if src.execute('PRAGMA quick_check').fetchall() != [('ok',)]:
                raise ValueError('Input database failed SQLite integrity check')
            src.backup(con)
            fields = {x[1] for x in con.execute('PRAGMA table_info(standards)')}
            if not {'id', 'acronym', 'designation', 'title', 'abstract', 'link', 'source'} <= fields:
                raise ValueError('This is not the Standards Selector database')
            old = con.execute('SELECT id, title, link, designation, abstract FROM standards WHERE source = ?', (SOURCE,)).fetchall()
            if not old:
                raise ValueError(f'Expected source {SOURCE} not present; choose the current Standards Selector database')
            existing = {}
            notice_only = []
            for ident, title, link, designation, abstract in old:
                # Federal Register incremental updates may have no official FDA
                # guidance page yet. Preserve those rows without treating a notice
                # publication date as an FDA Issue Date or accepting notice URLs
                # in the extracted official guidance catalogue.
                u = urlsplit(link.strip())
                if (u.scheme.lower() == 'https' and
                    (u.hostname or '').lower() in ('www.federalregister.gov', 'federalregister.gov') and
                    u.path.startswith('/documents/')):
                    notice_only.append((ident, title, link))
                    continue
                key = url_key(link)
                if key in existing:
                    raise ValueError(f'Existing database has a duplicate FDA URL: {link}')
                existing[key] = (ident, title, link, designation, abstract)
            extracted = {url_key(link) for _, link, _, _ in records}
            if not existing or len(records) < len(existing) * 0.9:
                raise ValueError('FDA returned fewer than 90% of existing guidance rows; review the extraction before applying it')
            total_before = con.execute('SELECT COUNT(*) FROM standards').fetchone()[0]
            for title, link, issued, order in records:
                key = url_key(link)
                designation, abstract = fields_for(issued, order)
                if key not in existing:
                    con.execute('INSERT INTO standards(acronym,designation,title,abstract,link,source) VALUES (?,?,?,?,?,?)', ('FDA', designation, title, abstract, link, SOURCE))
                    diff['new'] += 1
                    changes.append(('New', '', title, link))
                else:
                    ident, old_title, old_link, old_designation, old_abstract = existing[key]
                    designation, abstract = fields_for(issued, order, old_abstract)
                    if tidy(old_title) != title or old_link != link or old_designation != designation or old_abstract != abstract:
                        con.execute('UPDATE standards SET title=?,link=?,designation=?,abstract=? WHERE id=?', (title, link, designation, abstract, ident))
                        diff['updated'] += 1
                        changes.append(('Updated', old_title, title, link))
                    else:
                        diff['unchanged'] += 1
            for key, (_, title, link, _, _) in existing.items():
                if key not in extracted:
                    diff['missing_retained'] += 1
                    changes.append(('Missing from FDA; retained', title, '', link))
            for ident, title, link in notice_only:
                diff['missing_retained'] += 1
                changes.append(('Federal Register notice; retained', title, '', link))
            con.execute('INSERT OR REPLACE INTO metadata(key,value) VALUES (?,?)', ('exported_utc', now))
            total_after = con.execute('SELECT COUNT(*) FROM standards').fetchone()[0]
            if total_after != total_before + diff['new']:
                raise ValueError('SQLite row count reconciliation failed')
            con.commit()
            if con.execute('PRAGMA integrity_check').fetchall() != [('ok',)]:
                raise ValueError('Output database failed SQLite integrity check')
            preview = {'format': 1, 'exported': now, 'rows': [list(r) for r in con.execute("SELECT id,acronym,designation,title,'',link,source FROM standards ORDER BY id")]}
        raw = json.dumps(preview, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
        (staging / 'search-index.json.gz').write_bytes(gzip.compress(raw, mtime=0))
        if len(json.loads(gzip.decompress((staging / 'search-index.json.gz').read_bytes()))['rows']) != total_after:
            raise ValueError('Startup index verification failed')
        newdb.replace(output / 'public.sqlite3')
        (staging / 'search-index.json.gz').replace(output / 'search-index.json.gz')
    with (output / 'FDA-changes.csv').open('w', encoding='utf-8-sig', newline='') as f:
        w = csv.writer(f)
        w.writerow(['Change', 'Previous title', 'FDA title', 'Link'])
        w.writerows(changes)
    report = dict(diff, eligible=True, federal_register_notices_retained=len(notice_only), extracted=len(records), dated=sum(bool(r[2]) for r in records), undated=sum(not r[2] for r in records), total_before=total_before, total_after=total_after, exported_utc=now)
    (output / 'update-report.json').write_text(json.dumps(report, indent=2), encoding='utf-8')
    return report


def choose_db():
    from tkinter import Tk, filedialog
    root = Tk()
    root.withdraw()
    try:
        return filedialog.askopenfilename(title='Choose the latest Standards Selector public.sqlite3', filetypes=[('SQLite databases', '*.sqlite3'), ('All files', '*.*')])
    finally:
        root.destroy()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--db', type=Path, help='Latest Standards Selector public.sqlite3 (otherwise a file picker opens)')
    parser.add_argument('--output', type=Path, default=Path(__file__).resolve().parent / 'FDA-output')
    parser.add_argument('--extract-only', action='store_true', help='Only download FDA Excel and import CSV')
    parser.add_argument('--headless', action='store_true', help='Run browser without displaying it')
    parser.add_argument('--html', type=Path, help='Import a complete rendered HTML reference instead of accessing FDA directly')
    args = parser.parse_args()
    db = args.db
    if not args.extract_only and db is None:
        selection = choose_db()
        if not selection:
            print('Cancelled. No files changed.')
            return
        db = Path(selection)
    if db is not None and not db.is_file():
        raise FileNotFoundError(db)
    output = args.output / datetime.now().strftime('%Y%m%d-%H%M%S-%f')
    output.mkdir(parents=True, exist_ok=False)
    print(f'Output folder: {output}', flush=True)
    if args.html:
        records, capture = extract_saved_html(args.html)
        (output/'capture-validation.json').write_text(json.dumps(capture,indent=2),encoding='utf-8')
    else:
        records = extract(output, args.headless)
    write_csv(records, output / SOURCE)
    if not args.extract_only:
        print(json.dumps(prepare_update(db, output, records), indent=2))
        print('Ready for review. Commit public.sqlite3 AND search-index.json.gz together to GitHub.')
    print(f'Completed: {output}')


if __name__ == '__main__':
    try:
        main()
    except Exception as exc:
        print(f'ERROR: {exc}\nNo input database was modified. Do not publish a failed run.', file=sys.stderr)
        sys.exit(1)

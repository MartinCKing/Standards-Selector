"""Download all FDA guidance and safely prepare a Standards Selector update."""
from __future__ import annotations

import argparse
import csv
import gzip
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
from urllib.parse import urlsplit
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
                if (summary < 0) throw Error('FDA Summary column not found');
                return Array.from(table.querySelectorAll('tbody tr'), tr => {
                    const a = tr.cells[summary]?.querySelector('a[href]');
                    return {title: a?.innerText, link: a?.href};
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


def validate_records(rows):
    result = []
    seen = set()
    for row in rows:
        title, link = tidy(row.get('title')), (row.get('link') or '').strip()
        if not title or not link:
            raise ValueError('A guidance row is missing its title or Summary link; no update made.')
        key = url_key(link)
        if key in seen:
            raise ValueError(f'Duplicate FDA guidance link; review before updating: {link}')
        seen.add(key)
        result.append((title, link))
    if not result:
        raise ValueError('No FDA guidance extracted')
    return result


def write_csv(records, path):
    with path.open('w', encoding='utf-8-sig', newline='') as f:
        writer = csv.writer(f)
        writer.writerow(FIELDS)
        writer.writerows(('FDA', 'Guidance', title, ABSTRACT, link) for title, link in records)


def prepare_update(db_path, output, records):
    """Never change the input database; stage and validate both publication files."""
    records = validate_records([{'title': t, 'link': l} for t, l in records])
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
            old = con.execute('SELECT id, title, link FROM standards WHERE source = ?', (SOURCE,)).fetchall()
            if not old:
                raise ValueError(f'Expected source {SOURCE} not present; choose the current Standards Selector database')
            existing = {}
            for ident, title, link in old:
                key = url_key(link)
                if key in existing:
                    raise ValueError(f'Existing database has a duplicate FDA URL: {link}')
                existing[key] = (ident, title, link)
            extracted = {url_key(link) for _, link in records}
            if len(records) < len(old) * 0.9:
                raise ValueError('FDA returned fewer than 90% of existing guidance rows; review the extraction before applying it')
            total_before = con.execute('SELECT COUNT(*) FROM standards').fetchone()[0]
            for title, link in records:
                key = url_key(link)
                if key not in existing:
                    con.execute('INSERT INTO standards(acronym,designation,title,abstract,link,source) VALUES (?,?,?,?,?,?)', ('FDA', 'Guidance', title, ABSTRACT, link, SOURCE))
                    diff['new'] += 1
                    changes.append(('New', '', title, link))
                else:
                    ident, old_title, old_link = existing[key]
                    if tidy(old_title) != title or old_link != link:
                        con.execute('UPDATE standards SET title=?,link=? WHERE id=?', (title, link, ident))
                        diff['updated'] += 1
                        changes.append(('Updated', old_title, title, link))
                    else:
                        diff['unchanged'] += 1
            for key, (_, title, link) in existing.items():
                if key not in extracted:
                    diff['missing_retained'] += 1
                    changes.append(('Missing from FDA; retained', title, '', link))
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
    report = dict(diff, extracted=len(records), total_before=total_before, total_after=total_after, exported_utc=now)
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

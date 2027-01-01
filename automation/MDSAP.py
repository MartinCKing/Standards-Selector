"""Synchronize the public MDSAP library into a staged Standards Selector database."""
from __future__ import annotations
import argparse, gzip, json, re, sqlite3, time, urllib.request
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urljoin, urlsplit
from bs4 import BeautifulSoup

BASE = 'https://www.mdsap.global/documents/library'
SOURCE = 'Guidance_MDSAP.csv'
KINDS = {'Flowchart', 'Form', 'Guide', 'Notice', 'Outcome statement', 'Policy', 'Procedure', 'Report', 'Template', 'Training'}
DATE = re.compile(r'\b\d{1,2}\s+(?:January|February|March|April|May|June|July|August|September|October|November|December)\s+\d{4}\b', re.I)


def clean(s):
    return ' '.join(s.split())


def key(url):
    p = urlsplit(urljoin(BASE + '/', url))
    if p.scheme != 'https' or p.hostname not in ('www.mdsap.global', 'mdsap.global') or not re.fullmatch(r'/documents/library/[^/]+/?', p.path):
        raise ValueError(f'Unexpected document link: {url}')
    return 'https://www.mdsap.global' + p.path.rstrip('/')


def download(url):
    for attempt in range(3):
        try:
            req = urllib.request.Request(url, headers={'User-Agent': 'Standards-Selector MDSAP catalogue updater/1.0', 'Accept': 'text/html'})
            with urllib.request.urlopen(req, timeout=45) as res:
                if urlsplit(res.url).hostname not in ('www.mdsap.global', 'mdsap.global'):
                    raise ValueError('Unexpected redirect host')
                return res.read()
        except (OSError, TimeoutError):
            if attempt == 2:
                raise
            time.sleep(2 ** attempt)


def parse_page(html):
    soup = BeautifulSoup(html, 'html.parser')
    # First Show all count is the document-type facet, not the category facet.
    match = re.search(r'Show all\s*\(\s*([\d,]+)\s*\)', clean(soup.get_text(' ', strip=True)), re.I)
    expected = int(match[1].replace(',', '')) if match else None
    rows = {}
    for a in soup.select('a[href]'):
        try:
            url = key(a['href'])
        except ValueError:
            continue
        title = clean(a.get_text(' ', strip=True))
        if not title or url in rows:
            continue
        # Locate the smallest enclosing result card containing the listed type, code and date.
        for parent in a.parents:
            if parent.name in ('body', 'html', '[document]'):
                break
            links = set()
            for other in parent.select('a[href]'):
                try:
                    links.add(key(other['href']))
                except ValueError:
                    pass
            if links != {url}:
                break
            parts = [clean(s) for s in parent.stripped_strings if clean(s)]
            try:
                i = parts.index(title)
            except ValueError:
                continue
            type_indices = [j for j, p in enumerate(parts[:i]) if p in KINDS]
            if not type_indices:
                continue
            j = type_indices[-1]
            dates = DATE.findall(' '.join(parts[i+1:]))
            code = clean(' '.join(parts[j+1:i]))
            if len(dates) != 1 or not code:
                continue
            date = 'Published/listed: '+datetime.strptime(dates[0].title(), '%d %B %Y').date().isoformat()
            rows[url] = (parts[j], code, title, date, url, SOURCE)
            break
    return expected, rows


def extract():
    expected = None
    rows = {}
    for page in range(100):
        url = BASE if page == 0 else f'{BASE}?page={page}'
        count, current = parse_page(download(url))
        if page == 0:
            expected = count
            if not expected or expected < 20:
                raise ValueError(f'Could not confirm document catalogue count: {expected}')
        elif count is not None and count != expected:
            raise ValueError('Catalogue count changed during extraction; retry later')
        if not current or set(rows) & set(current):
            raise ValueError(f'Empty or repeated page {page}; extraction incomplete')
        rows.update(current)
        print(f'Page {page+1}: {len(current)} documents; {len(rows)}/{expected}', flush=True)
        if len(rows) == expected:
            return list(rows.values())
        if len(rows) > expected:
            raise ValueError('Extracted more than the advertised count')
        time.sleep(1)
    raise ValueError('Document pagination limit reached')


def verify_pair(output):
    with closing(sqlite3.connect((output/'public.sqlite3').resolve().as_uri()+'?mode=ro', uri=True)) as db:
        assert db.execute('PRAGMA integrity_check').fetchall() == [('ok',)]
        rows = [list(r) for r in db.execute("SELECT id,acronym,designation,title,'',link,source FROM standards ORDER BY id")]
        stamp = db.execute("SELECT value FROM metadata WHERE key='exported_utc'").fetchone()[0]
    with gzip.open(output/'search-index.json.gz', 'rt', encoding='utf-8') as f:
        preview = json.load(f)
    if preview != {'format': 1, 'exported': stamp, 'rows': rows}:
        raise ValueError('Fast-load index and SQLite do not match')
    return len(rows)


def prepare(db_path, output, records):
    output.mkdir(parents=True, exist_ok=True)
    newdb = output/'public.sqlite3'
    if newdb.resolve() == db_path.resolve() or newdb.exists():
        raise ValueError('Use a new output directory; the original database is never overwritten')
    incoming = {key(r[4]): tuple(r) for r in records}
    if len(incoming) != len(records) or not incoming:
        raise ValueError('Empty or duplicate extracted document links')
    changes = []
    report = dict(new=0, updated=0, unchanged=0, missing_retained=0, extracted=len(records))
    with closing(sqlite3.connect(db_path.resolve().as_uri()+'?mode=ro', uri=True)) as src, closing(sqlite3.connect(newdb)) as db:
        if src.execute('PRAGMA quick_check').fetchall() != [('ok',)]:
            raise ValueError('Invalid input SQLite')
        src.backup(db)
        old_rows = db.execute('SELECT id,acronym,designation,title,abstract,link,source FROM standards WHERE source=? ORDER BY id', (SOURCE,)).fetchall()
        if not old_rows or len(records) < len(old_rows)*0.9:
            raise ValueError('MDSAP source not found or extraction is below 90% of existing count')
        existing = {key(r[5]): r for r in old_rows}
        if len(existing) != len(old_rows):
            raise ValueError('Existing MDSAP duplicate document URLs; manual review required')
        other = db.execute('SELECT * FROM standards WHERE source<>? ORDER BY id', (SOURCE,)).fetchall()
        report['total_before'] = len(other)+len(old_rows)
        matched = set()
        # Prefer official document URL; if a URL changes, match only a unique existing designation.
        for url, r in incoming.items():
            old = existing.get(url)
            if old is None:
                candidates = [v for k,v in existing.items() if k not in incoming and v[0] not in matched and clean(v[2]).casefold()==clean(r[1]).casefold()]
                if len(candidates)==1 and sum(clean(x[1]).casefold()==clean(r[1]).casefold() for x in incoming.values())==1:
                    old = candidates[0]
            if old is None:
                db.execute('INSERT INTO standards(acronym,designation,title,abstract,link,source) VALUES(?,?,?,?,?,?)', r)
                report['new'] += 1
                changes.append({'change':'new','record':r})
            else:
                if old[0] in matched:
                    raise ValueError('Ambiguous duplicate update')
                matched.add(old[0])
                if tuple(old[1:]) != r:
                    db.execute('UPDATE standards SET acronym=?,designation=?,title=?,abstract=?,link=? WHERE id=? AND source=?', (*r[:5], old[0], SOURCE))
                    report['updated'] += 1
                    changes.append({'change':'updated','before':old[1:],'after':r})
                else:
                    report['unchanged'] += 1
        for old in old_rows:
            if old[0] not in matched:
                report['missing_retained'] += 1
                changes.append({'change':'missing_retained','record':old[1:]})
        if db.execute('SELECT * FROM standards WHERE source<>? ORDER BY id', (SOURCE,)).fetchall()!=other:
            raise ValueError('Non-MDSAP records changed!')
        report['total_after'] = db.execute('SELECT COUNT(*) FROM standards').fetchone()[0]
        if report['total_after'] != report['total_before']+report['new']:
            raise ValueError('Database count reconciliation failed')
        if report['new']+report['updated']:
            stamp = datetime.now(timezone.utc).isoformat()
            db.execute("INSERT OR REPLACE INTO metadata(key,value) VALUES('exported_utc',?)", (stamp,))
        else:
            stamp = db.execute("SELECT value FROM metadata WHERE key='exported_utc'").fetchone()[0]
        db.commit()
        preview = {'format':1,'exported':stamp,'rows':[list(r) for r in db.execute("SELECT id,acronym,designation,title,'',link,source FROM standards ORDER BY id")]}
    (output/'search-index.json.gz').write_bytes(gzip.compress(json.dumps(preview,ensure_ascii=False,separators=(',',':')).encode(),mtime=0))
    verify_pair(output)
    (output/'update-report.json').write_text(json.dumps(report, indent=2), encoding='utf-8')
    (output/'MDSAP-changes.json').write_text(json.dumps(changes, ensure_ascii=False, indent=2), encoding='utf-8')
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--db', type=Path, default=Path('public.sqlite3'))
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--verify-only', action='store_true')
    args = parser.parse_args()
    if args.verify_only:
        verify_pair(args.output)
        return
    if not args.db.is_file():
        raise FileNotFoundError(args.db)
    records = extract()
    print(json.dumps(prepare(args.db, args.output, records), indent=2))

if __name__ == '__main__':
    main()

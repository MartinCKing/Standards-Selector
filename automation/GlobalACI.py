"""Validate all Global ACI public catalogue categories before migrating IAF/ILAC."""
import argparse
import datetime as dt
import gzip
import hashlib
import json
import re
import sqlite3
import time
from contextlib import closing
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urljoin, urlsplit, parse_qs
from urllib.request import Request, urlopen

from lxml import html

NAME = 'GlobalACI'
SOURCE = 'Standards_GlobalACI.csv'
CATALOGUE = 'https://global-aci.org/en/documents-categories/'
BASE = 'https://global-aci.org/en/global_aci-documents/'
CATEGORIES = {
    1: 'Governance Documents',
    3: 'MRA Documents',
    5: 'Technical Documents (Non-Transition)',
    13: 'Technical Documents (Transition)',
    2: 'Management System Documents',
    9: 'Memoranda of Understanding and Agreements',
    7: 'Financial Documents',
    10: 'IAF/ILAC Documents - Cross-Reference Table',
}
SCOPED = tuple(s.lower() for s in (
    SOURCE, 'Standards_IAF.csv', 'Guidance_IAF.csv', 'Standards_ILAC.csv',
    'Guidance_ILAC.csv', 'Guidance_GlobalACI.csv',
))
WHERE = 'lower(source) IN (' + ','.join('?' for _ in SCOPED) + ')'
FIELDS = 'id,acronym,designation,title,abstract,link,source'
DOC_HOSTS = {'global-aci.org', 'www.global-aci.org', 'sys.global-aci.org',
             'iaf.nu', 'www.iaf.nu', 'ilac.org', 'www.ilac.org'}
INACTIVE = re.compile(r'^(withdrawn|superseded|obsolete|archived|draft|cancelled)(?:\s|$)', re.I)


def clean(value):
    return ' '.join((value or '').split())


def key(value):
    return clean(value).casefold().replace('–', '-').replace('—', '-')


def dump(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding='utf-8')


def date_value(value):
    value = clean(value)
    if value.lower() in ('', '-', '–', 'n/a', 'not applicable', 'tbd', 'to be determined'):
        return None
    value = re.sub(r'\bSept\b', 'Sep', value)
    for fmt in ('%d %b %Y', '%d %B %Y', '%Y-%m-%d', '%d/%m/%Y'):
        try:
            return dt.datetime.strptime(value, fmt).date().isoformat()
        except ValueError:
            pass
    # The IAF/ILAC transition table also publishes dates with month or
    # year precision. Keep that precision; never invent a day or month.
    for fmt in ('%b %Y', '%B %Y', '%Y-%m', '%m/%Y'):
        try:
            return dt.datetime.strptime(value, fmt).strftime('%Y-%m')
        except ValueError:
            pass
    if re.fullmatch(r'\d{4}', value) and 1 <= int(value) <= 9999:
        return value
    raise ValueError('Unrecognised date: ' + value)


def fetch(url):
    for attempt in range(3):
        try:
            req = Request(url, headers={'User-Agent': 'StandardsSelector-CatalogueMonitor/1.0',
                                        'Accept': 'text/html,application/xhtml+xml'})
            with urlopen(req, timeout=45) as response:
                actual = urlsplit(response.geturl())
                expected = urlsplit(url)
                if (actual.scheme != 'https' or actual.hostname not in ('global-aci.org', 'www.global-aci.org')
                        or actual.path.rstrip('/') != expected.path.rstrip('/')
                        or parse_qs(actual.query).get('cat_id') != parse_qs(expected.query).get('cat_id')):
                    raise ValueError('Unexpected catalogue redirect: ' + response.geturl())
                if 'html' not in response.headers.get('Content-Type', '').lower():
                    raise ValueError('Expected catalogue HTML')
                content = response.read(12_000_001)
                if len(content) > 12_000_000:
                    raise ValueError('Catalogue response too large')
                return html.fromstring(content)
        except HTTPError as exc:
            if exc.code in (401, 403, 429) or attempt == 2:
                raise  # Do not retry a rate limit/access refusal.
        except (TimeoutError, OSError):
            if attempt == 2:
                raise
        time.sleep(5 * (attempt + 1))


def file_url(raw, base):
    raw = (raw or '').strip()
    if not raw or raw.startswith(('#', 'javascript:', 'data:')):
        return None
    url = urljoin(base, raw)
    p = urlsplit(url)
    if (p.scheme == 'https' and p.hostname in DOC_HOSTS and not p.username and not p.password
            and re.search(r'\.(pdf|docx?|xlsx?|pptx?)$', p.path, re.I)):
        return url.split('#')[0]
    return None


def document_links(node, base):
    links = set()
    for el in node.iter():
        if not isinstance(el.tag, str):
            continue
        for attr in ('href', 'src', 'data', 'data-href', 'data-url', 'data-file', 'data-document', 'data-download'):
            value = file_url(el.get(attr), base)
            if value:
                links.add(value)
        # Accept a literal file URL in a document download's onclick, not executable code.
        if el.get('onclick'):
            for raw in re.findall(r"['\"]([^'\"]+\.(?:pdf|docx?|xlsx?|pptx?)(?:\?[^'\"]*)?)['\"]", el.get('onclick'), re.I):
                value = file_url(raw, base)
                if value:
                    links.add(value)
    return links


def detail_panels(tree, row, title):
    """Resolve only this row's modal or a detail panel with its exact displayed name."""
    candidates = []
    for el in row.iter():
        if not isinstance(el.tag, str):
            continue
        for attr in ('data-bs-target', 'data-target', 'href', 'aria-controls', 'data-modal'):
            raw = el.get(attr, '')
            target = raw.lstrip('#')
            if target and re.fullmatch(r'[A-Za-z0-9_-]+', target):
                candidates.extend(tree.xpath('//*[@id=$target]', target=target))
        # Some Bootstrap versions put the target ID inside an onclick handler.
        for target in re.findall(r"['\"]#([A-Za-z0-9_-]+)['\"]", el.get('onclick', '')):
            candidates.extend(tree.xpath('//*[@id=$target]', target=target))
    # Public catalogue HTML contains a Document Details panel per row.
    # Match a leaf/short container with the exact name, then ascend only to
    # the nearest container that also contains the document file label.
    name = key(title)
    for el in tree.xpath('//*[self::div or self::p or self::span or self::td or self::li or self::strong or self::h4 or self::h5]'):
        s = key(el.text_content())
        if s not in (name, 'name : ' + name, 'name: ' + name):
            continue
        for parent in [el, *el.iterancestors()]:
            if parent.tag in ('body', 'html'):
                break
            txt = key(parent.text_content())
            if 'document file' in txt and ('version number' in txt or 'document details' in txt):
                # Refuse a container containing multiple detail panels.
                if txt.count('document file') == 1:
                    candidates.append(parent)
                break
    return list(dict.fromkeys(candidates))


def split_title(name, category):
    # Keep the official numbering and optional mandatory/guidance marker.
    pattern = (r'^(Global ACI-[A-Z0-9]+(?:-[A-Z0-9.]+)*(?:\s+\d{4}-\d{2}-\d{2})?(?:\s+\([MG]\))?'
               r'|(?:IAF(?:/ILAC)?|ILAC)[ -][A-Z]+\s*\d+(?::(?:\d{1,2}/)?\d{4})?)\s+(.+)$')
    m = re.match(pattern, name, re.I)
    if m:
        return m.group(1), m.group(2)
    return category, name


def parse_category(tree, cid, base, today):
    category = CATEGORIES[cid]
    counts = {int(m.group(1)) for el in tree.xpath('//h1|//h2|//h3|//h4|//h5|//h6|//span')
              if (m := re.fullmatch(r'(\d+)\s+Documents?', clean(el.text_content()), re.I))}
    if len(counts) != 1:
        raise ValueError(f'Category {cid}: missing or ambiguous document count {counts}')
    expected = counts.pop()
    tables = []
    for table in tree.xpath('//table'):
        for tr in table.xpath('./thead/tr|./tr|./tbody/tr'):
            headers = [key(x.text_content()) for x in tr.xpath('./th')]
            if headers[:4] == ['name', 'category', 'issue date', 'implementation date']:
                tables.append(table)
                break
    if len(tables) != 1:
        raise ValueError(f'Category {cid}: expected one document table, found {len(tables)}')
    records, seen, excluded = [], set(), []
    table = tables[0]
    for row in table.xpath('./tbody/tr|./tr'):
        cells = row.xpath('./td')
        if not cells:
            continue
        if len(cells) < 4:
            raise ValueError(f'Category {cid}: incomplete table row')
        name, actual, issue_raw, impl_raw = [clean(x.text_content()) for x in cells[:4]]
        if not name or key(actual) != key(category):
            raise ValueError(f'Category {cid}: unexpected name/category: {name} / {actual}')
        if key(name) in seen:
            raise ValueError(f'Category {cid}: repeated name {name}')
        seen.add(key(name))
        try:
            issue, impl = date_value(issue_raw), date_value(impl_raw)
        except ValueError as exc:
            raise ValueError(f'Category {cid}: {name}: {exc}') from exc
        panels = detail_panels(tree, row, name)
        status = clean(row.get('data-status'))
        for panel in panels:
            if not status:
                status = clean(panel.get('data-status'))
        if INACTIVE.match(status) or INACTIVE.match(name):
            excluded.append({'name': name, 'status': status or 'Explicitly inactive title'})
            continue
        if not issue:
            raise ValueError(f'Category {cid}: missing publication date: {name}')
        links = document_links(row, base)
        for panel in panels:
            links.update(document_links(panel, base))
        if len(links) != 1:
            raise ValueError(f'Category {cid}: {name}: expected one official document link, found {len(links)}; modal matches={len(panels)}')
        link = next(iter(links))
        designation, title = split_title(name, category)
        version = ''
        for panel in panels:
            m = re.search(r'Version Number\s*:\s*([^\n]+?)(?=\s*(?:Issue Date|Implementation Date|Document File|$))', clean(panel.text_content()), re.I)
            if m:
                version = clean(m.group(1))
                break
        info = [f'Category: {category}', f'Issue date: {issue}', f'Implementation date: {impl or "Not specified"}']
        if version:
            info.append('Version: ' + version)
        if impl and impl > today:
            info.append('Published; implementation pending')
        elif impl and len(impl) < 10 and today.startswith(impl):
            info.append('Implementation date is approximate; exact day not specified')
        if cid == 10:
            info.append('Listed by Global ACI as a current transition reference')
        records.append((NAME, designation, title, '; '.join(info), link, SOURCE))
    if len(seen) != expected:
        raise ValueError(f'Category {cid}: {len(seen)}/{expected} records; no update')
    if not expected or not records:
        raise ValueError(f'Category {cid}: empty current catalogue; review required')
    return records, {'category': category, 'listed': expected, 'included': len(records), 'excluded': excluded}


def read_all(output, reader=fetch, delay=3):
    found, stats = [], {}
    today = dt.datetime.now(dt.timezone.utc).date().isoformat()
    landing = reader(CATALOGUE)
    discovered = set()
    for href in landing.xpath('//a[@href]/@href'):
        url = urlsplit(urljoin(CATALOGUE, href))
        if url.hostname in ('global-aci.org', 'www.global-aci.org') and url.path.rstrip('/') == '/en/global_aci-documents':
            values = parse_qs(url.query).get('cat_id', [])
            if len(values) == 1 and values[0].isdigit():
                discovered.add(int(values[0]))
    if discovered != set(CATEGORIES):
        raise ValueError(f'Catalogue categories changed: expected {sorted(CATEGORIES)}, found {sorted(discovered)}')
    for cid in CATEGORIES:
        url = BASE + '?cat_id=' + str(cid)
        print(f'Global ACI category {cid}: {CATEGORIES[cid]}', flush=True)
        dump(output / 'aci-progress.json', {'category_id': cid, 'url': url, 'completed': stats})
        records, result = parse_category(reader(url), cid, url, today)
        found.extend(records)
        stats[str(cid)] = result
        print(f'  {result["included"]}/{result["listed"]} documents validated', flush=True)
        if delay:
            time.sleep(delay)
    unique = {}
    for row in found:
        link = row[4]
        if link in unique and (unique[link][1], unique[link][2]) != (row[1], row[2]):
            raise ValueError('Same document URL has different catalogue identities: ' + link)
        unique.setdefault(link, row)
    if len(unique) < 60:
        raise ValueError('Unexpectedly small catalogue; review required')
    return sorted(unique.values(), key=lambda r: (r[1].casefold(), r[2].casefold(), r[4])), stats


def payload(db):
    stamp = db.execute("SELECT value FROM metadata WHERE key='exported_utc'").fetchone()[0]
    return {'format': 1, 'exported': stamp, 'rows': [list(r) for r in db.execute(
        "SELECT id,acronym,designation,title,'',link,source FROM standards ORDER BY id")]}


def verify(out):
    for filename in ('public.sqlite3', 'search-index.json.gz'):
        if (out / filename).stat().st_size >= 95_000_000:
            raise ValueError('File approaching GitHub size limit')
    with closing(sqlite3.connect((out / 'public.sqlite3').resolve().as_uri() + '?mode=ro', uri=True)) as db:
        if db.execute('PRAGMA integrity_check').fetchall() != [('ok',)]:
            raise ValueError('SQLite integrity failed')
        expected = payload(db)
    with gzip.open(out / 'search-index.json.gz', 'rt', encoding='utf-8') as f:
        if json.load(f) != expected:
            raise ValueError('Fast-load index mismatch')


def prepare(dbpath, out, rows):
    new = {r[4]: r for r in rows}
    if len(new) != len(rows) or len(new) < 60 or any(len(r) != 6 or r[5] != SOURCE for r in rows):
        raise ValueError('Invalid replacement catalogue')
    counts = {'new': 0, 'updated': 0, 'removed': 0, 'unchanged': 0}
    changes = []
    with closing(sqlite3.connect(dbpath.resolve().as_uri() + '?mode=ro', uri=True)) as src, closing(sqlite3.connect(out / 'public.sqlite3')) as db:
        if src.execute('PRAGMA integrity_check').fetchall() != [('ok',)]:
            raise ValueError('Input integrity failed')
        src.backup(db)
        old = db.execute(f'SELECT {FIELDS} FROM standards WHERE {WHERE} ORDER BY id', SCOPED).fetchall()
        prior = sum(r[6].lower() == SOURCE.lower() for r in old)
        if prior and len(new) < int(prior * .7):
            raise ValueError('Global ACI catalogue shrank by over 30%; review required')
        other = db.execute(f'SELECT {FIELDS} FROM standards WHERE NOT ({WHERE}) ORDER BY id', SCOPED).fetchall()
        max_id = db.execute('SELECT coalesce(max(id),0) FROM standards').fetchone()[0]
        remaining = dict(new)
        for prev in old:
            r = remaining.pop(prev[5], None)
            if r is None:
                db.execute('DELETE FROM standards WHERE id=?', (prev[0],))
                counts['removed'] += 1
                changes.append({'change': 'removed', 'before': list(prev)})
            elif tuple(prev[1:]) != r:
                db.execute('UPDATE standards SET acronym=?,designation=?,title=?,abstract=?,link=?,source=? WHERE id=?', (*r, prev[0]))
                counts['updated'] += 1
                changes.append({'change': 'updated', 'before': list(prev), 'after': list(r)})
            else:
                counts['unchanged'] += 1
        for r in remaining.values():
            max_id += 1
            db.execute(f'INSERT INTO standards({FIELDS}) VALUES(?,?,?,?,?,?,?)', (max_id, *r))
            counts['new'] += 1
            changes.append({'change': 'new', 'after': list(r)})
        if db.execute(f'SELECT {FIELDS} FROM standards WHERE NOT ({WHERE}) ORDER BY id', SCOPED).fetchall() != other:
            raise ValueError('Another catalogue was modified')
        active = db.execute(f'SELECT acronym,designation,title,abstract,link,source FROM standards WHERE {WHERE}', SCOPED).fetchall()
        if len(active) != len(new) or {r[4]: r for r in active} != new:
            raise ValueError('Migration reconciliation failed')
        changed = counts['new'] + counts['updated'] + counts['removed']
        if changed:
            db.execute("INSERT OR REPLACE INTO metadata(key,value) VALUES('exported_utc',?)", (dt.datetime.now(dt.timezone.utc).isoformat(),))
        db.commit()
        (out / 'search-index.json.gz').write_bytes(gzip.compress(json.dumps(payload(db), ensure_ascii=False, separators=(',', ':')).encode(), mtime=0))
    verify(out)
    dump(out / 'catalogue-changes.json', changes)
    return changed, counts


def main():
    p = argparse.ArgumentParser(description='Global ACI catalogue updater (IAF/ILAC migration)')
    p.add_argument('--db', type=Path, default=Path('public.sqlite3'))
    p.add_argument('--output', type=Path, required=True)
    p.add_argument('--verify-only', action='store_true')
    a = p.parse_args()
    if a.verify_only:
        verify(a.output)
        return
    a.output.mkdir(parents=True, exist_ok=True)
    identity = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
    result = {'name': NAME, 'source': SOURCE, 'catalogue': CATALOGUE, 'mode': 'official-public-category-tables', 'existing': 0, 'found': 0}
    report = {'eligible': False, 'changed': 0, 'adapter_id': identity, 'sources': [result]}
    try:
        with closing(sqlite3.connect(a.db.resolve().as_uri() + '?mode=ro', uri=True)) as db:
            result['existing'] = db.execute(f'SELECT count(*) FROM standards WHERE {WHERE}', SCOPED).fetchone()[0]
        first, evidence = read_all(a.output)
        second, second_evidence = read_all(a.output)
        if first != second or evidence != second_evidence:
            raise ValueError('Two independent public catalogue reads differ; no update')
        result['found'] = len(first)
        result['categories'] = evidence
        dump(a.output / 'aci-catalogue-report.json', evidence)
        change, counts = prepare(a.db, a.output, first)
        result.update(counts, status='validated')
        report.update(eligible=True, changed=change)
        dump(a.output / 'approval.json', {'source': SOURCE, 'adapter_id': identity})
    except Exception as exc:
        result.update(status='blocked; existing retained', error=str(exc))
        for filename in ('public.sqlite3', 'search-index.json.gz', 'approval.json'):
            (a.output / filename).unlink(missing_ok=True)
    dump(a.output / 'update-report.json', report)
    print(json.dumps(report, ensure_ascii=False, indent=2), flush=True)


if __name__ == '__main__':
    main()

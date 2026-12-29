"""Build a current IEC bibliographic catalogue from the public Relaton v2 snapshot."""
from __future__ import annotations

import argparse
import gzip
import json
import re
import sqlite3
import subprocess
import tempfile
import unicodedata
from collections import Counter
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlencode, urlsplit

MIRROR = 'https://github.com/relaton/relaton-data-iec'
SOURCE = 'Standards_IEC.csv'  # Preserve existing dropdown routing; not a CSV dependency.
DB, INDEX = 'public.sqlite3', 'search-index.json.gz'
MINIMUM = 2000
MAX_SIZE = 95_000_000
COLS = 'acronym,designation,title,abstract,link,source'


def seq(x):
    return x if isinstance(x, list) else ([] if x is None else [x])


def val(x):
    if isinstance(x, dict):
        x = x.get('content') or x.get('abbreviation') or ''
    return ' '.join(str(x or '').split())


def key(x):
    return re.sub(r'\s+', '', unicodedata.normalize('NFKC', x).upper().replace('–', '-').replace('—', '-'))


def primary_ref(raw):
    refs = [x for x in seq(raw.get('docidentifier')) if isinstance(x, dict)]
    refs = [x for x in refs if re.match(r'^(?:IEC|ISO/IEC)\b', val(x), re.I)]
    return next((val(x) for x in refs if x.get('primary') is True), val(refs[0]) if refs else '')


def get_status(raw):
    status = raw.get('status') or {}
    ext = raw.get('ext') or {}
    stage = val(status.get('stage')) if isinstance(status, dict) else val(status)
    sub = val(status.get('substage')) if isinstance(status, dict) else ''
    original = val(ext.get('stagename')) if isinstance(ext, dict) else ''
    # Relaton v2 converts original IEC status words to harmonized stage codes,
    # preserving the source word in ext.stagename. Prefer the explicit word.
    if original and not original.isdigit():
        return original.upper()
    if stage and not stage.isdigit() and not re.fullmatch(r'\d+\.\d+', stage):
        return stage.upper()
    if (stage == '60' and sub == '60') or stage in ('60.60', '6060'):
        return 'PUBLISHED'
    return ('STAGE ' + stage + '.' + sub) if stage else 'UNKNOWN'


def english_title(raw):
    titles = [x for x in seq(raw.get('title')) if isinstance(x, dict) and val(x)]
    for language in ('en', 'eng', 'fr', 'fra'):
        selected = [x for x in titles if language in seq(x.get('language'))]
        if selected:
            main = next((val(x) for x in selected if x.get('type') == 'main'), '')
            return main or ' — '.join(dict.fromkeys(val(x) for x in selected))
    return val(titles[0]) if titles else ''


def official_link(raw, reference):
    candidates = [x for x in seq(raw.get('source')) if isinstance(x, dict)]
    for row in sorted(candidates, key=lambda x: x.get('type') != 'src'):
        link = val(row)
        url = urlsplit(link)
        if url.scheme == 'https' and url.hostname in ('webstore.iec.ch', 'www.iec.ch', 'iec.ch', 'www.iso.org', 'iso.org'):
            if url.path not in ('', '/'):
                return link
    return 'https://webstore.iec.ch/en/iec-search/result?' + urlencode({'q': reference})


def parse_record(raw):
    if not isinstance(raw, dict):
        raise ValueError('Expected bibliographic mapping')
    status = get_status(raw)
    if status != 'PUBLISHED':
        return status, None
    if any(x.get('type') in ('obsoletedBy', 'supersededBy', 'replacedBy') for x in seq(raw.get('relation')) if isinstance(x, dict)):
        return 'SUPERSEDED_BY_RELATION', None
    reference = primary_ref(raw)
    if not reference:
        return 'PUBLISHED_WITHOUT_IEC_REFERENCE', None
    title = english_title(raw)
    if not title:
        raise ValueError('Published IEC record without title: ' + reference)
    ext = raw.get('ext') or {}
    ics = sorted({val(x.get('code')) for x in seq(ext.get('ics')) if isinstance(x, dict) and val(x.get('code'))})
    dates = [val(x.get('at')) for x in seq(raw.get('date')) if isinstance(x, dict) and x.get('type') == 'published']
    notes = ['IEC status: Published']
    if val(raw.get('edition')): notes.append('Edition: ' + val(raw.get('edition')))
    if any(dates): notes.append('Published: ' + ', '.join(x for x in dates if x))
    if ics: notes.append('ICS: ' + ', '.join(ics))
    notes.append('Bibliographic metadata: ' + MIRROR)
    return status, ('IEC', reference, title, '\n'.join(notes), official_link(raw, reference), SOURCE)


def read_catalogue(folder):
    import yaml
    provenance = json.loads((folder / 'provenance.json').read_text(encoding='utf-8'))
    crawl = json.loads((folder / 'crawl-report.json').read_text(encoding='utf-8'))
    if provenance.get('repository') != 'relaton/relaton-data-iec' or crawl.get('dataset') != 'iec':
        raise ValueError('Unexpected source provenance')
    if str(crawl.get('run_id')) != str(provenance.get('run_id')):
        raise ValueError('Crawl report and provenance disagree')
    stamp = datetime.fromisoformat(provenance['crawled_at'].replace('Z', '+00:00'))
    age = (datetime.now(timezone.utc) - stamp).total_seconds() / 86400
    if not -1 <= age <= 3:
        raise ValueError(f'Relaton IEC snapshot is not fresh ({age:.1f} days old); no update')
    counts = crawl.get('counts', {})
    if not counts or any(counts.get(k, 0) for k in ('records_failed','records_unindexed','prune_refused','collisions')) or crawl.get('upstream_errors'):
        raise ValueError('Upstream crawl reports errors; no update')
    paths = sorted((folder / 'data').glob('*.yaml'))
    records, statuses = {}, Counter()
    loader = getattr(yaml, 'CSafeLoader', yaml.SafeLoader)
    duplicates = 0
    for i, path in enumerate(paths, 1):
        if path.is_symlink() or path.stat().st_size > 2_000_000:
            raise ValueError('Unexpected YAML file: ' + path.name)
        try:
            status, row = parse_record(yaml.load(path.read_text(encoding='utf-8-sig'), Loader=loader))
        except Exception as e:
            raise ValueError(f'Invalid YAML record {path.name}: {e}') from e
        statuses[status] += 1
        if row:
            k = key(row[1])
            if k in records:
                if records[k] != row:
                    raise ValueError(f'Conflicting published IEC metadata for {row[1]}')
                duplicates += 1
            else:
                records[k] = row
        if i % 5000 == 0: print(f'IEC: {i:,}/{len(paths):,} YAML files; {len(records):,} active references', flush=True)
    print('IEC status counts: ' + json.dumps(statuses, sort_keys=True), flush=True)
    if len(records) < MINIMUM:
        raise ValueError(f'Only {len(records)} current IEC entries; minimum {MINIMUM}; no update')
    if statuses['UNKNOWN'] + statuses['PUBLISHED_WITHOUT_IEC_REFERENCE'] > max(100, len(paths)*.05):
        raise ValueError('Too many unidentified records; review source schema')
    return records, dict(upstream_date=stamp.isoformat(), yaml_files=len(paths),
                         status_counts=dict(statuses), duplicates=duplicates, current=len(records))


def ro(path):
    return sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True)


def payload(db):
    stamp = db.execute("SELECT value FROM metadata WHERE key='exported_utc'").fetchone()[0]
    return {'format':1,'exported':stamp,'rows':[list(r) for r in db.execute("SELECT id,acronym,designation,title,'',link,source FROM standards ORDER BY id")]}


def verify(out):
    if any((out / name).stat().st_size >= MAX_SIZE for name in (DB,INDEX)):
        raise ValueError('Output approaches GitHub file size limit')
    with closing(ro(out / DB)) as db:
        if db.execute('PRAGMA integrity_check').fetchall() != [('ok',)]:
            raise ValueError('SQLite integrity failed')
        expected = payload(db)
    with gzip.open(out / INDEX,'rt',encoding='utf-8') as f:
        if json.load(f) != expected: raise ValueError('Fast-load index mismatch')


def prepare(dbpath, out, records, stats, minimum=MINIMUM):
    if len(records) < minimum or any(k != key(r[1]) or r[5] != SOURCE for k,r in records.items()):
        raise ValueError('Invalid IEC catalogue')
    if out.exists(): raise ValueError('Choose a new output directory')
    out.mkdir(parents=True)
    report = dict(stats, new=0, updated=0, removed=0, unchanged=0)
    changes = []
    with closing(ro(dbpath)) as src, closing(sqlite3.connect(out / DB)) as db:
        if src.execute('PRAGMA integrity_check').fetchall() != [('ok',)]: raise ValueError('Input SQLite integrity failed')
        src.backup(db)
        old = db.execute(f'SELECT id,{COLS} FROM standards WHERE source=? ORDER BY id',(SOURCE,)).fetchall()
        other = db.execute('SELECT * FROM standards WHERE source<>? ORDER BY id',(SOURCE,)).fetchall()
        if not old or len(records) < len(old)*.8: raise ValueError('IEC source absent or catalogue shrank by over 20%; no publication')
        previous = db.execute("SELECT value FROM metadata WHERE key='iec_upstream_date'").fetchone()
        if previous and datetime.fromisoformat(previous[0]) > datetime.fromisoformat(stats['upstream_date']):
            raise ValueError('Snapshot is older than existing IEC catalogue')
        old_by_key = {}
        for r in old: old_by_key.setdefault(key(r[2]), r)
        matched = set()
        for k,r in sorted(records.items()):
            prior = old_by_key.get(k)
            if prior is None:
                db.execute(f'INSERT INTO standards({COLS}) VALUES(?,?,?,?,?,?)',r)
                report['new'] += 1; changes.append({'change':'new','reference':r[1]})
            else:
                matched.add(prior[0])
                if tuple(prior[1:]) != r:
                    db.execute('UPDATE standards SET acronym=?,designation=?,title=?,abstract=?,link=? WHERE id=? AND source=?',(*r[:5],prior[0],SOURCE))
                    report['updated'] += 1; changes.append({'change':'updated','reference':r[1]})
                else: report['unchanged'] += 1
        for r in old:
            if r[0] not in matched:
                db.execute('DELETE FROM standards WHERE id=? AND source=?',(r[0],SOURCE))
                report['removed'] += 1; changes.append({'change':'removed_from_current_snapshot','reference':r[2]})
        active = db.execute(f'SELECT {COLS} FROM standards WHERE source=?',(SOURCE,)).fetchall()
        if len(active) != len(records) or {key(r[1]):tuple(r) for r in active} != records:
            raise ValueError('IEC row reconciliation failed')
        if db.execute('SELECT * FROM standards WHERE source<>? ORDER BY id',(SOURCE,)).fetchall() != other:
            raise ValueError('Non-IEC rows changed')
        report.update(total_before=len(old)+len(other), total_after=len(active)+len(other))
        if report['total_after'] != report['total_before']+report['new']-report['removed']:
            raise ValueError('Total row reconciliation failed')
        report['changed'] = bool(report['new']+report['updated']+report['removed'])
        if report['changed']:
            db.execute("INSERT OR REPLACE INTO metadata VALUES('exported_utc',?)",(datetime.now(timezone.utc).isoformat(),))
            db.execute("INSERT OR REPLACE INTO metadata VALUES('iec_upstream_date',?)",(stats['upstream_date'],))
        db.commit()
        data = payload(db)
    (out / INDEX).write_bytes(gzip.compress(json.dumps(data,ensure_ascii=False,separators=(',',':')).encode(),mtime=0))
    verify(out)
    (out / 'update-report.json').write_text(json.dumps(report,indent=2),encoding='utf-8')
    (out / 'IEC-changes.json').write_text(json.dumps(changes,indent=2,ensure_ascii=False),encoding='utf-8')
    return report


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--db',type=Path,default=Path(DB))
    p.add_argument('--output',type=Path,required=True)
    p.add_argument('--relaton-dir',type=Path)
    p.add_argument('--verify-only',action='store_true')
    a = p.parse_args()
    if a.verify_only: verify(a.output); return
    with tempfile.TemporaryDirectory() as temp:
        folder = a.relaton_dir
        if folder is None:
            folder = Path(temp) / 'relaton'
            subprocess.run(['git','clone','--depth','1','--single-branch','--branch','v2','--no-tags',MIRROR+'.git',str(folder)],check=True,timeout=900)
        records, stats = read_catalogue(folder)
        print(json.dumps(prepare(a.db,a.output,records,stats),indent=2),flush=True)


if __name__ == '__main__': main()

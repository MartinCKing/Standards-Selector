"""ISO Open Data -> separate full catalogue and existing focused catalogue.

The input DB is never modified. The official JSONL metadata is used, not PDFs.
"""
from __future__ import annotations

import argparse
import collections
import csv
import email.utils
import gzip
import hashlib
import json
import re
import shutil
import sqlite3
import subprocess
import tempfile
import unicodedata
import urllib.request
import urllib.error
from contextlib import closing
from datetime import datetime, timezone
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urlsplit

FEED = 'https://isopublicstorageprod.blob.core.windows.net/opendata/_latest/iso_deliverables_metadata/json/iso_deliverables_metadata.jsonl'
MIRROR = 'https://github.com/relaton/relaton-data-iso'
ATTRIBUTION = ('Based on iso_deliverables_metadata from ISO Open Data '
               '(https://www.iso.org/open-data.html#iso_deliverables_metadata), '
               'licensed under ODC Attribution License (ODC-By) v1.0 '
               '(https://opendatacommons.org/licenses/by/1-0/).')
SOURCES = ('Standards_ISO.csv', 'Standards_ISO_2026.csv')
FULL_DB, FULL_INDEX = 'iso-full.sqlite3', 'iso-full-search-index.json.gz'
FOCUS_DB, FOCUS_INDEX = 'public.sqlite3', 'search-index.json.gz'
MAX_FILE = 95_000_000  # Leave headroom below GitHub's single-file limit.
DATA_SOURCE = FEED
SOURCE_DATE = ''
SCHEMA = """CREATE TABLE standards(id INTEGER PRIMARY KEY, acronym TEXT NOT NULL DEFAULT '',
designation TEXT NOT NULL DEFAULT '', title TEXT NOT NULL DEFAULT '', abstract TEXT NOT NULL DEFAULT '',
link TEXT NOT NULL DEFAULT '', source TEXT NOT NULL DEFAULT '');
CREATE TABLE metadata(key TEXT PRIMARY KEY,value TEXT NOT NULL);"""
DETAIL_SCHEMA = """CREATE TABLE IF NOT EXISTS iso_metadata (
standard_id INTEGER PRIMARY KEY, iso_id INTEGER NOT NULL, status TEXT NOT NULL,
stage INTEGER NOT NULL, publication_date TEXT NOT NULL, committee TEXT NOT NULL,
ics_codes TEXT NOT NULL, replaces TEXT NOT NULL, replaced_by TEXT NOT NULL,
edition TEXT NOT NULL, source_title TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS iso_metadata_iso_id ON iso_metadata(iso_id);"""
DETAIL_COLS = 'standard_id,iso_id,status,stage,publication_date,committee,ics_codes,replaces,replaced_by,edition,source_title'


def tidy(value):
    return ' '.join(str(value or '').split())


class PlainText(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []
    def handle_data(self, data):
        self.parts.append(data)
    def handle_starttag(self, tag, attrs):
        if tag in ('p', 'br', 'li', 'div', 'tr'):
            self.parts.append(' ')
    def handle_endtag(self, tag):
        if tag in ('p', 'li', 'div', 'tr'):
            self.parts.append(' ')


def plain(value):
    p = PlainText()
    p.feed(str(value or ''))
    p.close()
    return tidy(''.join(p.parts))


def language(value, fallback=False):
    if not isinstance(value, dict):
        return ''
    return plain(value.get('en') or (value.get('fr') if fallback else ''))


def compact(value):
    return json.dumps(value, ensure_ascii=False, separators=(',', ':'))


def normalized_ref(value):
    x = unicodedata.normalize('NFKC', value or '').upper().replace('–', '-').replace('—', '-')
    return re.sub(r'\s+', '', x)


def family(value):
    # Same exact numbered part, but ignore publication year and supplements.
    x = normalized_ref(value)
    m = re.match(r'^(.*?):(\d{4})(?:/.*)?$', x)
    return m.group(1) if m else ''


def edition_year(value):
    m = re.search(r':(\d{4})(?:/|$)', normalized_ref(value))
    return int(m.group(1)) if m else 0


def numeric_iso_id(link):
    url = urlsplit(link)
    if url.hostname not in ('www.iso.org', 'iso.org'):
        return None
    m = re.search(r'/standard/(?:\d+/)*(\d+)\.html$', url.path)
    return int(m.group(1)) if m else None


def stage_value(value):
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        raise ValueError(f'Invalid ISO currentStage: {value!r}')
    return int(str(value).replace('.', ''))


def status_for(stage):
    if stage == 9599: return 'Withdrawn'
    if stage in (9099, 9520, 9560): return 'Withdrawal proposed'
    if stage == 9092: return 'Revision planned'
    if stage in (9020, 9060): return 'Under review'
    if stage == 9093: return 'Confirmed'
    if stage == 9592: return 'Published (withdrawal rejected)'
    return 'Published'


def integer_array(value):
    if value is None: return []
    if not isinstance(value, list): raise ValueError('Expected ISO array field')
    return sorted(set(int(x) for x in value))


def normalize(raw):
    ident = int(raw['id'])
    stage = stage_value(raw['currentStage'])
    # 60.00 is still under publication. 60.60/90.xx/95.xx are published
    # deliverables or their subsequent review/withdrawal stages.
    if stage != 6060 and not (9000 <= stage <= 9599):
        return None
    reference = tidy(raw.get('reference'))
    if not reference or ident <= 0: raise ValueError('Published ISO record missing id/reference')
    title = language(raw.get('title'), fallback=True)
    if not title: title = reference
    codes = raw.get('icsCode') or []
    if not isinstance(codes, list): raise ValueError('Expected ISO icsCode array')
    return dict(id=ident, reference=reference, title=title,
                scope=language(raw.get('scope')), stage=stage, status=status_for(stage),
                publication_date=tidy(raw.get('publicationDate')),
                committee=tidy(raw.get('ownerCommittee')),
                ics=sorted(set(tidy(x) for x in codes if tidy(x))),
                replaces=integer_array(raw.get('replaces')),
                replaced_by=integer_array(raw.get('replacedBy')),
                edition=tidy(raw.get('edition')))


def download(path):
    req = urllib.request.Request(FEED, headers={'User-Agent': 'Standards-Selector-ISO-Metadata/1.0', 'Accept': 'application/json, application/x-ndjson, */*'})
    with urllib.request.urlopen(req, timeout=180) as response, path.open('wb') as f:
        if urlsplit(response.geturl()).hostname != 'isopublicstorageprod.blob.core.windows.net':
            raise ValueError('Unexpected ISO feed redirect')
        size = 0
        expected = response.headers.get('Content-Length')
        for block in iter(lambda: response.read(1024 * 1024), b''):
            size += len(block)
            if size > 700_000_000: raise ValueError('ISO feed exceeded safety size limit')
            f.write(block)
        if expected and size != int(expected): raise ValueError('Incomplete ISO feed download')
        modified = response.headers.get('Last-Modified')
        return email.utils.parsedate_to_datetime(modified).astimezone(timezone.utc).isoformat() if modified else ''


def as_list(value):
    if value is None: return []
    return value if isinstance(value,list) else [value]


def content(value):
    if isinstance(value,dict): return tidy(value.get('content'))
    return tidy(value)


def primary_ref(raw):
    identifiers=[x for x in as_list(raw.get('docidentifier')) if isinstance(x,dict)]
    primary=next((content(x) for x in identifiers if x.get('primary') and x.get('type') in ('ISO','IEC','ISO/IEC') and content(x)), '')
    if primary: return primary
    return next((content(x) for x in identifiers if x.get('type') in ('ISO','IEC','ISO/IEC') and content(x)), '')


def language_matches(row, code):
    return code in as_list(row.get('language'))


def mirror_title(raw):
    titles=[x for x in as_list(raw.get('title')) if isinstance(x,dict)]
    for lang in ('en','fr'):
        selected=[x for x in titles if language_matches(x,lang)]
        main=next((content(x) for x in selected if x.get('type')=='main' and content(x)), '')
        if main: return main
        components=[content(x) for x in selected if content(x)]
        if components: return ' — '.join(dict.fromkeys(components))
    return ''


def mirror_record(raw):
    """Only ISO-derived published YAML with a real ISO project/detail-page ID.
    Relaton also stores draft and independently maintained bibliographic items."""
    if not isinstance(raw,dict): return None
    status=raw.get('status') or {}
    if not isinstance(status,dict): return None
    a,b=content(status.get('stage')),content(status.get('substage'))
    if not a.isdigit() or not b.isdigit(): return None
    stage=int(a)*100+int(b)
    if stage!=6060 and not (9000<=stage<=9599): return None
    ext=raw.get('ext') or {}
    if not isinstance(ext,dict): return None
    structured=ext.get('structuredidentifier') or {}
    if not isinstance(structured,dict): return None
    project=content(structured.get('project_number'))
    ident=None
    for link in as_list(raw.get('source')):
        if isinstance(link,dict) and link.get('type')=='src':
            found=numeric_iso_id(content(link))
            if found: ident=found; break
    if not ident or not project.isdigit() or int(project)!=ident:
        return None
    reference=primary_ref(raw)
    if not reference: raise ValueError('Published ISO-derived YAML missing primary reference')
    title=mirror_title(raw) or reference
    scope=' '.join(plain(content(x)) for x in as_list(raw.get('abstract')) if isinstance(x,dict) and language_matches(x,'en'))
    dates=[x for x in as_list(raw.get('date')) if isinstance(x,dict)]
    publication_date=next((content(x.get('at')) for x in dates if x.get('type')=='published'), '')
    codes=[tidy(x.get('code')) for x in as_list(ext.get('ics')) if isinstance(x,dict) and x.get('code')]
    committees=[]
    for contributor in as_list(raw.get('contributor')):
        if not isinstance(contributor,dict): continue
        org=contributor.get('organization') or {}
        if not isinstance(org,dict): continue
        for subdivision in as_list(org.get('subdivision')):
            if not isinstance(subdivision,dict): continue
            committees.extend(content(x) for x in as_list(subdivision.get('identifier')) if content(x))
    rec=dict(id=ident,reference=reference,title=title,scope=scope,stage=stage,status=status_for(stage),
             publication_date=publication_date,committee='; '.join(dict.fromkeys(committees)),
             ics=sorted(set(codes)),replaces=[],replaced_by=[],edition=content(raw.get('edition')))
    relations={'replaces':[], 'replaced_by':[]}
    for relation in as_list(raw.get('relation')):
        if not isinstance(relation,dict): continue
        kind={'obsoletes':'replaces','obsoletedBy':'replaced_by'}.get(relation.get('type'))
        item=relation.get('bibitem') or {}
        if not kind or not isinstance(item,dict): continue
        ref=primary_ref(item) or content(item.get('formattedref'))
        if ref: relations[kind].append(ref)
    return rec,relations


def read_mirror(folder, minimum=20_000):
    import yaml
    global DATA_SOURCE,SOURCE_DATE
    DATA_SOURCE=MIRROR
    raw_date=(folder/'last_modified.txt').read_text(encoding='utf-8').strip()
    SOURCE_DATE=email.utils.parsedate_to_datetime(raw_date).astimezone(timezone.utc).isoformat()
    source_time=datetime.fromisoformat(SOURCE_DATE)
    age=(datetime.now(timezone.utc)-source_time).total_seconds()/86400
    if age < -1: raise ValueError('Relaton upstream data timestamp is in the future')
    print(f'Relaton upstream ISO date: {SOURCE_DATE} (approx. {max(age,0):.1f} days old)',flush=True)
    loader=getattr(yaml,'CSafeLoader',yaml.SafeLoader)
    selected, pending, skipped, duplicates, total = {}, {}, 0, 0, 0
    for path in sorted((folder/'data').rglob('*.yaml')):
        if not path.is_file() or path.is_symlink(): continue
        total+=1
        if path.stat().st_size>2_000_000: raise ValueError(f'Unexpected oversized Relaton YAML: {path.name}')
        try:
            item=mirror_record(yaml.load(path.read_text(encoding='utf-8-sig'),Loader=loader))
        except Exception as exc:
            raise ValueError(f'Cannot parse Relaton YAML {path.name}: {exc}') from exc
        if item is None: skipped+=1; continue
        rec,relations=item; ident=rec['id']
        if ident in selected:
            if selected[ident]!=rec or pending[ident]!=relations:
                raise ValueError(f'Conflicting published records for ISO project {ident}')
            duplicates+=1; continue
        selected[ident],pending[ident]=rec,relations
    refs=collections.defaultdict(set)
    for ident,r in selected.items(): refs[normalized_ref(r['reference'])].add(ident)
    unresolved=0
    for ident,rel in pending.items():
        for kind,values in rel.items():
            for ref in values:
                matches=refs.get(normalized_ref(ref),set())
                if len(matches)==1: selected[ident][kind].extend(matches)
                else: unresolved+=1
            selected[ident][kind]=sorted(set(selected[ident][kind]))
    active=sum(r['status']!='Withdrawn' for r in selected.values())
    if active<minimum: raise ValueError(f'Relaton only provided {active:,} non-withdrawn published ISO records; need at least {minimum:,}')
    counts=collections.Counter(r['stage'] for r in selected.values())
    revision=''
    try: revision=subprocess.check_output(['git','-C',str(folder),'rev-parse','HEAD'],text=True,stderr=subprocess.DEVNULL).strip()
    except (OSError,subprocess.SubprocessError): pass
    return selected,dict(total_feed=total,published_and_withdrawn=len(selected),active_or_under_review=active,
                         withdrawn=len(selected)-active,excluded_unpublished=skipped,duplicate_yaml_records=duplicates,
                         unresolved_replacement_references=unresolved,stage_counts=dict(sorted(counts.items())),
                         upstream_date=SOURCE_DATE,upstream_age_days=round(max(age,0),2),mirror_revision=revision,
                         source_note='Relaton ISO-derived snapshot; excluded unpublished and unidentified/non-ISO records')


def read_feed(path, minimum=20_000):
    selected, seen, stages = {}, set(), collections.Counter()
    with path.open(encoding='utf-8-sig') as f:
        for number, line in enumerate(f, 1):
            if not line.strip(): continue
            try:
                raw = json.loads(line)
                ident = int(raw['id'])
                if ident in seen: raise ValueError(f'Duplicate ISO ID {ident}')
                seen.add(ident)
                stages[stage_value(raw['currentStage'])] += 1
                rec = normalize(raw)
                if rec: selected[ident] = rec
            except (KeyError, ValueError, TypeError) as e:
                raise ValueError(f'Invalid ISO JSONL row {number}: {e}') from e
    active = sum(r['status'] != 'Withdrawn' for r in selected.values())
    if active < minimum: raise ValueError(f'Only {active:,} non-withdrawn published records; expected at least {minimum:,}')
    return selected, dict(total_feed=len(seen), published_and_withdrawn=len(selected),
                          active_or_under_review=active, withdrawn=len(selected)-active,
                          excluded_unpublished=len(seen)-len(selected), stage_counts=dict(sorted(stages.items())))


def link_for(ident): return f'https://www.iso.org/standard/{ident}.html'


def title_for(rec):
    prefix = '[Withdrawn] ' if rec['status'] == 'Withdrawn' else '[Withdrawal proposed] ' if rec['status'] == 'Withdrawal proposed' else ''
    return prefix + rec['title']


def abstract_for(rec, records):
    replacements = ', '.join(records[x]['reference'] if x in records else f'ISO project {x}' for x in rec['replaced_by'])
    previous = ', '.join(records[x]['reference'] if x in records else f'ISO project {x}' for x in rec['replaces'])
    bits = [f"ISO status: {rec['status']} (stage {rec['stage']//100}.{rec['stage']%100:02d})"]
    if rec['publication_date']: bits.append('Published: ' + rec['publication_date'])
    if rec['committee']: bits.append('Committee: ' + rec['committee'])
    if rec['ics']: bits.append('ICS: ' + ', '.join(rec['ics']))
    if previous: bits.append('Replaces: ' + previous)
    if replacements: bits.append('Replaced by / successor projects: ' + replacements)
    if rec['scope']: bits.append(rec['scope'])
    bits.append(ATTRIBUTION)
    if DATA_SOURCE==MIRROR: bits.append('Metadata obtained through the Relaton ISO catalogue: '+MIRROR)
    return '\n'.join(bits)


def detail_tuple(row_id, rec):
    return (row_id, rec['id'], rec['status'], rec['stage'], rec['publication_date'], rec['committee'],
            compact(rec['ics']), compact(rec['replaces']), compact(rec['replaced_by']), rec['edition'], rec['title'])


def metadata_set(db, key, value):
    db.execute('INSERT OR REPLACE INTO metadata(key,value) VALUES (?,?)', (key, value))


def open_ro(path):
    return sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True)


def integrity(db):
    if db.execute('PRAGMA integrity_check').fetchall() != [('ok',)]:
        raise ValueError('SQLite integrity check failed')


def write_index(db_path, index_path):
    with closing(open_ro(db_path)) as db:
        integrity(db)
        stamp = db.execute("SELECT value FROM metadata WHERE key='exported_utc'").fetchone()[0]
        rows = [list(x) for x in db.execute("SELECT id,acronym,designation,title,'',link,source FROM standards ORDER BY id")]
    index_path.write_bytes(gzip.compress(compact({'format':1,'exported':stamp,'rows':rows}).encode('utf-8'), mtime=0))
    verify_pair(db_path, index_path)


def verify_pair(db_path, index_path):
    if db_path.stat().st_size >= MAX_FILE or index_path.stat().st_size >= MAX_FILE:
        raise ValueError('Publication file approaches GitHub file limit; no files published')
    with closing(open_ro(db_path)) as db:
        integrity(db)
        stamp = db.execute("SELECT value FROM metadata WHERE key='exported_utc'").fetchone()[0]
        rows = [list(x) for x in db.execute("SELECT id,acronym,designation,title,'',link,source FROM standards ORDER BY id")]
    with gzip.open(index_path, 'rt', encoding='utf-8') as f:
        data = json.load(f)
    if data != {'format':1,'exported':stamp,'rows':rows}:
        raise ValueError(f'Database/startup index mismatch: {db_path.name}')
    return len(rows)


def is_withdrawn(rec):
    return rec['stage']==9599 or rec['status'].strip().casefold()=='withdrawn'


def full_catalogue(records, repo, output, timestamp):
    # Retain withdrawn metadata internally for replacement references, not public rows.
    active = {ident:r for ident,r in records.items() if not is_withdrawn(r)}
    # Include the active-only policy in the fingerprint to force the first clean rebuild.
    digest = hashlib.sha256()
    digest.update(('active-only-v1\n'+DATA_SOURCE+'\n'+SOURCE_DATE+'\n').encode('utf-8'))
    for ident in sorted(records): digest.update((compact(records[ident])+'\n').encode('utf-8'))
    signature = digest.hexdigest()
    olddb, oldindex = repo / FULL_DB, repo / FULL_INDEX
    if olddb.exists() and oldindex.exists():
        previous = verify_pair(olddb, oldindex)
        with closing(open_ro(olddb)) as db:
            prior_active = db.execute("SELECT COUNT(*) FROM standards s LEFT JOIN iso_metadata m ON m.standard_id=s.id WHERE COALESCE(m.stage,0)<>9599 AND LOWER(COALESCE(m.status,''))<>'withdrawn' AND LOWER(s.title) NOT LIKE '[withdrawn]%'").fetchone()[0]
            if len(active) < prior_active * .9: raise ValueError('Active ISO feed shrank by more than 10%; manual review required')
            old_hash = db.execute("SELECT value FROM metadata WHERE key='iso_snapshot_hash'").fetchone()
            old_date = db.execute("SELECT value FROM metadata WHERE key='iso_upstream_updated'").fetchone()
        if old_date and old_date[0] and SOURCE_DATE and datetime.fromisoformat(old_date[0])>datetime.fromisoformat(SOURCE_DATE):
            raise ValueError('Candidate ISO source is older than the published catalogue; refusing downgrade')
        if old_hash and old_hash[0] == signature: return False
    newdb = output / FULL_DB
    with closing(sqlite3.connect(newdb)) as db:
        db.executescript(SCHEMA + DETAIL_SCHEMA)
        db.executemany('INSERT INTO standards VALUES (?,?,?,?,?,?,?)', (
            (ident,'ISO',r['reference'],title_for(r),abstract_for(r,records),link_for(ident),SOURCES[0])
            for ident,r in sorted(active.items())))
        db.executemany(f'INSERT INTO iso_metadata({DETAIL_COLS}) VALUES ({",".join("?" for _ in range(11))})',
                       (detail_tuple(ident,rec) for ident,rec in sorted(active.items())))
        for key,val in [('exported_utc',timestamp),('iso_snapshot_hash',signature),('iso_source',DATA_SOURCE),('iso_upstream_updated',SOURCE_DATE),('iso_attribution',ATTRIBUTION)]: metadata_set(db,key,val)
        db.commit()
    write_index(newdb, output / FULL_INDEX)
    return True


def focused_catalogue(records, repo, output, timestamp, minimum_match=.65):
    original = repo / FOCUS_DB
    new = output / FOCUS_DB
    by_ref = collections.defaultdict(list)
    for ident,r in records.items(): by_ref[normalized_ref(r['reference'])].append(ident)
    report = dict(existing=0,matched=0,updated=0,new=0,removed_withdrawn=0,unmatched_retained=0,duplicate_matches_retained=0,tracking_added=0)
    changes, matched_ids, families = [], set(), {}
    with closing(open_ro(original)) as src, closing(sqlite3.connect(new)) as db:
        integrity(src); src.backup(db)
        db.executescript(DETAIL_SCHEMA)
        db.execute('CREATE TABLE IF NOT EXISTS iso_focus_tracking(iso_id INTEGER PRIMARY KEY, reference TEXT NOT NULL)')
        tracked = dict(db.execute('SELECT iso_id,reference FROM iso_focus_tracking'))
        others = db.execute('SELECT * FROM standards WHERE source NOT IN (?,?) ORDER BY id',SOURCES).fetchall()
        rows = db.execute('SELECT id,acronym,designation,title,abstract,link,source FROM standards WHERE source IN (?,?) ORDER BY id', SOURCES).fetchall()
        if not rows and not tracked: raise ValueError('No existing ISO source rows in the focused database')
        report['existing'] = len(rows)
        before = db.execute('SELECT COUNT(*) FROM standards').fetchone()[0]
        counted = 0
        tracked_families = set()
        # Persist focus seeds so future replacements can be discovered after withdrawal.
        for ident,reference in tracked.items():
            fam=family(reference)
            if fam:
                tracked_families.add(fam); families[fam]=max(families.get(fam,0),edition_year(reference))
        for rowid,acro,ref,old_title,old_abstract,old_link,source in rows:
            norm = normalized_ref(ref)
            if norm.startswith('ISO'): counted += 1
            candidates = by_ref[norm]
            numeric = numeric_iso_id(old_link)
            # Never accept a conflicting number as a match without the exact reference.
            ident = numeric if numeric in candidates else candidates[0] if len(candidates)==1 else None
            if ident is None:
                prior_status=db.execute('SELECT stage,status,iso_id FROM iso_metadata WHERE standard_id=?',(rowid,)).fetchone()
                if (prior_status and (prior_status[0]==9599 or prior_status[1].casefold()=='withdrawn')) or old_title.lower().startswith('[withdrawn]'):
                    if prior_status and prior_status[2] not in tracked:
                        db.execute('INSERT OR IGNORE INTO iso_focus_tracking VALUES (?,?)',(prior_status[2],ref)); tracked[prior_status[2]]=ref; report['tracking_added']+=1
                    db.execute('DELETE FROM iso_metadata WHERE standard_id=?',(rowid,))
                    db.execute('DELETE FROM standards WHERE id=? AND source IN (?,?)',(rowid,*SOURCES))
                    report['removed_withdrawn']+=1
                    changes.append(('Removed previously verified withdrawal',str(rowid),ref,'Withdrawn',old_link))
                    continue
                report['unmatched_retained'] += 1
                changes.append(('Unmatched retained',str(rowid),ref,'',old_link))
                continue
            rec = records[ident]
            if ident in matched_ids: report['duplicate_matches_retained'] += 1
            matched_ids.add(ident)
            report['matched'] += 1
            fam = family(rec['reference'])
            if fam:
                tracked_families.add(fam)
                families[fam] = max(families.get(fam,0),edition_year(rec['reference']))
            if ident not in tracked:
                db.execute('INSERT OR IGNORE INTO iso_focus_tracking VALUES (?,?)',(ident,rec['reference'])); tracked[ident]=rec['reference']; report['tracking_added']+=1
            if is_withdrawn(rec):
                db.execute('DELETE FROM iso_metadata WHERE standard_id=?',(rowid,))
                db.execute('DELETE FROM standards WHERE id=? AND source IN (?,?)',(rowid,*SOURCES))
                report['removed_withdrawn']+=1
                changes.append(('Removed withdrawn',str(rowid),rec['reference'],rec['status'],link_for(ident)))
                continue
            title, abstract, link = title_for(rec), abstract_for(rec,records), link_for(ident)
            # Preserve authored abstracts (the original ISO collection has blanks).
            if old_abstract and ATTRIBUTION not in old_abstract:
                abstract = old_abstract + '\n\n' + abstract
            # Preserve any original user notes across later updates.
            elif '\n\nISO status:' in old_abstract and ATTRIBUTION in old_abstract:
                prefix = old_abstract.split('\n\nISO status:',1)[0]
                abstract = prefix + '\n\n' + abstract
            prior = db.execute(f'SELECT {DETAIL_COLS} FROM iso_metadata WHERE standard_id=?',(rowid,)).fetchone()
            detail = detail_tuple(rowid,rec)
            if (old_title,old_abstract,old_link,ref)!=(title,abstract,link,rec['reference']) or prior!=detail:
                db.execute('UPDATE standards SET designation=?, title=?, abstract=?, link=? WHERE id=?',(rec['reference'],title,abstract,link,rowid))
                db.execute(f'INSERT OR REPLACE INTO iso_metadata({DETAIL_COLS}) VALUES ({",".join("?" for _ in detail)})',detail)
                report['updated'] += 1
                changes.append(('Updated',str(rowid),rec['reference'],rec['status'],link))
        if counted and report['matched'] < counted*minimum_match:
            raise ValueError(f"Too few focused matches: {report['matched']} of {counted} ISO-reference rows; review feed before publishing")
        # Follow replacement relationships in both directions as declared by ISO.
        successors = collections.defaultdict(set)
        for ident,rec in records.items():
            successors[ident].update(rec['replaced_by'])
            for previous in rec['replaces']: successors[previous].add(ident)
        eligible = set(matched_ids) | {ident for ident in tracked if ident in records}
        queue = collections.deque(eligible)
        while queue:
            for ident in successors[queue.popleft()]:
                if ident in records and ident not in eligible:
                    eligible.add(ident); queue.append(ident)
        # Also pick up currently published editions/amendments of the same exact part.
        for ident,rec in records.items():
            fam = family(rec['reference'])
            if fam in tracked_families and edition_year(rec['reference']) >= families[fam]: eligible.add(ident)
        for ident in sorted(eligible-matched_ids):
            rec = records[ident]
            if is_withdrawn(rec): continue  # Never add withdrawn standards.
            # If an unmatched exact designation already exists (e.g. ambiguous ISO IDs), retain it, don't duplicate.
            if db.execute('SELECT 1 FROM standards WHERE source IN (?,?) AND designation=? LIMIT 1',(*SOURCES,rec['reference'])).fetchone(): continue
            rowid = db.execute('INSERT INTO standards(acronym,designation,title,abstract,link,source) VALUES (?,?,?,?,?,?)',
                               ('ISO',rec['reference'],title_for(rec),abstract_for(rec,records),link_for(ident),SOURCES[0])).lastrowid
            detail = detail_tuple(rowid,rec)
            db.execute(f'INSERT INTO iso_metadata({DETAIL_COLS}) VALUES ({",".join("?" for _ in detail)})',detail)
            if ident not in tracked:
                db.execute('INSERT OR IGNORE INTO iso_focus_tracking VALUES (?,?)',(ident,rec['reference'])); tracked[ident]=rec['reference']; report['tracking_added']+=1
            report['new'] += 1
            changes.append(('New tracked successor or same part',str(rowid),rec['reference'],rec['status'],link_for(ident)))
        report['before_total'] = before
        report['after_total'] = db.execute('SELECT COUNT(*) FROM standards').fetchone()[0]
        if report['after_total'] != before + report['new'] - report['removed_withdrawn']: raise ValueError('Focused total reconciliation failed')
        if db.execute('SELECT * FROM standards WHERE source NOT IN (?,?) ORDER BY id',SOURCES).fetchall()!=others: raise ValueError('Other agencies changed')
        remaining=db.execute("SELECT COUNT(*) FROM standards s LEFT JOIN iso_metadata m ON m.standard_id=s.id WHERE s.source IN (?,?) AND (m.stage=9599 OR LOWER(m.status)='withdrawn' OR LOWER(s.title) LIKE '[withdrawn]%')",SOURCES).fetchone()[0]
        if remaining: raise ValueError('Withdrawn ISO record remains in focused catalogue')
        changed = bool(report['new'] or report['updated'] or report['removed_withdrawn'] or report['tracking_added'])
        if changed:
            metadata_set(db,'exported_utc',timestamp); metadata_set(db,'iso_attribution',ATTRIBUTION); metadata_set(db,'iso_source',DATA_SOURCE); metadata_set(db,'iso_upstream_updated',SOURCE_DATE)
            db.commit()
    with (output/'ISO-focused-changes.csv').open('w',encoding='utf-8-sig',newline='') as f:
        writer=csv.writer(f); writer.writerow(['Change','Row ID','Reference','ISO status','Link']); writer.writerows(changes)
    if changed: write_index(new,output/FOCUS_INDEX)
    else: new.unlink()  # Don't publish timestamp-only changes.
    return changed,report


def run(repo, output, input_file=None, full_only=False, minimum=20_000, minimum_match=.65, source_mode='auto', mirror_dir=None):
    global DATA_SOURCE,SOURCE_DATE
    DATA_SOURCE,SOURCE_DATE=FEED,''
    repo=repo.resolve(); output=output.resolve()
    if output==repo or output.exists(): raise ValueError('Choose a new output folder outside the repository root')
    output.parent.mkdir(parents=True,exist_ok=True)
    timestamp=datetime.now(timezone.utc).isoformat()
    with tempfile.TemporaryDirectory(dir=output.parent) as temp:
        stage=Path(temp)/'result'; stage.mkdir()
        source=input_file
        use_mirror=source_mode=='relaton' or mirror_dir is not None
        if source is None and not use_mirror:
            source=Path(temp)/'iso.jsonl'
            print('Downloading ISO Open Data...',flush=True)
            try: SOURCE_DATE=download(source)
            except (urllib.error.HTTPError,urllib.error.URLError,TimeoutError) as exc:
                if source_mode=='official': raise
                print(f'Official ISO download unavailable ({exc}); using independently published Relaton catalogue.',flush=True)
                use_mirror=True
        if use_mirror:
            if input_file is not None: raise ValueError('Choose either input JSONL or Relaton, not both')
            folder=mirror_dir
            if folder is None:
                folder=Path(temp)/'relaton'
                print('Checking out Relaton public data only...',flush=True)
                subprocess.run(['git','clone','--depth','1','--single-branch','--branch','v2','--no-tags',MIRROR+'.git',str(folder)],check=True,timeout=900)
            records,report=read_mirror(folder,minimum)
        else:
            records,report=read_feed(source,minimum)
            report['upstream_date']=SOURCE_DATE
        report['full_catalogue_count']=sum(not is_withdrawn(r) for r in records.values())
        print(f"ISO: {report['full_catalogue_count']:,} non-withdrawn deliverables; {report['withdrawn']:,} withdrawn excluded",flush=True)
        files=[]
        # Show the actual SOURCE date on the standalone catalogue, not the day
        # the older snapshot was converted to SQLite.
        if full_catalogue(records,repo,stage,SOURCE_DATE or timestamp): files.extend([FULL_DB,FULL_INDEX])
        reason=''
        if full_only: reason='Full-only selected by operator'
        elif use_mirror and report['upstream_age_days']>3:
            reason='Relaton source older than 3 days; existing healthcare catalogue left untouched'
        elif SOURCE_DATE:
            with closing(open_ro(repo/FOCUS_DB)) as db:
                previous=db.execute("SELECT value FROM metadata WHERE key='iso_upstream_updated'").fetchone()
            if previous and previous[0] and datetime.fromisoformat(previous[0])>datetime.fromisoformat(SOURCE_DATE):
                reason='Candidate source is older than focused ISO data; left untouched'
        if not reason:
            changed,focused=focused_catalogue(records,repo,stage,timestamp,minimum_match)
            report['focused']=focused
            if changed: files.extend([FOCUS_DB,FOCUS_INDEX])
        else:
            report['focused_skipped_reason']=reason
            print(reason,flush=True)
        report.update(publish_files=files,exported_utc=timestamp,source=DATA_SOURCE,attribution=ATTRIBUTION)
        (stage/'ISO-update-report.json').write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding='utf-8')
        shutil.move(str(stage),str(output))
    return report


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--repo',type=Path,default=Path.cwd())
    parser.add_argument('--output',type=Path,required=True)
    parser.add_argument('--input-jsonl',type=Path,help='Use a previously downloaded official JSONL feed')
    parser.add_argument('--full-only',action='store_true',help='Build only the standalone ISO database; skip focused updates')
    parser.add_argument('--source',choices=('auto','official','relaton'),default='auto',help='Auto uses the official source, with Relaton fallback')
    parser.add_argument('--relaton-dir',type=Path,help='Use an existing checked-out public Relaton data directory')
    a=parser.parse_args()
    report=run(a.repo,a.output,a.input_jsonl,a.full_only,source_mode=a.source,mirror_dir=a.relaton_dir)
    print(json.dumps(report,indent=2,ensure_ascii=False))


if __name__=='__main__': main()

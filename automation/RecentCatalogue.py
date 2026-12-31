"""Track recent changes across the Standards Selector public catalogue.

The source SQLite database is read-only. History lives in its own SQLite file,
so source-specific publishers do not need changes. No external fetches.
"""
import argparse
import collections
import datetime as dt
import hashlib
import json
import re
import sqlite3
from contextlib import closing
from pathlib import Path
from zoneinfo import ZoneInfo

UTC=dt.timezone.utc
LOCAL=ZoneInfo('Europe/Zurich')
WINDOW=dt.timedelta(days=7)
FIELDS=('id','acronym','designation','title','abstract','link','source')
VERSION=1
# Restrict to explicit publishing metadata, not dates mentioned in document text.
DATE_PREFIXES=(
    r'Last updated\s*:', r'Published(?:/listed)?\s*:', r'Publication date\s*:',
    r'Date of entry\s*:', r'Issue date\s*:', r'Federal Register publication\s+',
    r'EDQM RSS publication notice\s*\|\s*',r'OJ date\s+',
)
DATE_TOKEN=r'(\d{4}-\d{2}-\d{2}|\d{1,2}[./]\d{1,2}[./]\d{4}|\d{1,2}\s+[A-Za-z]+\s+\d{4})'
DATE_PATTERN=re.compile(r'(?:^|[\n;.]\s*|\s)('+ '|'.join(DATE_PREFIXES)+r')\s*'+DATE_TOKEN,re.I)

def norm(value):
    return ' '.join(str(value or '').split())

def digest(values):
    return hashlib.sha256(json.dumps(values,ensure_ascii=False,separators=(',',':')).encode()).hexdigest()

def iso(t):
    return t.astimezone(UTC).isoformat(timespec='seconds').replace('+00:00','Z')

def as_time(date_string):
    return dt.datetime.fromisoformat(date_string.replace('Z','+00:00'))

def date_for(row,now):
    # Only inspect explicit, recognisable fields in importer metadata, never arbitrary URLs.
    source=row['source'].casefold()
    a=row['abstract'] or ''
    matches=[]
    # Several importers put their publishing metadata at the start of the abstract.
    for m in DATE_PATTERN.finditer(a[:900]):
        prefix=m.group(1).casefold(); token=m.group(2)
        fmts=['%Y-%m-%d','%d.%m.%Y','%d/%m/%Y','%d %B %Y','%d %b %Y']
        if source=='fda_consensus_standards.csv' and prefix.startswith('date of entry'):
            fmts=['%m/%d/%Y']
        for fmt in fmts:
            try:
                day=dt.datetime.strptime(token,fmt).date()
            except ValueError: continue
            if day<=now.astimezone(LOCAL).date(): matches.append(day)
            break
    if not matches and source=='guidance_team-nb.csv':
        m=re.match(r'^(\d{4}-\d{2}-\d{2})(?:\s*\||$)',row['designation'])
        if m:
            try:
                day=dt.date.fromisoformat(m.group(1))
                if day<=now.astimezone(LOCAL).date(): matches.append(day)
            except ValueError: pass
    if not matches: return None
    return iso(dt.datetime.combine(max(matches),dt.time.min,tzinfo=LOCAL))

def load_catalogue(path,now):
    with closing(sqlite3.connect(path.resolve().as_uri()+'?mode=ro',uri=True)) as db:
        if db.execute('PRAGMA quick_check').fetchall()!=[('ok',)]: raise ValueError('Source SQLite integrity check failed')
        rows=[]
        for cols in db.execute('SELECT id,acronym,designation,title,abstract,link,source FROM standards ORDER BY id'):
            r=dict(zip(FIELDS,cols))
            for k in FIELDS[1:]: r[k]=str(r[k] or '')
            if not r['source'].strip(): raise ValueError('Record without source')
            r['fingerprint']=digest([norm(r[k]) for k in FIELDS[1:]])
            r['publisher_date']=date_for(r,now)
            rows.append(r)
        if not rows: raise ValueError('Empty public catalogue; refusing to reset history')
        return rows

SCHEMA="""
CREATE TABLE IF NOT EXISTS metadata(key TEXT PRIMARY KEY,value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS snapshot(
    id INTEGER PRIMARY KEY,source TEXT NOT NULL,acronym TEXT NOT NULL,
    designation TEXT NOT NULL,title TEXT NOT NULL,link TEXT NOT NULL,
    fingerprint TEXT NOT NULL,publisher_date TEXT,
    event_at TEXT,event_kind TEXT,event_basis TEXT,detected_at TEXT
);
CREATE INDEX IF NOT EXISTS snapshot_fingerprint ON snapshot(fingerprint);
CREATE TABLE IF NOT EXISTS events(
    event_id INTEGER PRIMARY KEY, id INTEGER NOT NULL,source TEXT NOT NULL,
    acronym TEXT NOT NULL,designation TEXT NOT NULL,title TEXT NOT NULL,link TEXT NOT NULL,
    fingerprint TEXT NOT NULL,event_at TEXT NOT NULL,event_kind TEXT NOT NULL,
    event_basis TEXT NOT NULL,detected_at TEXT NOT NULL,publisher_date TEXT,
    UNIQUE(source,fingerprint,event_at,event_kind,event_basis)
);
"""

def compare(db,rows,now):
    stamp=iso(now); cutoff=now-WINDOW
    db.row_factory=sqlite3.Row
    initialized=db.execute("SELECT value FROM metadata WHERE key='initialized'").fetchone() is not None
    old=[dict(r) for r in db.execute('SELECT * FROM snapshot')]
    if initialized and not old: raise ValueError('Initialized history unexpectedly empty')
    old_by_id={r['id']:r for r in old}
    by_fp=collections.defaultdict(list)
    for o in old: by_fp[o['fingerprint']].append(o)
    consumed=set(); matched={}; changed=collections.Counter()
    # Match exact fingerprints first, including when a rebuild changes row IDs.
    for r in rows:
        o=old_by_id.get(r['id'])
        if o and o['fingerprint']==r['fingerprint'] and o['id'] not in consumed:
            matched[r['id']]=o; consumed.add(o['id'])
    for r in rows:
        if r['id'] in matched: continue
        o=next((o for o in by_fp[r['fingerprint']] if o['id'] not in consumed),None)
        if o: matched[r['id']]=o; consumed.add(o['id'])
    # For changed records, only match a reused ID if source and another stable
    # identity field agree; otherwise treat as a new catalogue entry.
    for r in rows:
        if r['id'] in matched: continue
        o=old_by_id.get(r['id'])
        if o and o['id'] not in consumed and o['source']==r['source'] and (
            (r['link'] and r['link']==o['link']) or
            (r['title'] and norm(r['title']).casefold()==norm(o['title']).casefold())
        ):
            matched[r['id']]=o; consumed.add(o['id'])
    columns=('id','source','acronym','designation','title','link','fingerprint','publisher_date','event_at','event_kind','event_basis','detected_at')
    next_rows=[]
    for r in rows:
        o=matched.get(r['id'])
        d=r['publisher_date']
        event=(None,None,None,None)
        if o and o['fingerprint']==r['fingerprint']:
            event=tuple(o[k] for k in ('event_at','event_kind','event_basis','detected_at'))
        else:
            kind='updated' if o else 'new'
            if not initialized:
                # Baseline only genuinely recent, dated material; do not flag old or undated stock.
                if d and as_time(d)>=cutoff: event=(d,'listed','publisher',stamp)
            elif o:
                # A new publisher date is authoritative. Otherwise classify this
                # as a catalogue metadata change, not an asserted publication/revision.
                if d and d!=o['publisher_date']:
                    event=(d,kind,'publisher',stamp)
                else: event=(stamp,kind,'detected',stamp)
            elif d:
                event=(d,kind,'publisher',stamp)
            elif not by_fp.get(r['fingerprint']):
                event=(stamp,kind,'detected',stamp)
            if event[0]:
                changed[event[1]]+=1
                db.execute("""INSERT OR IGNORE INTO events
                (id,source,acronym,designation,title,link,fingerprint,event_at,event_kind,event_basis,detected_at,publisher_date)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                tuple(r[k] for k in ('id','source','acronym','designation','title','link','fingerprint'))+event+(d,))
        r.update(zip(('event_at','event_kind','event_basis','detected_at'),event))
        next_rows.append(tuple(r[k] for k in columns))
    # Guard against mass truncation or a surprising source rebuild.
    if initialized and len(rows)<len(old)*0.75:
        raise ValueError('Public catalogue shrank by more than 25%; review before resetting history')
    db.execute('DELETE FROM snapshot')
    db.executemany('INSERT INTO snapshot('+','.join(columns)+') VALUES('+','.join('?' for _ in columns)+')',next_rows)
    db.execute("INSERT OR REPLACE INTO metadata VALUES('initialized','1')")
    db.execute("INSERT OR REPLACE INTO metadata VALUES('last_scan_utc',?)",(stamp,))
    result=[]; visible=set()
    for r in sorted(rows,key=lambda x:x['id']):
        t=r['event_at']
        if not t or not cutoff<=as_time(t)<=now: continue
        if r['fingerprint'] in visible: continue
        visible.add(r['fingerprint'])
        result.append({k:r[k] for k in ('id','source','acronym','designation','title','link','event_at','event_kind','event_basis','detected_at')})
    result.sort(key=lambda r:(r['event_at'],r['detected_at'],r['id']),reverse=True)
    return {'version':VERSION,'generated_at':stamp,'baseline':not initialized,'catalogue_rows':len(rows),
            'entries':result},dict(changed)

def main():
    p=argparse.ArgumentParser()
    p.add_argument('--db',type=Path,default=Path('public.sqlite3'))
    p.add_argument('--history',type=Path,default=Path('catalogue-history.sqlite3'))
    p.add_argument('--output',type=Path,default=Path('recent-catalogue.json'))
    args=p.parse_args()
    now=dt.datetime.now(UTC)
    rows=load_catalogue(args.db,now)
    # Work against a temporary database, leaving the existing state untouched on any failure.
    args.history.parent.mkdir(parents=True,exist_ok=True)
    temp=args.history.with_name(args.history.name+'.tmp')
    outtmp=args.output.with_name(args.output.name+'.tmp')
    temp.unlink(missing_ok=True);outtmp.unlink(missing_ok=True)
    try:
        with closing(sqlite3.connect(temp)) as db:
            if args.history.exists():
                with closing(sqlite3.connect(args.history.resolve().as_uri()+'?mode=ro',uri=True)) as old:
                    if old.execute('PRAGMA quick_check').fetchall()!=[('ok',)]: raise ValueError('History SQLite integrity failed')
                    old.backup(db)
            db.executescript(SCHEMA)
            with db: payload,counts=compare(db,rows,now)
            if [tuple(r) for r in db.execute('PRAGMA quick_check')]!=[('ok',)]: raise ValueError('History integrity failed')
        outtmp.write_text(json.dumps(payload,ensure_ascii=False,separators=(',',':'))+'\n',encoding='utf-8')
        if temp.stat().st_size>=95_000_000: raise ValueError('History nearing GitHub file size limit; migrate before proceeding')
        temp.replace(args.history);outtmp.replace(args.output)
        print(json.dumps({'baseline':payload['baseline'],'catalogue_rows':len(rows),'last_7_days':len(payload['entries']),
                          'last_24_hours':sum(as_time(r['event_at'])>=now-dt.timedelta(days=1) for r in payload['entries']),
                          'recorded_events':counts},indent=2))
    finally:
        temp.unlink(missing_ok=True);outtmp.unlink(missing_ok=True)

if __name__=='__main__': main()

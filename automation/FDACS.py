"""FDA recognized consensus standards -> existing FDACS SQLite section."""
from __future__ import annotations
import argparse, gzip, json, re, sqlite3, time, unicodedata, urllib.request
from collections import Counter
from contextlib import closing
from datetime import datetime, timezone
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urlencode, urljoin, urlsplit, parse_qs

URL = 'https://www.accessdata.fda.gov/scripts/cdrh/cfdocs/cfStandards/results.cfm'
SOURCE = 'FDA_Consensus_Standards.csv'
DB, INDEX = 'public.sqlite3', 'search-index.json.gz'
COLS = 'acronym,designation,title,abstract,link,source'
MINIMUM = 1000
PAGE = 100
RECOGNITION = re.compile(r'\d{1,2}-\d{1,5}')
RANGE = re.compile(r'([\d,]+)\s+to\s+([\d,]+)\s+of\s+([\d,]+)\s+Results',re.I)


def tidy(s): return ' '.join(str(s or '').split())
def norm(s): return re.sub(r'\s+', '', unicodedata.normalize('NFKC',s).casefold())
def result_url(start):
    return URL+'?'+urlencode(dict(ascapilotyn='off',category='',effectivedatefrom='',effectivedateto='',organization='',pagenum=PAGE,productcode='',recognitionnumber='',referencenumber='',regulationnumber='',sortcolumn='',start_search=start,supportingdocsyn='off',title=''))


def fetch(url):
    for attempt in range(3):
        try:
            req=urllib.request.Request(url,headers={'User-Agent':'StandardsSelector/1.0 (public FDA catalogue metadata)','Accept':'text/html','Cache-Control':'no-cache'})
            with urllib.request.urlopen(req,timeout=60) as r:
                if urlsplit(r.url).hostname!='www.accessdata.fda.gov': raise ValueError('Unexpected FDA redirect')
                data=r.read(10_000_001)
                if len(data)>10_000_000: raise ValueError('Unexpectedly large FDA page')
                return data.decode(r.headers.get_content_charset() or 'utf-8',errors='replace')
        except (OSError,TimeoutError):
            if attempt==2: raise
            time.sleep(2**attempt)


class Tables(HTMLParser):
    """Read HTML tables with cell spans and link metadata, no browser needed."""
    def __init__(self, html):
        super().__init__(convert_charrefs=True)
        self.stack=[]; self.tables=[]; self.text=[]
        self.feed(html); self.close()
    def handle_starttag(self,tag,attrs):
        attrs=dict(attrs)
        if tag=='table': self.stack.append({'rows':[],'row':None,'cell':None}); return
        if not self.stack: return
        f=self.stack[-1]
        if tag=='tr':
            f['row']=[]; f['rows'].append(f['row']); f['cell']=None
        elif tag in ('th','td') and f['row'] is not None:
            f['cell']={'text':[],'links':[],'rowspan':int(attrs.get('rowspan') or 1),'colspan':int(attrs.get('colspan') or 1)}
            f['row'].append(f['cell'])
        elif tag=='a' and f['cell'] is not None and attrs.get('href'):
            f['cell']['links'].append(attrs['href'])
    def handle_endtag(self,tag):
        if not self.stack: return
        if tag=='table': self.tables.append(self.stack.pop()['rows']); return
        if tag in ('td','th','tr'): self.stack[-1]['cell']=None
        if tag=='tr': self.stack[-1]['row']=None
    def handle_data(self,data):
        if not data.strip(): return
        self.text.append(data)
        for f in self.stack:
            if f['cell'] is not None: f['cell']['text'].append(data)


def celltext(cell): return tidy(' '.join(cell['text'])) if cell else ''


def grid(rows):
    pending={}
    for cells in rows:
        row={}; spans={}
        for i,(cell,left) in pending.items():
            row[i]=cell
            if left>1: spans[i]=(cell,left-1)
        col=0
        for cell in cells:
            while col in row: col+=1
            width,height=cell['colspan'],cell['rowspan']
            if not 1<=width<=100 or not 1<=height<=100: raise ValueError('Unexpected FDA table span')
            for j in range(width):
                if col+j in row: raise ValueError('Overlapping FDA cells')
                row[col+j]=cell
                if height>1: spans[col+j]=(cell,height-1)
            col+=width
        pending=spans
        if row: yield [row.get(i) for i in range(max(row)+1)]


def parse_page(html):
    doc=Tables(html)
    totals={tuple(int(v.replace(',','')) for v in m.groups()) for m in RANGE.finditer(tidy(' '.join(doc.text)))}
    if len(totals)!=1: raise ValueError('FDA result count missing or ambiguous')
    bounds=totals.pop()
    candidates=[]
    for table in doc.tables:
        rows=list(grid(table))
        for i,row in enumerate(rows):
            if len(row)==7 and all(fragment in celltext(c).casefold() for fragment,c in zip(('date of','specialty task','recognition number','extent of','standards developing','standard designation','standard title'),row)):
                candidates.append(rows[i+1:]); break
    if len(candidates)!=1: raise ValueError(f'Expected one FDA results table, found {len(candidates)}')
    entries={}; identifiers=set(); alias_rows=0; prior=None
    for row in candidates[0]:
        texts=[celltext(c) for c in row]
        if len(row)!=7:
            if any('detail.cfm' in link.casefold() for c in row if c for link in c['links']): raise ValueError('Unexpected FDA data row layout')
            continue
        date,group,recognition,extent,sdo,designation,title=texts
        links=[urljoin(URL,link) for link in (row[-1]['links'] if row[-1] else []) if 'detail.cfm' in link.casefold()]
        if not links:
            if any(texts) and RECOGNITION.fullmatch(recognition): raise ValueError('FDA record missing detail link')
            continue
        if not recognition.strip('^ ') and prior:
            date,group,recognition,extent=prior
        if not RECOGNITION.fullmatch(recognition) or extent.casefold() not in ('complete','partial') or not all((date,group,sdo,designation,title)):
            raise ValueError('Incomplete/unrecognized FDA entry: '+str(texts))
        datetime.strptime(date,'%m/%d/%Y')
        prior=(date,group,recognition,extent)
        detail_ids=set()
        for link in links:
            p=urlsplit(link)
            v=parse_qs(p.query).get('standard__identification_no',[])
            if p.hostname!='www.accessdata.fda.gov' or len(v)!=1 or not v[0].isdigit(): raise ValueError('Invalid FDA detail link')
            detail_ids.add(v[0])
        if len(detail_ids)!=1: raise ValueError('Ambiguous FDA detail entry')
        if recognition in identifiers: alias_rows+=1
        identifiers.add(recognition)
        reference=tidy(sdo+' '+designation)
        link=URL+'?'+urlencode({'recognitionnumber':recognition})
        abstract=f'FDA recognition: {recognition}\nExtent: {extent}\nSpecialty task group: {group}\nDate of entry: {date}\nFDA recognition information: https://www.accessdata.fda.gov/scripts/cdrh/cfdocs/cfStandards/detail.cfm?standard__identification_no={detail_ids.pop()}'
        record=('FDACS',reference,title,abstract,link,SOURCE)
        k=(recognition,norm(reference))
        if k in entries and entries[k]!=record: raise ValueError('Conflicting FDA recognition alias')
        entries[k]=record
    if not entries: raise ValueError('No recognized FDA entries found')
    return bounds,entries,identifiers,alias_rows


def extract():
    start=1; total=None; data={}; ids=set(); pages=aliases=0
    while total is None or start<=total:
        bounds,entries,identifiers,alias_rows=parse_page(fetch(result_url(start)))
        first,last,count=bounds
        if total is None: total=count
        if total<MINIMUM or total>10000 or count!=total or first!=start or last!=min(start+PAGE-1,total):
            raise ValueError(f'Unexpected or changing FDA result range: {bounds}')
        if len(identifiers)!=last-first+1 or ids.intersection(identifiers) or data.keys() & entries.keys():
            raise ValueError(f'Incomplete/overlapping FDA page starting at {start}: {len(identifiers)} unique recognition numbers')
        data.update(entries);ids.update(identifiers);pages+=1;aliases+=alias_rows
        print(f'FDA consensus standards: {len(ids)}/{total} recognition numbers; {len(data)} designation rows',flush=True)
        start=last+1
        if start<=total: time.sleep(.5)
    if len(ids)!=total: raise ValueError('FDA catalogue count mismatch')
    return data,dict(fda_reported_recognitions=total,recognitions=len(ids),designation_rows=len(data),alias_rows=aliases,pages=pages,complete_rows=sum('Extent: Complete' in r[3] for r in data.values()),partial_rows=sum('Extent: Partial' in r[3] for r in data.values()))


def rowkey(r):
    numbers=parse_qs(urlsplit(r[4]).query).get('recognitionnumber',[])
    number=tidy(numbers[0]) if numbers else ''
    return number,norm(r[1])


def ro(p): return sqlite3.connect(p.resolve().as_uri()+'?mode=ro',uri=True)
def payload(db):
    stamp=db.execute("SELECT value FROM metadata WHERE key='exported_utc'").fetchone()[0]
    return {'format':1,'exported':stamp,'rows':[list(r) for r in db.execute("SELECT id,acronym,designation,title,'',link,source FROM standards ORDER BY id")]}


def verify(out):
    if any((out/name).stat().st_size>=95_000_000 for name in (DB,INDEX)): raise ValueError('File approaches GitHub limit')
    with closing(ro(out/DB)) as db:
        if db.execute('PRAGMA integrity_check').fetchall()!=[('ok',)]: raise ValueError('SQLite integrity failed')
        expected=payload(db)
    with gzip.open(out/INDEX,'rt',encoding='utf-8') as f:
        if json.load(f)!=expected: raise ValueError('Fast-load index mismatch')


def prepare(dbpath,out,records,stats,minimum=MINIMUM):
    if len(records)<minimum or any(k!=rowkey(r) or r[5]!=SOURCE for k,r in records.items()): raise ValueError('Invalid FDA catalogue')
    if out.exists(): raise ValueError('Choose a new output directory')
    out.mkdir(parents=True)
    report=dict(stats,new=0,updated=0,removed=0,unchanged=0); changes=[]
    with closing(ro(dbpath)) as src,closing(sqlite3.connect(out/DB)) as db:
        if src.execute('PRAGMA integrity_check').fetchall()!=[('ok',)]: raise ValueError('Input SQLite integrity failed')
        src.backup(db)
        old=db.execute(f'SELECT id,{COLS} FROM standards WHERE source=? ORDER BY id',(SOURCE,)).fetchall()
        other=db.execute('SELECT * FROM standards WHERE source<>? ORDER BY id',(SOURCE,)).fetchall()
        if not old or len(records)<len(old)*.75: raise ValueError('FDA source absent or dropped more than 25%; no update')
        lookup={}
        for r in old: lookup.setdefault(rowkey(r[1:]),r)
        matched=set()
        for k,r in sorted(records.items()):
            prior=lookup.get(k)
            if prior is None:
                db.execute(f'INSERT INTO standards({COLS}) VALUES(?,?,?,?,?,?)',r);report['new']+=1;changes.append({'change':'new','row':r})
            else:
                matched.add(prior[0])
                if tuple(prior[1:])!=r:
                    db.execute('UPDATE standards SET acronym=?,designation=?,title=?,abstract=?,link=? WHERE id=? AND source=?',(*r[:5],prior[0],SOURCE));report['updated']+=1;changes.append({'change':'updated','before':prior[1:],'after':r})
                else: report['unchanged']+=1
        for r in old:
            if r[0] not in matched:
                db.execute('DELETE FROM standards WHERE id=? AND source=?',(r[0],SOURCE));report['removed']+=1;changes.append({'change':'not_in_current_FDA_list','row':r[1:]})
        if db.execute('SELECT * FROM standards WHERE source<>? ORDER BY id',(SOURCE,)).fetchall()!=other: raise ValueError('Other records changed')
        active=db.execute(f'SELECT {COLS} FROM standards WHERE source=?',(SOURCE,)).fetchall()
        if len(active)!=len(records) or {rowkey(r):tuple(r) for r in active}!=records: raise ValueError('FDACS rows mismatch')
        report.update(total_before=len(old)+len(other),total_after=len(active)+len(other))
        if report['total_after']!=report['total_before']+report['new']-report['removed']: raise ValueError('Total reconciliation failed')
        if report['new']+report['updated']+report['removed']:
            db.execute("INSERT OR REPLACE INTO metadata VALUES('exported_utc',?)",(datetime.now(timezone.utc).isoformat(),))
        db.commit();data=payload(db)
    (out/INDEX).write_bytes(gzip.compress(json.dumps(data,ensure_ascii=False,separators=(',',':')).encode(),mtime=0));verify(out)
    (out/'update-report.json').write_text(json.dumps(report,indent=2),encoding='utf-8')
    (out/'FDACS-changes.json').write_text(json.dumps(changes,ensure_ascii=False,indent=2),encoding='utf-8')
    return report


def main():
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('--db',type=Path,default=Path(DB));p.add_argument('--output',type=Path,required=True);p.add_argument('--verify-only',action='store_true');a=p.parse_args()
    if a.verify_only: verify(a.output);return
    records,stats=extract();print(json.dumps(prepare(a.db,a.output,records,stats),indent=2))


if __name__=='__main__': main()

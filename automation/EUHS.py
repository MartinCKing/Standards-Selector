"""EU MDR and IVDR harmonised standards from Commission summary workbooks."""
from __future__ import annotations
import argparse, gzip, io, json, re, sqlite3, time, unicodedata, urllib.request
from collections import Counter
from contextlib import closing
from datetime import date, datetime, timezone
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urljoin, urlsplit
from zoneinfo import ZoneInfo

BASE='https://single-market-economy.ec.europa.eu/single-market/goods/european-standards/harmonised-standards/'
CONFIG={'MDR':('2017/745',BASE+'medical-devices_en',40,'2021/1182'),
        'IVDR':('2017/746',BASE+'iv-diagnostic-medical-devices_en',10,'2021/1195')}
SOURCE='Standards_EUHS.csv'  # New SQLite source label, not a file dependency.
DB,INDEX='public.sqlite3','search-index.json.gz'
COLS='acronym,designation,title,abstract,link,source'
MONTHS='January February March April May June July August September October November December'.split()
AMEND=re.compile(r'Amendment\s+of\s+(\d{1,2})\s+('+'|'.join(MONTHS)+r')\s+(\d{4})',re.I)
REF=re.compile(r'^(?:EN(?:\s+(?:ISO/IEC|ISO|IEC))?|CEN(?:/TS|/TR)|CLC(?:/TS|/TR))\s+\d[\w .:+/()\-–]*:\d{4}(?:[\w .:+/()\-–]*)$',re.I)


def tidy(s): return ' '.join(str(s if s is not None else '').split())
def norm(s): return re.sub(r'\s+','',unicodedata.normalize('NFKC',s).casefold())
def heading(s): return re.sub(r'[^a-z0-9]','',tidy(s).casefold())


def eu_url(url):
    p=urlsplit(url); host=p.hostname or ''
    if p.scheme!='https' or not (host=='europa.eu' or host.endswith('.europa.eu')): raise ValueError('Unexpected EU source URL: '+url)
    return url


def fetch(url,limit):
    for attempt in range(3):
        try:
            req=urllib.request.Request(eu_url(url),headers={'User-Agent':'StandardsSelector/1.0 (public EU standards metadata)','Cache-Control':'no-cache','Accept':'*/*'})
            with urllib.request.urlopen(req,timeout=90) as r:
                eu_url(r.geturl()); data=r.read(limit+1)
                if len(data)>limit: raise ValueError('EU source exceeded size safety limit')
                return data
        except (OSError,TimeoutError):
            if attempt==2: raise
            time.sleep(2**attempt)


class Links(HTMLParser):
    def __init__(self,html):
        super().__init__(convert_charrefs=True);self.links=[];self.a=None;self.feed(html);self.close()
    def handle_starttag(self,tag,attrs):
        if tag=='a': self.a=[dict(attrs).get('href',''),[]]
    def handle_data(self,data):
        if self.a is not None: self.a[1].append(data)
    def handle_endtag(self,tag):
        if tag=='a' and self.a is not None: self.links.append((self.a[0],tidy(' '.join(self.a[1]))));self.a=None


def discover(html,page):
    links=Links(html).links
    sheets={eu_url(urljoin(page,u)) for u,t in links if u and re.search(r'summary\s+list\s+as\s+xlsx?\s+file',t,re.I)}
    dates=[]
    for _,t in links:
        m=AMEND.search(t)
        if m: dates.append(date(int(m[3]),MONTHS.index(m[2].title())+1,int(m[1])))
    if len(sheets)!=1 or not dates: raise ValueError('Expected one Commission XLSX list and amendment dates: '+page)
    return sheets.pop(),max(dates)


def asdate(v,required=False):
    if isinstance(v,datetime): return v.date()
    if isinstance(v,date): return v
    s=tidy(v)
    if not s and not required: return None
    for form in ('%d.%m.%Y','%d/%m/%Y','%Y-%m-%d','%d %B %Y','%d %b %Y'):
        try: return datetime.strptime(s,form).date()
        except ValueError: pass
    raise ValueError('Unrecognized legal date: '+repr(v))


def split_reference(v):
    lines=[tidy(x) for x in str(v or '').splitlines() if tidy(x)]
    if not lines or not REF.fullmatch(lines[0]): raise ValueError('Unrecognized standard reference/title cell: '+repr(v))
    refs=[];titles=[]
    for line in lines:
        if REF.fullmatch(line): refs.append(line)
        else: titles.append(line)
    if not titles: raise ValueError('Standard title missing: '+repr(v))
    # Retain all cited amendments and corrigenda as a single legal bundle.
    return ' + '.join(dict.fromkeys(refs)), ' '.join(titles)


def decision_url(ref):
    m=re.search(r'\b(20\d{2})\s*/\s*(\d+)\b',tidy(ref))
    if not m: raise ValueError('Unrecognized publication decision: '+repr(ref))
    return f'https://eur-lex.europa.eu/eli/dec_impl/{m[1]}/{m[2]}/oj'


def parse_workbook(data,regime,latest,today):
    from openpyxl import load_workbook
    config=CONFIG[regime];leg,page,minimum,base_decision=config
    if not data.startswith(b'PK'): raise ValueError('Commission download is not an XLSX workbook')
    wb=load_workbook(io.BytesIO(data),read_only=True,data_only=True)
    candidates=[]; generated=[]
    required={'legislation','eso','startoflegaleffect','publicationojreference','publicationdecisionreference','publicationojdate','endoflegaleffect','withdrawalojreference','withdrawaldecisionreference','withdrawalojdate'}
    try:
        for ws in wb.worksheets:
            for i,row in enumerate(ws.iter_rows(values_only=True),1):
                if i>40: break
                for cell in row:
                    m=re.search(r'Generated\s+on\s+(.+)',tidy(cell),re.I)
                    if m: generated.append(asdate(m[1],True))
                headers={heading(v):j for j,v in enumerate(row) if v is not None}
                title=next((k for k in headers if k.startswith('referenceandtitle')),None)
                if required.issubset(headers) and title:
                    headers['referenceandtitle']=headers[title];candidates.append((ws,i,headers));break
        if len(candidates)!=1: raise ValueError(f'{regime}: expected one recognized summary worksheet, found {len(candidates)}')
        ws,start,h=candidates[0]; records={}; stats=Counter(); max_oj=None
        def get(row,k): return row[h[k]] if k in h and h[k]<len(row) else None
        for row in ws.iter_rows(min_row=start+1,values_only=True):
            legal=tidy(get(row,'legislation'));raw=get(row,'referenceandtitle')
            if not legal and not tidy(raw): continue
            if leg not in legal or not tidy(raw): raise ValueError(f'{regime}: unexpected or incomplete legislation row: {legal!r}')
            reference,title=split_reference(raw)
            eso=tidy(get(row,'eso')); pub=tidy(get(row,'publicationdecisionreference')); oj=tidy(get(row,'publicationojreference'))
            if not eso or not pub or not oj: raise ValueError(f'{regime}: incomplete citation metadata: {reference}')
            begins=asdate(get(row,'startoflegaleffect'),True); ends=asdate(get(row,'endoflegaleffect'))
            pubdate=asdate(get(row,'publicationojdate'),True); withdrawaldate=asdate(get(row,'withdrawalojdate'))
            if ends and ends<begins: raise ValueError('End precedes start: '+reference)
            if ends and not (tidy(get(row,'withdrawaldecisionreference')) and withdrawaldate): raise ValueError('Missing withdrawal citation: '+reference)
            max_oj=max(d for d in (max_oj,pubdate,withdrawaldate) if d is not None)
            stats['source_rows']+=1
            if begins>today: stats['not_yet_effective']+=1;continue
            if ends and ends<=today: stats['expired']+=1;continue
            status='Current — scheduled withdrawal' if ends else 'Current'
            info=[f'EU {regime} — Regulation (EU) {leg}',f'Status: {status}',f'ESO: {eso}',f'Start of legal effect: {begins.isoformat()}',f'Publication: {oj}; Decision (EU) {pub}; OJ date {pubdate.isoformat()}']
            if ends:
                info.extend((f'End of legal effect: {ends.isoformat()}',f'Withdrawal decision: {tidy(get(row,"withdrawaldecisionreference"))}; {tidy(get(row,"withdrawalojreference"))}; OJ date {withdrawaldate.isoformat()}'))
                stats['scheduled_withdrawal']+=1
            provision=tidy(get(row,'provision'))
            if provision: info.append('Provision / restriction: '+provision)
            info.extend(('Commission summary: '+page,'Consult the official decision and any restrictions; summary is informational.'))
            item=(regime,reference,title,'\n'.join(info),decision_url(pub),SOURCE)
            k=(regime,norm(reference))
            if k in records:
                if records[k]!=item: raise ValueError('Conflicting active citation bundle: '+reference)
                stats['duplicates']+=1
            records[k]=item
        if len(records)<minimum: raise ValueError(f'{regime}: only {len(records)} active records, expected at least {minimum}')
        stamp=max(generated) if generated else max_oj
        if not stamp or stamp<latest or stamp>today or not max_oj or max_oj<latest:
            raise ValueError(f'{regime}: summary may be stale, generated={stamp}, latest listed amendment={latest}, newest OJ date={max_oj}')
        stats['active']=len(records)
        return records,dict(stats,source_date=stamp.isoformat(),latest_amendment=latest.isoformat())
    finally: wb.close()


def extract(today):
    records={};report={}
    for regime,(_,page,_,_) in CONFIG.items():
        url,latest=discover(fetch(page,4_000_000).decode('utf-8-sig'),page)
        print(f'{regime}: downloading Commission summary, latest amendment {latest}',flush=True)
        data=fetch(url,15_000_000)
        result,stats=parse_workbook(data,regime,latest,today)
        records.update(result);report[regime]=stats
        print(f'{regime}: {stats}',flush=True)
    return records,report


def ro(p): return sqlite3.connect(p.resolve().as_uri()+'?mode=ro',uri=True)
def rowkey(r): return r[0],norm(r[1])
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


def prepare(dbpath,out,records,stats):
    counts=Counter(r[0] for r in records.values())
    if set(counts)!=set(CONFIG) or any(counts[k]<CONFIG[k][2] for k in CONFIG) or any(k!=rowkey(r) or r[5]!=SOURCE for k,r in records.items()): raise ValueError('Invalid EU harmonised catalogue')
    if out.exists(): raise ValueError('Choose a new output directory')
    out.mkdir(parents=True);report=dict(stats,new=0,updated=0,removed=0,unchanged=0);changes=[]
    with closing(ro(dbpath)) as src,closing(sqlite3.connect(out/DB)) as db:
        if src.execute('PRAGMA integrity_check').fetchall()!=[('ok',)]: raise ValueError('Input SQLite integrity failed')
        src.backup(db)
        old=db.execute(f'SELECT id,{COLS} FROM standards WHERE source=? ORDER BY id',(SOURCE,)).fetchall()
        other=db.execute('SELECT * FROM standards WHERE source<>? ORDER BY id',(SOURCE,)).fetchall()
        previous_counts=Counter(r[1] for r in old)
        if any(counts[k]<previous_counts[k]*.75 for k in CONFIG): raise ValueError('EU source shrank by over 25%; review manually')
        for k in CONFIG:
            prev=db.execute('SELECT value FROM metadata WHERE key=?',('euhs_'+k+'_date',)).fetchone()
            if prev and date.fromisoformat(prev[0])>date.fromisoformat(stats[k]['source_date']): raise ValueError('Candidate is older than published EU source')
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
                db.execute('DELETE FROM standards WHERE id=? AND source=?',(r[0],SOURCE));report['removed']+=1;changes.append({'change':'not_in_current_EU_list','row':r[1:]})
        if db.execute('SELECT * FROM standards WHERE source<>? ORDER BY id',(SOURCE,)).fetchall()!=other: raise ValueError('Non-EUHS records changed')
        active=db.execute(f'SELECT {COLS} FROM standards WHERE source=?',(SOURCE,)).fetchall()
        if len(active)!=len(records) or {rowkey(r):tuple(r) for r in active}!=records: raise ValueError('EUHS rows mismatch')
        report.update(total_before=len(old)+len(other),total_after=len(active)+len(other))
        if report['total_after']!=report['total_before']+report['new']-report['removed']: raise ValueError('Total reconciliation failed')
        if report['new']+report['updated']+report['removed']:
            db.execute("INSERT OR REPLACE INTO metadata VALUES('exported_utc',?)",(datetime.now(timezone.utc).isoformat(),))
            for k in CONFIG: db.execute('INSERT OR REPLACE INTO metadata VALUES(?,?)',('euhs_'+k+'_date',stats[k]['source_date']))
        db.commit();data=payload(db)
    (out/INDEX).write_bytes(gzip.compress(json.dumps(data,ensure_ascii=False,separators=(',',':')).encode(),mtime=0));verify(out)
    (out/'update-report.json').write_text(json.dumps(report,indent=2),encoding='utf-8')
    (out/'EUHS-changes.json').write_text(json.dumps(changes,ensure_ascii=False,indent=2),encoding='utf-8')
    return report


def main():
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('--db',type=Path,default=Path(DB));p.add_argument('--output',type=Path,required=True);p.add_argument('--verify-only',action='store_true');a=p.parse_args()
    if a.verify_only: verify(a.output);return
    records,stats=extract(datetime.now(ZoneInfo('Europe/Brussels')).date())
    print(json.dumps(prepare(a.db,a.output,records,stats),indent=2))


if __name__=='__main__':main()

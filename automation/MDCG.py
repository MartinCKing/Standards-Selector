"""Synchronize the Commission's current MDCG guidance and linked PMSV forms."""
from __future__ import annotations
import argparse, gzip, json, re, sqlite3, time, unicodedata, urllib.request
from collections import Counter, defaultdict
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import parse_qs, urljoin, urlsplit, urlunsplit
from bs4 import BeautifulSoup

URL='https://health.ec.europa.eu/medical-devices-sector/new-regulations/guidance-mdcg-endorsed-documents-and-other-guidance_en'
PMSV='https://health.ec.europa.eu/medical-devices-sector/new-regulations/guidance-mdcg-endorsed-documents-and-other-guidance/pmsv-reporting-forms_en'
SOURCE='Guidance_MDCG.csv'
MONTH=r'January|February|March|April|May|June|July|August|September|October|November|December'
DATE=re.compile(rf'\b({MONTH})\s*(20\d{{2}})\b',re.I)
REF=re.compile(r'\bMDCG\s*20\d{2}\s*-\s*\d+(?:\s*[-/]\s*\d+)*',re.I)
TRANSLATIONS={'arabic','chinese','japanese','russian','french','german','spanish','italian','polish','portuguese','all eu languages','other languages','translations'}
REQUIRED={'annex xvi products','borderline and classification','class i devices','clinical investigation and evaluation, performance studies and evaluation','covid-19','custom-made devices','eudamed','european medical device nomenclature (emdn)','implant cards','in-house devices','authorised representatives, importers, distributors','article 10a – interruption or discontinuation of supply','in vitro diagnostic medical devices (ivd)','new technologies','notified bodies','person responsible for regulatory compliance (prrc)','post-market surveillance and vigilance (pmsv)','standards','unique device identifier (udi)','other topics','other guidance documents'}


def clean(s):return ' '.join(str(s or '').split())

def text(node):return clean(node.get_text(' ',strip=True)) if node else ''

def dash(s):return unicodedata.normalize('NFKC',s).replace('–','-').replace('—','-').replace('−','-')

def normalize(s):return re.sub(r'[^a-z0-9]+','',dash(clean(s)).casefold())


def canonical(raw,base=URL):
    p=urlsplit(urljoin(base,raw)); host=(p.hostname or '').lower()
    if host=='view.officeapps.live.com':
        src=parse_qs(p.query).get('src',[])
        if len(src)==1:return canonical(src[0],base)
    if p.scheme not in ('https','http') or not host:raise ValueError(f'Not a document URL: {raw}')
    if host=='health.ec.europa.eu' and re.fullmatch(r'/document/download/[a-f0-9-]+(?:_[a-z]+)?/?',p.path,re.I):
        # Commission document UUID is stable; filename and viewer parameters are presentation only.
        return urlunsplit(('https',host,p.path.rstrip('/'),'',''))
    return urlunsplit((p.scheme,host,p.path,p.query,p.fragment))


def fetch(url):
    for i in range(3):
        try:
            req=urllib.request.Request(url,headers={'User-Agent':'Mozilla/5.0 StandardsSelector public guidance catalogue updater','Accept':'text/html','Cache-Control':'no-cache','Accept-Language':'en'})
            with urllib.request.urlopen(req,timeout=60) as r:
                if urlsplit(r.url).hostname!='health.ec.europa.eu':raise ValueError('Unexpected Commission redirect: '+r.url)
                return r.read()
        except (OSError,TimeoutError):
            if i==2:raise
            time.sleep(2**i)


def grid(table):
    """Expand HTML colspan/rowspan, retaining original cells for anchor ownership."""
    pending={}
    for tr in table.find_all('tr'):
        if tr.find_parent('table')!=table:continue
        row={}; spans={}
        for i,(cell,left) in pending.items():
            row[i]=cell
            if left>1:spans[i]=(cell,left-1)
        col=0
        for cell in tr.find_all(['th','td'],recursive=False):
            while col in row:col+=1
            width=max(1,int(cell.get('colspan',1))); height=max(1,int(cell.get('rowspan',1)))
            for j in range(width):
                if col+j in row:raise ValueError('Overlapping table cells')
                row[col+j]=cell
                if height>1:spans[col+j]=(cell,height-1)
            col+=width
        pending=spans
        if row:yield [row.get(i) for i in range(max(row)+1)]


def blocks(cell):
    if cell is None:return []
    # Keep separate paragraphs or explicit line breaks when they genuinely map to multiple documents.
    clone=BeautifulSoup(str(cell),'html.parser')
    for node in clone.find_all('br'):node.replace_with(' ||| ')
    for node in clone.find_all(['p','li']):node.append(' ||| ')
    return [clean(x) for x in clone.get_text(' ',strip=True).split('|||') if clean(x)]


def format_ref(value):
    value=clean(dash(value));value=re.sub(r'\bMDCG\s*(20\d{2})\s*-\s*(\d+)',r'MDCG \1-\2',value,flags=re.I)
    value=re.sub(r'\s*-?\s+rev\.?\s*(\d+)',r' rev.\1',value,flags=re.I)
    return value


def family(ref):
    if not REF.search(dash(ref)):return ''
    r=format_ref(ref).casefold();r=re.sub(r'\brev\.?\s*\d+\b|\bv(?:ersion)?\.?\s*\d+\b','',r)
    return normalize(r)


def dates(cell):return [f'{m[0].title()} {m[1]}' for m in DATE.findall(text(cell))]


def entry(ref,title,section,published,link):
    r=format_ref(ref) or 'Guidance';t=clean(title) or r
    a='MDCG' if REF.search(r) else 'EU'
    meta='Current Commission guidance | Category: '+section
    if published:meta+=' | Publication: '+published
    return (a,r,t,meta,link,SOURCE)


def parse_row(row,section):
    if len(row)<3:raise ValueError(f'Unexpected table row width in {section}')
    ref_cell,title_cell,date_cell=row[:3];ref_text,text_title=text(ref_cell),text(title_cell)
    ds=dates(date_cell); rb=blocks(ref_cell);tb=blocks(title_cell)
    distinct=[]; seen=set()
    for cell in (ref_cell,title_cell):
        if not cell:continue
        for a in cell.find_all('a',href=True):
            label=text(a)
            if label.casefold() in TRANSLATIONS:continue
            try:link=canonical(a['href'])
            except ValueError:continue
            if link in seen:continue
            if a['href'].startswith(('#','mailto:','javascript:')):continue
            if 'obsolete-guidance' in link or 'ongoing-development' in link:continue
            seen.add(link);distinct.append((a,label,link,cell is ref_cell))
    if not distinct:
        if REF.search(dash(ref_text)) or ds:raise ValueError(f'Document row with no eligible link: {section}: {ref_text}')
        return []
    result=[]; n=len(distinct)
    for i,(a,label,link,in_ref) in enumerate(distinct):
        # Main reference may have revision text outside its anchor (e.g. MDCG 2025-7 Rev 1).
        if in_ref and REF.search(dash(label)):
            reference=label
            if n==1 and REF.search(dash(ref_text)):reference=ref_text
            elif len(rb)==n and i<len(rb) and normalize(rb[i]).startswith(normalize(label)):reference=rb[i]
        elif i==0 and ref_cell is not title_cell and ref_text and (not in_ref or n==1):reference=ref_text
        elif i==0 and in_ref:reference=label or ref_text
        elif REF.search(dash(ref_text)):reference=(format_ref(ref_text.split(' - Word version')[0]) if n==1 else format_ref(distinct[0][1]))+' – '+label
        else:reference=label or ref_text
        if i==0 and text_title and title_cell is not ref_cell:
            title=tb[0] if len(tb)>1 and n>1 else text_title
        elif i<len(tb) and len(tb)==n and title_cell is not ref_cell:title=tb[i]
        elif i>0 and re.search(r'\b(?:annex|appendix|template|form|word version|background note)\b',label,re.I):title=label+' — '+(tb[0] if tb else ref_text)
        else:title=label or text_title or ref_text
        published=ds[i] if len(ds)==n else ds[0] if ds else ''
        result.append(entry(reference,title,section,published,link))
    return result


def parse_guidance(html):
    soup=BeautifulSoup(html,'html.parser'); active=False; ended=False; sections=set();section=''; tables=0;rowcount=0; skipped=0; result={}
    for node in soup.find_all(['h2','h3','h4','table']):
        if node.find_parent('table'):continue
        if node.name!='table':
            heading=text(node); n=heading.casefold()
            if n=='current guidance':active=True;continue
            if active and (n=='latest updates' or n=='obsolete guidance' or n=='documents'):ended=True;break
            if active:section=heading
            continue
        if not active:continue
        rows=list(grid(node))
        if not rows:continue
        # Find the three-column guidance header, ignoring unrelated decorative tables.
        h=next((i for i,r in enumerate(rows) if len(r)>=3 and [text(x).casefold() for x in r[:3]]==['reference','title','publication']),None)
        if h is None:continue
        if not section:raise ValueError('Guidance table has no category heading')
        sections.add(section.casefold());tables+=1
        for row in rows[h+1:]:
            if all(not text(x) for x in row):continue
            extracted=parse_row(row,section)
            if not extracted:skipped+=1;continue
            rowcount+=1
            for r in extracted:result.setdefault(r[4],r)
    missing=[r for r in REQUIRED if normalize(r) not in {normalize(x) for x in sections}]
    if not active or not ended or tables<18 or missing or rowcount<100 or len(result)<120:
        raise ValueError(f'Incomplete Commission catalogue: {tables} tables, {rowcount} rows, {len(result)} documents; missing categories: {missing}; current/end boundaries: {active}/{ended}')
    if skipped>5:raise ValueError(f'Too many unlinked rows ({skipped}); review extraction')
    return result,dict(guidance_tables=tables,guidance_rows=rowcount,guidance_documents=len(result),unlinked_note_rows=skipped)


def parse_forms(html):
    soup=BeautifulSoup(html,'html.parser'); h1=soup.find('h1')
    if not h1 or 'pmsv reporting forms' not in text(h1).casefold():raise ValueError('PMSV reporting forms page not found')
    result={}; section=''; context=''; seen_sections=set(); ended=False
    for node in h1.find_all_next(['h2','h3','p','a']):
        if node.name in ('h2','h3'):
            title=text(node)
            if title.casefold() in ('latest updates','documents'):ended=True;break
            section=title;context='';seen_sections.add(title.casefold());continue
        if not section or not any(x in section.casefold() for x in ('mir','fsca','other forms')):continue
        if node.name=='p':
            if 'mandatory' in text(node).casefold():context=text(node)
            continue
        label=text(node);href=node.get('href','')
        if not label or 'request the password' in label.casefold() or not href or href.startswith('#'):continue
        try:link=canonical(href,PMSV)
        except ValueError:continue
        host=urlsplit(link).hostname or ''
        if not (host=='europa.eu' or host.endswith('.europa.eu')):continue
        meta='Current published Commission PMSV resource | '+section
        if context:meta+=' | '+context
        result.setdefault(link,('EU',section,label,meta,link,SOURCE))
    if not ended or len(result)<8 or not any('mir' in x for x in seen_sections) or not any('fsca' in x for x in seen_sections) or not any('other forms' in x for x in seen_sections):raise ValueError('PMSV reporting forms extraction incomplete')
    result[PMSV]=('EU','PMSV reporting forms','PMSV reporting forms','Official Commission reporting forms and effective dates',PMSV,SOURCE)
    return result


def extract():
    rows,report=parse_guidance(fetch(URL));forms=parse_forms(fetch(PMSV));report['forms_documents']=len(forms)
    for k,r in forms.items():rows.setdefault(k,r)
    report['extracted']=len(rows);print(json.dumps(report,indent=2),flush=True)
    return list(rows.values()),report


def verify_pair(out):
    with closing(sqlite3.connect((out/'public.sqlite3').resolve().as_uri()+'?mode=ro',uri=True)) as db:
        if db.execute('PRAGMA integrity_check').fetchall()!=[('ok',)]:raise ValueError('SQLite integrity check failed')
        rows=[list(r) for r in db.execute("SELECT id,acronym,designation,title,'',link,source FROM standards ORDER BY id")]
        stamp=db.execute("SELECT value FROM metadata WHERE key='exported_utc'").fetchone()[0]
    with gzip.open(out/'search-index.json.gz','rt',encoding='utf-8') as f:payload=json.load(f)
    if payload!={'format':1,'exported':stamp,'rows':rows}:raise ValueError('Fast-load index mismatch')
    return len(rows)


def prepare(dbpath,out,records,stats):
    out.mkdir(parents=True,exist_ok=True);dbfile=out/'public.sqlite3'
    if dbfile.exists() or dbfile.resolve()==dbpath.resolve():raise ValueError('Use a new output directory')
    incoming={r[4]:tuple(r) for r in records}
    if len(incoming)!=len(records) or len(incoming)<120 or any(r[5]!=SOURCE for r in records):raise ValueError('Invalid MDCG input')
    report=dict(stats,new=0,updated=0,revisions_replaced=0,unchanged=0,removed=0);changes=[]
    with closing(sqlite3.connect(dbpath.resolve().as_uri()+'?mode=ro',uri=True)) as src, closing(sqlite3.connect(dbfile)) as db:
        if src.execute('PRAGMA quick_check').fetchall()!=[('ok',)]:raise ValueError('Input database failed integrity check')
        src.backup(db)
        old=db.execute('SELECT id,acronym,designation,title,abstract,link,source FROM standards WHERE source=? ORDER BY id',(SOURCE,)).fetchall()
        if not old or len(incoming)<len(old)*.75:raise ValueError('MDCG source absent or current catalogue dropped more than 25%')
        previous=defaultdict(list)
        for r in old:previous[canonical(r[5])].append(r)
        other=db.execute('SELECT * FROM standards WHERE source<>? ORDER BY id',(SOURCE,)).fetchall();report['total_before']=len(old)+len(other);matched=set()
        families=Counter(family(r[1]) for r in incoming.values() if family(r[1]))
        for link,r in incoming.items():
            hits=previous.get(link,[]);prior=hits[0] if hits else None;revision=False;fam=family(r[1])
            if prior is None and fam and families[fam]==1:
                candidates=[v for url,group in previous.items() for v in group if url not in incoming and v[0] not in matched and family(v[2])==fam]
                if len(candidates)==1:prior=candidates[0];revision=True
            if prior is None:
                db.execute('INSERT INTO standards(acronym,designation,title,abstract,link,source) VALUES(?,?,?,?,?,?)',r);report['new']+=1;changes.append({'change':'new','after':r})
            else:
                if prior[0] in matched:raise ValueError('Ambiguous document update')
                matched.add(prior[0])
                if tuple(prior[1:])!=r:
                    db.execute('UPDATE standards SET acronym=?,designation=?,title=?,abstract=?,link=? WHERE id=? AND source=?',(*r[:5],prior[0],SOURCE));report['updated']+=1
                    if revision:report['revisions_replaced']+=1
                    changes.append({'change':'revised' if revision else 'updated','before':prior[1:],'after':r})
                else:report['unchanged']+=1
        for r in old:
            if r[0] not in matched:
                db.execute('DELETE FROM standards WHERE id=? AND source=?',(r[0],SOURCE));report['removed']+=1;changes.append({'change':'not_listed_in_current_catalogue','before':r[1:]})
        if db.execute('SELECT * FROM standards WHERE source<>? ORDER BY id',(SOURCE,)).fetchall()!=other:raise ValueError('Other agency records changed')
        active=db.execute('SELECT acronym,designation,title,abstract,link,source FROM standards WHERE source=?',(SOURCE,)).fetchall()
        if len(active)!=len(incoming) or {r[4]:tuple(r) for r in active}!=incoming:raise ValueError('MDCG records do not match current catalogue')
        report['total_after']=db.execute('SELECT count(*) FROM standards').fetchone()[0]
        if report['total_after']!=report['total_before']+report['new']-report['removed']:raise ValueError('Row count reconciliation failed')
        if report['new']+report['updated']+report['removed']:db.execute("INSERT OR REPLACE INTO metadata VALUES('exported_utc',?)",(datetime.now(timezone.utc).isoformat(),))
        stamp=db.execute("SELECT value FROM metadata WHERE key='exported_utc'").fetchone()[0];db.commit()
        index={'format':1,'exported':stamp,'rows':[list(r) for r in db.execute("SELECT id,acronym,designation,title,'',link,source FROM standards ORDER BY id")]}
    (out/'search-index.json.gz').write_bytes(gzip.compress(json.dumps(index,ensure_ascii=False,separators=(',',':')).encode(),mtime=0));verify_pair(out)
    (out/'update-report.json').write_text(json.dumps(report,indent=2),encoding='utf-8');(out/'MDCG-changes.json').write_text(json.dumps(changes,ensure_ascii=False,indent=2),encoding='utf-8')
    return report


def main():
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('--db',type=Path,default=Path('public.sqlite3'));p.add_argument('--output',type=Path,required=True);p.add_argument('--verify-only',action='store_true');a=p.parse_args()
    if a.verify_only:verify_pair(a.output);return
    if not a.db.is_file():raise FileNotFoundError(a.db)
    rows,stats=extract();print(json.dumps(prepare(a.db,a.output,rows,stats),indent=2))

if __name__=='__main__':main()

"""EDPB English official catalogue metadata only; conservative reconciliation."""
from pathlib import Path
from contextlib import closing
import argparse, datetime as dt, gzip, hashlib, json, re, sqlite3, time
from urllib.parse import urlsplit,urljoin
from urllib.request import Request,urlopen,HTTPRedirectHandler,build_opener
from urllib.error import HTTPError
from urllib.robotparser import RobotFileParser
from lxml import html
NAME='EDPB'
SOURCE='Guidance_edpb.csv'
CATALOGUE='https://www.edpb.europa.eu/documents_en'
AGENT='StandardsSelectorCatalogue/1.0 (+https://github.com/MartinCKing/Standards-Selector)'
FIELDS='id,acronym,designation,title,abstract,link,source'
MARKER='EDPB official catalogue.'
DATE=re.compile(r'\b\d{1,2}\s+(?:January|February|March|April|May|June|July|August|September|October|November|December)\s+\d{4}\b',re.I)
COUNT=re.compile(r'\b([\d,]+)\s+items?\b',re.I)
DOC_TYPES={
'opinion-of-the-board-art-64':'Opinion of the Board (Art. 64)',
'edpb-binding-decisions':'EDPB Binding Decisions',
'guidelines':'Guidelines','guideline':'Guidelines','recommendations':'Recommendations',
'statement':'Statement','statements':'Statement','other-guidance':'Other guidance',
'legislative-opinion':'Legislative opinion','opinions-on-general-matters':'Opinion',
'guidelines-at-a-glance':'Guidelines at a glance'}
def clean(s):return ' '.join((s or '').split())
def titlekey(s):return re.sub(r'[^\w]+',' ',clean(s).casefold()).strip()
def dump(path,data):path.write_text(json.dumps(data,ensure_ascii=False,indent=2),encoding='utf-8')
def doclink(base,href):
    p=urlsplit(urljoin(base,href))
    if p.scheme!='https' or p.hostname!='www.edpb.europa.eu' or not p.path.startswith('/documents/') or not p.path.endswith('_en') or len(p.path.strip('/').split('/'))<3:return None
    return 'https://www.edpb.europa.eu'+p.path
def designation(link):
    slug=urlsplit(link).path.split('/')[2]
    return DOC_TYPES.get(slug,slug.replace('-',' ').capitalize())
def page_links(tree,base):
    return {k for a in tree.xpath('.//a[@href]') if (k:=doclink(base,a.get('href')))}
def parse_page(source,base):
    tree=html.fromstring(source)
    counts={int(m.replace(',','')) for m in COUNT.findall(clean(' '.join(tree.itertext())))}
    if len(counts)!=1:raise ValueError('Missing or ambiguous EDPB catalogue count')
    total=counts.pop()
    candidates={}
    anchors=tree.xpath('//a[@href]')
    primary=[a for a in anchors if re.match(r'^read more about\s+',clean(a.get('aria-label') or a.text_content()),re.I)]
    for a in primary or anchors:
        link=doclink(base,a.get('href'))
        if not link:continue
        label=clean(a.get('aria-label') or a.text_content())
        title= re.sub(r'^read more about\s+','',label,flags=re.I) if re.match(r'^read more about\s+',label,re.I) else ''
        best=None
        for card in a.iterancestors():
            if card.tag in ('body','html','main'):break
            text=clean(' '.join(card.itertext()))
            dates=DATE.findall(text)
            if len(set(dates))!=1 or page_links(card,base)!={link}:continue
            if not title:
                headings=[clean(x.text_content()) for x in card.xpath('.//h2|.//h3|.//h4') if clean(x.text_content())]
                if len(set(headings))==1:title=headings[0]
                elif label and label.casefold() not in ('read more','download','view document'):title=label
            if not title or len(title)<5:continue
            # Status text on the card, not words embedded in the title (e.g. an opinion on a draft decision).
            rest=text.replace(title,'')
            status='Final version' if re.search(r'\bFinal version\b',rest,re.I) else ''
            if not status:
                for pattern in ('Public consultation closed','Public consultation open','Public consultation','Draft version','Superseded','Withdrawn'):
                    if re.search(r'\b'+pattern+r'\b',rest,re.I):status=pattern;break
            date=dt.datetime.strptime(dates[0],'%d %B %Y').date().isoformat()
            candidate={'title':title,'link':link,'date':date,'designation':designation(link),'status':status}
            best=candidate
        if best:
            if link in candidates and candidates[link]!=best:raise ValueError('Conflicting listing metadata: '+link)
            candidates[link]=best
    if not candidates:raise ValueError('No validated EDPB document cards')
    return total,list(candidates.values())
class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self,*args,**kwargs):raise ValueError('Unexpected redirect; no request made to redirected URL')
def raw(url):
    with build_opener(NoRedirect()).open(Request(url,headers={'User-Agent':AGENT,'Accept':'text/html, text/plain;q=0.9'}),timeout=45) as response:
        data=response.read(8_000_001)
        if len(data)>8_000_000:raise ValueError('Oversized response')
        return data
def extract(out):
    robots=RobotFileParser()
    try:robots.parse(raw('https://www.edpb.europa.eu/robots.txt').decode('utf-8').splitlines())
    except HTTPError as exc:
        if exc.code!=404:raise
        robots.parse(['User-agent: *','Disallow:'])
    rate=robots.request_rate(AGENT)
    delay=max(3,robots.crawl_delay(AGENT) or 0,rate.seconds/rate.requests if rate and rate.requests else 0)
    seen={};page=0;expected=None;size=None
    while True:
        url=CATALOGUE if page==0 else CATALOGUE+'?page='+str(page)
        if not robots.can_fetch(AGENT,url):raise ValueError('EDPB robots rules disallow catalogue request')
        if page:time.sleep(delay)
        dump(out/'progress.json',{'page':page+1,'url':url,'unique':len(seen),'expected':expected})
        # Stop immediately on forbidden/rate-limited responses. No bypass.
        total,rows=parse_page(raw(url),url)
        if expected is None:
            expected=total;size=len(rows)
            if expected<100 or not 1<=size<=100 or expected>10000:raise ValueError('Unexpected catalogue size')
        if total!=expected or len(rows)!=min(size,expected-len(seen)):raise ValueError('Changing catalogue or incomplete page')
        for x in rows:
            if x['link'] in seen:raise ValueError('Duplicate document across catalogue pages')
            seen[x['link']]=x
        print(f'EDPB page {page+1}: {len(seen)}/{expected}',flush=True)
        if len(seen)==expected:break
        page+=1
    rows=list(seen.values())
    dump(out/'edpb-all-listings.json',rows)
    included=[r for r in rows if r['status'] in ('','Final version')]
    if len(included)<100:raise ValueError('Too few eligible EDPB documents')
    dump(out/'edpb-snapshot.json',included)
    return included
def formatted(x):
    if doclink(CATALOGUE,x['link'])!=x['link'] or not clean(x['title']) or x['status'] not in ('','Final version'):raise ValueError('Invalid candidate')
    dt.date.fromisoformat(x['date'])
    return (NAME,x['designation'],x['title'],MARKER+' Published/listed: '+x['date']+'. '+(x['status']+'. ' if x['status'] else '')+'See official page for available documents and versions.',x['link'],SOURCE)
def prepare(dbpath,out,items):
    out.mkdir(parents=True,exist_ok=True)
    if not items:raise ValueError('Empty snapshot')
    stats={'new':0,'updated':0,'removed':0,'unchanged':0,'ambiguous':0};changes=[];review=[]
    with closing(sqlite3.connect(dbpath.resolve().as_uri()+'?mode=ro',uri=True)) as src,closing(sqlite3.connect(out/'public.sqlite3')) as db:
        if src.execute('PRAGMA integrity_check').fetchall()!=[('ok',)]:raise ValueError('Input integrity failed')
        src.backup(db)
        old=db.execute(f'SELECT {FIELDS} FROM standards WHERE source=? ORDER BY id',(SOURCE,)).fetchall()
        other=db.execute(f'SELECT {FIELDS} FROM standards WHERE source<>? ORDER BY id',(SOURCE,)).fetchall()
        used=set();seen=set()
        for x in items:
            row=formatted(x)
            if row[4] in seen:raise ValueError('Duplicate snapshot link')
            seen.add(row[4])
            exact=[r for r in old if r[5]==row[4]]
            matches=exact or [r for r in old if titlekey(r[3])==titlekey(row[2])]
            if len(matches)>1 or (matches and matches[0][0] in used):
                stats['ambiguous']+=1;review.append({'reason':'Multiple matching existing records; retained',**x});continue
            if matches:
                prev=matches[0];used.add(prev[0])
                if tuple(prev[1:])==row:stats['unchanged']+=1;continue
                db.execute('UPDATE standards SET acronym=?,designation=?,title=?,abstract=?,link=?,source=? WHERE id=?',(*row,prev[0]))
                stats['updated']+=1;changes.append({'change':'updated','before':list(prev),'after':list(row)})
            else:
                db.execute('INSERT INTO standards(acronym,designation,title,abstract,link,source) VALUES(?,?,?,?,?,?)',row)
                stats['new']+=1;changes.append({'change':'new','after':list(row)})
        for r in old:
            if r[0] not in used:review.append({'reason':'Existing entry not uniquely reconciled; retained','title':r[3],'link':r[5]})
        if db.execute(f'SELECT {FIELDS} FROM standards WHERE source<>? ORDER BY id',(SOURCE,)).fetchall()!=other:raise ValueError('Other sources changed')
        stats['final_count']=db.execute('SELECT count(*) FROM standards WHERE source=?',(SOURCE,)).fetchone()[0]
        if stats['final_count']!=len(old)+stats['new']:raise ValueError('Count mismatch')
        changed=stats['new']+stats['updated']
        if changed:db.execute("INSERT OR REPLACE INTO metadata(key,value) VALUES('exported_utc',?)",(dt.datetime.now(dt.timezone.utc).isoformat(),))
        db.commit()
        (out/'search-index.json.gz').write_bytes(gzip.compress(json.dumps(payload(db),ensure_ascii=False,separators=(',',':')).encode(),mtime=0))
    verify(out);dump(out/'catalogue-changes.json',changes);dump(out/'review-retained.json',review)
    return changed,stats

def payload(db):
    stamp=db.execute("SELECT value FROM metadata WHERE key='exported_utc'").fetchone()[0]
    return {'format':1,'exported':stamp,'rows':[list(r) for r in db.execute("SELECT id,acronym,designation,title,'',link,source FROM standards ORDER BY id")]}
def verify(out):
    for name in ('public.sqlite3','search-index.json.gz'):
        if (out/name).stat().st_size>=95_000_000:raise ValueError('File approaching GitHub size limit')
    with closing(sqlite3.connect((out/'public.sqlite3').resolve().as_uri()+'?mode=ro',uri=True)) as db:
        if db.execute('PRAGMA integrity_check').fetchall()!=[('ok',)]:raise ValueError('SQLite integrity failed')
        actual=payload(db)
    with gzip.open(out/'search-index.json.gz','rt',encoding='utf-8') as f:
        if json.load(f)!=actual:raise ValueError('Fast-load index mismatch')
def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--db',type=Path,default=Path('public.sqlite3'));p.add_argument('--output',type=Path,required=True);p.add_argument('--verify-only',action='store_true')
    a=p.parse_args();out=a.output;out.mkdir(parents=True,exist_ok=True)
    if a.verify_only:verify(out);return
    adapter=hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
    result={'name':NAME,'source':SOURCE,'catalogue':CATALOGUE,'mode':'official-edpb-document-catalogue','existing':0,'found':0}
    report={'eligible':False,'changed':0,'adapter_id':adapter,'sources':[result]}
    try:
        with closing(sqlite3.connect(a.db.resolve().as_uri()+'?mode=ro',uri=True)) as db:result['existing']=db.execute('SELECT count(*) FROM standards WHERE source=?',(SOURCE,)).fetchone()[0]
        items=extract(out);result.update(found=len(items))
        changed,stats=prepare(a.db,out,items);result.update(stats,status='validated')
        report.update(eligible=True,changed=changed);dump(out/'approval.json',{'source':SOURCE,'adapter_id':adapter})
    except Exception as exc:
        result.update(status='blocked; existing retained',error=str(exc))
        for n in ('public.sqlite3','search-index.json.gz','approval.json'):(out/n).unlink(missing_ok=True)
    dump(out/'update-report.json',report);print(json.dumps(report,ensure_ascii=False,indent=2),flush=True)
if __name__=='__main__':main()


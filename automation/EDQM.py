"""Offline EDQM RSS reference importer; never contacts EDQM or replaces the full catalogue."""
import argparse, datetime as dt, gzip, hashlib, json, re, sqlite3, time
from contextlib import closing
from email.utils import parsedate_to_datetime
from difflib import SequenceMatcher
from pathlib import Path
from urllib.parse import urljoin, urlsplit, urlunsplit, unquote
from lxml import etree, html

NAME='EDQM'
SOURCE='Guidance_EDQM.csv'
CATALOGUE='https://www.edqm.eu/en/rss-feeds'
AGENT='StandardsSelector-EDQM-RSS/1.0'
BASE='https://www.edqm.eu/en/'
FEEDS={
 'Ph. Eur.':'newsroom-pheur/-/asset_publisher/Yc1ufeVOprN7/rss',
 'CEP':'newsroom-cep/-/asset_publisher/cUV3HrUHZ3lm/rss',
 'Reference standards':'reference-standards-newsroom/-/asset_publisher/1EuknXQ3U6bR/rss',
 'OMCL':'omcl-newsroom/-/asset_publisher/r4PyiBp3v1mb/rss',
 'Products and services':'products-and-services-newsroom/-/asset_publisher/fkgsRmNgi0OG/rss',
 'Nitrosamines':'newsroom-nitrosamine/-/asset_publisher/eWCokWQrwcmE/rss',
 'Anti-falsification':'newsroom-anti-falsification/-/asset_publisher/AvBt3U3vHLuq/rss',
 'Food contact':'newsroom-food-contact-materials-and-articles/-/asset_publisher/kxFjes6z4EYE/rss',
}
FIELDS='id,acronym,designation,title,abstract,link,source'
MARKER='EDQM RSS publication notice | '
HOSTS={'www.edqm.eu','edqm.eu','freepub.edqm.eu'}
DOC=re.compile(r'^/documents/\d+/\d+/[^/]+\.(?:pdf|docx?|xlsx?)/[0-9a-f-]{36}/?$',re.I)
FREE=re.compile(r'^/publications/[A-Za-z0-9_-]+/detail/?$')
GUIDANCE=re.compile(r'\b(?:guidance|guidelines?|guides?|recommendations?|technical (?:documents?|reports?)|pharmacopoeia|monographs?|document describing the stepwise process|general chapter)\b',re.I)
RELEASE=re.compile(r'\b(?:published|publishes|publication of|releases?|released|now available|new edition|revised|revises|updated|update to|revision of)\b',re.I)
EXCLUDE=re.compile(r'\b(?:draft|consultation|withdrawn|superseded|obsolete|archived|soon to be published|published for comment|invited to comment|reference standards|working party|webinars?|training|symposium|workshop|conference|survey|call for|meeting|public consultation)\b',re.I)
REF=re.compile(r'PA\s*[/_ -]\s*PH\s*[/_ -]\s*(?:Exp\.\s*)?CEP(?:/T)?\s*\(\d{2,4}\)\s*\d+',re.I)
GENERIC=re.compile(r'^(?:here|read more|download(?: the (?:document|pdf))?|click here|more information|pdf|document|link|full text)$',re.I)

def clean(s):return ' '.join((s or '').split())
def key(s):return re.sub(r'[^\w]+',' ',clean(s).casefold()).strip()
def dump(p,v):p.write_text(json.dumps(v,ensure_ascii=False,indent=2),encoding='utf-8')
def official(u):
    p=urlsplit(u)
    return p.scheme=='https' and p.hostname in HOSTS and not p.username and not p.password and p.port in (None,443)
def canonical(u):
    p=urlsplit(u)
    if DOC.fullmatch(unquote(p.path)):return 'doc:'+p.path.rstrip('/').split('/')[-1].lower()
    return urlunsplit(('https',p.netloc.lower().removeprefix('www.'),p.path.rstrip('/'),'',''))
def direct(u):
    p=urlsplit(u)
    return official(u) and ((p.hostname=='freepub.edqm.eu' and FREE.fullmatch(p.path)) or (p.hostname!='freepub.edqm.eu' and DOC.fullmatch(unquote(p.path))))
def news(u):
    p=urlsplit(u)
    return official(u) and p.hostname!='freepub.edqm.eu' and p.path.startswith('/en/') and ('/-/' in p.path) and not p.path.endswith('/rss')
def feed_url(u):
    p=urlsplit(u)
    return official(u) and p.hostname!='freepub.edqm.eu' and p.path.startswith('/en/') and p.path.endswith('/rss')
def date(s):
    try:d=parsedate_to_datetime(s)
    except (ValueError,TypeError,OverflowError):
        d=dt.datetime.fromisoformat(s.replace('Z','+00:00'))
    if d.tzinfo is None:d=d.replace(tzinfo=dt.timezone.utc)
    return d.astimezone(dt.timezone.utc).date().isoformat()
def ref(s):
    m=REF.search(s or '')
    return key(m[0]) if m else ''
def fragment(s):
    return html.fromstring('<div>'+s+'</div>')
def parse_feed(data,base):
    root=etree.fromstring(data,parser=etree.XMLParser(resolve_entities=False,no_network=True,load_dtd=False))
    if root.getroottree().docinfo.doctype:raise ValueError('Unexpected XML doctype')
    name=etree.QName(root).localname
    if name=='rss':nodes=root.xpath('./channel/item'); valid=bool(root.xpath('./channel/title'))
    elif name=='feed':nodes=root.xpath('./*[local-name()="entry"]');valid=bool(root.xpath('./*[local-name()="title"]'))
    else:raise ValueError('Not an RSS or Atom feed')
    if not valid:raise ValueError('Missing feed title')
    rows=[]
    for n in nodes:
        def val(*names):
            for nm in names:
                a=n.xpath('./*[local-name()=$nm]',nm=nm)
                if a:return ''.join(a[0].itertext()).strip()
            return ''
        title=clean(fragment(val('title')).text_content())
        link=val('link')
        if name=='feed':
            links=n.xpath('./*[local-name()="link" and (not(@rel) or @rel="alternate")]/@href')
            link=links[0] if links else link
        u=urljoin(base,link)
        if not title or not (news(u) or direct(u)):continue
        try:d=date(val('pubDate','published','updated','date'))
        except (ValueError,TypeError,OverflowError):continue
        content=val('encoded','content','description','summary')
        rows.append({'title':title,'notice':u,'date':d,'content':content})
    if nodes and not rows:raise ValueError('No valid English EDQM publication links in feed')
    return rows

def candidate(item):
    title=item['title'];body=fragment(item['content']); summary=clean(body.text_content())
    if EXCLUDE.search(title) or not GUIDANCE.search(title) or not RELEASE.search(title+' '+summary):return None
    # An RSS news item is not proof of the status of every document it mentions.
    if re.search(r'\b(?:draft|public consultation|withdrawn|superseded|not yet available|will be published|will be released|forthcoming|planned publication|publication planned)\b',title+' '+summary[:450],re.I):return None
    text=title+' '+summary
    refs={key(m[0]):clean(m[0]) for m in REF.finditer(text)}
    if len(refs)>1:return {'review':'Multiple document references','notice':item['notice'],'title':title}
    links={}
    if direct(item['notice']):links[canonical(item['notice'])]=(title,item['notice'])
    for a in body.xpath('.//a[@href]'):
        u=urljoin(item['notice'],a.get('href'));t=clean(a.text_content())
        if direct(u) and t and not EXCLUDE.search(t):links[canonical(u)]=(t,u)
    if len(links)>1:return {'review':'Multiple direct document links','notice':item['notice'],'title':title}
    t,u=next(iter(links.values()),(title,item['notice'].split('?')[0]))
    if GENERIC.fullmatch(t) or len(t)<15:t=title
    return {'title':t,'link':u,'notice':item['notice'],'date':item['date'],'designation':next(iter(refs.values()),'EDQM Guidance'),'direct':bool(direct(u))}
def reference_files(reference_dir, repo_root=Path('.')):
    # Existing GitHub root uploads take precedence over same-named nested files.
    paths={p.name:p for p in reference_dir.glob('*.xml')}
    for name in ('cep.xml','pheur.xml'):
        p=repo_root/name
        if p.is_file() or p.is_symlink():paths[name]=p
    return sorted(paths.values(),key=str)

def extract(out,reference_dir,repo_root=Path('.')):
    reports={};items={};reviews=[]
    today=dt.datetime.now(dt.timezone.utc).date()
    fresh=0;bad=0
    files=reference_files(reference_dir,repo_root)
    print('EDQM reference files:', [str(p) for p in files],flush=True)
    for p in files:
        try:
            if p.is_symlink() or p.stat().st_size>6_000_000:raise ValueError('Unexpected reference file')
            data=p.read_bytes()
            root=etree.fromstring(data,parser=etree.XMLParser(resolve_entities=False,no_network=True,load_dtd=False))
            if root.getroottree().docinfo.doctype:raise ValueError('Unexpected XML doctype')
            if etree.QName(root).localname!='rss':raise ValueError('Expected EDQM RSS XML')
            title=clean(root.xpath('string(./channel/title)'))
            url=clean(root.xpath('string(./channel/link)'))
            stamp=clean(root.xpath('string(./channel/pubDate)'))
            if 'EDQM' not in title or not feed_url(url):raise ValueError('Not an identified EDQM English RSS channel')
            captured=dt.date.fromisoformat(date(stamp))
            if captured>today:raise ValueError('Reference timestamp is in the future')
            if (today-captured).days>14:
                reports[str(p)]={'status':'stale; refresh required','feed':url,'as_of':str(captured)}
                continue
            rows=parse_feed(data,url)
            count=len(root.xpath('./channel/item'))
            if not count or len(rows)!=count:raise ValueError('Incomplete reference item metadata')
            if any(dt.date.fromisoformat(x['date'])>captured for x in rows):raise ValueError('Item timestamp later than channel capture')
            fresh+=1
            reports[str(p)]={'status':'validated','feed':url,'as_of':str(captured),'items':len(rows),'sha256':hashlib.sha256(data).hexdigest()}
            for x in rows:
                k=canonical(x['notice'])
                if k not in items or x['date']>items[k]['date']:items[k]=x
        except Exception as e:
            bad+=1;reports[str(p)]={'status':'invalid; no database update','error':str(e)}
    dump(out/'discovery-report.json',reports)
    if bad:raise ValueError('Invalid EDQM reference file; correct it before publishing')
    if not files:raise ValueError('No EDQM XML files found. Upload cep.xml and pheur.xml to repository root or XML references to references/edqm/.')
    if not fresh:raise ValueError('EDQM XML files found but all are stale. Refresh the RSS files; inspect discovery-report.json.')
    cutoff=(today-dt.timedelta(days=180)).isoformat()
    candidates=[]
    for x in items.values():
        if not cutoff<=x['date']<=str(today):continue
        r=candidate(x)
        if not r:continue
        if 'review' in r:reviews.append(r)
        else:candidates.append(r)
    dump(out/'rss-review.json',reviews)
    scopes={'rss':sorted(candidates,key=lambda x:(x['date'],x['notice']))}
    dump(out/'edqm-snapshot.json',scopes)
    return scopes,reports

def payload(db):
    stamp=db.execute("SELECT value FROM metadata WHERE key='exported_utc'").fetchone()[0]
    return {'format':1,'exported':stamp,'rows':[list(r) for r in db.execute("SELECT id,acronym,designation,title,'',link,source FROM standards ORDER BY id")]}
def verify(out):
    for n in ('public.sqlite3','search-index.json.gz'):
        if (out/n).stat().st_size>=95_000_000:raise ValueError('File approaching GitHub size limit')
    with closing(sqlite3.connect((out/'public.sqlite3').resolve().as_uri()+'?mode=ro',uri=True)) as db:
        if db.execute('PRAGMA integrity_check').fetchall()!=[('ok',)]:raise ValueError('SQLite integrity failed')
        p=payload(db)
    with gzip.open(out/'search-index.json.gz','rt',encoding='utf-8') as f:
        if json.load(f)!=p:raise ValueError('Fast-load index mismatch')
def prepare(dbpath,out,scopes):
    out.mkdir(parents=True,exist_ok=True)
    if set(scopes)!={'rss'}:raise ValueError('Not an incremental RSS snapshot')
    stats={'new':0,'updated':0,'removed':0,'unchanged':0,'review':0};changes=[]
    with closing(sqlite3.connect(dbpath.resolve().as_uri()+'?mode=ro',uri=True)) as src,closing(sqlite3.connect(out/'public.sqlite3')) as db:
        if src.execute('PRAGMA integrity_check').fetchall()!=[('ok',)]:raise ValueError('Input integrity failed')
        src.backup(db);before=db.execute(f'SELECT {FIELDS} FROM standards ORDER BY id').fetchall()
        rows={r[0]:r for r in before if r[6]==SOURCE};existing=len(rows);maxid=max((r[0] for r in before),default=0)
        for x in scopes['rss']:
            if not official(x['link']) or not (news(x['notice']) or direct(x['notice'])) or not (direct(x['link']) or news(x['link'])) or EXCLUDE.search(x['title']):raise ValueError('Invalid RSS candidate')
            dt.date.fromisoformat(x['date'])
            designation=x['designation'];rk=ref(designation);tk=key(x['title'])
            matches=[r for r in rows.values() if (rk and (ref(r[2])==rk or ref(r[3])==rk)) or key(r[3])==tk or (r[5] and canonical(r[5])==canonical(x['link']) and key(r[3])==tk) or (r[4] or '').startswith(MARKER) and ('Notice: '+x['notice'].split('?')[0]) in r[4]]
            note=MARKER+x['date']+'. '+('Direct publication link.' if direct(x['link']) else 'Official publication announcement; follow EDQM for the document.')+' Notice: '+x['notice'].split('?')[0]
            row=(NAME,designation,x['title'],note,x['link'],SOURCE)
            if not matches and re.search(r'\b(?:revised|revision|updated|new edition)\b',x['title'],re.I):
                similar=[r for r in rows.values() if SequenceMatcher(None,tk,key(r[3])).ratio()>=0.73]
                if similar:
                    stats['review']+=1;changes.append({'change':'review: possible revision of existing document','candidate':x,'existing':similar});continue
            if not matches:
                maxid+=1;db.execute(f'INSERT INTO standards({FIELDS}) VALUES(?,?,?,?,?,?,?)',(maxid,*row));rows[maxid]=(maxid,*row);stats['new']+=1;changes.append({'change':'new','title':x['title'],'link':x['link']})
                continue
            if len(matches)==1:
                prev=matches[0];abstract=prev[4] or ''
                if prev[1:]==row or (key(prev[3])==tk and canonical(prev[5])==canonical(x['link']) and not abstract.startswith(MARKER)):
                    stats['unchanged']+=1;continue
                olddate=abstract[len(MARKER):len(MARKER)+10] if abstract.startswith(MARKER) else ''
                # Never downgrade a direct link to a notice or replace an undated legacy record.
                if olddate and x['date']>olddate and (direct(x['link']) or not direct(prev[5])):
                    db.execute('UPDATE standards SET acronym=?,designation=?,title=?,abstract=?,link=?,source=? WHERE id=?',(*row,prev[0]));rows[prev[0]]=(prev[0],*row);stats['updated']+=1;changes.append({'change':'updated','title':x['title'],'link':x['link']});continue
                if olddate and x['date']<=olddate:stats['unchanged']+=1;continue
            stats['review']+=1;changes.append({'change':'review: possible legacy revision or ambiguous match; retained','candidate':x,'existing':list(matches)})
        after=db.execute(f'SELECT {FIELDS} FROM standards ORDER BY id').fetchall()
        if [r for r in after if r[6]!=SOURCE]!=[r for r in before if r[6]!=SOURCE]:raise ValueError('Unrelated rows changed')
        stats['final_count']=len(rows)
        if stats['final_count']!=existing+stats['new']:raise ValueError('EDQM count mismatch')
        changed=stats['new']+stats['updated']
        if changed:db.execute("INSERT OR REPLACE INTO metadata(key,value) VALUES('exported_utc',?)",(dt.datetime.now(dt.timezone.utc).isoformat(),))
        db.commit()
        (out/'search-index.json.gz').write_bytes(gzip.compress(json.dumps(payload(db),ensure_ascii=False,separators=(',',':')).encode(),mtime=0))
    verify(out);dump(out/'catalogue-changes.json',changes);return changed,stats

def main():
    p=argparse.ArgumentParser(description=__doc__);p.add_argument('--db',type=Path,default=Path('public.sqlite3'));p.add_argument('--reference-dir',type=Path,default=Path('references/edqm'));p.add_argument('--output',type=Path,required=True);p.add_argument('--verify-only',action='store_true');a=p.parse_args()
    out=a.output;out.mkdir(parents=True,exist_ok=True)
    if a.verify_only:verify(out);return
    adapter=hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
    result={'name':NAME,'source':SOURCE,'catalogue':CATALOGUE,'mode':'repository-rss-incremental-offline','existing':0,'found':0}
    report={'eligible':False,'changed':0,'adapter_id':adapter,'sources':[result]}
    try:
        with closing(sqlite3.connect(a.db.resolve().as_uri()+'?mode=ro',uri=True)) as db:result['existing']=db.execute('SELECT count(*) FROM standards WHERE source=?',(SOURCE,)).fetchone()[0]
        scopes,reports=extract(out,a.reference_dir);result.update(found=len(scopes['rss']),feeds=reports)
        changed,stats=prepare(a.db,out,scopes);result.update(stats,status='validated')
        report.update(eligible=True,changed=changed);dump(out/'approval.json',{'source':SOURCE,'adapter_id':adapter})
    except Exception as e:
        result.update(status='blocked; existing retained',error=str(e))
        for n in ('public.sqlite3','search-index.json.gz','approval.json'):(out/n).unlink(missing_ok=True)
    dump(out/'update-report.json',report);print(json.dumps(report,ensure_ascii=False,indent=2),flush=True)
if __name__=='__main__':main()

"""EDQM public publications and certification guidance metadata updater."""
import argparse, datetime as dt, gzip, hashlib, json, re, sqlite3, time
from contextlib import closing
from pathlib import Path
from urllib.parse import urljoin,urlsplit,urlunsplit,unquote
from urllib.request import Request,urlopen
from urllib.error import HTTPError
from urllib.robotparser import RobotFileParser
from lxml import html

NAME='EDQM'; SOURCE='Guidance_EDQM.csv'
FREE='https://freepub.edqm.eu/publications/'
CEP='https://www.edqm.eu/en/certification-policy-documents-guidelines'
GUIDES='https://www.edqm.eu/en/guide-to-edqm-publications'
CATALOGUE=FREE
AGENT='StandardsSelector-EDQM-Catalogue/1.0'
FIELDS='id,acronym,designation,title,abstract,link,source'
MARKER='EDQM official catalogue: '
FREE_PATH=re.compile(r'^/publications/[A-Za-z0-9_-]+/detail/?$')
DOC_PATH=re.compile(r'^/documents/\d+/\d+/[^/]+\.(?:pdf|docx?|xlsx?|pptx?)/[0-9a-f-]{36}/?$',re.I)
INACTIVE=re.compile(r'\b(?:withdrawn|superseded|obsolete|archived|archive|draft|consultation)\b',re.I)
CEP_SECTIONS={'Governance documents':13,'Operational documents':7,'How to build a good CEP application':20,'Electronic submissions':3}
GUIDE_TITLES={
 'Blood Transfusion Guide':'Guide to the preparation, use and quality assurance of blood components',
 'Organ Transplantation Guide':'Guide to the quality and safety of organs for transplantation',
 'Tissue & Cells Guide':'Guide to the quality and safety of tissues and cells for human application',
}
HOSTS={'freepub.edqm.eu','www.edqm.eu','edqm.eu'}
CLS=lambda n:'contains(concat(" ",normalize-space(@class)," ")," '+n+' ")'
def clean(s):return ' '.join((s or '').split())
def titlekey(s):return re.sub(r'[^\w]+',' ',clean(s).casefold()).strip()
def dump(p,v):p.write_text(json.dumps(v,ensure_ascii=False,indent=2),encoding='utf-8')
def official(u):
    p=urlsplit(u);return p.scheme=='https' and p.hostname in HOSTS and not p.username and not p.password and p.port in (None,443)
def is_free(u):
    p=urlsplit(u);return p.hostname=='freepub.edqm.eu' and bool(FREE_PATH.fullmatch(p.path))
def is_doc(u):
    p=urlsplit(u);return p.hostname in ('www.edqm.eu','edqm.eu') and bool(DOC_PATH.fullmatch(unquote(p.path)))
def canonical(u):
    p=urlsplit(u)
    if is_doc(u):return 'document:'+p.path.rstrip('/').split('/')[-1].lower()
    return urlunsplit((p.scheme.lower(),p.netloc.lower(),p.path.rstrip('/'),'',''))
def reference(t):
    m=re.search(r'PA\s*[/_ -]\s*PH\s*[/_ -]\s*(?:Exp\.\s*)?CEP(?:/T)?\s*\(\d{2,4}\)\s*\d+(?:\s*,?\s*(?:R\s*\d+|\d+\s*R))?',t,re.I)
    if m:return clean(m[0]).replace('_','/')
    m=re.search(r'\b(?:FORM/\d+\s*rev\d+|AP-CSP\s*\(\d+\)\s*\d+)',t,re.I)
    return clean(m[0]) if m else 'EDQM CEP Guidance'
def record(scope,title,link,designation='EDQM Publication',category='',edition=''):
    if not official(link) or not title or INACTIVE.search(title):raise ValueError('Invalid candidate '+title)
    if scope=='freepub' and not is_free(link):raise ValueError('Invalid Free Publications link')
    if scope=='cep' and not is_doc(link):raise ValueError('Invalid CEP document link')
    return {'scope':scope,'title':title,'link':link,'designation':designation,'category':category,'edition':edition}
def fetch_raw(url,limit=6_000_000):
    if not official(url):raise ValueError('Unexpected EDQM host')
    req=Request(url,headers={'User-Agent':AGENT,'Accept':'text/html,text/plain;q=0.9'})
    with urlopen(req,timeout=60) as r:
        if not official(r.geturl()):raise ValueError('Redirect outside EDQM')
        data=r.read(limit+1)
        if len(data)>limit:raise ValueError('Oversized response')
        return data,r.geturl(),r.headers.get('Content-Type','')
def fetch(url,cache):
    p=urlsplit(url);origin=p.scheme+'://'+p.netloc
    if origin not in cache:
        policy=RobotFileParser()
        try:
            data,_,ctype=fetch_raw(origin+'/robots.txt',250000)
            if 'html' in ctype.lower() or data.lstrip().lower().startswith(b'<'):raise ValueError('Unexpected robots response')
            policy.parse(data.decode('utf-8',errors='replace').splitlines())
        except HTTPError as exc:
            if exc.code not in (404,410):raise
            policy.parse(['User-agent: *','Disallow:'])
        cache[origin]=policy
    policy=cache[origin]
    if not policy.can_fetch(AGENT,url):raise ValueError('EDQM robots rules disallow request')
    delay=max(5,policy.crawl_delay(AGENT) or policy.crawl_delay('*') or 0)
    rate=policy.request_rate(AGENT) or policy.request_rate('*')
    if rate:delay=max(delay,rate.seconds/rate.requests)
    time.sleep(delay)
    data,base,ctype=fetch_raw(url)
    if 'html' not in ctype.lower():raise ValueError('Expected catalogue HTML')
    return html.fromstring(data),base

def parse_free(tree,base):
    countnode=tree.xpath('//*[@id="filter-results"]')
    if len(countnode)!=1:raise ValueError('Missing Free Publications filter counts')
    text=clean(countnode[0].text_content())
    m=re.search(r'(\d+)\s+publications found',text,re.I)
    lang=re.search(r'English\s*\(\s*(\d+)\s*/\s*(\d+)\s*\)',text,re.I)
    cards=tree.xpath('//*['+CLS('pub-card')+']')
    if not m or not lang or int(m[1])!=len(cards) or len(cards)<55 or lang[1]!=lang[2]:raise ValueError('Incomplete or filtered Free Publications catalogue')
    rows=[];excluded=[];seen=set();english=0
    for c in cards:
        hs=c.xpath('.//h3');links=[urljoin(base,a.get('href')) for a in c.xpath('.//a[@href]') if clean(a.text_content()).casefold()=='detail']
        if len(hs)!=1 or len(links)!=1 or not is_free(links[0]) or not official(links[0]):raise ValueError('Invalid publication card')
        t=clean(hs[0].text_content());u=links[0];k=canonical(u)
        if not t or k in seen:raise ValueError('Duplicate or empty publication card')
        seen.add(k)
        if not re.search(r'English\s*\(',clean(c.text_content()),re.I):continue
        english+=1
        if INACTIVE.search(t):excluded.append({'title':t,'link':u});continue
        rows.append(record('freepub',t,u))
    if english!=int(lang[1]) or len(rows)<50:raise ValueError('Incomplete English publication list')
    return rows,{'listed':len(cards),'english':english,'excluded':excluded}
def parse_cep(tree,base):
    groups={};items={};excluded=[]
    for panel in tree.xpath('//*['+CLS('featured-item-accordeon')+']'):
        h=panel.xpath('.//h4')
        if len(h)!=1:continue
        name=clean(h[0].text_content())
        if name not in CEP_SECTIONS:continue
        if name in groups:raise ValueError('Duplicate CEP group '+name)
        links=panel.xpath('.//a[@href]')
        if len(links)<max(1,int(CEP_SECTIONS[name]*.75)):raise ValueError('CEP group incomplete: '+name)
        groups[name]=len(links)
        for a in links:
            t=clean(a.text_content());u=urljoin(base,a.get('href'))
            if not t:raise ValueError('Empty CEP link label')
            if INACTIVE.search(t):excluded.append({'title':t,'link':u});continue
            if not official(u) or not is_doc(u):raise ValueError('Unexpected CEP document link: '+u)
            k=canonical(u);r=record('cep',t,u,reference(t),name)
            if k in items:
                prev=items[k]
                categories=set(prev['category'].split(' | '))|{name}
                if len(r['designation'])>len(prev['designation']):items[k]=r
                items[k]['category']=' | '.join(sorted(categories))
            else:items[k]=r
    if set(groups)!=set(CEP_SECTIONS) or len(items)<30:raise ValueError('Incomplete CEP catalogue')
    return list(items.values()),{'sections':groups,'unique':len(items),'excluded':excluded}
def parse_guides(tree,base):
    headings=list(GUIDE_TITLES)+['Cosmetics guides','Food contact materials guides','European Pharmacopoeia']
    found={}
    for h in tree.xpath('//h2'):
        title=clean(h.text_content())
        if title not in headings:continue
        if title in found:raise ValueError('Duplicate guide heading')
        nxt=h.getnext()
        if title=='European Pharmacopoeia':
            links=nxt.xpath('.//a[@href]') if nxt is not None else []
            candidates=[a for a in links if re.search(r'\d+(?:st|nd|rd|th) Edition',clean(a.text_content()),re.I)]
            if len(candidates)!=1:raise ValueError('Missing Ph. Eur. edition')
            a=candidates[0];u=urljoin(base,a.get('href'))
            if not official(u):raise ValueError('Invalid Ph. Eur. overview link')
            found[title]={'title':clean(a.text_content()),'link':u,'edition':clean(a.text_content())};continue
        if nxt is None or nxt.tag.lower()!='p' or not clean(nxt.text_content()).startswith('Latest publication:'):raise ValueError('Missing latest guide edition '+title)
        t=clean(nxt.text_content()).split(':',1)[1].strip()
        ul=nxt.getnext()
        links=ul.xpath('.//a[@href]') if ul is not None else []
        if len(links)!=1 or not re.search(r'\d{4}',t):raise ValueError('Missing latest guide link/date '+title)
        u=urljoin(base,links[0].get('href'))
        if not official(u):raise ValueError('Invalid guide link')
        found[title]={'title':title,'link':u,'edition':t}
    if set(found)!=set(headings):raise ValueError('Incomplete latest-edition page')
    return found
def annotate(free,guides):
    # Preserve direct publication links while recording latest guide edition.
    for heading,info in guides.items():
        if heading=='European Pharmacopoeia':continue
        if heading in GUIDE_TITLES:
            key=titlekey(GUIDE_TITLES[heading])
        else:key=titlekey(re.sub(r'\s*\([^()]*\d{4}[^()]*\)\s*$','',info['edition']))
        matched=[r for r in free if canonical(r['link'])==canonical(info['link']) or titlekey(r['title'])==key]
        if len(matched)==1:matched[0]['edition']=info['edition']
        elif not matched:
            # Only catalogue links are supported; overview page is useful even when links change.
            continue
        else:raise ValueError('Ambiguous latest guide '+heading)
def extract(out):
    cache={};scopes={};reports={};guideinfo={}
    for scope,url,parser in [('freepub',FREE,parse_free),('cep',CEP,parse_cep),('guides',GUIDES,parse_guides)]:
        try:
            tree,base=fetch(url,cache)
            if scope=='guides':
                guideinfo=parser(tree,base);reports[scope]={'status':'validated','editions':guideinfo}
                info=guideinfo['European Pharmacopoeia']
                scopes['guides']=[record('guides',info['title'],info['link'],'EDQM Edition overview',edition=info['edition'])]
            else:
                rows,details=parser(tree,base);scopes[scope]=rows;reports[scope]={'status':'validated',**details}
        except Exception as exc:reports[scope]={'status':'unavailable; existing retained','error':str(exc)}
        dump(out/'discovery-report.json',reports)
        print(scope,reports[scope].get('status'),flush=True)
    if 'freepub' in scopes and guideinfo:annotate(scopes['freepub'],guideinfo)
    if not scopes:raise ValueError('No validated EDQM source')
    dump(out/'edqm-snapshot.json',scopes)
    return scopes,reports

def managed_scope(r):
    if r[6]!=SOURCE:return None
    if is_free(r[5]):return 'freepub'
    abstract=r[4] or ''
    for scope in ('cep','guides'):
        if abstract.startswith(MARKER+scope+'.'):return scope
    return None
def formatted(x):
    abstract=MARKER+x['scope']+'. Listed by EDQM; check applicability on cited page.'
    if x['category']:abstract+=' Category: '+x['category']+'.'
    if x['edition']:abstract+=' Latest publication: '+x['edition']+'.'
    designation=x['designation']
    if x['scope']=='freepub' and x['edition']:
        m=re.search(r'\(([^()]+edition[^()]+)\)\s*$',x['edition'],re.I)
        designation+=' | '+(m[1] if m else x['edition'])
    return (NAME,designation,x['title'],abstract,x['link'],SOURCE)
def prepare(dbpath,out,scopes):
    out.mkdir(parents=True,exist_ok=True)
    stats={'new':0,'updated':0,'removed':0,'unchanged':0,'duplicate_skipped':0};changes=[]
    with closing(sqlite3.connect(dbpath.resolve().as_uri()+'?mode=ro',uri=True)) as src,closing(sqlite3.connect(out/'public.sqlite3')) as db:
        if src.execute('PRAGMA integrity_check').fetchall()!=[('ok',)]:raise ValueError('Input integrity failed')
        src.backup(db)
        before=db.execute(f'SELECT {FIELDS} FROM standards ORDER BY id').fetchall()
        old=[r for r in before if r[6]==SOURCE];protected=[r for r in before if managed_scope(r) not in scopes]
        maxid=max((r[0] for r in before),default=0)
        preserved_links={canonical(r[5]) for r in protected if r[6]==SOURCE}
        preserved_titles={titlekey(r[3]) for r in protected if r[6]==SOURCE}
        for scope,items in scopes.items():
            if scope not in ('freepub','cep','guides') or not items:raise ValueError('Invalid validated scope')
            pending={}
            for x in items:
                if x['scope']!=scope:raise ValueError('Scope mismatch')
                record(scope,x['title'],x['link'],x['designation'],x['category'],x['edition'])
                key=canonical(x['link'])
                if key in pending:raise ValueError('Duplicate candidate')
                if key in preserved_links or titlekey(x['title']) in preserved_titles:stats['duplicate_skipped']+=1;continue
                pending[key]=x
            scoped=[r for r in old if managed_scope(r)==scope]
            # Do not remove preserved links outside validated scopes.
            for prev in scoped:
                k=canonical(prev[5]);x=pending.pop(k,None)
                if x is None:
                    # Reconcile old numeric Freepub paths with the new publication identifiers.
                    matches=[(key,item) for key,item in pending.items() if titlekey(item['title'])==titlekey(prev[3])]
                    if len(matches)==1:
                        key,x=matches[0];del pending[key]
                if x is None:
                    db.execute('DELETE FROM standards WHERE id=?',(prev[0],));stats['removed']+=1;changes.append({'change':'removed from validated listing','before':list(prev)})
                    continue
                row=formatted(x)
                # If major-guide overview unavailable, do not lose previously verified edition metadata.
                if scope=='freepub' and not x['edition'] and 'guides' not in scopes and 'Latest publication:' in (prev[4] or ''):
                    row=(row[0],prev[2],row[2],prev[4],*row[4:])
                if tuple(prev[1:])==row:stats['unchanged']+=1
                else:
                    db.execute('UPDATE standards SET acronym=?,designation=?,title=?,abstract=?,link=?,source=? WHERE id=?',(*row,prev[0]));stats['updated']+=1;changes.append({'change':'updated','after':list(row)})
            for x in pending.values():
                row=formatted(x);maxid+=1
                db.execute(f'INSERT INTO standards({FIELDS}) VALUES(?,?,?,?,?,?,?)',(maxid,*row));stats['new']+=1;changes.append({'change':'new','after':list(row)})
        after=db.execute(f'SELECT {FIELDS} FROM standards ORDER BY id').fetchall()
        if [r for r in after if managed_scope(r) not in scopes]!=protected:raise ValueError('Unmanaged records changed')
        stats['final_count']=sum(r[6]==SOURCE for r in after)
        if stats['final_count']!=len(old)+stats['new']-stats['removed']:raise ValueError('EDQM count mismatch')
        changed=stats['new']+stats['updated']+stats['removed']
        if changed:db.execute("INSERT OR REPLACE INTO metadata(key,value) VALUES('exported_utc',?)",(dt.datetime.now(dt.timezone.utc).isoformat(),))
        db.commit()
        (out/'search-index.json.gz').write_bytes(gzip.compress(json.dumps(payload(db),ensure_ascii=False,separators=(',',':')).encode(),mtime=0))
    verify(out);dump(out/'catalogue-changes.json',changes)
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
    result={'name':NAME,'source':SOURCE,'catalogue':CATALOGUE,'mode':'official-edqm-scoped-catalogues','existing':0,'found':0}
    report={'eligible':False,'changed':0,'adapter_id':adapter,'sources':[result]}
    try:
        with closing(sqlite3.connect(a.db.resolve().as_uri()+'?mode=ro',uri=True)) as db:result['existing']=db.execute('SELECT count(*) FROM standards WHERE source=?',(SOURCE,)).fetchone()[0]
        scopes,reports=extract(out);result.update(found=sum(map(len,scopes.values())),catalogues=reports)
        changed,stats=prepare(a.db,out,scopes);result.update(stats,status='validated')
        report.update(eligible=True,changed=changed);dump(out/'approval.json',{'source':SOURCE,'adapter_id':adapter})
    except Exception as exc:
        result.update(status='blocked; existing retained',error=str(exc))
        for n in ('public.sqlite3','search-index.json.gz','approval.json'):(out/n).unlink(missing_ok=True)
    dump(out/'update-report.json',report);print(json.dumps(report,ensure_ascii=False,indent=2),flush=True)
if __name__=='__main__':main()


"""Update MEDDEV legacy-directive guidance from the EC catalogue PDF."""
import argparse, datetime as dt, gzip, hashlib, json, re, sqlite3, time
from contextlib import closing
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit
from urllib.request import Request,urlopen
from urllib.error import HTTPError
import fitz

NAME='MEDDEV'
SOURCE='Guidance_MEDDEV.csv'
CATALOGUE='https://health.ec.europa.eu/document/download/c1a6aa0b-d8c8-498b-8ed4-9f3c6211896d_en'
FIELDS='id,acronym,designation,title,abstract,link,source'
CODE=re.compile(r'^MEDDEV\s+(\d+\.\d+(?:/\d+(?:\.\d+)?)?)(?:\s+rev\.\s*(\d+))?$',re.I)
DATE=re.compile(r'^(?:January|February|March|April|May|June|July|August|September|October|November|December)\s+(?:19|20)\d{2}$',re.I)
SIZE=re.compile(r'\s*\(\s*\d+(?:[.,]\d+)?\s*(?:kB|MB|KB)\s*\)',re.I)
LEGACY='Legacy directive guidance; listing does not establish applicability under MDR or IVDR.'
INACTIVE=re.compile(r'\b(?:withdrawn|superseded|obsolete|cancelled)\b',re.I)

def clean(s): return ' '.join((s or '').split())
def dump(path,value): path.write_text(json.dumps(value,ensure_ascii=False,indent=2),encoding='utf-8')

def norm(url):
    p=urlsplit(url)
    return urlunsplit(('https',p.netloc.lower(),p.path.rstrip('/'),p.query,''))

def publication(url):
    p=urlsplit(url)
    if p.scheme not in ('https','http') or p.username or p.password or p.port not in (None,443,80): return False
    return (p.hostname=='ec.europa.eu' and (re.fullmatch(r'/docsroom/documents/\d+(?:/attachments/\d+/translations)?/?',p.path) or re.fullmatch(r'/growth/sites/growth/files/[^/]+\.zip',p.path,re.I))) or (p.hostname=='eur-lex.europa.eu' and p.path.rstrip('/')=='/legal-content/EN/TXT' and 'uri=CELEX:' in p.query) or (p.hostname=='health.ec.europa.eu' and p.path.startswith('/document/download/'))

def fetch():
    for attempt in range(3):
        try:
            req=Request(CATALOGUE,headers={'User-Agent':'StandardsSelector-CatalogueMonitor/1.0','Accept':'application/pdf'})
            with urlopen(req,timeout=90) as response:
                if urlsplit(response.geturl()).hostname!='health.ec.europa.eu':
                    raise ValueError('Unexpected PDF redirect')
                raw=response.read(12_000_001)
                if len(raw)>12_000_000 or not raw.startswith(b'%PDF-'): raise ValueError('Expected official catalogue PDF')
                return raw
        except HTTPError as exc:
            if exc.code<500 or attempt==2: raise
        except OSError:
            if attempt==2: raise
        time.sleep(15*(attempt+1))

def lines(page):
    return sorted([(fitz.Rect(l['bbox']),clean(''.join(s['text'] for s in l['spans'])))
                   for b in page.get_text('dict')['blocks'] if 'lines' in b for l in b['lines']
                   if clean(''.join(s['text'] for s in l['spans']))], key=lambda x:(x[0].y0,x[0].x0))

def main_title(page,rect,label):
    ls=lines(page)
    hits=[(i,r,t) for i,(r,t) in enumerate(ls) if r.intersects(rect) and t.lower().startswith(label.lower())]
    if len(hits)!=1: raise ValueError('Cannot locate full title for '+label)
    idx,r,t=hits[0]; content=[t[len(label):].strip()];date=None
    for rr,tt in ls[idx+1:]:
        if rr.y0-r.y0>120: break
        if abs(rr.x0-r.x0)>5: continue
        if DATE.fullmatch(tt): date=tt;break
        if not tt.lower().startswith('annex '): content.append(tt)
    if not date: raise ValueError('Missing publication date for '+label)
    title=clean(SIZE.sub('', ' '.join(content)))
    title=re.sub(r'\s*[-–]\s*SAE reporting form$','',title,flags=re.I)
    if len(title)<8: raise ValueError('Missing full title for '+label)
    return title,date

def code_info(label):
    m=CODE.fullmatch(label)
    if not m: return None
    return m[1],int(m[2] or 0)

def auxiliary(label,parent):
    label=clean(SIZE.sub('',label)).strip(' (')
    low=label.lower()
    if low.startswith('interpretative document of 21 august'):
        return 'Information','Interpretative document on the relationship between MDD and PPE Directive','August 2009'
    if low.startswith("interpretative document of the commission"):
        return 'Information','Interpretative document on transitional regime of Directive 2007/47/EC','June 2009'
    if low.startswith('appendix 1:'):
        return 'Appendix',label,'December 2008'
    if re.fullmatch(r'annex\s+\d+',low):
        if not parent: raise ValueError('Annex without parent MEDDEV')
        return parent+' '+label, parent+' – '+label,'April 2001' if parent=='MEDDEV 2.10/2 rev.1' else ''
    if low=='sae reporting form': return 'Form','Serious adverse event (SAE) reporting form',''
    if low.startswith('additional guidance on meddev'): return 'Guidance',label,'July 2019' if '2.12/1 rev.8' in low else ''
    if low=='changelog file': return 'Change Record','Manufacturer incident report (MIR) changelog',''
    if low.startswith('questions and answers'): return 'Guidance',label,''
    if 'help text' in low or 'q&a' in low: return 'Guidance',label,''
    if 'template' in low: return 'Template',label,''
    if any(x in low for x in ('form','report','reply','xml','field safety corrective action')): return 'Form',label,''
    raise ValueError('Unrecognised supplementary catalogue link: '+label)

def parse(raw,out=None):
    if not raw.startswith(b'%PDF-'): raise ValueError('Not a PDF')
    doc=fitz.open(stream=raw,filetype='pdf')
    if doc.page_count<6 or doc.page_count>30: raise ValueError('Unexpected catalogue page count')
    text=' '.join(clean(p.get_text()) for p in doc)
    if not all(x in text.lower() for x in ('guidance meddevs','list of guidance meddevs','medical device directives')):
        raise ValueError('Unexpected catalogue headings')
    groups={};excluded=[];parent=''
    for page in doc:
        for l in sorted(page.get_links(),key=lambda l:(l['from'].y0,l['from'].x0)):
            url=l.get('uri')
            if not url: raise ValueError('Unexpected link type in catalogue')
            label=clean(page.get_textbox(l['from']))
            if not label: raise ValueError('Empty hyperlink label')
            if ('eusurvey/runner/mirpwdrequest' in url or 'imdrf.org/documents/doc-ghtf-sg4.asp' in url):
                excluded.append({'label':label,'url':url});continue
            if not publication(url): raise ValueError('Unexpected catalogue link: '+url)
            url=norm(url)
            if url not in groups:
                groups[url]={'labels':[],'page':page.number+1,'parent':parent,'title':None,'date':''}
            item=groups[url];item['labels'].append(label)
            if code_info(label):
                parent='MEDDEV '+code_info(label)[0]+(f' rev.{code_info(label)[1]}' if code_info(label)[1] else '')
                item['designation']=parent
                item['title'],item['date']=main_title(page,l['from'],label)
    rows=[]; audit=[]
    for url,item in groups.items():
        label=clean(' '.join(item['labels']))
        if item['title'] is not None:
            des,title,date=item['designation'],item['title'],item['date']
        else:
            des,title,date=auxiliary(label,item['parent'])
        if INACTIVE.search(title):
            excluded.append({'label':title,'url':url});continue
        displayed=title+' [Legacy directives'+('; '+date if date else '')+']'
        rows.append((NAME,des,displayed,LEGACY+(' Publication date: '+date+'.' if date else ''),url,SOURCE))
        audit.append({'page':item['page'],'designation':des,'title':title,'date':date,'link':url,'labels':item['labels']})
    # If multiple main revisions are listed, keep the latest one, but keep separately linked supplements.
    newest={}
    for r in rows:
        info=code_info(r[1])
        if info: newest[info[0]]=max(newest.get(info[0],-1),info[1])
    rows=[r for r in rows if not code_info(r[1]) or code_info(r[1])[1]==newest[code_info(r[1])[0]]]
    if out: dump(out/'catalogue-extraction.json',{'pages':doc.page_count,'records':audit,'excluded':excluded})
    doc.close()
    validate(rows)
    return rows

def validate(rows):
    if len(rows)<45 or len({norm(r[4]) for r in rows})!=len(rows):
        raise ValueError('Incomplete or duplicate record list')
    if any(len(r)!=6 or r[0]!=NAME or r[5]!=SOURCE or not publication(r[4]) or '[Legacy directives' not in r[2] for r in rows):
        raise ValueError('Invalid MEDDEV record')
    codes=[code_info(r[1]) for r in rows if code_info(r[1])]
    if len(codes)<25 or len({c[0] for c in codes})!=len(codes):
        raise ValueError('Missing or duplicate main MEDDEV designations')
    expected={'2.1','2.2','2.4','2.5','2.7','2.10','2.12','2.13','2.14','2.15'}
    if not expected.issubset({c[0].split('/')[0] for c in codes}):
        raise ValueError('Missing catalogue sections')
    return dict(codes)

def extract(out): return parse(fetch(),out)

def payload(db):
    stamp=db.execute("SELECT value FROM metadata WHERE key='exported_utc'").fetchone()[0]
    return {'format':1,'exported':stamp,'rows':[list(r) for r in db.execute("SELECT id,acronym,designation,title,'',link,source FROM standards ORDER BY id")]}

def verify(out):
    for name in ('public.sqlite3','search-index.json.gz'):
        if (out/name).stat().st_size>=95_000_000: raise ValueError('File approaching GitHub size limit')
    with closing(sqlite3.connect((out/'public.sqlite3').resolve().as_uri()+'?mode=ro',uri=True)) as db:
        if db.execute('PRAGMA integrity_check').fetchall()!=[('ok',)]: raise ValueError('SQLite integrity failed')
        data=payload(db)
    with gzip.open(out/'search-index.json.gz','rt',encoding='utf-8') as f:
        if json.load(f)!=data: raise ValueError('Fast-load index mismatch')

def prepare(dbpath,out,rows):
    versions=validate(rows)
    counts={'new':0,'updated':0,'removed':0,'unchanged':0}; changes=[]
    with closing(sqlite3.connect(dbpath.resolve().as_uri()+'?mode=ro',uri=True)) as src, closing(sqlite3.connect(out/'public.sqlite3')) as db:
        if src.execute('PRAGMA integrity_check').fetchall()!=[('ok',)]: raise ValueError('Input SQLite integrity failed')
        src.backup(db)
        old=db.execute(f'SELECT {FIELDS} FROM standards WHERE source=? ORDER BY id',(SOURCE,)).fetchall()
        other=db.execute(f'SELECT {FIELDS} FROM standards WHERE source<>? ORDER BY id',(SOURCE,)).fetchall()
        for r in old:
            info=code_info(r[2])
            if info and info[0] in versions and info[1]>versions[info[0]]:
                raise ValueError('Refusing to downgrade existing '+info[0]+' edition')
        maxid=db.execute('SELECT coalesce(max(id),0) FROM standards').fetchone()[0]
        pending={norm(r[4]):r for r in rows}
        for prev in old:
            row=pending.pop(norm(prev[5]),None)
            if row is None:
                counts['removed']+=1; changes.append({'change':'removed','before':list(prev)})
                db.execute('DELETE FROM standards WHERE id=? AND source=?',(prev[0],SOURCE))
            elif tuple(prev[1:])==row:
                counts['unchanged']+=1
            else:
                counts['updated']+=1;changes.append({'change':'updated','before':list(prev),'after':list(row)})
                db.execute('UPDATE standards SET acronym=?,designation=?,title=?,abstract=?,link=?,source=? WHERE id=?',(*row,prev[0]))
        for row in pending.values():
            maxid+=1;counts['new']+=1;changes.append({'change':'new','after':list(row)})
            db.execute(f'INSERT INTO standards({FIELDS}) VALUES(?,?,?,?,?,?,?)',(maxid,*row))
        if db.execute(f'SELECT {FIELDS} FROM standards WHERE source<>? ORDER BY id',(SOURCE,)).fetchall()!=other:
            raise ValueError('Other catalogues changed')
        if set(db.execute('SELECT acronym,designation,title,abstract,link,source FROM standards WHERE source=?',(SOURCE,)))!=set(rows):
            raise ValueError('MEDDEV reconciliation failed')
        changed=sum(counts[k] for k in ('new','updated','removed'))
        if changed: db.execute("INSERT OR REPLACE INTO metadata(key,value) VALUES('exported_utc',?)",(dt.datetime.now(dt.timezone.utc).isoformat(),))
        db.commit()
        (out/'search-index.json.gz').write_bytes(gzip.compress(json.dumps(payload(db),ensure_ascii=False,separators=(',',':')).encode(),mtime=0))
    verify(out);dump(out/'catalogue-changes.json',changes)
    return changed,counts

def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--db',type=Path,default=Path('public.sqlite3'))
    p.add_argument('--output',type=Path,required=True)
    p.add_argument('--input-pdf',type=Path)
    p.add_argument('--verify-only',action='store_true')
    args=p.parse_args();out=args.output
    if args.verify_only: verify(out);return
    out.mkdir(parents=True,exist_ok=True)
    identifier=hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
    result={'name':NAME,'source':SOURCE,'catalogue':CATALOGUE,'mode':'official-ec-meddev-pdf','existing':0,'found':0}
    report={'eligible':False,'changed':0,'adapter_id':identifier,'sources':[result]}
    try:
        with closing(sqlite3.connect(args.db.resolve().as_uri()+'?mode=ro',uri=True)) as db:
            result['existing']=db.execute('SELECT count(*) FROM standards WHERE source=?',(SOURCE,)).fetchone()[0]
        rows=parse(args.input_pdf.read_bytes(),out) if args.input_pdf else extract(out);result['found']=len(rows)
        changed,stats=prepare(args.db,out,rows);result.update(stats,status='validated',final_count=len(rows))
        report.update(eligible=True,changed=changed)
        dump(out/'approval.json',{'source':SOURCE,'adapter_id':identifier})
    except Exception as exc:
        result.update(status='blocked; existing retained',error=str(exc))
        for name in ('public.sqlite3','search-index.json.gz','approval.json'): (out/name).unlink(missing_ok=True)
    dump(out/'update-report.json',report);print(json.dumps(report,ensure_ascii=False,indent=2),flush=True)

if __name__=='__main__': main()



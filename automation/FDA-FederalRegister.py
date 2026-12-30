"""Incrementally monitor FDA guidance availability via the Federal Register."""
from __future__ import annotations
import argparse, difflib, gzip, io, json, re, sqlite3, time, unicodedata
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlencode, urljoin, urlsplit
from urllib.request import Request, urlopen
from urllib.error import HTTPError, URLError
from bs4 import BeautifulSoup

API = 'https://www.federalregister.gov/api/v1/documents'
FDA = 'https://www.fda.gov/regulatory-information/search-fda-guidance-documents/'
SOURCE = 'Guidance_FDA.csv'
AGENCY = 'food-and-drug-administration'
UA = 'Standards-Selector FDA guidance catalogue monitor (public metadata)'
MAX_BYTES = 30 * 1024 * 1024
STOP = {'a','an','the','to','of','for','in','on','by','with','and','or','at','from'}
FDA_UNAVAILABLE = False

def clean(s):
    return ' '.join(str(s or '').split())

def parts(s):
    # The title before the first genuine guidance suffix; preserve colons inside titles.
    s = clean(s)
    s = re.split(r'\s*[;|:]\s*(?:(?:draft|final|revised)\s+)?guidance\b',s, maxsplit=1, flags=re.I)[0]
    s = re.sub(r'\s*\[(?:Federal Register notice|Draft Guidance|Final Guidance)\]\s*$', '', s, flags=re.I)
    return s.strip(' ;|:')

def norm(s):
    return ' '.join(re.findall(r'[a-z0-9]+',unicodedata.normalize('NFKD',parts(s)).encode('ascii','ignore').decode().lower()))

def status_of(s):
    return 'Draft' if re.search(r'\bdraft\s+guidance\b',s,re.I) else 'Final' if re.search(r'\bfinal\s+guidance\b',s,re.I) else ''

def secure(url, hosts):
    u=urlsplit(url)
    return u.scheme=='https' and u.hostname in hosts and not u.username and not u.password and u.port in (None,443)

def fda_page(url):
    return secure(url, {'www.fda.gov','fda.gov'}) and urlsplit(url).path.startswith(urlsplit(FDA).path) and urlsplit(url).path.rstrip('/') != urlsplit(FDA).path.rstrip('/') 

def get(url, hosts, limit=MAX_BYTES):
    if not secure(url,hosts): raise ValueError('Unexpected public URL: '+url)
    for attempt in range(3):
        time.sleep(0.5)
        try:
            with urlopen(Request(url,headers={'User-Agent':UA,'Accept':'*/*'}),timeout=35) as r:
                if not secure(r.geturl(),hosts): raise ValueError('Unexpected redirect: '+r.geturl())
                data=r.read(limit+1)
                if len(data)>limit: raise ValueError('Response exceeds size limit')
                return data
        except HTTPError as exc:
            if exc.code not in (429,500,502,503,504) or attempt==2: raise
            delay=exc.headers.get('Retry-After','')
            time.sleep(min(60,int(delay)) if delay.isdigit() else 3*(2**attempt))
        except (URLError,TimeoutError):
            if attempt==2: raise
            time.sleep(3*(2**attempt))

def api_json(url):
    return json.loads(get(url,{'www.federalregister.gov','federalregister.gov'}))

def collect(start,end,reader=api_json):
    params={'conditions[agencies][]':AGENCY,'conditions[term]':'guidance',
            'conditions[type][]':'NOTICE','conditions[publication_date][gte]':start.isoformat(),
            'conditions[publication_date][lte]':end.isoformat(),'order':'newest','per_page':100}
    seen={}; expected=None
    for page in range(1,101):
        data=reader(API+'.json?'+urlencode(dict(params,page=page)))
        if not isinstance(data.get('results'),list) or type(data.get('count')) is not int:
            raise ValueError('Unexpected Federal Register response')
        if expected is None: expected=data['count']
        if data['count']!=expected: raise ValueError('Federal Register result count changed during pagination; retry')
        for row in data['results']:
            doc=row.get('document_number','')
            if not re.fullmatch(r'\d{4}-\d{4,6}',doc) or doc in seen: raise ValueError('Invalid or duplicate notice number: '+doc)
            if not any(a.get('slug')==AGENCY or a.get('id')==199 for a in row.get('agencies',[])): raise ValueError('Unexpected agency')
            if row.get('type')!='Notice' or not start<=date.fromisoformat(row['publication_date'])<=end: raise ValueError('Unexpected notice type/date')
            u=row.get('html_url','')
            if not secure(u,{'www.federalregister.gov','federalregister.gov'}) or '/'+doc+'/' not in u: raise ValueError('Unexpected notice link')
            seen[doc]=row
        print(f'Federal Register page {page}: {len(seen)}/{expected} notices',flush=True)
        if not data.get('next_page_url'):
            if len(seen)!=expected: raise ValueError('Incomplete Federal Register query')
            return sorted(seen.values(),key=lambda x:(x['publication_date'],x['document_number']),reverse=True)
        if not data['results']: raise ValueError('Empty intermediate page')
    raise ValueError('Pagination limit exceeded; shorten date range')

def classify(row):
    title=clean(row.get('title')); abstract=clean(row.get('abstract'))
    tail=title.split(';')
    if re.search(r'\bwithdraw(?:al|n|ing)?\b|\bsupersed(?:e[ds]?|ing)\b',title,re.I) and re.search(r'\bguidance\b',title,re.I):
        return 'review'
    if len(tail)<3 or not re.fullmatch(r'\s*Availability\.?\s*',tail[-1],re.I): return ''
    if not re.match(r'\s*(?:(?:draft|final|revised)\s+)?guidance\b',tail[-2],re.I): return ''
    if not re.search(r'\b(?:announc\w*|issu\w*|mak\w*)\b.{0,100}\b(?:availability|guidance)\b',abstract,re.I): return 'review'
    explicit=re.search(r'\b(draft|final)\s+guidance\b',abstract[:450],re.I)
    status=status_of(tail[-2]) or (explicit.group(1).title() if explicit else '')
    return status or 'review'

def slug(s):
    return '-'.join(w for w in norm(s).split() if w not in STOP)[:100].rstrip('-')

def validated_fda(html, row, status):
    soup=BeautifulSoup(html,'html.parser')
    h=soup.find('h1')
    if not h or norm(h.get_text(' ',strip=True))!=norm(row['title']): return None
    text=clean(soup.get_text(' ',strip=True))
    # A link back to the exact FR announcement is strong version evidence.
    exact=any('/'+row['document_number']+'/' in str(a.get('href','')) and 'federalregister.gov' in str(a.get('href','')) for a in soup.find_all('a'))
    pdfs=[]
    for a in soup.find_all('a',href=True):
        u=urljoin(FDA,a['href'])
        label=clean(a.get_text(' ',strip=True))
        if secure(u,{'www.fda.gov','fda.gov'}) and re.search(r'/media/\d+/download(?:$|\?)',u) and 'guidance' in label.lower() and 'download' in label.lower() and not (status=='Final' and 'draft' in label.lower()):
            pdfs.append(u)
    if not exact or not re.search(r'\b'+status+r'\b',text,re.I): return None
    return list(dict.fromkeys(pdfs))

def verified_pdf(url,row,status):
    # Never publish a PDF just because it has a download link.
    from pypdf import PdfReader
    data=get(url,{'www.fda.gov','fda.gov'})
    if not data.startswith(b'%PDF-'): return False
    pdf=PdfReader(io.BytesIO(data))
    text=clean(' '.join((p.extract_text() or '') for p in pdf.pages[:2]))
    target=norm(row['title']); actual=' '.join(re.findall(r'[a-z0-9]+',text.lower()))
    if target not in actual: return False
    if status=='Final' and re.search(r'\bdraft\s+(?:guidance|for|not)',text[:2200],re.I): return False
    if status=='Draft' and not re.search(r'\bdraft\b',text[:2200],re.I): return False
    d=date.fromisoformat(row['publication_date'])
    return bool(re.search(r'\b'+d.strftime('%B')+r'\s+'+str(d.year)+r'\b',text[:4000],re.I))

def resolve(row,status,existing_url='',previous=None):
    global FDA_UNAVAILABLE
    result={'guidance_url':'','guidance_pdf':'','docket':'','resolution':'Federal Register notice'}
    try:
        detail=api_json(API+'/'+row['document_number']+'.json')
        if detail.get('document_number')!=row['document_number']: raise ValueError('Detail number mismatch')
        docket=' '.join(str(x) for x in (detail.get('docket_ids') or []))+' '+str(detail.get('docket_id') or '')
        m=re.search(r'\bFDA-\d{4}-[A-Z]-\d{4,6}\b',docket,re.I)
        if m: result['docket']=m.group().upper()
        direct=[]
        body=detail.get('body_html_url')
        if isinstance(body,str) and secure(body,{'www.federalregister.gov','federalregister.gov'}):
            try:
                soup=BeautifulSoup(get(body,{'www.federalregister.gov','federalregister.gov'}),'html.parser')
                direct=[a['href'] for a in soup.find_all('a',href=True) if fda_page(a['href'])]
            except Exception as exc: print('Notice body unavailable:',exc,flush=True)
    except Exception as exc:
        print('Notice details unavailable:',exc,flush=True); direct=[]
    if previous and previous.get('guidance_url'):
        # Keep already validated evidence; retry only a missing PDF.
        result.update({k:previous[k] for k in ('guidance_url','guidance_pdf','resolution')})
        if not result['docket']: result['docket']=previous.get('docket','')
        if result['guidance_pdf']: return result
    if FDA_UNAVAILABLE: return result
    candidates=list(dict.fromkeys([u for u in [existing_url]+direct+[FDA+slug(row['title']),FDA+slug(row['title'])+'-guidance-industry'] if fda_page(u)]))[:4]
    for candidate in candidates:
        try:
            html=get(candidate,{'www.fda.gov','fda.gov'})
            pdfs=validated_fda(html,row,status)
            if pdfs is None: continue
            result.update(guidance_url=candidate,resolution='FDA guidance page')
            for pdf in pdfs[:2]:
                try:
                    if verified_pdf(pdf,row,status):
                        result['guidance_pdf']=pdf; result['resolution']='FDA guidance page and validated PDF'; break
                except Exception as exc: print('PDF not validated:',exc,flush=True)
            return result
        except HTTPError as exc:
            if exc.code in (401,403,429) or 'apology_objects' in exc.geturl():
                FDA_UNAVAILABLE=True; print('FDA access blocked; keeping Federal Register links',flush=True); break
            if exc.code!=404: print('FDA page unavailable:',exc,flush=True)
        except Exception as exc: print('FDA page unavailable:',exc,flush=True)
    return result

def prepare(db,output,rows,resolver=resolve):
    count={'notices':len(rows),'new':0,'updated':0,'matched':0,'ignored':0,'review':0,'audit_changed':0}
    reports=[]; seen=set()
    target=output/'public.sqlite3'
    with closing(sqlite3.connect(db.resolve().as_uri()+'?mode=ro',uri=True)) as old, closing(sqlite3.connect(target)) as con:
        if old.execute('PRAGMA quick_check').fetchall()!=[('ok',)]: raise ValueError('Input SQLite integrity failed')
        old.backup(con)
        all_rows=con.execute('SELECT id,title,link,abstract FROM standards WHERE source=?',(SOURCE,)).fetchall()
        if not all_rows: raise ValueError('Existing FDA baseline missing')
        original_nonfda=con.execute('SELECT count(*) FROM standards WHERE source<>?',(SOURCE,)).fetchone()[0]
        total_before=con.execute('SELECT count(*) FROM standards').fetchone()[0]
        con.execute('CREATE TABLE IF NOT EXISTS fda_fr_monitor(document_number TEXT PRIMARY KEY, publication_date TEXT NOT NULL, title_key TEXT NOT NULL, status TEXT NOT NULL, record_id INTEGER NOT NULL, payload TEXT NOT NULL)')
        existing={}
        for item in all_rows: existing.setdefault(norm(item[1]),[]).append(item)
        for row in rows:
            st=classify(row); doc=row['document_number']; key=norm(row['title'])
            entry={'document_number':doc,'publication_date':row['publication_date'],'title':row['title'],'notice_url':row['html_url']}
            if not st: count['ignored']+=1; continue
            if st=='review' or not key:
                count['review']+=1; reports.append(dict(entry,action='Manual review: withdrawal, unclear status or other change')); continue
            if key in seen:
                count['ignored']+=1; continue
            seen.add(key)
            matches=existing.get(key,[])
            if len(matches)>1:
                count['review']+=1; reports.append(dict(entry,action='Multiple existing titles; retained unchanged')); continue
            if not matches:
                near=difflib.get_close_matches(key,existing.keys(),n=2,cutoff=0.94)
                if near:
                    count['review']+=1; reports.append(dict(entry,action='Similar existing title; review to avoid duplicate',possible_matches=[existing[x][0][1] for x in near])); continue
            prior=con.execute('SELECT document_number,publication_date,status,payload FROM fda_fr_monitor WHERE title_key=? ORDER BY publication_date DESC,document_number DESC LIMIT 1',(key,)).fetchone()
            if prior and (row['publication_date'],doc)<(prior[1],prior[0]):
                count['ignored']+=1; continue
            previous=json.loads(prior[3]) if prior and prior[0]==doc else None
            match=matches[0] if matches else None
            if match and st=='Draft' and status_of(match[1])!='Draft' and not (prior and prior[2]=='Draft'):
                count['review']+=1; reports.append(dict(entry,action='Draft notice matched existing non-draft/unknown record; retained')); continue
            if match and st=='Final' and status_of(match[1])=='Draft' and not re.search(r'\bfinaliz(?:es|ing|ed)\b|\bsupersed(?:es|ing|ed)\b',row.get('abstract',''),re.I):
                count['review']+=1; reports.append(dict(entry,action='Draft/final transition not explicit; retained')); continue
            resolved=resolver(row,st,match[2] if match else '',previous)
            entry.update(status=st,notice_pdf=row.get('pdf_url',''),**resolved)
            if resolved.get('docket'): entry['docket_url']='https://www.regulations.gov/docket/'+resolved['docket']
            # Notice link is a trustworthy fallback; marked as such, never presented as the actual FDA PDF.
            link=resolved.get('guidance_url') or row['html_url']
            title=parts(row['title'])+' | '+st+' Guidance'+(' [Federal Register notice]' if not resolved.get('guidance_url') else '')
            abstract='Federal Register publication '+row['publication_date']+'; '+doc+'. '+clean(row.get('abstract'))
            if resolved.get('guidance_pdf'): abstract+=' Verified FDA PDF: '+resolved['guidance_pdf']
            if not match:
                ident=con.execute('INSERT INTO standards(acronym,designation,title,abstract,link,source) VALUES (?,?,?,?,?,?)',('FDA','Guidance',title,abstract,link,SOURCE)).lastrowid
                existing[key]=[(ident,title,link,abstract)]
                count['new']+=1; action='New'
            else:
                ident,old_title,old_link,old_abstract=match
                promote=st=='Final' and status_of(old_title)=='Draft'
                upgrade='[Federal Register notice]' in old_title and bool(resolved.get('guidance_url'))
                verified_replacement=bool(resolved.get('guidance_url')) and old_link!=resolved['guidance_url']
                # Do not replace a legitimate existing FDA page with a guessed URL or generic notice,
                # except when a documented final revision replaces an explicitly labelled draft.
                if promote or upgrade or verified_replacement:
                    con.execute('UPDATE standards SET title=?,abstract=?,link=? WHERE id=?',(title,abstract,link,ident))
                    existing[key]=[(ident,title,link,abstract)]
                    count['updated']+=1; action='Updated'
                else:
                    count['matched']+=1; action='Existing record retained'
            payload=json.dumps(entry,ensure_ascii=False,sort_keys=True)
            old_payload=con.execute('SELECT payload,record_id FROM fda_fr_monitor WHERE document_number=?',(doc,)).fetchone()
            if old_payload!=(payload,ident):
                con.execute('INSERT OR REPLACE INTO fda_fr_monitor VALUES (?,?,?,?,?,?)',(doc,row['publication_date'],key,st,ident,payload))
                count['audit_changed']+=1
            reports.append(dict(entry,action=action))
        total_after=con.execute('SELECT count(*) FROM standards').fetchone()[0]
        if total_after!=total_before+count['new'] or con.execute('SELECT count(*) FROM standards WHERE source<>?',(SOURCE,)).fetchone()[0]!=original_nonfda:
            raise ValueError('SQLite row reconciliation failed')
        changed=bool(count['new']+count['updated']+count['audit_changed'])
        if changed:
            stamp=datetime.now(timezone.utc).isoformat()
            con.execute('INSERT OR REPLACE INTO metadata VALUES (?,?)',('exported_utc',stamp))
        else:
            stamp=con.execute("SELECT value FROM metadata WHERE key='exported_utc'").fetchone()[0]
        con.commit()
        if con.execute('PRAGMA integrity_check').fetchall()!=[('ok',)]: raise ValueError('Output SQLite integrity failed')
        index={'format':1,'exported':stamp,'rows':[list(r) for r in con.execute("SELECT id,acronym,designation,title,'',link,source FROM standards ORDER BY id")]}
    (output/'search-index.json.gz').write_bytes(gzip.compress(json.dumps(index,ensure_ascii=False,separators=(',',':')).encode(),mtime=0))
    return dict(count,eligible=True,changed=changed,total_before=total_before,total_after=total_after,records=reports)

def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--db',type=Path,required=True); p.add_argument('--output',type=Path,required=True)
    p.add_argument('--days',type=int,default=30)
    a=p.parse_args()
    if not 1<=a.days<=365: p.error('--days must be 1–365')
    if not a.db.is_file(): p.error('Input SQLite not found')
    a.output.mkdir(parents=True,exist_ok=False)
    try:
        end=datetime.now(timezone.utc).date(); start=end-timedelta(days=a.days-1)
        rows=collect(start,end)
        report=prepare(a.db,a.output,rows)
        report.update(from_date=start.isoformat(),to_date=end.isoformat())
        (a.output/'update-report.json').write_text(json.dumps(report,indent=2,ensure_ascii=False),encoding='utf-8')
        print(json.dumps({k:v for k,v in report.items() if k!='records'},indent=2))
    except Exception as exc:
        for f in ('public.sqlite3','search-index.json.gz'): (a.output/f).unlink(missing_ok=True)
        (a.output/'update-report.json').write_text(json.dumps({'eligible':False,'error':str(exc)},indent=2),encoding='utf-8')
        raise

if __name__=='__main__': main()


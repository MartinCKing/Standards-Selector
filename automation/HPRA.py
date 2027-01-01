"""HPRA medical-device guidance metadata from the official article, not navigation."""
from __future__ import annotations
import argparse, datetime as dt, gzip, json, re, sqlite3
from pathlib import Path
from urllib.parse import urljoin, urlsplit, unquote
from bs4 import BeautifulSoup
from AuthorityCatalogue import Fetcher, clean, dump, canonical, FIELDS, INACTIVE

NAME='HPRA'
SOURCE='Guidance_HPRA.csv'
URL='https://www.hpra.ie/regulation/medical-devices/documents-and-guidance/guidance-documents'
HEADING=re.compile(r'^Guidance documents\s*[-–—]\s*medical devices$',re.I)
PATH=re.compile(r'^/data/docs/default-source/external-guidance-document/([a-z]+-g\d+)-.+-v(\d+(?:\.\d+)*)\.pdf$',re.I)
INFO=re.compile(r'^PDF\s*:\s*[\d.,]+\s*(?:KB|MB|B)\s*\|\s*(\d{1,2}/\d{1,2}/\d{4})$',re.I)

def identity(link):
    u=urlsplit(link)
    if u.scheme!='https' or u.netloc!='assets.hpra.ie':raise ValueError('Unexpected HPRA PDF host')
    m=PATH.fullmatch(unquote(u.path))
    if not m:raise ValueError('Unexpected HPRA guidance PDF path: '+link)
    return m[1].upper(),m[2]

def version(v):return tuple(int(x) for x in v.split('.'))

def parse(raw):
    if isinstance(raw,bytes):
        try:raw=raw.decode('utf-8-sig')
        except UnicodeDecodeError:pass
    soup=BeautifulSoup(raw,'html.parser')
    headings=[x for x in soup.find_all('h1') if HEADING.fullmatch(clean(x.get_text(' ',strip=True)))]
    if len(headings)!=1:raise ValueError('Expected official HPRA medical device guidance heading')
    article=headings[0].find_parent('article')
    if article is None:raise ValueError('HPRA guidance article missing')
    rows={};excluded=[]
    for a in article.find_all('a',href=True):
        link=canonical(urljoin(URL,a['href']));u=urlsplit(link)
        path=unquote(u.path)
        if u.hostname!='assets.hpra.ie' or '/external-guidance-document' not in path.lower():continue
        if 'tracked' in path.lower() or 'tracked changes' in clean(a.get_text(' ',strip=True)).lower():
            excluded.append({'link':link,'reason':'tracked changes'});continue
        title_el=a.select_one('h2.title');info_el=a.select_one('.info')
        if not title_el or not info_el:raise ValueError('Missing guidance title or publication information: '+link)
        title=clean(title_el.get_text(' ',strip=True))
        if INACTIVE.search(title):
            excluded.append({'link':link,'title':title,'reason':'inactive or draft'});continue
        code,v=identity(link)
        m=INFO.fullmatch(clean(info_el.get_text(' ',strip=True)))
        if not m:raise ValueError('Unrecognised HPRA date: '+clean(info_el.get_text(' ',strip=True)))
        date=dt.datetime.strptime(m[1],'%d/%m/%Y').date().isoformat()
        if not title or len(title)>400:raise ValueError('Invalid HPRA title: '+link)
        r={'title':title,'link':link,'date':date,'code':code,'version':v}
        old=rows.get(code)
        if old:
            if old==r:continue
            if version(v)==version(old['version']):raise ValueError('Conflicting current document identity: '+code)
            if version(v)<version(old['version']):
                excluded.append({'link':link,'reason':'older listed version'});continue
            excluded.append({'link':old['link'],'reason':'older listed version'})
        rows[code]=r
    if len(rows)<3:raise ValueError('Only '+str(len(rows))+' current guidance cards; no update')
    return sorted(rows.values(),key=lambda r:(r['date'],r['code']),reverse=True),excluded

def validate(rows):
    if len(rows)<3 or len({r['code'] for r in rows})!=len(rows):raise ValueError('Incomplete/duplicate extraction')
    for r in rows:
        if identity(r['link'])!=(r['code'],r['version']) or INACTIVE.search(r['title']) or not r['title']:raise ValueError('Invalid staged HPRA row')
        if dt.date.fromisoformat(r['date']).isoformat()!=r['date']:raise ValueError('Invalid staged date')

def stage(dbpath,out,rows):
    src=sqlite3.connect(dbpath.resolve().as_uri()+'?mode=ro',uri=True)
    db=sqlite3.connect(out/'public.sqlite3')
    try:
        if src.execute('PRAGMA quick_check').fetchall()!=[('ok',)]:raise ValueError('Invalid input database')
        src.backup(db)
        old=db.execute(f'SELECT {FIELDS} FROM standards WHERE lower(source)=lower(?) ORDER BY id',(SOURCE,)).fetchall()
        other=db.execute(f'SELECT {FIELDS} FROM standards WHERE lower(source)<>lower(?) OR source IS NULL ORDER BY id',(SOURCE,)).fetchall()
        bycode={};unmanaged=[]
        for row in old:
            try:code,v=identity(row[5]);bycode.setdefault(code,[]).append((row,v))
            except (ValueError,TypeError):unmanaged.append(row)
        changed=[];warnings=[]
        for r in rows:
            previous=bycode.get(r['code'],[])
            if any(version(v)>version(r['version']) for _,v in previous):
                warnings.append({'code':r['code'],'reason':'existing version newer than catalogue; unchanged'});continue
            designation=f"{r['date']} | {r['code']} v{r['version']}"
            vals=(NAME,designation,r['title'],f"HPRA official medical-device guidance catalogue. Listed date: {r['date']}. Document reference: {r['code']}, version {r['version']}.",r['link'],SOURCE)
            if not previous:
                # Do not create a duplicate if a manual record already has the same title.
                matches=[x for x in unmanaged if clean(x[3]).casefold()==r['title'].casefold()]
                if len(matches)>1:
                    warnings.append({'code':r['code'],'reason':'multiple existing manual title matches; retained'});continue
                if matches:
                    keep=matches[0]
                    # A same-title record may have a different source/identity. Retain for review.
                    warnings.append({'code':r['code'],'reason':'manual title match; retained for review','existing_id':keep[0]});continue
                db.execute('INSERT INTO standards(acronym,designation,title,abstract,link,source) VALUES(?,?,?,?,?,?)',vals);changed.append({'new':r['code']})
            else:
                keep=max(previous,key=lambda x:(version(x[1]),x[0][5]==r['link']))[0]
                if tuple(keep[1:])!=vals:
                    db.execute('UPDATE standards SET acronym=?,designation=?,title=?,abstract=?,link=?,source=? WHERE id=?',(*vals,keep[0]));changed.append({'updated':r['code']})
                for oldrow,_ in previous:
                    if oldrow[0]!=keep[0]:
                        db.execute('DELETE FROM standards WHERE id=?',(oldrow[0],));changed.append({'removed_superseded_or_duplicate':oldrow[0]})
        if db.execute(f'SELECT {FIELDS} FROM standards WHERE lower(source)<>lower(?) OR source IS NULL ORDER BY id',(SOURCE,)).fetchall()!=other:raise ValueError('Unrelated records changed')
        for x in unmanaged:
            if db.execute(f'SELECT {FIELDS} FROM standards WHERE id=?',(x[0],)).fetchone()!=x:raise ValueError('Manual HPRA entry changed')
        if changed:db.execute("INSERT OR REPLACE INTO metadata(key,value) VALUES('exported_utc',?)",(dt.datetime.now(dt.timezone.utc).isoformat(),))
        db.commit()
        if db.execute('PRAGMA integrity_check').fetchall()!=[('ok',)]:raise ValueError('Output DB invalid')
        stamp=db.execute("SELECT value FROM metadata WHERE key='exported_utc'").fetchone()[0]
        idx={'format':1,'exported':stamp,'rows':[list(r) for r in db.execute("SELECT id,acronym,designation,title,'',link,source FROM standards ORDER BY id")]}
        blob=gzip.compress(json.dumps(idx,ensure_ascii=False,separators=(',',':')).encode(),mtime=0)
        (out/'search-index.json.gz').write_bytes(blob)
        if json.loads(gzip.decompress(blob))!=idx or max(len(blob),(out/'public.sqlite3').stat().st_size)>=95_000_000:raise ValueError('Index validation failed')
        return {'existing':len(old),'found':len(rows),'dated':len(rows),'changed':len(changed),'changes':changed,'review':warnings}
    finally:db.close();src.close()

def main():
    p=argparse.ArgumentParser();p.add_argument('--db',type=Path,default=Path('public.sqlite3'));p.add_argument('--output',type=Path,required=True);p.add_argument('--reference-dir',type=Path);p.add_argument('--replay',type=Path);a=p.parse_args()
    out=a.output;out.mkdir(parents=True,exist_ok=True)
    report={'eligible':False,'changed':0,'authority':NAME,'mode':'official medical-device guidance article; document identity and version','catalogues':[URL]}
    try:
        if a.replay:rows=json.loads(a.replay.read_text(encoding='utf8'))
        else:
            print('HPRA: extracting dated official guidance cards',flush=True)
            raw=(a.reference_dir/'page-1.html').read_bytes() if a.reference_dir else Fetcher().fetch(URL)
            (out/'page-1.html').write_bytes(raw)
            rows,excluded=parse(raw);dump(out/'excluded.json',excluded);report['excluded']=len(excluded)
        validate(rows);dump(out/'records.json',rows)
        report.update(stage(a.db,out,rows));report['eligible']=True
    except Exception as e:
        report['error']=str(e)
        for x in ('public.sqlite3','search-index.json.gz'):(out/x).unlink(missing_ok=True)
    dump(out/'update-report.json',report);print(json.dumps({k:v for k,v in report.items() if k not in ('changes','review')},ensure_ascii=False,indent=2));return 0 if report['eligible'] else 1

if __name__=='__main__':raise SystemExit(main())

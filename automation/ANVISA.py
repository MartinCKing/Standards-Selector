"""Official AnvisaLegis Lista de Guias: follow all listed years and reconcile current versions."""
from __future__ import annotations
import argparse, datetime as dt, gzip, json, re, sqlite3, unicodedata
from pathlib import Path
from urllib.parse import urljoin, urlsplit, parse_qs
from bs4 import BeautifulSoup
from AuthorityCatalogue import Fetcher, clean, dump, FIELDS, UA

HOST='anvisalegis.datalegis.net'
ROOT='https://'+HOST+'/action/ActionDatalegis.php?acao=abrirResenhaAnoData&cod_modulo=644&cod_menu=9486'
SOURCE='Guidance_ANVISA.csv'
ACTIVE={'vigente','vigente e aberto a contribuicao','vigente com alteracoes','ativo','ativa'}
INACTIVE={'revogado','revogada','revogador','revogadora','nao vigente','encerrado','encerrada','efeitos suspensos','suspenso','suspensa','tornado insubsistente','substituido','substituida','obsoleto','obsoleta','a entrar em vigor','minuta','rascunho'}
HEADER=re.compile(r'Guia\s*n\s*[º°o.]*\s*(\d+)\s*,?\s*de\s*(\d{1,2}/\d{1,2}/\d{4})(?:\s*[-–—]\s*vers[aã]o\s*(\d+(?:\.\d+)*))?',re.I)

def norm(s):return ' '.join(''.join(c for c in unicodedata.normalize('NFKD',clean(s).lower()) if not unicodedata.combining(c)).split())
def query(url):
    u=urlsplit(url)
    if u.scheme!='https' or u.hostname!=HOST or u.username or u.password or u.path!='/action/ActionDatalegis.php':raise ValueError('Unexpected AnvisaLegis URL: '+url)
    q=parse_qs(u.query)
    if any(len(v)!=1 for v in q.values()):raise ValueError('Ambiguous URL: '+url)
    return {k:v[0] for k,v in q.items()}

def year_links(raw):
    s=BeautifulSoup(raw,'html.parser');years={}
    for a in s.find_all('a',href=True):
        if not re.fullmatch(r'20\d{2}',clean(a.get_text(' ',strip=True))):continue
        url=urljoin(ROOT,a['href'])
        try:q=query(url)
        except ValueError:continue
        if q.get('acao')!='abrirResenhaAnoData' or q.get('cod_modulo')!='644' or q.get('cod_menu')!='9486' or q.get('ano')!=clean(a.get_text(' ',strip=True)):continue
        y=int(q['ano'])
        if y<2010 or y>dt.datetime.now(dt.timezone.utc).year+1:raise ValueError('Unexpected guide year')
        if y in years and years[y]!=url:raise ValueError('Multiple URLs for guide year')
        years[y]=url
    if not years:raise ValueError('No official Lista de Guias year links')
    return dict(sorted(years.items(),reverse=True))

def guide_id(link):
    q=query(link)
    if q.get('acao')!='abrirTextoAto' or q.get('tipo')!='GUI' or not q.get('numeroAto','').isdigit() or not re.fullmatch(r'20\d{2}',q.get('valorAno','')):raise ValueError('Invalid guide document link: '+link)
    return int(q['numeroAto']),int(q['valorAno'])

def page_count(s):
    node=s.select_one('#selectPaginas')
    m=re.search(r'\b(\d[\d.]*)\s*-\s*(\d[\d.]*)\s+de\s+(\d[\d.]*)\s+itens?\b',node.get_text(' ',strip=True) if node else '',re.I)
    return tuple(int(x.replace('.','')) for x in m.groups()) if m else None

def parse_year(raw,year,url,expected_years):
    if set(year_links(raw))!=set(expected_years):raise ValueError(f'{year}: year menu changed or partial response')
    s=BeautifulSoup(raw,'html.parser');cards=s.select('article.ato');out=[];seen=set()
    if not cards:raise ValueError(f'{year}: no guide cards')
    # Each observed year fits on one page. Verify its official item count.
    pages=[clean(x.get_text(' ',strip=True)) for x in s.select('#fieldPage option')]
    if pages!=['1'] or page_count(s)!=(1,len(cards),len(cards)):
        raise ValueError(f'{year}: incomplete or multi-page year; cards={len(cards)}, count={page_count(s)}, pages={pages}')
    for card in cards:
        a=card.select_one('.ementa a[href]');status=card.select_one('.ico-situacao')
        if not a or not status:raise ValueError(f'{year}: malformed guide card')
        link=urljoin(url,a['href']);number,link_year=guide_id(link)
        strong=a.find('strong');title=a.find('p')
        if not strong or not title:raise ValueError(f'{year}: missing guide title/header')
        heading=clean(strong.get_text(' ',strip=True));m=HEADER.search(heading)
        if not m:raise ValueError(f'{year}: unrecognised guide heading: {heading[:120]}')
        n=int(m[1]);d=dt.datetime.strptime(m[2],'%d/%m/%Y').date();version=m[3] or ''
        if number!=n or year!=link_year or d.year!=year:raise ValueError(f'{year}: guide number/year mismatch')
        if link in seen:raise ValueError(f'{year}: repeated guide link')
        seen.add(link);st=clean(status.get('title') or status.get_text(' ',strip=True));st_norm=norm(st)
        if st_norm not in ACTIVE|INACTIVE:raise ValueError(f'{year}: unknown validity status: {st}')
        title_text=clean(title.get_text(' ',strip=True))
        if len(title_text)<5:raise ValueError(f'{year}: empty guide title')
        out.append(dict(number=n,year=year,version=version,date=d.isoformat(),title=title_text,link=link,status=st,active=st_norm in ACTIVE,catalogue=url))
    return out

def version_key(r):return tuple(int(x) for x in r['version'].split('.')) if r['version'] else (0,)
def choose_current(rows):
    current={};excluded=[]
    for r in rows:
        if not r['active']:excluded.append(r);continue
        n=r['number'];prior=current.get(n)
        if prior:
            if version_key(r)==version_key(prior) and r['date']==prior['date'] and r['link']!=prior['link']:raise ValueError(f'Conflicting current guide identity {n}')
            if (version_key(r),r['date'])<=(version_key(prior),prior['date']):excluded.append(r);continue
            excluded.append(prior)
        current[n]=r
    if not current:raise ValueError('No current guides in complete year inventory')
    return list(current.values()),excluded

def validate_replay(data):
    years=data['years'];rows=data['rows']
    if not years or len(set(years))!=len(years) or not rows:raise ValueError('Empty or duplicate year inventory')
    if set(years)!={r['year'] for r in rows}:raise ValueError('Staged rows lack year coverage')
    if data.get('counts')!={str(y):sum(r['year']==y for r in rows) for y in years}:raise ValueError('Staged year totals mismatch')
    seen=set()
    for r in rows:
        if guide_id(r['link'])!=(r['number'],r['year']):raise ValueError('Staged link mismatch')
        if r['link'] in seen:raise ValueError('Duplicate staged guide')
        seen.add(r['link'])
        if dt.date.fromisoformat(r['date']).year!=r['year']:raise ValueError('Staged date mismatch')
        st=norm(r['status'])
        if st not in ACTIVE|INACTIVE or r['active']!=(st in ACTIVE):raise ValueError('Staged status mismatch')
        if not r['title'].strip() or (r['version'] and not re.fullmatch(r'\d+(?:\.\d+)*',r['version'])):raise ValueError('Invalid staged metadata')
    return choose_current(rows)

def stage(dbpath,out,rows):
    src=sqlite3.connect(dbpath.resolve().as_uri()+'?mode=ro',uri=True);db=sqlite3.connect(out/'public.sqlite3')
    try:
        if src.execute('PRAGMA quick_check').fetchall()!=[('ok',)]:raise ValueError('Input database corrupt')
        src.backup(db)
        old=db.execute(f'SELECT {FIELDS} FROM standards WHERE lower(source)=lower(?) ORDER BY id',(SOURCE,)).fetchall()
        other=db.execute(f'SELECT {FIELDS} FROM standards WHERE lower(source)<>lower(?) OR source IS NULL ORDER BY id',(SOURCE,)).fetchall()
        managed={};unmanaged=[]
        for r in old:
            try:n,_=guide_id(r[5]);managed.setdefault(n,[]).append(r)
            except ValueError:unmanaged.append(r)
        changed=0;changes=[];new_numbers=set()
        for r in rows:
            n=r['number'];new_numbers.add(n);version=' - versão '+r['version'] if r['version'] else ''
            des=f"{r['date']} | Guia nº {n}{version}"
            values=('ANVISA',des,r['title'],f"Official AnvisaLegis Lista de Guias. Status: {r['status']}. Publication date: {r['date']}.",r['link'],SOURCE)
            prev=managed.get(n,[])
            if not prev:
                db.execute('INSERT INTO standards(acronym,designation,title,abstract,link,source) VALUES(?,?,?,?,?,?)',values);changed+=1;changes.append({'new':n})
            else:
                keep=next((x for x in prev if x[5]==r['link']),prev[0])
                if tuple(keep[1:])!=values:db.execute('UPDATE standards SET acronym=?,designation=?,title=?,abstract=?,link=?,source=? WHERE id=?',(*values,keep[0]));changed+=1;changes.append({'updated':n})
                for x in prev:
                    if x[0]!=keep[0]:db.execute('DELETE FROM standards WHERE id=?',(x[0],));changed+=1;changes.append({'removed_duplicate':x[0]})
        for n,prev in managed.items():
            if n not in new_numbers:
                for x in prev:db.execute('DELETE FROM standards WHERE id=?',(x[0],));changed+=1;changes.append({'removed_not_current':n})
        if db.execute(f'SELECT {FIELDS} FROM standards WHERE lower(source)<>lower(?) OR source IS NULL ORDER BY id',(SOURCE,)).fetchall()!=other:raise ValueError('Unrelated rows changed')
        for x in unmanaged:
            if db.execute(f'SELECT {FIELDS} FROM standards WHERE id=?',(x[0],)).fetchone()!=x:raise ValueError('Non-AnvisaLegis historical record changed')
        if changed:db.execute("INSERT OR REPLACE INTO metadata(key,value) VALUES('exported_utc',?)",(dt.datetime.now(dt.timezone.utc).isoformat(),))
        db.commit()
        if db.execute('PRAGMA integrity_check').fetchall()!=[('ok',)]:raise ValueError('Output integrity check failed')
        stamp=db.execute("SELECT value FROM metadata WHERE key='exported_utc'").fetchone()[0]
        index={'format':1,'exported':stamp,'rows':[list(r) for r in db.execute("SELECT id,acronym,designation,title,'',link,source FROM standards ORDER BY id")]}
        blob=gzip.compress(json.dumps(index,ensure_ascii=False,separators=(',',':')).encode(),mtime=0);(out/'search-index.json.gz').write_bytes(blob)
        if json.loads(gzip.decompress(blob))!=index or max(len(blob),(out/'public.sqlite3').stat().st_size)>=95_000_000:raise ValueError('Fast index/size validation failed')
        return dict(changed=changed,found=len(rows),existing=len(old),unmanaged_retained=len(unmanaged),changes=changes)
    finally:db.close();src.close()

def main():
    p=argparse.ArgumentParser();p.add_argument('--db',type=Path,default=Path('public.sqlite3'));p.add_argument('--output',type=Path,required=True);p.add_argument('--reference-dir',type=Path);p.add_argument('--replay',type=Path);a=p.parse_args();out=a.output;out.mkdir(parents=True,exist_ok=True)
    report={'eligible':False,'changed':0,'authority':'ANVISA','mode':'official AnvisaLegis guide year catalogue','years':{}}
    try:
        if a.replay:data=json.loads(a.replay.read_text(encoding='utf-8'))
        else:
            fetch=Fetcher()
            def read(url,filename):
                raw=(a.reference_dir/filename).read_bytes() if a.reference_dir else fetch.fetch(url)
                # A successful permitted HTTP response may be just the JavaScript shell.
                # Use an ordinary browser only to render that public page, never to evade a denial.
                if not a.reference_dir:
                    soup=BeautifulSoup(raw,'html.parser')
                    need_render=not soup.select_one('a[href*="abrirResenhaAnoData"][href*="ano="]') or (filename!='index.html' and (not soup.select_one('article.ato') or page_count(soup) is None or not soup.select_one('#fieldPage option')))
                    if need_render:
                        heading=clean(soup.title.get_text(' ',strip=True)) if soup.title else ''
                        if re.search(r'forbidden|access denied|captcha|just a moment',heading,re.I):raise ValueError('Publisher denial; stopping')
                        from playwright.sync_api import sync_playwright
                        with sync_playwright() as pw:
                            browser=pw.chromium.launch(headless=True)
                            try:
                                page=browser.new_page(user_agent=UA)
                                response=page.goto(url,wait_until='domcontentloaded',timeout=60000)
                                if response is None or response.status>=400 or urlsplit(page.url).hostname!=HOST:raise ValueError('Browser catalogue response denied or redirected')
                                page.locator('a[href*="abrirResenhaAnoData"][href*="ano="]').first.wait_for(state='attached',timeout=30000)
                                if filename!='index.html':
                                    page.locator('article.ato').first.wait_for(state='attached',timeout=30000)
                                    page.locator('#fieldPage option').first.wait_for(state='attached',timeout=30000)
                                    page.wait_for_function(r"() => /\b\d[\d.]*\s*-\s*\d[\d.]*\s+de\s+\d[\d.]*\s+itens?\b/i.test(document.querySelector('#selectPaginas')?.innerText || '')",timeout=30000)
                                raw=page.content().encode('utf-8')
                            finally:browser.close()
                (out/filename).write_bytes(raw);return raw
            root=read(ROOT,'index.html');years=year_links(root);rows=[]
            print('ANVISA year inventory: '+', '.join(map(str,years)),flush=True)
            for i,(year,url) in enumerate(years.items(),1):
                raw=read(url,f'{year}.html');batch=parse_year(raw,year,url,years);rows.extend(batch)
                report['years'][str(year)]={'listed':len(batch),'current':sum(r['active'] for r in batch)}
                print(f'ANVISA {i}/{len(years)}: {year}, {len(batch)} guides, {sum(r["active"] for r in batch)} current',flush=True)
            data={'years':list(years),'counts':{str(y):report['years'][str(y)]['listed'] for y in years},'rows':rows}
        current,excluded=validate_replay(data)
        # Guard against a partial or unexpectedly shrunken official catalogue before deletion.
        with sqlite3.connect(a.db.resolve().as_uri()+'?mode=ro',uri=True) as db:
            prior=[]
            for (link,) in db.execute('SELECT link FROM standards WHERE lower(source)=lower(?)',(SOURCE,)):
                try:prior.append(guide_id(link)[0])
                except ValueError:pass
        if prior and len(current)<len(set(prior))*0.8:raise ValueError('Current guide count dropped by more than 20%; review required')
        dump(out/'records.json',data);dump(out/'current-guides.json',current);dump(out/'excluded-guides.json',excluded)
        report.update(stage(a.db,out,current));report.update(eligible=True,excluded=len(excluded),total_listed=len(data['rows']))
    except Exception as e:
        report['error']=str(e)
        for f in ('public.sqlite3','search-index.json.gz'):(out/f).unlink(missing_ok=True)
    dump(out/'update-report.json',report);print(json.dumps({k:v for k,v in report.items() if k!='changes'},ensure_ascii=False,indent=2));return 0 if report['eligible'] else 1

if __name__=='__main__':raise SystemExit(main())

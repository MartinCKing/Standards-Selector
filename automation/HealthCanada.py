"""Health Canada: structured public guidance tables, one record per document URL."""
from __future__ import annotations
import argparse, datetime as dt, json, re
from collections import defaultdict
from pathlib import Path
from urllib.parse import urljoin, urlsplit
from bs4 import BeautifulSoup
from AuthorityCatalogue import Fetcher, canonical, clean, dump, stage, INACTIVE, NOISE

NAME='HealthCanada'
URLS=[
    'https://www.canada.ca/en/health-canada/services/drugs-health-products/medical-devices/application-information/guidance-documents.html',
    'https://www.canada.ca/en/health-canada/services/drugs-health-products/drug-products/applications-submissions/guidance-documents.html',
]
PATH=re.compile(r'^/en/health-canada/services/drugs-health-products/(?:medical-devices|drug-products)/.*guidance-documents/[^?]+\.html$',re.I)
TYPES={'guidance':'Guidance','guide':'Guidance','guidelines':'Guidance','guidance - summary':'Guidance','notice':'Notice','policy':'Policy','regulation':'Regulation'}
TITLE_TYPE=re.compile(r'\b(?:GUI|GN|GL|TR|POL)[- ]?\d{1,4}(?:[- ]?R\d{1,3})?\b',re.I)

def valid_url(link):
    u=urlsplit(link)
    return u.scheme=='https' and u.netloc=='www.canada.ca' and not u.query and bool(PATH.fullmatch(u.path))

def parse_date(raw):
    raw=clean(raw)
    if not raw or raw.casefold() in {'n/a','na','not applicable','-','—'}:return ''
    try:return dt.date.fromisoformat(raw).isoformat()
    except ValueError:raise ValueError('Unrecognised catalogue Date cell: '+raw)

def parse(raw,url):
    soup=BeautifulSoup(raw,'html.parser')
    main=soup.select_one('main,[role=main],#main-content') or soup.body or soup
    tables=[]
    for table in main.find_all('table'):
        h=table.find('thead')
        headers=[clean(x.get_text(' ',strip=True)).casefold() for x in (h or table).find_all('th')]
        if not {'subject','title','type'}<=set(headers):continue
        tables.append((table,headers))
    if len(tables)!=1:raise ValueError(f'Expected one official Subject/Title/Type table on {url}; got {len(tables)}')
    table,headers=tables[0];rows=[];excluded=[];listed=0
    for tr in table.find_all('tr'):
        cells=tr.find_all('td',recursive=False)
        if not cells:continue
        listed+=1
        if len(cells)!=len(headers):raise ValueError('Unexpected catalogue table row structure: '+url)
        tc=cells[headers.index('title')]
        cell_title=clean(tc.get_text(' ',strip=True))
        typ=clean(cells[headers.index('type')].get_text(' ',strip=True))
        named=[]
        for anchor in tc.find_all('a',href=True):
            link=canonical(urljoin(url,anchor['href']))
            if not valid_url(link):continue
            title=clean(anchor.get_text(' ',strip=True))
            if not title:
                # Live publisher HTML contains an empty anchor to another document.
                # Never give it the neighbouring document title.
                excluded.append({'title':'','link':link,'reason':'unnamed anchor; use its own named listing','cell_title':cell_title})
                continue
            named.append((link,title))
        distinct={link for link,_ in named}
        for link,title in named:
            if len(title)>400:
                excluded.append({'title':title,'link':link,'reason':'overlong anchor title; review'});continue
            status_text=cell_title if len(distinct)==1 else title
            if INACTIVE.search(status_text) or INACTIVE.search(typ) or NOISE.search(title):
                excluded.append({'title':title,'link':link,'reason':'inactive, draft or non-guidance'});continue
            label=TYPES.get(typ.casefold())
            if not label:
                excluded.append({'title':title,'link':link,'reason':'out of scope type: '+typ});continue
            code=TITLE_TYPE.search(title)
            # A shared date is not necessarily attributable to multiple documents.
            date=parse_date(cells[headers.index('date')].get_text(' ',strip=True)) if 'date' in headers and len(distinct)==1 else ''
            rows.append({'title':title,'link':link,'date':date,'label':code.group() if code else label,'catalogue':url})
    if len({r['link'] for r in rows})<5:raise ValueError(f'Only {len(rows)} matched documents on {url}; inspection required')
    return rows,excluded,listed

def reconcile(rows):
    grouped=defaultdict(list)
    for r in rows:grouped[r['link']].append(r)
    result=[];duplicates=[]
    for link,group in grouped.items():
        # Catalogue lists priority/recent entries first. Keep the first official
        # title, but report every observed alias and conflicting date or designation.
        row=dict(group[0])
        dates={r['date'] for r in group if r['date']}
        row['date']=next(iter(dates)) if len(dates)==1 else ''
        if len(group)>1:
            duplicates.append({'link':link,'occurrences':len(group),'chosen_title':row['title'],
                               'titles':list(dict.fromkeys(r['title'] for r in group)),
                               'dates':sorted(dates),'date_conflict':len(dates)>1,
                               'labels':list(dict.fromkeys(r['label'] for r in group))})
        result.append(row)
    return result,duplicates

def validate(rows):
    if not rows or len({r['link'] for r in rows})!=len(rows):raise ValueError('Empty or duplicate staged records')
    for r in rows:
        if r['catalogue'] not in URLS or not valid_url(r['link']) or not r['title'] or INACTIVE.search(r['title']) or NOISE.search(r['title']):raise ValueError('Invalid staged record')
        if r['date'] and parse_date(r['date'])!=r['date']:raise ValueError('Invalid staged date')
        if r['label'] not in TYPES.values() and not TITLE_TYPE.fullmatch(r['label']):raise ValueError('Invalid staged designation')

def main():
    p=argparse.ArgumentParser();p.add_argument('--db',type=Path,default=Path('public.sqlite3'));p.add_argument('--output',type=Path,required=True);p.add_argument('--reference-dir',type=Path);p.add_argument('--replay',type=Path);a=p.parse_args()
    out=a.output;out.mkdir(parents=True,exist_ok=True)
    report={'eligible':False,'changed':0,'authority':NAME,'mode':'structured official catalogue tables; named anchors only; deduplicate by URL','catalogues':URLS}
    try:
        if a.replay:rows=json.loads(a.replay.read_text(encoding='utf8'))
        else:
            fetch=Fetcher();all_rows=[];excluded=[];counts={}
            for i,url in enumerate(URLS,1):
                print(f'{NAME}: page {i}/{len(URLS)} {url}',flush=True)
                raw=(a.reference_dir/f'page-{i}.html').read_bytes() if a.reference_dir else fetch.fetch(url)
                (out/f'page-{i}.html').write_bytes(raw)
                batch,skip,listed=parse(raw,url);all_rows.extend(batch);excluded.extend(skip)
                counts[url]={'listed':listed,'matched':len(batch),'unique':len({r['link'] for r in batch})}
                print(f'{NAME}: {len(batch)} matched; {counts[url]["unique"]} unique links',flush=True)
            rows,dups=reconcile(all_rows);dump(out/'duplicates.json',dups);dump(out/'excluded.json',excluded)
            report.update(pages=counts,duplicate_links=len(dups),duplicate_listings=len(all_rows)-len(rows))
            print(f'{NAME}: {len(rows)} unique records after merging duplicate listings',flush=True)
        validate(rows);dump(out/'records.json',rows)
        report.update(stage(a.db,out,NAME,rows));report['eligible']=True
    except Exception as e:
        report['error']=str(e)
        for file in ('public.sqlite3','search-index.json.gz'):(out/file).unlink(missing_ok=True)
    dump(out/'update-report.json',report);print(json.dumps({k:v for k,v in report.items() if k not in ('changes','review')},ensure_ascii=False,indent=2));return 0 if report['eligible'] else 1

if __name__=='__main__':raise SystemExit(main())

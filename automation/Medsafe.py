"""Medsafe regulatory metadata: scoped official indexes and public guidance pages."""
from __future__ import annotations
import argparse, json, re, sys
from pathlib import Path
from urllib.parse import urljoin, urlsplit
from bs4 import BeautifulSoup
from AuthorityCatalogue import Fetcher, clean, dates, dump, stage, INACTIVE

BASE = 'https://www.medsafe.govt.nz'
ROOTS = {
    'industry': '/regulatory/reg.asp',
    'guidelines': '/regulatory/current-guidelines.asp',
    'medicine-policy': '/Medicines/policy-statements.asp',
    'device-policy': '/devices/policy-statements.asp',
    'devices': '/regulatory/devicesnew/industry.asp',
    'gmp': '/regulatory/Guideline/code.asp',
    'gmp-part1': '/regulatory/Guideline/NZRGMPart1.asp',
    'recall': '/safety/recall-code-2015.asp',
    'clinical': '/medicines/clinical-trials.asp',
}
DIRECT = {
    '/regulatory/devicesnew/1Definition.asp': 'Definitions',
    '/regulatory/DevicesNew/3-2Explanation.asp': 'WAND',
    '/regulatory/devicesnew/3-6RegulatoryRequirements.asp': 'Sponsor',
    '/regulatory/devicesnew/3-7RiskClassification.asp': 'Classification',
    '/regulatory/devicesnew/3-8MDExempt.asp': 'Exempt',
    '/regulatory/devicesnew/4Importing.asp': 'Import',
    '/regulatory/devicesnew/6Contraceptive.asp': 'Contraceptive',
    '/regulatory/devicesnew/7InVitro.asp': 'Diagnostic|IVD',
    '/Devices/labelling-and-ifu.asp': 'Labelling|Instructions',
    '/regulatory/devicesnew/12Advertising.asp': 'Advertising',
    '/regulatory/DevicesNew/13ConductingClinicalTrials.asp': 'Clinical Trial',
    '/regulatory/devicesnew/8Recalls.asp': 'Recall|Corrective',
    '/regulatory/devicesnew/safety-monitoring.asp': 'Safety Monitoring',
    '/regulatory/devicesnew/9AdverseEvent.asp': 'Adverse Event',
    '/regulatory/DevicesNew/3-4AccessingWANDDatabase.asp': 'WAND',
    '/regulatory/DevicesNew/3-5QuickReference.asp': 'Quick Reference|WAND',
    '/regulatory/ClinicalTrials/Clinical-Trials-Processes.asp': 'Clinical Trial',
    '/regulatory/Guideline/NZGMPCodePart1Intro.asp': 'GMP|Manufactur',
}
EXTRA = re.compile(r"categorisation of products|evaluation and approval process|evaluation timeframes|unapproved medicines|regulation of dietary supplements|disseminating dear healthcare professional|reporting adverse reactions|excipients in medicines|applications for approval of melatonin|tobacco-based and synthetic-based oral nicotine|introducing an abbreviated process for eligible clinical trials|recall action definitions", re.I)
SKIP = re.compile(r'\b(?:archive[ds]?|withdrawn|superseded|obsolete|draft|consultation|notification form|application form|investigator CV template|data sheet template$|tracked changes|login|subscribe)\b',re.I)
HEAD = re.compile(r'^(?:Medicines|Medical Devices|Information for Industry|Safety Information|Consumers|Consumer Information|Health Professionals|Healthcare Professionals|Information for Health Professionals|Information for Consumers|Compliance|Consumer Safety|Safety|Regulatory Information)$',re.I)

def link_for(base, href):
    u=urlsplit(urljoin(base,href))
    if u.scheme!='https' or u.hostname not in ('www.medsafe.govt.nz','medsafe.govt.nz') or u.username or u.password or u.port or u.query or not re.search(r'\.(?:asp|pdf)$',u.path,re.I):
        return ''
    if not href.strip() or href.startswith('#'): return ''
    return BASE+u.path

def key(url): return urlsplit(url).path

def heading(raw):
    soup=BeautifulSoup(raw,'html.parser')
    h=next((h for h in soup.find_all('h1') if HEAD.fullmatch(clean(h.get_text(' ',strip=True)))),None)
    if h is None:
        candidates=[x for x in soup.find_all('h1') if clean(x.get_text(' ',strip=True)).lower()!='medsafe']
        if len(candidates)!=1: raise ValueError('Missing Medsafe main content heading')
        h=candidates[0]
    title=h.find_next('h2')
    if title is None: title=soup.title
    if title is None: raise ValueError('Missing Medsafe document heading')
    return soup,h,title

def main_links(h):
    for a in h.find_all_next('a',href=True):
        if a.find_parent(['footer','nav']): continue
        if clean(a.get_text(' ',strip=True)).lower()=='home': break
        yield a

def item_date(text):
    found=dates(text)
    return next(iter(found)) if len(found)==1 else ''

def page_date(h):
    surrounding=' '.join(clean(x) for x in list(h.find_all_previous(string=True))[:18][::-1])
    for label in ('Revised','Published','Updated'):
        hits=list(re.finditer(r'\b'+label+r'\s*:\s*(\d{1,2}\s+[A-Za-z]+\s+\d{4}|\d{1,2}/\d{1,2}/\d{4}|\d{4}-\d{2}-\d{2})',surrounding,re.I))
        if hits:
            d=item_date(hits[-1][1])
            if d: return d
    return ''

def row(title,url,date,label,source):
    return dict(title=clean(title).strip(' .'),link=url,date=date,label=label,catalogue=source)

def attachment_rows(h,url,kind):
    out=[]
    for a in main_links(h):
        link=link_for(url,a['href'])
        title=clean(a.get_text(' ',strip=True))
        if not link or not link.lower().endswith('.pdf') or len(title)<8 or SKIP.search(title): continue
        parent=a.find_parent(['li','p','tr']) or a.parent
        context=clean(parent.get_text(' ',strip=True))
        d=item_date(context)
        # The pharmacovigilance effective date is in its adjacent paragraph.
        if kind=='guidelines' and 'pharmacovigilance' in title.lower() and not d:
            nxt=parent.find_next_sibling()
            if nxt and re.search(r'effective from',nxt.get_text(' ',strip=True),re.I): d=item_date(nxt.get_text(' ',strip=True))
            if not d:
                nxt=parent.find_next('p')
                if nxt and re.search(r'^\s*\(?effective from',nxt.get_text(' ',strip=True),re.I): d=item_date(nxt.get_text(' ',strip=True))
        out.append(row(title,link,d,'Guidance' if kind=='guidelines' else 'GMP / Recall Code',url))
    return out

def policy_rows(h,url):
    out=[]
    for tr in h.find_all_next('tr'):
        cells=tr.find_all('td',recursive=False)
        if len(cells)<2: continue
        d=item_date(cells[0].get_text(' ',strip=True))
        if not d: continue
        for a in cells[1].find_all('a',href=True):
            title=clean(a.get_text(' ',strip=True)); link=link_for(url,a['href'])
            if link and len(title)>8 and not SKIP.search(title): out.append(row(title,link,d,'Policy statement',url))
    return out

def extract(fetch,out,reference=None):
    seen={}; report={}; discovered={}; clinical_dates={}
    def read(url):
        # Stable filenames for diagnostics or manual saved HTML references.
        name=urlsplit(url).path.strip('/').replace('/','__')+'.html'
        raw=(reference/name).read_bytes() if reference else fetch.fetch(url)
        (out/name).write_bytes(raw)
        return heading(raw)
    def add(r):
        if not r['title'] or INACTIVE.search(r['title']) or SKIP.search(r['title']): return
        k=key(r['link']); old=seen.get(k)
        if old:
            if not old['date'] and r['date']: old['date']=r['date']
            return
        # Medsafe uses inconsistent capitalization for some links. Deduplicate only observed variants.
        for previous in seen.values():
            if previous['link'].casefold()==r['link'].casefold():
                if not previous['date'] and r['date']: previous['date']=r['date']
                return
        seen[k]=r
    for kind,path in ROOTS.items():
        url=BASE+path; print('Medsafe:',kind,url,flush=True)
        soup,h,t=read(url); title=clean(t.get_text(' ',strip=True))
        if kind=='guidelines' and not re.search('Current Guidelines',title,re.I): raise ValueError('Unexpected current guidelines heading')
        if 'policy' in kind and not re.search('Policy Statements',title,re.I): raise ValueError('Unexpected policy heading')
        if kind in ('guidelines','gmp','gmp-part1','recall'):
            batch=attachment_rows(h,url,kind)
            if kind=='recall':
                # Effective date is in the introduction, not the page revision.
                match=re.search(r'current Recall Code came into effect on\s+(\d+\s+[A-Za-z]+\s+\d{4})',soup.get_text(' ',strip=True),re.I)
                for r in batch:
                    if match and 'appendix' not in r['title'].lower(): r['date']=item_date(match[1])
            if kind=='guidelines' and len(batch)<12: raise ValueError('Current guidelines index looks incomplete')
            if kind in ('gmp','recall') and len(batch)<2: raise ValueError('Incomplete '+kind+' list')
            if kind=='gmp-part1' and not batch: raise ValueError('No local GMP Part 1 documents')
            if kind=='gmp-part1':
                match=re.search(r'On (\d+\s+[A-Za-z]+\s+\d{4}) the Code of Good Manufacturing Practice',soup.get_text(' ',strip=True),re.I)
                if match:
                    for r in batch:
                        if not r['date']: r['date']=item_date(match[1])
                add(row(title+' – Part 1: Manufacture of Pharmaceutical Products',url,page_date(h),'GMP',url))
            for r in batch:
                if kind=='gmp' and 'recall code' in r['title'].lower(): continue # use authoritative recall page
                add(r)
        elif 'policy' in kind:
            batch=policy_rows(h,url)
            if len(batch)<1: raise ValueError('Empty policy catalogue: '+url)
            for r in batch: add(r)
        elif kind=='clinical':
            for a in main_links(h):
                link=link_for(url,a['href'])
                if link and link.lower().endswith('.pdf'):
                    parent=a.find_parent(['p','li','tr']) or a.parent
                    d=item_date(parent.get_text(' ',strip=True))
                    if d: clinical_dates[link.casefold()]=d
        # The industry and device directory links also identify new scoped pages.
        if kind in ('industry','devices','clinical'):
            for a in (main_links(h) if kind!='devices' else soup.find_all('a',href=True)):
                name=clean(a.get_text(' ',strip=True)); dest=link_for(url,a['href'])
                if dest and dest.lower().endswith('.asp') and EXTRA.search(name) and not SKIP.search(name):
                    discovered[dest]=EXTRA.search(name).group()
        report[kind]={'heading':title,'unique_so_far':len(seen)}
    for r in seen.values():
        if not r['date'] and r['link'].casefold() in clinical_dates: r['date']=clinical_dates[r['link'].casefold()]
    targets={BASE+p:v for p,v in DIRECT.items()}
    for u,v in discovered.items():
        if u.casefold() not in {x.casefold() for x in targets} and u.casefold() not in { (BASE+p).casefold() for p in ROOTS.values()}:
            targets[u]=None
    for url,expected in targets.items():
        print('Medsafe guidance:',url,flush=True)
        _,h,t=read(url); title=clean(t.get_text(' ',strip=True))
        if url.lower().endswith('/labelling-and-ifu.asp'): title='Labelling of Medical Devices and Instructions for Use (IFU)'
        if expected and not re.search(expected,title,re.I): raise ValueError('Unexpected guidance heading: '+url+' – '+title)
        if SKIP.search(title): raise ValueError('Inactive or non-guidance page: '+url)
        add(row(title,url,page_date(h),'Guidance',url))
        report[url]={'heading':title,'unique_so_far':len(seen)}
    dump(out/'coverage.json',report)
    if len(seen)<30: raise ValueError('Incomplete Medsafe extraction')
    return sorted(seen.values(),key=lambda r:(r['date'],r['title']),reverse=True)

def main():
    p=argparse.ArgumentParser(); p.add_argument('--db',type=Path,default=Path('public.sqlite3')); p.add_argument('--output',type=Path,required=True)
    p.add_argument('--reference-dir',type=Path); p.add_argument('--replay',type=Path); a=p.parse_args(); out=a.output; out.mkdir(parents=True,exist_ok=True)
    report={'eligible':False,'changed':0,'authority':'Medsafe','mode':'official scoped public catalogue, incremental','catalogues':[BASE+x for x in ROOTS.values()]}
    try:
        rows=json.loads(a.replay.read_text(encoding='utf-8')) if a.replay else extract(Fetcher(),out,a.reference_dir)
        if len(rows)<30: raise ValueError('Incomplete record batch')
        for r in rows:
            if link_for(BASE,r['link'])!=r['link'] or link_for(BASE,r['catalogue'])!=r['catalogue'] or not r['title'] or SKIP.search(r['title']) or INACTIVE.search(r['title']) or (r['date'] and not re.fullmatch(r'\d{4}-\d{2}(?:-\d{2})?',r['date'])): raise ValueError('Invalid record: '+str(r))
        dump(out/'records.json',rows)
        report.update(stage(a.db,out,'Medsafe',rows)); report['eligible']=True
    except Exception as e:
        report['error']=str(e)
        for f in ('public.sqlite3','search-index.json.gz'): (out/f).unlink(missing_ok=True)
    dump(out/'update-report.json',report)
    print(json.dumps({k:v for k,v in report.items() if k not in ('changes','review')},ensure_ascii=False,indent=2))
    return 0 if report['eligible'] else 1

if __name__=='__main__': sys.exit(main())



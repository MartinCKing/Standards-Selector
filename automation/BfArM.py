"""BfArM incremental metadata catalogue. Existing AuthorityCatalogue.py is required."""
from __future__ import annotations
import argparse, json, re, datetime as dt
from pathlib import Path
from urllib.parse import urljoin, urlsplit, urlunsplit, parse_qsl, urlencode
from bs4 import BeautifulSoup
from AuthorityCatalogue import Fetcher, clean, dump, document_date, stage, INACTIVE, NOISE

BASE='https://www.bfarm.de'
# Four roots are discovery only. Topic pages are separately verified and may be indexed
# as directly usable guidance/classification references (not generic navigation pages).
SOURCES=[
 ('medicinal-root','/EN/Medicinal-products/_node.html','Medicinal products',r'medicinal products',None),
 ('devices-root','/EN/Medical-devices/_node.html','Medical devices',r'medical devices',None),
 ('codes-root','/EN/Code-systems/_node.html','Code systems',r'code systems|coding systems',None),
 ('home','/EN/Home/_node.html','General',r'BfArM|Homepage',None),
 ('licensing','/EN/Medicinal-products/Licensing/Licensing-procedures/_node.html','Medicinal products',r'licensing procedures','Licensing procedures for medicinal products'),
 ('trials','/EN/Medicinal-products/Clinical-trials/_node.html','Medicinal products',r'clinical trials','Clinical trials — medicinal products'),
 ('rmp','/EN/Medicinal-products/Pharmacovigilance/Risk-information/Risk-Management-Plans-RMP/_artikel.html','Medicinal products',r'risk management plans','Risk management plans (RMP)'),
 ('advice','/EN/BfArM/Tasks/Advice/_node.html','General',r'advice','Regulatory and scientific advice'),
 ('recommendations','/EN/Medical-devices/Tasks/Risk-assessment-and-research/BfArM-recommendations/_node.html','Medical devices',r'BfArM recommendations',None),
 ('classification','/EN/Medical-devices/_FAQ/Classification-differentiation/faq-liste.html','Medical devices',r'classification|categorisation','Regulatory status, classification and categorisation of medical devices'),
 ('diga','/EN/Medical-devices/Tasks/DiGA-and-DiPA/Digital-Health-Applications/_node.html','Digital health',r'DiGA|digital health applications','Digital health applications (DiGA) — current official guidance and guide'),
 ('dipa','/EN/Medical-devices/Tasks/DiGA-and-DiPA/Digital-Nursing-Applications/Interesting-facts/_node.html','Digital health',r'DiPA|digital nursing applications','Digital nursing applications (DiPA) — official information'),
 ('icd10','/EN/Code-systems/Classifications/ICD/ICD-10-GM/_verteilerseite.html','Code systems',r'ICD.*10.*GM','ICD-10-GM — official current classification'),
 ('icd11','/EN/Code-systems/Classifications/ICD/ICD-11/_node.html','Code systems',r'ICD.*11','ICD-11 — official implementation information'),
 ('ops','/EN/Code-systems/Classifications/OPS-ICHI/OPS/_node.html','Code systems',r'\bOPS\b','OPS — official current procedure classification'),
 ('atc','/EN/Code-systems/Classifications/ATC/_node.html','Code systems',r'\bATC\b','ATC/DDD — official current German classification'),
 ('snomed','/EN/Code-systems/_FAQ/SNOMED-CT/Licensing/faq-liste.html','Code systems',r'SNOMED.*CT','SNOMED CT — licensing information for Germany'),
 ('codeservices','/EN/Code-systems/Services/_node.html','Code systems',r'services',None),
]
BY_URL={BASE+path:(name,topic,marker,title) for name,path,topic,marker,title in SOURCES}
TITLE=re.compile(r'guidance|guideline|\bguide\b|recommendation|risk management plan|position paper|technical specification|clinical (?:trial|investigation)|regulatory (?:status|requirements?)|classification|coding (?:rules|guidance)|semantic strategy|leitfaden|empfehlung|richtlinie|orientierung|zulassung|kodierregeln',re.I)
EXCLUDE=re.compile(r'\b(?:archiv|archive|archived|withdrawn|superseded|obsolete|draft|entwurf|aufgehoben|zurückgezogen|ungültig|annual report|newsletter|press release|proposal|vorschlag|test version|beta)\b',re.I)
PDF=re.compile(r'^/SharedDocs/Downloads/(?:EN|DE)/(?:MedicalDevices|MedicinalProducts|Code-Systems|CodeSystems|Service/AdviceProcedures|Pharmacovigilance)/.+\.pdf$',re.I)
ART=re.compile(r'^/EN/(?:Medical-devices|Medicinal-products|Code-systems)/.+/(?:[^/]+\.html)$',re.I)

def normalized(base,href):
    u=urlsplit(urljoin(base,href))
    if u.scheme!='https' or u.hostname!='www.bfarm.de' or u.username or u.password or u.port not in (None,443):return ''
    query=urlencode([(k,v) for k,v in parse_qsl(u.query) if k=='__blob' and v=='publicationFile'])
    return urlunsplit(('https','www.bfarm.de',u.path,query,''))

def allowed_link(link,topic):
    u=urlsplit(link)
    if EXCLUDE.search(u.path.replace('-',' ')):return False
    if PDF.fullmatch(u.path):return True
    if ART.fullmatch(u.path) and '/BfArM-recommendations/' in u.path and not u.path.endswith(('_node.html','_verteilerseite.html')):return True
    # General roots are not recursively crawled. Other scoped webpages are added only
    # from the reviewed explicit source list, avoiding menu/navigation and news links.
    return link in BY_URL and BY_URL[link][3] is not None

def page_records(raw,url):
    name,topic,marker,stable_title=BY_URL[url]
    soup=BeautifulSoup(raw,'html.parser')
    main=soup.select_one('main, [role=main], #main-content, #content, #contents') or soup.body
    if main is None:raise ValueError(f'{name}: no HTML document body')
    heads=' '.join(clean(h.get_text(' ',strip=True)) for h in main.find_all(['h1','h2','h3']))
    if soup.title:heads+=' '+clean(soup.title.get_text(' ',strip=True))
    if not re.search(marker,heads,re.I) or re.search(r'access denied|forbidden|captcha|just a moment',heads,re.I):raise ValueError(f'{name}: expected official heading not found')
    for el in main.select('nav,footer,header,script,style,aside'):el.decompose()
    rows=[];excluded=[]
    if stable_title:
        # Stable official topic URLs point to current information. Do not use the page's
        # generic modification date as a document's publication date or infer 1 January.
        rows.append(dict(title=stable_title,link=url,date='',label='Classification' if topic=='Code systems' and name in ('icd10','ops','atc') else 'Guidance',catalogue=url))
    for a in main.find_all('a',href=True):
        link=normalized(url,a['href'])
        if not link or link==url or not allowed_link(link,topic):continue
        title=clean(a.get_text(' ',strip=True))
        title=re.sub(r'\s+(?:PDF|Portable Document Format)\s*,?\s*[\d.,]+\s*(?:KB|MB).*$','',title,flags=re.I)
        if len(title)<12 or len(title)>400 or not TITLE.search(title):continue
        # Explicitly avoid legacy English DiGA PDF: publisher states the current guide
        # is available only in German. Users can follow the official DiGA page instead.
        if re.search(r'/EN/MedicalDevices/DiGA[_-]?Guide\.pdf',urlsplit(link).path,re.I):
            excluded.append(dict(title=title,link=link,reason='English DiGA guide not confirmed current; use stable current DiGA page'));continue
        parent=a.find_parent(['tr','li','article']) or a.parent
        context=clean(parent.get_text(' ',strip=True)) if parent else title
        if len(context)>800:context=title
        if INACTIVE.search(title) or EXCLUDE.search(title) or NOISE.search(title) or EXCLUDE.search(context):
            excluded.append(dict(title=title,link=link,reason='inactive, draft, historical or non-guidance wording'));continue
        if link in BY_URL:continue  # populated by its own checked page, with stable title
        date=document_date(title,context)
        # Only date precision supported by the existing frontend; unknown remains blank.
        rows.append(dict(title=title,link=link,date=date,label='Recommendation' if name=='recommendations' else 'Guidance',catalogue=url))
    return rows,excluded

def validate(rows):
    if not rows:raise ValueError('Empty staged BfArM records')
    seen=set()
    for r in rows:
        if r['catalogue'] not in BY_URL or normalized(r['catalogue'],r['link'])!=r['link'] or not allowed_link(r['link'],BY_URL[r['catalogue']][1]):raise ValueError('Invalid official record link')
        if EXCLUDE.search(r['title']) or INACTIVE.search(r['title']):raise ValueError('Inactive staged record')
        if r['date'] and not re.fullmatch(r'\d{4}-\d{2}(?:-\d{2})?',r['date']):raise ValueError('Invalid date precision')
        if r['label'] not in ('Guidance','Recommendation','Classification'):raise ValueError('Invalid designation')
        if r['link'] in seen:raise ValueError('Duplicate staged URL')
        seen.add(r['link'])

def main():
    p=argparse.ArgumentParser();p.add_argument('--db',type=Path,default=Path('public.sqlite3'));p.add_argument('--output',type=Path,required=True);p.add_argument('--reference-dir',type=Path);p.add_argument('--replay',type=Path);a=p.parse_args();out=a.output;out.mkdir(parents=True,exist_ok=True)
    report={'eligible':False,'changed':0,'authority':'BfArM','mode':'scoped incremental official guidance and coding references','pages':{}}
    try:
        if a.replay:rows=json.loads(a.replay.read_text(encoding='utf-8'))
        else:
            fetch=Fetcher();found={};excluded=[]
            for i,(name,path,topic,marker,title) in enumerate(SOURCES,1):
                url=BASE+path;print(f'BfArM {i}/{len(SOURCES)} {name}: {url}',flush=True)
                raw=(a.reference_dir/f'page-{i}.html').read_bytes() if a.reference_dir else fetch.fetch(url)
                (out/f'page-{i}.html').write_bytes(raw)
                batch,skip=page_records(raw,url);excluded.extend(skip)
                report['pages'][name]={'url':url,'topic':topic,'matched':len(batch),'excluded':len(skip)}
                for r in batch:
                    key=urlsplit(r['link']).path.lower()
                    if key in found:
                        previous=found[key]
                        if previous['date'] and r['date'] and previous['date']!=r['date']:
                            excluded.append({'link':r['link'],'reason':'conflicting listing dates; retained without a date'});previous['date']=''
                        elif not previous['date']:previous['date']=r['date']
                    else:found[key]=r
            rows=list(found.values());dump(out/'excluded.json',excluded)
            # A navigation shell with just headings is not sufficient evidence of an
            # actual catalogue. Require at least one directly listed downloadable document
            # or recommendation, over and above the fixed verified topic references.
            if not any(r['link'] not in BY_URL for r in rows):raise ValueError('No direct guidance documents or recommendations extracted; inspection required')
        validate(rows);dump(out/'records.json',rows)
        report.update(stage(a.db,out,'BfArM',rows));report['eligible']=True
    except Exception as e:
        report['error']=str(e)
        for file in ('public.sqlite3','search-index.json.gz'):(out/file).unlink(missing_ok=True)
    dump(out/'update-report.json',report);print(json.dumps({k:v for k,v in report.items() if k not in ('changes','review')},ensure_ascii=False,indent=2));return 0 if report['eligible'] else 1

if __name__=='__main__':raise SystemExit(main())

"""CEN life-science catalogue: official published-only committee search and public detail metadata."""
from contextlib import closing
import argparse, datetime as dt, gzip, hashlib, json, re, sqlite3, time
from pathlib import Path
from urllib.parse import urljoin, urlsplit
from lxml import html

NAME='CEN'
SOURCE='Standards_CEN.csv'
CATALOGUE='https://standards.cencenelec.eu/ords/f?p=CEN:105'
FIELDS='id,acronym,designation,title,abstract,link,source'
ABSTRACT='"Visit the link for more information"'
APPROVED_PREFIX='[Approved – not yet published] '
ALLOWED_STATUS={'Published'}
INACTIVE_STATUS={'approved','withdrawn','superseded','abandoned','deleted','preliminary stage','under draft','under approval','under enquiry'}
SELECTOR_SENTINELS={'CEN':{'6122'},'CLC':{'1257161'}}
# The existing 22 committees, plus related life-science and horizontal committees.
# CLC/TC 62 already accounts for 208 legacy records and remains in the existing dropdown.
SCOPE={
'679535':'Cosmetics','6274':'Assistive products','581003':'Medical device quality','6085':'Sterilizers',
'6122':'IVD','6039':'Dentistry','6186':'Non-active medical devices','6196':'Respiratory and anaesthetic',
'6266':'Non-active implants','2837624':'Exoskeletons','6197':'Disinfectants','6214':'Biotechnology (legacy)',
'6220':'Medical vehicles','6151':'Ophthalmic optics','622704':'Hyperbaric chambers (legacy)',
'2401823':'Active implants','1257161':'Medical electrical equipment (CLC/TC 62)',
'6185':'Sterilization','6187':'Biological and clinical evaluation','463105':'Infusion containers',
'6340':'Medical equipment general','398096':'Transfusion equipment',
'6224':'Cleanrooms','6232':'Health informatics','622707':'Healthcare quality management',
'6313':'Laboratory equipment','508478':'Nanotechnology','1961493':'Additive manufacturing',
'17372':'Conformity assessment','2916257':'AI','2307986':'Cybersecurity',
'766801':'Aesthetic medical services','2934264':'Animal diagnostic analyses',
'3645730':'Blood-brain barrier on-chip','3141871':'Digital health consent',
'3880395':'Telehealth adoption','3934797':'Connected remote care security',
'3102473':'Medical imaging patient pathway','916155':'Health checks',
'6205':'Personal identification','6206':'Automatic identification and data capture (UDI)',
'628904':'Breath-alcohol testers','2448818':'Laboratory electrical safety',
}
LEGACY_RETIRED={'6214','622704'}
# Committee codes from the agreed scope plus the six committees in the latest supplied export.
# Resolve codes from the live official selector; do not invent numeric IDs for inactive committees.
EXTRA_CODES={'CEN/TC 258','CEN/TC 316','CEN/TC 224','CEN/TC 225','CEN/TC 367',
             'CEN/TC 251','CLC/TC 31','CEN/TC 305','CEN/TC 137','CEN/TC 231','CEN/SS S30'}
# TC 258 and TC 316 are absent from the currently visible committee selector.
# Their absence is reported rather than treated as an empty, successfully verified catalogue.

PROJECT=re.compile(r'FSP_PROJECT,FSP_ORG_ID:(\d+),(\d+)',re.I)
def clean(s): return ' '.join(s.split())
def link_ids(link):
    p=urlsplit(link); m=PROJECT.search(p.query)
    if p.scheme!='https' or p.hostname!='standards.cencenelec.eu' or not m or not re.search(r'f\?p=(?:CEN|CENELEC):110:',link,re.I):
        raise ValueError('Invalid official standard link: '+link)
    return m.group(1),m.group(2)
def record(designation,title,link,status='Published'):
    link_ids(link)
    if not designation or not title: raise ValueError('Missing standard metadata')
    if status not in ALLOWED_STATUS: raise ValueError('Unsupported status: '+status)
    abstract=ABSTRACT
    return ('CEN',designation,title,abstract,link,SOURCE)
def status_of(row): return 'Approved' if row[2].startswith(APPROVED_PREFIX) else 'Published'
def parse_index(source,base,committee=None,ics=None,excluded=None,pending=None):
    doc=html.fromstring(source)
    counts=doc.xpath('//*[@id="sdashsub1"]//input[contains(@class,"list-num")]/@value')
    if len(counts)!=1 or not re.fullmatch(r'\d+',counts[0]): raise ValueError('Missing catalogue count')
    expected=int(counts[0])
    checked=doc.xpath('//input[@id="STATUS_CHOICE" and @checked]/@value')
    # Browser's live filter state is checked separately; HTML attributes also verify the response.
    if set(checked)!={'S6'}: raise ValueError('Response did not enforce Published only')
    selected=doc.xpath('//select[@id="TC_CODE_LIST"]/option[@selected]/@value')
    if committee is not None and set(selected)!={committee}: raise ValueError('Response committee mismatch: '+str(selected))
    if ics is not None:
        if any(selected): raise ValueError('Unexpected committee restriction in ICS query')
        values=doc.xpath('//select[@id="ICS_LIST"]/option[@selected]/@value')
        if set(values)!={ics}: raise ValueError('Response ICS mismatch: '+str(values))
    tables=doc.xpath('//*[@id="DASHBOARD_LISTTCPUBS"]//table')
    if len(tables)!=1: raise ValueError('Missing result table')
    rows=[]; seen=set(); raw_count=0
    for tr in tables[0].xpath('.//tr[td]'):
        raw_count+=1
        cells=tr.xpath('./td')
        try:
            if len(cells)!=4: raise ValueError(f'Unexpected cell count {len(cells)}')
            status=clean(cells[2].text_content())
            anchors=[]
            for a in cells[1].xpath('.//a[@href]'):
                link=urljoin(base,a.get('href'))
                try: ids=link_ids(link)
                except ValueError: continue
                anchors.append((a,link,ids))
            if len(anchors)!=1: raise ValueError(f'Expected one official project link, got {len(anchors)}')
            a,link,(project,org)=anchors[0]
            if committee is not None and org!=committee: raise ValueError('Standard is from a different committee')
            if project in seen: raise ValueError('Repeated project within committee')
            seen.add(project)
            if not status and pending is not None:
                wi=re.search(r'\(WI\s*=\s*([A-Z0-9]+)\)',clean(cells[1].text_content()),re.I)
                designation=clean(a.text_content())
                if not designation: raise ValueError('Unidentified blank-status project')
                pending.append({'project_id':project,'committee':org,'designation':designation,'work_item':wi.group(1) if wi else '', 'link':link})
                continue
            if status not in ALLOWED_STATUS:
                if status.casefold() not in INACTIVE_STATUS: raise ValueError(f'Unrecognized status {status!r}')
                if excluded is not None: excluded.append({'project_id':project,'committee':org,'status':status,'link':link})
                continue
            breaks=cells[1].xpath('./br')
            if not breaks: raise ValueError('Missing reference/title separator')
            title=clean((breaks[0].tail or '')+' '+ ' '.join(x.text_content()+' '+(x.tail or '') for x in breaks[0].itersiblings()))
            rows.append(record(clean(a.text_content()),title,link,status))
        except ValueError as exc:
            excerpt=clean(tr.text_content())[:400]
            markup=html.tostring(tr,encoding='unicode',with_tail=False)[:1800]
            raise ValueError(f'committee={committee}, ICS={ics}, row={raw_count}: {exc}; {excerpt}; HTML={markup}') from exc
    if expected>=1000 or raw_count!=expected: raise ValueError(f'Incomplete/capped committee {committee}: {raw_count}/{expected}')
    return rows
def parse_detail(source,link,expected=None,allow_blank=False):
    doc=html.fromstring(source)
    fields={}
    for tr in doc.xpath('//tr[th and td]'):
        key=clean(tr.xpath('./th')[0].text_content())
        val=clean(tr.xpath('./td')[0].text_content())
        if key in ('Reference','Title','Status','Work Item Number'): fields[key]=val
    required=('Reference','Title','Work Item Number') if expected is not None or allow_blank else ('Reference','Title','Status','Work Item Number')
    if not all(fields.get(k) for k in required):
        raise ValueError('Unable to verify legacy project status: '+link)
    if expected is not None:
        if clean(fields['Reference']).casefold()!=clean(expected['designation']).casefold() or fields['Work Item Number'].casefold()!=expected['work_item'].casefold():
            raise ValueError('Detail reference or work item number does not match the catalogue row')
    status=fields.get('Status','')
    if not status and (expected is not None or allow_blank): return None,'Unverified: status blank on official detail page'
    if status in ALLOWED_STATUS: return record(fields['Reference'],fields['Title'],link,status),status
    if status.casefold() in INACTIVE_STATUS:
        return None,status
    raise ValueError('Unrecognized project status: '+status)
def resolve_pending(rows,pending,excluded,fetch_detail,old_ids=()):
    """Check all blank statuses; never assume that blank means published or withdrawn."""
    audit=[]
    for item in pending:
        entry={**item,'previously_in_database':item['project_id'] in old_ids}
        if item['project_id'] not in old_ids:
            entry.update(status='Unverified',decision='excluded: new or formerly approved blank-status project; not confirmed published')
            audit.append(entry)
            continue
        try:
            if not item['work_item']: raise ValueError('Missing work item number for existing project')
            row,status=fetch_detail(item)
            if row:
                if status not in ALLOWED_STATUS or status_of(row)!=status or link_ids(row[4])[0]!=item['project_id']:
                    raise ValueError('Unexpected verified project identity or status')
                rows.append(row)
                entry.update(status=status,decision='included after detail verification')
            elif status.casefold() in INACTIVE_STATUS:
                entry.update(status=status,decision='excluded: detail confirms ineligible status')
                excluded.append(entry.copy())
            else:
                entry.update(status=status,decision='excluded: no confirmed Published status')
        except Exception as exc:
            entry.update(status='Unverified',decision='excluded: detail could not confirm status',error=str(exc))
        audit.append(entry)
    return audit
def retry(label,fn):
    for n in range(3):
        try: return fn()
        except Exception as e:
            if n==2: raise
            delay=15*(n+1); print(f'{label}: retry after {delay}s ({e})',flush=True); time.sleep(delay)
def review_limit(rows,excluded,audit):
    # An unlisted committee has no result batch, not an empty verified batch.
    if rows is None: return [],False
    unresolved=[x for x in audit if x['previously_in_database'] and x['decision'].startswith('excluded:') and 'ineligible status' not in x['decision']]
    excessive=len(unresolved)>max(5,int((len(rows)+len(excluded)+len(unresolved))*0.05))
    return unresolved,excessive
def gather(old,out):
    from playwright.sync_api import sync_playwright
    old_groups={}
    for r in old:
        _,org=link_ids(r[5]); old_groups.setdefault(org,[]).append(r)
    scope={**SCOPE,**{x:'Existing catalogue committee' for x in old_groups if x not in SCOPE}}
    report=[]; items={}; unavailable=[]; failures=[]
    old_ids={link_ids(r[5])[0] for r in old}
    old_published_ids={link_ids(r[5])[0] for r in old if status_of(r[1:])=='Published'}
    def merge(rows):
        for r in rows:
            key=link_ids(r[4])[0]
            if key in items and (items[key][1],items[key][2])!=(r[1],r[2]):
                raise ValueError('Conflicting project metadata: '+key)
            items.setdefault(key,r)
    with sync_playwright() as pw:
        browser=pw.chromium.launch(headless=True)
        context=browser.new_context(accept_downloads=True)
        page=context.new_page()
        # Surface an unexpected form alert as an error, not as an empty catalogue.
        alerts=[]
        def on_dialog(d):
            alerts.append(d.message); d.dismiss()
        page.on('dialog',on_dialog)
        try:
            def open_search(org):
                alerts.clear()
                page.goto(CATALOGUE,wait_until='domcontentloaded',timeout=60000)
                page.wait_for_selector('#TC_CODE_LIST',timeout=30000)
                # Clear only through the official reset control when a previous search has survived.
                if any(page.locator(s).input_value() for s in ('#KEYWORDS_AND','#STAND_REF','#TC_CODE_LIST','#ICS_LIST','#SEC_LIST','#HEAD_LIST','#DIRECTIVES_LIST','#SDG_LIST')):
                    with page.expect_navigation(wait_until='domcontentloaded',timeout=60000):
                        page.get_by_role('link',name='RESET',exact=True).click()
                # Enable the desired organization before disabling the other, so
                # the server never receives a transient empty organization choice.
                order=('CLC','CEN') if org=='CLC' else ('CEN','CLC')
                for value in order:
                    box=page.locator(f'input[id=CEN_CLC_CHOICE][value={value}]')
                    want=org=='BOTH' or value==org
                    if box.is_checked()!=want:
                        with page.expect_navigation(wait_until='domcontentloaded',timeout=60000):
                            box.set_checked(want)
                for value in ('S1','S2','S3','S4','S5','S6','S7'):
                    page.locator(f'input[id=STATUS_CHOICE][value={value}]').set_checked(value in {'S6'})
                page.locator('input[id=BIBLIO_CHOICE][value=B1]').check()
                page.locator('input[id=BIBLIO_CHOICE][value=B2]').uncheck()
                checked={v for v in ('CEN','CLC') if page.locator(f'input[id=CEN_CLC_CHOICE][value={v}]').is_checked()}
                expected={'CEN','CLC'} if org=='BOTH' else {org}
                if checked!=expected: raise ValueError(f'Organization state mismatch: expected {expected}, got {checked}')
                ids=set(page.locator('#TC_CODE_LIST option').evaluate_all('(xs)=>xs.map(x=>x.value)'))
                if org in SELECTOR_SENTINELS and not SELECTOR_SENTINELS[org].issubset(ids):
                    raise ValueError(f'Incomplete {org} committee selector; missing {SELECTOR_SENTINELS[org]-ids}')
                return ids
            def query(committee,org):
                options=open_search(org)
                if committee not in options: raise ValueError(f'Previously discovered committee {committee} disappeared from {org} selector')
                page.locator('#TC_CODE_LIST').select_option(committee)
                alerts.clear()
                with page.expect_navigation(wait_until='domcontentloaded',timeout=60000):
                    page.get_by_role('link',name='SEARCH',exact=True).click()
                if alerts: raise ValueError('Official search alert: '+str(alerts))
                page.wait_for_selector('#DASHBOARD_LISTTCPUBS',timeout=30000)
                if {v for v in ('CEN','CLC') if page.locator(f'input[id=CEN_CLC_CHOICE][value={v}]').is_checked()}!={org}: raise ValueError('Organization filter lost')
                if page.locator('#TC_CODE_LIST').input_value()!=committee: raise ValueError('Committee selection lost')
                if {v for v in ('S1','S2','S3','S4','S5','S6','S7') if page.locator(f'input[id=STATUS_CHOICE][value={v}]').is_checked()}!={'S6'}: raise ValueError('Published-only status filter lost')
                excluded=[]; pending=[]
                rows=parse_index(page.content(),page.url,committee,excluded=excluded,pending=pending)
                audit=resolve_pending(rows,pending,excluded,fetch_detail,old_published_ids)
                return rows,excluded,audit
            def fetch_detail(item):
                time.sleep(2)
                def get():
                    page.goto(item['link'],wait_until='domcontentloaded',timeout=60000)
                    if link_ids(page.url)!=link_ids(item['link']): raise ValueError('Detail page redirected to a different project')
                    return page.content(),page.url
                source,link=retry('Blank status '+item['designation'],get)
                return parse_detail(source,link,expected=item)
            code_map={}; committee_org={}
            def code_key(label):
                label=clean(label).upper()
                match=re.search(r'(CEN|CLC|CENELEC)/\s*(TC|SS)\s*([A-Z]?\d+[A-Z]?)',label)
                if match:
                    org,kind,number=match.groups()
                    return f'{"CLC" if org=="CENELEC" else org}/{kind} {number}'
                return label
            for org in ('CEN','CLC'):
                retry('Discover '+org+' committee codes',lambda:open_search(org))
                options=page.locator('#TC_CODE_LIST option').evaluate_all('(xs)=>xs.map(x=>[x.value,x.textContent.trim()])')
                for ident,code in options:
                    if not ident: continue
                    committee_org.setdefault(ident,org)
                    code_map.setdefault(code_key(code),set()).add(ident)
                print(f'{org}: {len(options)-1} committee options verified',flush=True)
            for code in sorted(EXTRA_CODES):
                found=code_map.get(code_key(code),set())
                if not found:
                    report.append({'committee_code':code,'status':'not listed in official selector; coverage gap','found':0})
                    print(f'WARNING: {code} is not listed in current official selector',flush=True)
                for ident in sorted(found): scope.setdefault(ident,code)
            (out/'committee-report.json').write_text(json.dumps(report,indent=2),encoding='utf-8')
            for i,(committee,name) in enumerate(scope.items(),1):
                time.sleep(2)
                org=committee_org.get(committee)
                excluded=[]; audit=[]
                if org:
                    try:
                        rows,excluded,audit=retry(name,lambda:query(committee,org))
                    except Exception as exc:
                        report.append({'committee':committee,'name':name,'organization':org,'status':'failed','error':str(exc)})
                        failures.append(f'{name}: {exc}')
                        (out/'committee-report.json').write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding='utf-8')
                        print(f'WARNING: {name}: search failed; continuing diagnostic scan',flush=True)
                        continue
                else: rows=None
                if rows is None:
                    if committee in old_groups:
                        unavailable.append(committee)
                    report.append({'committee':committee,'name':name,'status':'not listed in committee selector','found':0})
                else:
                    # A sudden zero in an existing committee is not silently treated as a withdrawal.
                    if not rows and any(status_of(r[1:])=='Published' for r in old_groups.get(committee,[])): unavailable.append(committee)
                    merge(rows)
                    report.append({'committee':committee,'name':name,'status':'validated','organization':org,'found':len(rows),'excluded_inactive':excluded,'blank_status_review':audit,
                                   'published':sum(status_of(r)=='Published' for r in rows),
                                   'approved':sum(status_of(r)=='Approved' for r in rows),
                                   'new_published':sum(status_of(r)=='Published' and link_ids(r[4])[0] not in old_ids for r in rows),
                                   'new_approved':sum(status_of(r)=='Approved' and link_ids(r[4])[0] not in old_ids for r in rows)})
                print(f'CEN committee {i}/{len(scope)}: {name}: {len(rows) if rows is not None else "not listed"}; {len(items)} unique projects',flush=True)
                (out/'committee-report.json').write_text(json.dumps(report,indent=2),encoding='utf-8')
                unresolved,excessive=review_limit(rows,excluded,audit)
                if unresolved:
                    print(f'WARNING: {name}: {len(unresolved)} blank-status projects not confirmed as current; excluded and reported',flush=True)
                if excessive:
                    error=f'{name}: excessive unverified status records ({len(unresolved)}); catalogue requires review'
                    failures.append(error)
                    report[-1]['status']='failed'
                    report[-1]['error']=error
                    (out/'committee-report.json').write_text(json.dumps(report,indent=2),encoding='utf-8')
            # Supplementary ICS 11: use the visible classification selector. Check one
            # primary group at a time to avoid the 1,000-row cap. If the portal refuses
            # classification-only searches, preserve committee results and report the gap.
            ics_report=[]; ics_items={}
            try:
                open_search('BOTH')
                ics_options=page.locator('#ICS_LIST option').evaluate_all('(xs)=>xs.map(x=>[x.value,x.textContent.trim()])')
                group_ids={label.split(' - ')[0]:ident for ident,label in ics_options
                           if re.match(r'^11\.\d{3} - ',label)}
                if not group_ids: raise ValueError('Missing ICS 11 subgroups')
                def query_ics(code,ident):
                    open_search('BOTH')
                    page.locator('#ICS_LIST').select_option(ident)
                    alerts.clear()
                    # Clicking an invalid filter can show a validation alert instead of navigating.
                    # Let the registered handler dismiss it, but never interpret it as zero results.
                    with page.expect_navigation(wait_until='domcontentloaded',timeout=25000):
                        page.get_by_role('link',name='SEARCH',exact=True).click()
                    if alerts: raise ValueError('Official ICS search rejected: '+str(alerts))
                    excluded=[]; pending=[]
                    rows=parse_index(page.content(),page.url,ics=ident,excluded=excluded,pending=pending)
                    audit=resolve_pending(rows,pending,excluded,fetch_detail,old_published_ids)
                    if any(x['previously_in_database'] and x['decision'].startswith('excluded:') and 'ineligible status' not in x['decision'] for x in audit):
                        raise ValueError(f'ICS {code}: unverified statuses; committee results retained')
                    return rows
                for code,ident in sorted(group_ids.items()):
                    time.sleep(2)
                    batch=query_ics(code,ident)
                    for r in batch:
                        key=link_ids(r[4])[0]
                        if key in ics_items and ics_items[key][1:3]!=r[1:3]:
                            raise ValueError('Conflicting ICS project metadata: '+key)
                        ics_items.setdefault(key,r)
                    ics_report.append({'ics':code,'count':len(batch),'status':'validated'})
                # Only merge a complete pass; committee results have primary precedence.
                if any(k in items and items[k][1:3]!=r[1:3] for k,r in ics_items.items()):
                    raise ValueError('ICS project metadata conflicts with committee result')
                merge(list(ics_items.values()))
                ics_status='validated'
            except Exception as exc:
                ics_status='unavailable or incomplete; committee coverage retained'
                ics_report.append({'status':ics_status,'error':str(exc)})
                print('WARNING: '+ics_status+': '+str(exc),flush=True)
            (out/'ics-coverage-report.json').write_text(json.dumps({'status':ics_status,'groups':ics_report,
                         'candidate_projects':len(ics_items)},ensure_ascii=False,indent=2),encoding='utf-8')
            report.append({'coverage':'ICS 11','status':ics_status})
            (out/'committee-report.json').write_text(json.dumps(report,indent=2),encoding='utf-8')
            # Retired/unlisted committees: verify legacy projects individually; never assume missing means withdrawn.
            for org in unavailable:
                for r in old_groups[org]:
                    if status_of(r[1:])=='Approved':
                        report.append({'committee':org,'project':link_ids(r[5])[0],'designation':r[2],'status':'excluded: formerly approved; not confirmed published'})
                        continue
                    time.sleep(2)
                    def detail():
                        page.goto(r[5],wait_until='domcontentloaded',timeout=60000)
                        detail_link=page.url
                        if link_ids(detail_link)!=link_ids(r[5]): raise ValueError('Legacy project redirected to another standard')
                        row,status=parse_detail(page.content(),detail_link,allow_blank=True)
                        return row,status
                    try:
                        row,status=retry(r[2],detail)
                    except Exception as exc:
                        failures.append(f'Legacy {r[2]}: {exc}')
                        report.append({'committee':org,'project':link_ids(r[5])[0],'designation':r[2],'status':'failed','error':str(exc)})
                        (out/'committee-report.json').write_text(json.dumps(report,indent=2),encoding='utf-8')
                        continue
                    if row: merge([row])
                    entry={'committee':org,'project':link_ids(r[5])[0],'designation':r[2],'status':status}
                    if status.startswith('Unverified:'):
                        entry['blank_status_review']=[{'project_id':link_ids(r[5])[0],'committee':org,'designation':r[2],'link':r[5],'previously_in_database':True,'status':status,'decision':'excluded: no confirmed Published status'}]
                    report.append(entry)
                    print(f'CEN legacy verification: {r[2]}: {status}',flush=True)
                    (out/'committee-report.json').write_text(json.dumps(report,indent=2),encoding='utf-8')
        finally: browser.close()
    audit=[item for c in report for item in c.get('blank_status_review',[])]
    (out/'blank-status-report.json').write_text(json.dumps(audit,ensure_ascii=False,indent=2),encoding='utf-8')
    if failures:
        partial={'unique_projects':len(items),'published':sum(status_of(r)=='Published' for r in items.values()),'approved':sum(status_of(r)=='Approved' for r in items.values()),'failures':failures}
        (out/'partial-extraction-report.json').write_text(json.dumps(partial,ensure_ascii=False,indent=2),encoding='utf-8')
        raise ValueError(f'{len(failures)} catalogue checks failed; {len(items)} unique projects extracted but publication blocked. See partial-extraction-report.json.')
    # Missing projects are compared by official project identifier, not the provisional reference.
    missing=[{'committee':link_ids(r[4])[1],'designation':r[1],'title':r[2],
              'status':status_of(r),'project_id':link_ids(r[4])[0],'link':r[4]}
             for r in items.values() if link_ids(r[4])[0] not in old_ids]
    (out/'new-published.json').write_text(json.dumps(missing,ensure_ascii=False,indent=2),encoding='utf-8')
    return list(items.values()),report
def payload(db):
    stamp=db.execute("SELECT value FROM metadata WHERE key='exported_utc'").fetchone()[0]
    return {"format":1,"exported":stamp,"rows":[list(r) for r in db.execute("SELECT id,acronym,designation,title,'',link,source FROM standards ORDER BY id")]}

def verify(out):
    for name in ("public.sqlite3","search-index.json.gz"):
        if (out/name).stat().st_size>=95_000_000: raise ValueError("File approaching GitHub size limit")
    with closing(sqlite3.connect((out/"public.sqlite3").resolve().as_uri()+"?mode=ro",uri=True)) as db:
        if db.execute("PRAGMA integrity_check").fetchall()!=[("ok",)]: raise ValueError("SQLite integrity failed")
        expected=payload(db)
    with gzip.open(out/"search-index.json.gz","rt",encoding="utf-8") as f:
        if json.load(f)!=expected: raise ValueError("Fast-load index mismatch")

def prepare(dbpath,out,old,rows,inactive,replace_scope=False):
    key=lambda row: link_ids(row[4])[0]
    if not rows or any(len(row)!=6 or row[0]!=NAME or row[5]!=SOURCE or status_of(row)!="Published" or row[3]!=ABSTRACT for row in rows): raise ValueError("Invalid catalogue records")
    new={key(r):r for r in rows}
    if len(new)!=len(rows): raise ValueError("Duplicate current record identity")
    oldkeys={key(r[1:]) for r in old}
    removed=[r for r in old if key(r[1:]) not in new]
    approved_removed=sum(status_of(r[1:])=='Approved' for r in removed)
    old_published=sum(status_of(r[1:])=='Published' for r in old)
    unconfirmed=len(removed)-approved_removed
    if not replace_scope and unconfirmed>max(3,int(old_published*0.15)):
        raise ValueError(f"Too many unconfirmed removals: {unconfirmed}; review required")
    if not replace_scope and len(new)<max(1,int(old_published*0.80)):
        raise ValueError("Catalogue unexpectedly small")
    report={"new":0,"updated":0,"removed":0,"unchanged":0,"explicitly_inactive":len(inactive),"removed_previously_approved":approved_removed}
    changes=[]
    with closing(sqlite3.connect(dbpath.resolve().as_uri()+"?mode=ro",uri=True)) as src, closing(sqlite3.connect(out/"public.sqlite3")) as db:
        if src.execute("PRAGMA integrity_check").fetchall()!=[("ok",)]: raise ValueError("Input integrity failed")
        src.backup(db)
        other=db.execute("SELECT * FROM standards WHERE source<>? ORDER BY id",(SOURCE,)).fetchall()
        # Keep stable IDs for matching current records; deduplicate legacy rows.
        used=set()
        for prev in old:
            ident=key(prev[1:])
            if ident not in new or ident in used:
                db.execute("DELETE FROM standards WHERE id=? AND source=?",(prev[0],SOURCE))
                report["removed"]+=1
                changes.append({"change":"removed","before":list(prev[1:])})
            else:
                used.add(ident); row=new[ident]
                if tuple(prev[1:])!=row:
                    db.execute("UPDATE standards SET acronym=?,designation=?,title=?,abstract=?,link=? WHERE id=? AND source=?",(*row[:5],prev[0],SOURCE))
                    report["updated"]+=1;changes.append({"change":"updated","before":list(prev[1:]),"after":list(row)})
                else: report["unchanged"]+=1
        for ident,row in new.items():
            if ident not in used:
                db.execute("INSERT INTO standards(acronym,designation,title,abstract,link,source) VALUES(?,?,?,?,?,?)",row)
                report["new"]+=1;changes.append({"change":"new","after":list(row)})
        if db.execute("SELECT * FROM standards WHERE source<>? ORDER BY id",(SOURCE,)).fetchall()!=other:
            raise ValueError("Another catalogue changed")
        active=db.execute("SELECT acronym,designation,title,abstract,link,source FROM standards WHERE source=?",(SOURCE,)).fetchall()
        if len(active)!=len(new) or {key(r):r for r in active}!=new: raise ValueError("Source reconciliation failed")
        changed=sum(report[x] for x in ("new","updated","removed"))
        if changed:
            db.execute("INSERT OR REPLACE INTO metadata(key,value) VALUES('exported_utc',?)",(dt.datetime.now(dt.timezone.utc).isoformat(),))
        db.commit()
        (out/"search-index.json.gz").write_bytes(gzip.compress(json.dumps(payload(db),ensure_ascii=False,separators=(",",":")).encode(),mtime=0))
    verify(out)
    (out/"catalogue-changes.json").write_text(json.dumps(changes,ensure_ascii=False,indent=2),encoding="utf-8")
    return changed,report



def harmonised_crosscheck(dbpath,rows,out):
    with closing(sqlite3.connect(dbpath.resolve().as_uri()+'?mode=ro',uri=True)) as db:
        eu=db.execute('SELECT designation,title,link FROM standards WHERE source=? ORDER BY designation',('Standards_EUHS.csv',)).fetchall()
    def norm(s): return re.sub(r'[^a-z0-9]','',s.casefold())
    keys={norm(r[1]) for r in rows if status_of(r)=='Published'}
    gaps=[{'designation':r[0],'title':r[1],'official_eu_link':r[2]} for r in eu if norm(r[0]) not in keys]
    info={'status':'compared existing EUHS source' if eu else 'EUHS source not in input database',
          'eu_records':len(eu),'exact_reference_gaps':len(gaps),'missing':gaps,
          'note':'Reference normalization only; combined amendments may require review. No unverified EU rows added to CEN.'}
    (out/'eu-harmonised-crosscheck.json').write_text(json.dumps(info,ensure_ascii=False,indent=2),encoding='utf-8')
    return info
def main():
    p=argparse.ArgumentParser(description='CEN official current life-science catalogue updater')
    p.add_argument('--db',type=Path,default=Path('public.sqlite3'))
    p.add_argument('--output',type=Path,required=True)
    p.add_argument('--verify-only',action='store_true')
    p.add_argument('--replace-scope',action='store_true',help='Approve a large reduction after reviewing the preview')
    a=p.parse_args()
    if a.verify_only: verify(a.output);return
    a.output.mkdir(parents=True,exist_ok=True)
    identity=hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
    result={'name':NAME,'source':SOURCE,'catalogue':CATALOGUE,'mode':'official-published-only-committee-catalogues','existing':0,'found':0}
    report={'eligible':False,'changed':0,'adapter_id':identity,'sources':[result]}
    try:
        with closing(sqlite3.connect(a.db.resolve().as_uri()+'?mode=ro',uri=True)) as db:
            old=db.execute(f'SELECT {FIELDS} FROM standards WHERE source=? ORDER BY id',(SOURCE,)).fetchall()
        result['existing']=len(old)
        rows,committees=gather(old,a.output)
        result.update(found=len(rows),committees=sum(x.get('status')=='validated' for x in committees),
                      published=sum(status_of(r)=='Published' for r in rows),
                      approved=sum(status_of(r)=='Approved' for r in rows),
                      coverage_gaps=[x for x in committees if 'not listed' in x.get('status','')])
        blank_audit=[item for c in committees for item in c.get('blank_status_review',[])]
        result['blank_status_reviewed']=len(blank_audit)
        result['blank_status_unverified_excluded']=sum(x['decision'].startswith('excluded:') and 'ineligible status' not in x['decision'] for x in blank_audit)
        (a.output/'blank-status-report.json').write_text(json.dumps(blank_audit,ensure_ascii=False,indent=2),encoding='utf-8')
        eu=harmonised_crosscheck(a.db,rows,a.output)
        result['eu_harmonised_exact_reference_gaps']=eu['exact_reference_gaps']
        result['eu_harmonised_crosscheck_status']=eu['status']
        result['ics_coverage']=next((x['status'] for x in committees if x.get('coverage')=='ICS 11'),'not checked')
        if len(rows)<100: raise ValueError('Unexpectedly few current records')
        (a.output/'cen-current-records.json').write_text(json.dumps(rows,ensure_ascii=False,indent=2),encoding='utf-8')
        keys={link_ids(r[4])[0] for r in rows}
        missing=[dict(designation=r[2],title=r[3],link=r[5]) for r in old if link_ids(r[5])[0] not in keys]
        (a.output/'legacy-not-in-current-scope.json').write_text(json.dumps(missing,ensure_ascii=False,indent=2),encoding='utf-8')
        result['legacy_not_in_current_scope']=len(missing)
        previous={link_ids(r[5])[0]:r for r in old}
        result['new_published']=sum(status_of(r)=='Published' and link_ids(r[4])[0] not in previous for r in rows)
        result['new_approved']=sum(status_of(r)=='Approved' and link_ids(r[4])[0] not in previous for r in rows)
        result['approved_to_published']=sum(status_of(r)=='Published' and link_ids(r[4])[0] in previous and previous[link_ids(r[4])[0]][3].startswith(APPROVED_PREFIX) for r in rows)
        changed,counts=prepare(a.db,a.output,old,rows,set(),a.replace_scope)
        result.update(counts,status='validated',final_count=len(rows))
        report.update(eligible=True,changed=changed)
        (a.output/'approval.json').write_text(json.dumps({'source':SOURCE,'adapter_id':identity},sort_keys=True)+'\n',encoding='utf-8')
    except Exception as exc:
        result.update(status='blocked; existing retained',error=str(exc))
        for n in ('public.sqlite3','search-index.json.gz','approval.json'): (a.output/n).unlink(missing_ok=True)
    (a.output/'update-report.json').write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding='utf-8')
    print(json.dumps(result,ensure_ascii=False,indent=2))
if __name__=='__main__': main()


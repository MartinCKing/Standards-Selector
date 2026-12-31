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
    if p.scheme!='https' or p.hostname!='standards.cencenelec.eu' or not m or not re.search(r'f\?p=(?:CEN|CLC|CENELEC):110:',link,re.I):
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
def retry(label,fn):
    for n in range(3):
        try: return fn()
        except Exception as e:
            if n==2: raise
            delay=15*(n+1); print(f'{label}: retry after {delay}s ({e})',flush=True); time.sleep(delay)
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
                if committee not in options:
                    print(f'{committee} absent from {org}; checking combined organization selector',flush=True)
                    org='BOTH'
                    options=open_search(org)
                if committee not in options: raise ValueError(f'Previously discovered committee {committee} disappeared from {org} selector')
                page.locator('#TC_CODE_LIST').select_option(committee)
                alerts.clear()
                with page.expect_navigation(wait_until='domcontentloaded',timeout=60000):
                    page.get_by_role('link',name='SEARCH',exact=True).click()
                if alerts: raise ValueError('Official search alert: '+str(alerts))
                page.wait_for_selector('#DASHBOARD_LISTTCPUBS',timeout=30000)
                if {v for v in ('CEN','CLC') if page.locator(f'input[id=CEN_CLC_CHOICE][value={v}]').is_checked()}!=({'CEN','CLC'} if org=='BOTH' else {org}): raise ValueError('Organization filter lost')
                if page.locator('#TC_CODE_LIST').input_value()!=committee: raise ValueError('Committee selection lost')
                if {v for v in ('S1','S2','S3','S4','S5','S6','S7') if page.locator(f'input[id=STATUS_CHOICE][value={v}]').is_checked()}!={'S6'}: raise ValueError('Published-only status filter lost')
                excluded=[]; pending=[]
                rows=parse_index(page.content(),page.url,committee,excluded=excluded,pending=pending)
                audit=[{**item,'previously_in_database':item['project_id'] in old_published_ids,
                        'status':'Unverified','decision':'excluded: blank status; no detail request'} for item in pending]
                return rows,excluded,audit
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
                    explicit=re.search(r'\b(CEN|CLC|CENELEC)\s*/',code,re.I)
                    if explicit:
                        committee_org[ident]='CLC' if explicit.group(1).upper() in {'CLC','CENELEC'} else 'CEN'
                    elif ident not in committee_org:
                        committee_org[ident]=org
                    code_map.setdefault(code_key(code),set()).add(ident)
                print(f'{org}: {len(options)-1} committee options verified',flush=True)
            for ident in ('1257161','2448818','1257157'):
                if ident in committee_org: committee_org[ident]='CLC'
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
                if org: print(f'Checking {name} ({org}, {committee})',flush=True)
                excluded=[]; audit=[]
                if org:
                    try:
                        rows,excluded,audit=retry(name,lambda:query(committee,org))
                    except Exception as exc:
                        report.append({'committee':committee,'name':name,'organization':org,'status':'failed','error':str(exc)})
                        failures.append(f'{name}: {exc}')
                        (out/'committee-report.json').write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding='utf-8')
                        print(f'WARNING: {name}: search failed; existing committee records retained',flush=True)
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
                if audit:
                    print(f'WARNING: {name}: {len(audit)} blank-status projects excluded from import; existing matching records retained',flush=True)
            print(f'Committee scan finished: {len(items)} unique published projects. No ICS or legacy detail searches.',flush=True)
        finally: browser.close()
    audit=[item for c in report for item in c.get('blank_status_review',[])]
    (out/'blank-status-report.json').write_text(json.dumps(audit,ensure_ascii=False,indent=2),encoding='utf-8')
    missing=[{'committee':link_ids(r[4])[1],'designation':r[1],'title':r[2],
              'status':status_of(r),'project_id':link_ids(r[4])[0],'link':r[4]}
             for r in items.values() if link_ids(r[4])[0] not in old_ids]
    (out/'new-published.json').write_text(json.dumps(missing,ensure_ascii=False,indent=2),encoding='utf-8')
    return list(items.values()),report

def reconcile_committee_rows(old,rows,committees,replace_scope=False):
    # Only complete positive committee results can justify omission-based removal.
    # Missing, failed, zero and anomalously reduced batches keep old records.
    new={link_ids(r[4])[0]:r for r in rows}
    validated={c['committee']:c for c in committees if c.get('status')=='validated'}
    old_counts={}
    for r in old:
        if status_of(r[1:])=='Published':
            org=link_ids(r[5])[1]; old_counts[org]=old_counts.get(org,0)+1
    protected={org for org,c in validated.items() if not c['found'] or
               (not replace_scope and c['found']<0.8*old_counts.get(org,0))}
    inactive={x['project_id'] for c in validated.values() for x in c.get('excluded_inactive',[])}
    blank={x['project_id'] for c in validated.values() for x in c.get('blank_status_review',[])}
    retained=[]; absent=[]
    for prev in old:
        r=tuple(prev[1:]); ident,org=link_ids(r[4])
        if ident in new or status_of(r)=='Approved' or ident in inactive: continue
        if org not in validated or org in protected or ident in blank:
            new[ident]=r
            retained.append({'designation':r[1],'project_id':ident,'committee':org,
                             'reason':'committee not verified' if org not in validated else 'blank status' if ident in blank else 'zero or unusually small result'})
        else:
            absent.append({'designation':r[1],'project_id':ident,'committee':org})
    # Additional conservative global guard: keep omission-only removals for review
    # when a large overall reduction would otherwise occur.
    if not replace_scope and len(absent)>max(3,int(sum(old_counts.values())*0.15)):
        restore={x['project_id'] for x in absent}
        for prev in old:
            r=tuple(prev[1:]); ident=link_ids(r[4])[0]
            if ident in restore: new.setdefault(ident,r)
        retained.extend({**x,'reason':'large omission-only reduction; review required'} for x in absent)
        absent=[]
    return list(new.values()),retained,absent,inactive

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
    old_rows={tuple(r[1:]) for r in old}
    if not rows or any(len(row)!=6 or row[0]!=NAME or row[5]!=SOURCE or status_of(row)!="Published" or (row[3]!=ABSTRACT and tuple(row) not in old_rows) for row in rows): raise ValueError("Invalid catalogue records")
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
        result['ics_coverage']='not run; committee-only'
        if len(rows)<100: raise ValueError('Unexpectedly few confirmed published records; no update')
        (a.output/'cen-current-records.json').write_text(json.dumps(rows,ensure_ascii=False,indent=2),encoding='utf-8')
        keys={link_ids(r[4])[0] for r in rows}
        missing=[dict(designation=r[2],title=r[3],link=r[5]) for r in old if link_ids(r[5])[0] not in keys]
        (a.output/'legacy-not-in-current-scope.json').write_text(json.dumps(missing,ensure_ascii=False,indent=2),encoding='utf-8')
        result['legacy_not_in_current_scope']=len(missing)
        previous={link_ids(r[5])[0]:r for r in old}
        result['new_published']=sum(status_of(r)=='Published' and link_ids(r[4])[0] not in previous for r in rows)
        result['new_approved']=sum(status_of(r)=='Approved' and link_ids(r[4])[0] not in previous for r in rows)
        result['approved_to_published']=sum(status_of(r)=='Published' and link_ids(r[4])[0] in previous and previous[link_ids(r[4])[0]][3].startswith(APPROVED_PREFIX) for r in rows)
        final,retained,absent,inactive=reconcile_committee_rows(old,rows,committees,a.replace_scope)
        (a.output/'retained-unverified.json').write_text(json.dumps(retained,ensure_ascii=False,indent=2),encoding='utf-8')
        (a.output/'removed-from-verified-committees.json').write_text(json.dumps(absent,ensure_ascii=False,indent=2),encoding='utf-8')
        result['retained_unverified']=len(retained)
        result['failed_committees']=[x for x in committees if x.get('status')=='failed']
        result['complete_committee_coverage']=not result['failed_committees'] and not result['coverage_gaps']
        changed,counts=prepare(a.db,a.output,old,final,inactive,True)
        result.update(counts,status='validated',final_count=len(final))
        report.update(eligible=True,changed=changed)
        (a.output/'approval.json').write_text(json.dumps({'source':SOURCE,'adapter_id':identity},sort_keys=True)+'\n',encoding='utf-8')
    except Exception as exc:
        result.update(status='blocked; existing retained',error=str(exc))
        for n in ('public.sqlite3','search-index.json.gz','approval.json'): (a.output/n).unlink(missing_ok=True)
    (a.output/'update-report.json').write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding='utf-8')
    print(json.dumps(result,ensure_ascii=False,indent=2))
if __name__=='__main__': main()


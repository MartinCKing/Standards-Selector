'use strict';
const $=id=>document.getElementById(id), tbody=$('tableBody'), container=$('tableContainer');
const selections={focused:new Set(),isoFull:new Set()};
let all=[],filtered=[],displayed=0,selected=selections.focused,selectedOnly=false,ready=false,timer,phase='loading',snapshotDate='',snapshotSource='',snapshotUpstream='',mode='',loadController=null;
// Rolling recent events use a separate index; all underlying rows remain in the public catalogue.
const RECENT_GROUPS={'new-1d':86400000,'new-7d':7*86400000};
let recentEvents=new Map(),recentPhase='idle',recentGenerated='',recentPromise=null;
const recentGroup=()=>String($('guidanceDropdown').value).toLowerCase();
const isRecent=g=>Object.prototype.hasOwnProperty.call(RECENT_GROUPS,g);
function recentRecord(r,g){
  const item=recentEvents.get(String(r[0]));
  if(!item||!item.event_at||item.source!==r[6]||item.acronym!==r[1]||item.designation!==r[2]||item.title!==r[3]||item.link!==r[5])return null;
  const t=Date.parse(item.event_at),age=Date.now()-t;
  return Number.isFinite(t)&&age>=0&&age<=RECENT_GROUPS[g]?item:null;
}
function loadRecent(){
  if(recentPromise)return recentPromise;
  recentPhase='loading';
  recentPromise=fetch('recent-catalogue.json',{cache:'no-store'}).then(r=>{
    if(!r.ok)throw new Error('HTTP '+r.status);
    return r.json();
  }).then(data=>{
    if(data.version!==1||!Array.isArray(data.entries)||!Number.isFinite(Date.parse(data.generated_at)))throw new Error('Invalid recent index');
    recentEvents=new Map(data.entries.map(e=>[String(e.id),e]));
    recentGenerated=data.generated_at;recentPhase='ready';
  }).catch(()=>{recentEvents=new Map();recentGenerated='';recentPhase='error';}).finally(()=>{
    recentPromise=null;
    if(isRecent(recentGroup())&&ready)refresh();
  });
  return recentPromise;
}
function recentLabel(e){
  const day=new Intl.DateTimeFormat('en-CA',{timeZone:'Europe/Zurich',year:'numeric',month:'2-digit',day:'2-digit'}).format(new Date(e.event_at));
  const kind=e.event_kind==='listed'?'Recent publication':e.event_kind==='updated'?(e.event_basis==='publisher'?'Updated':'Catalogue change'):'New';
  const basis=e.event_basis==='publisher'?'publisher date':'first detected';
  return [e.acronym,kind,day,basis].join(' · ');
}
const desiredMode=()=> $('guidanceDropdown').value==='ISO-FULL'?'isoFull':'focused';
const designations=new Intl.Collator(undefined,{numeric:true,sensitivity:'base'});
const complete=()=>phase==='full'||phase==='offline';
const partial=()=>phase==='preview'||phase==='preview-error';
const batch=250;
// Sorting control lives beside the Designation filter; no index.html edits needed.
const sortSelect=document.createElement('select');sortSelect.id='designationSort';
sortSelect.setAttribute('aria-label','Sort results by designation or date');
sortSelect.title='Choose automatic catalogue order, reference order, or publication date';
Object.assign(sortSelect.style,{display:'block',maxWidth:'100%',width:'100%',marginTop:'3px',fontSize:'12px'});
for(const [value,label] of [['auto','Sort: Automatic'],['designation','Sort: Designation'],['date','Sort: Date (newest first)']]){
  const option=document.createElement('option');option.value=value;option.textContent=label;sortSelect.append(option);
}
$('designationSearch').insertAdjacentElement('afterend',sortSelect);
const requestedSort=new URLSearchParams(location.search).get('sort');
if(['auto','designation','date'].includes(requestedSort))sortSelect.value=requestedSort;
function sortMode(){return sortSelect.value;}

document.body.classList.add('hide-abstract');
function matcher(q){q=normalizeSpaces(q);if(!q)return ()=>true;if(!q.includes('*'))return v=>normalizeSpaces(v).includes(q);const pattern=new RegExp(q.split('*').map(x=>x.replace(/[.*+?^${}()|[\]\\]/g,'\\$&')).join('.*'),'i');return v=>pattern.test(normalizeSpaces(v));}
const authorityGroups = new Set(["npra", "moh-my", "mahtas", "my-cpg", "mda", "mhra", "nmpa", "drap", "titck", "hpra", "pmda", "hsa", "hkmdd", "mfds", "healthcanada", "anvisa", "sfda", "cdsco", "tfda", "thai-fda", "dav", "fda-ph", "medsafe", "bfarm", "ansm", "who"]);
function groupScore(r,g){if(!g)return 0;if(authorityGroups.has(g))return String(r[6]||'').toLowerCase()===`guidance_${g}.csv`?5:0;let name=r[6].replace(/\.csv$/i,'').toLowerCase();const bySource=name===`standards_${g}`||name===`guidance_${g}`||g==='iso'&&name==='standards_iso_2026'||g==='fdacs'&&name==='fda_consensus_standards'||g==='sopp'&&name==='fda_cber_sopps'||g==='meddev'&&name==='meddev_guidance';const score=getDropdownSourceScore({'ASD Acronym':r[1],Designation:r[2],'Title of Standard':r[3]},g);return Math.max(score,bySource?5:0);}
function fields(){return [$('designationSearch').value,$('titleSearch').value,$('abstractSearch').value];}
// Standards: natural reference order. Guidance: official publication/update dates newest first.
const orderCache=new WeakMap();
const monthNumbers={jan:1,feb:2,mar:3,apr:4,may:5,jun:6,jul:7,aug:8,sep:9,oct:10,nov:11,dec:12};
function catalogueDate(value){
  const s=String(value||'').trim();
  let m=s.match(/^((?:18|19|20)\d{2})(?:-(\d{2})(?:-(\d{2}))?)?(?![\d-])/),y,mo=0,d=0;
  if(m){y=Number(m[1]);mo=Number(m[2]||0);d=Number(m[3]||0);if((m[2]&&!mo)||(m[3]&&!d))return 0;}
  else if(m=s.match(/^(\d{1,2})[. ]+([a-z]{3,9})[ ,]+((?:18|19|20)\d{2})\b/i)){d=Number(m[1]);mo=monthNumbers[m[2].slice(0,3).toLowerCase()];y=Number(m[3]);}
  else if(m=s.match(/^([a-z]{3,9})[ ,]+(?:(\d{1,2}),?\s+)?((?:18|19|20)\d{2})\b/i)){mo=monthNumbers[m[1].slice(0,3).toLowerCase()];d=Number(m[2]||0);y=Number(m[3]);}
  else return 0;
  if(!Number.isInteger(mo)||mo<0||mo>12||d<0||d>31||d&&!mo)return 0;
  if(d&&new Date(Date.UTC(y,mo-1,d)).getUTCMonth()!==mo-1)return 0;
  return y*10000+mo*100+d;
}
function designationParts(row){
  let ref=String(row[2]||'').trim(),date=0;
  // Date-only values and date prefixes/suffixes separated from the document type.
  const prefix=ref.match(/^((?:18|19|20)\d{2}-\d{2}(?:-\d{2})?)(?=$|\s|[|:])/);
  if(prefix&&(date=catalogueDate(prefix[1])))ref=ref.slice(prefix[0].length).replace(/^[\s|:–—-]+/,'');
  const labeled=ref.match(/^((?:18|19|20)\d{2})\s*\|\s*/);
  if(labeled){date=catalogueDate(labeled[1]);ref=ref.slice(labeled[0].length);}
  const suffix=ref.match(/\s+\|\s+((?:18|19|20)\d{2}(?:-\d{2}(?:-\d{2})?)?)$/);
  if(suffix&&(date=catalogueDate(suffix[1])))ref=ref.slice(0,suffix.index);
  // A bare year on a guidance entry is not a formal reference.
  if(/^(?:18|19|20)\d{2}$/.test(ref)&&/^guidance_/i.test(row[6]||'')){date=catalogueDate(ref);ref='';}
  const genericYear=ref.match(/^(.*?\b(?:guidance|guideline|guide|article|publication|report|white paper|position paper|technical document|information document|notice|book|resource))\s*\(?(?:\s*)((?:18|19|20)\d{2})\)?$/i);
  if(genericYear){date=catalogueDate(genericYear[2]);ref=genericYear[1];}
  // Version/revision/edition alone does not identify a numbered document series.
  const code=ref.replace(/\b(?:version|ver\.?|revision|rev\.?|edition|ed\.?)\s*[:.]?\s*v?\d+(?:[.\-/]\d+)*[a-z]?\b/gi,'').replace(/\b\d+(?:st|nd|rd|th)\s+edition\b/gi,'').replace(/^\s*v\d+(?:\.\d+)*\s*$/i,'');
  return {numbered:/\d/.test(code),date};
}
function isNonStandard(row){
  const source=String(row[6]||'');
  // NIST technical publications are chronological; formal FIPS standards retain natural order.
  if(/^standards_nist\.csv$/i.test(source))return !/^(?:NIST\s+|NBS\s+)?FIPS\b/i.test(String(row[2]||''));
  return /^(?:guidance_|fda_cber_sopps\.csv$|standards_(?:globalaci|iaf)\.csv$)/i.test(source);
}
function sourceDate(value,source){
  const s=String(value||'').trim();
  // These catalogues explicitly use day-first numerical dates.
  const m=s.match(/^(\d{1,2})[./](\d{1,2})[./]((?:18|19|20)\d{2})(?!\d)/);
  if(m&&/^guidance_(?:mdsap|team-nb)\.csv$/i.test(source)){
    return catalogueDate(`${m[3]}-${m[2].padStart(2,'0')}-${m[1].padStart(2,'0')}`);
  }
  return catalogueDate(s);
}
function catalogueOrder(row){
  if(orderCache.has(row))return orderCache.get(row);
  const result=designationParts(row), source=String(row[6]||''), metadata=String(row[4]||'');
  result.nonstandard=isNonStandard(row);
  result.showDate=true;
  // For formal standards, only explicit publisher metadata counts. Never interpret the edition/reference year as a publication date.
  if(!result.nonstandard&&!/^standards_nist\.csv$/i.test(source))result.date=0;
  // Only an official FDA Issue Date counts for FDA catalogue ordering.
  if(/^guidance_fda\.csv$/i.test(source)){
    const official=String(row[2]||'').match(/^((?:18|19|20)\d{2}-\d{2}-\d{2})\s*\|/);
    result.date=official?catalogueDate(official[1]):0;
    result.position=Number(metadata.match(/FDA same-day order:\s*(\d+)/i)?.[1]||Number.MAX_SAFE_INTEGER);
  }else if(result.showDate){
    // Prefer explicitly labelled publication/issue dates over last-updated dates.
    // Do not use implementation/effective dates, years in titles or detection dates.
    const publication=result.nonstandard?metadata.match(/(?<!First )\b(?:publication(?: date)?|published\/listed|published(?: on)?|issue date|date of publication|release date|EDQM RSS publication notice)\s*(?::|\|)\s*([^\n;|]+)/i):metadata.match(/(?:^|\n)\s*(?:publication date|published|issue date)\s*:\s*([^\n;|]+)/i);
    const updated=metadata.match(/\b(?:last updated|last revised|updated on|revision date)\s*(?::|\|)\s*([^\n;|]+)/i);
    const bare=/^guidance_(?:cioms|mdsap)\.csv$/i.test(source)&&/^(?:(?:18|19|20)\d{2}|\d{1,2}[./]\d{1,2}[./]\d{4})$/.test(metadata.trim())?sourceDate(metadata,source):0;
    const adopted=/^guidance_ich\.csv$/i.test(source)?metadata.match(/\b(?:Adoption date|Adopted\s*\(Step 4\))\s*:\s*([^\n;|]+)/i):null;
    const first=/^guidance_ipec\.csv$/i.test(source)?metadata.match(/\bFirst publication date\s*:\s*([^\n;|]+)/i):null;
    const effective=/^(?:fda_cber_sopps|guidance_mda)\.csv$/i.test(source)?metadata.match(/\bEffective date\s*:\s*([^\n;|]+)/i):null;
    const unYear=/^guidance_ghs\.csv$/i.test(source)&&/Official United Nations publication/.test(metadata)?String(row[3]||'').match(/\(((?:18|19|20)\d{2})\)$/):null;
    const approval=/^standards_ansi_pdf\.csv$/i.test(source)?metadata.match(/\bApproval date:\s*((?:18|19|20)\d{2}-\d{2}-\d{2})/i):null;
    const bulletin=/^standards_bsi\.csv$/i.test(source)?metadata.match(/\bPublication bulletin month:\s*((?:18|19|20)\d{2}-\d{2})/i):null;
    const oj=/^standards_euhs\.csv$/i.test(source)?metadata.match(/\bOJ date\s+((?:18|19|20)\d{2}-\d{2}-\d{2})/i):null;
    const recognition=/^fda_consensus_standards\.csv$/i.test(source)?metadata.match(/\bDate of entry:\s*(\d{1,2})\/(\d{1,2})\/((?:18|19|20)\d{2})/i):null;
    const recognitionDate=recognition?catalogueDate(`${recognition[3]}-${recognition[1].padStart(2,'0')}-${recognition[2].padStart(2,'0')}`):0;
    result.date=result.date||sourceDate(publication?.[1],source)||bare||sourceDate(adopted?.[1],source)||sourceDate(updated?.[1],source)||sourceDate(first?.[1],source)||sourceDate(effective?.[1],source)||sourceDate(unYear?.[1],source)||sourceDate(approval?.[1],source)||sourceDate(bulletin?.[1],source)||sourceDate(oj?.[1],source)||recognitionDate;
  }
  orderCache.set(row,result);
  return result;
}
function formatCatalogueDate(n){
  const y=Math.floor(n/10000),m=Math.floor(n/100)%100,d=n%100;
  return String(y)+(m?'-'+String(m).padStart(2,'0'):'')+(d?'-'+String(d).padStart(2,'0'):'');
}
function displayDesignation(row){
  const raw=String(row[2]||'').trim(),order=catalogueOrder(row);
  if(!order.showDate||!order.date)return raw;
  const date=formatCatalogueDate(order.date);
  // Preserve the existing FDA date prefix and official designation without duplication.
  if(raw===date||raw.startsWith(date+' |'))return raw;
  const suffix=raw.match(/\s+\|\s+((?:18|19|20)\d{2}(?:-\d{2}(?:-\d{2})?)?)$/);
  const ref=suffix&&catalogueDate(suffix[1])===order.date?raw.slice(0,suffix.index):raw;
  return date+' | '+(ref||'Guidance');
}
function referenceForSort(row){
  let ref=String(row[2]||'').trim();
  // Strip only the date decoration, not a year inside a formal designation.
  if(catalogueOrder(row).showDate){
    ref=ref.replace(/^(?:18|19|20)\d{2}(?:-\d{2}(?:-\d{2})?)?\s*\|\s*/,'')
           .replace(/\s*\|\s*(?:18|19|20)\d{2}(?:-\d{2}(?:-\d{2})?)?$/,'');
  }
  return ref;
}
function compareCatalogue(a,b,group,rank,sort='auto'){
  if(rank){const relevance=b.score-a.score||b.hits-a.hits;if(relevance)return relevance;}
  if(sort==='designation'){
    return designations.compare(referenceForSort(a.r),referenceForSort(b.r))||designations.compare(a.r[3],b.r[3])||a.r[0]-b.r[0];
  }
  if(sort==='date'){
    const x=catalogueOrder(a.r),y=catalogueOrder(b.r),dx=x.showDate?x.date:0,dy=y.showDate?y.date:0;
    if(dx!==dy)return dy-dx;
    if(dx&&a.r[6]===b.r[6]&&/^guidance_fda\.csv$/i.test(a.r[6])){
      const sameDay=x.position-y.position;if(sameDay)return sameDay;
    }
    // Group same-day results by source for a transitive, deterministic tie-break.
    if(dx){const source=designations.compare(a.r[6],b.r[6]);if(source)return source;}
    return designations.compare(referenceForSort(a.r),referenceForSort(b.r))||designations.compare(a.r[3],b.r[3])||a.r[0]-b.r[0];
  }
  // Preserve exact source priority on the FDA and Team-NB dropdowns.
  if(!rank&&['fda','team-nb'].includes(group)){
    const exact=r=>String(r[6]).toLowerCase()===`guidance_${group}.csv`;
    const priority=Number(exact(b.r))-Number(exact(a.r));if(priority)return priority;
  }
  const x=catalogueOrder(a.r),y=catalogueOrder(b.r);
  // In mixed views retain standards first; guidance rows then follow date order.
  if(x.nonstandard!==y.nonstandard)return Number(x.nonstandard)-Number(y.nonstandard);
  if(x.nonstandard){
    const chronological=y.date-x.date;if(chronological)return chronological;
    if(x.date&&/^guidance_fda\.csv$/i.test(a.r[6])&&/^guidance_fda\.csv$/i.test(b.r[6])){
      const sameDay=x.position-y.position;if(sameDay)return sameDay;
    }
    // Explicit source key makes ties transitive across FDA and other catalogues.
    if(x.date){const source=designations.compare(a.r[6],b.r[6]);if(source)return source;}
    // Unknown dates last; retain designation order where dates are unavailable.
    if(x.numbered!==y.numbered)return Number(y.numbered)-Number(x.numbered);
    if(x.numbered){const ref=designations.compare(a.r[2],b.r[2]);if(ref)return ref;}
    return designations.compare(a.r[3],b.r[3])||designations.compare(a.r[2],b.r[2])||a.r[0]-b.r[0];
  }
  if(x.numbered!==y.numbered)return Number(y.numbered)-Number(x.numbered);
  if(x.numbered)return designations.compare(a.r[2],b.r[2])||designations.compare(a.r[3],b.r[3])||a.r[0]-b.r[0];
  return y.date-x.date||designations.compare(a.r[3],b.r[3])||designations.compare(a.r[2],b.r[2])||a.r[0]-b.r[0];
}
function compute(){const q=fields(),m=q.map(matcher),group=mode==='isoFull'?'':$('guidanceDropdown').value.toLowerCase(),rank=$('rankAll').checked;if(isRecent(group)){if(recentPhase!=='ready')return [];return all.map(r=>({r,event:recentRecord(r,group),hits:m.map((fn,i)=>fn(i===0?displayDesignation(r):r[i+2]))})).filter(x=>x.event&&(!selectedOnly||selected.has(x.r[0]))&&(rank||x.hits.every(Boolean))).sort((a,b)=>sortMode()!=='auto'?compareCatalogue(a,b,group,false,sortMode()):Date.parse(b.event.event_at)-Date.parse(a.event.event_at)||Date.parse(b.event.detected_at)-Date.parse(a.event.detected_at)||designations.compare(a.r[2],b.r[2])||a.r[0]-b.r[0]).map(x=>x.r);}return all.map(r=>{let hits=m.map((fn,i)=>fn(i===0?displayDesignation(r):r[i+2]));return {r,score:groupScore(r,group),hits:hits.filter((x,i)=>x&&q[i].trim()).length,match:hits.every(Boolean)}}).filter(x=>(!selectedOnly||selected.has(x.r[0]))&&(rank||(x.match&&(!group||x.score>0)))).sort((a,b)=>compareCatalogue(a,b,group,rank,sortMode())).map(x=>x.r);}
function highlight(node,value,q){const text=String(value??'');const needle=String(q??'').trim();if(!needle||needle.includes('*')){node.textContent=text;return;}const re=new RegExp(needle.replace(/[.*+?^${}()|[\]\\]/g,'\\$&'),'gi');let last=0;for(const m of text.matchAll(re)){node.append(document.createTextNode(text.slice(last,m.index)));let mark=document.createElement('mark');mark.textContent=m[0];node.append(mark);last=m.index+m[0].length;}node.append(document.createTextNode(text.slice(last)));}
function contentCell(tr,value,link,q,cls){const td=tr.insertCell();if(cls)td.className=cls;let node=td;if(safeLink(link)){node=document.createElement('a');node.href=link;node.target='_blank';node.rel='noopener noreferrer';td.append(node);}highlight(node,value,q);}
function appendRows(){const fragment=document.createDocumentFragment(),q=fields();for(const r of filtered.slice(displayed,displayed+batch)){const tr=document.createElement('tr');tr.dataset.id=r[0];tr.classList.toggle('selected-row',selected.has(r[0]));const td=tr.insertCell(),check=document.createElement('input');check.type='checkbox';check.disabled=!complete();check.checked=selected.has(r[0]);check.setAttribute('aria-label','Select '+(r[2]||r[3]));td.append(check);check.addEventListener('change',()=>toggle(r[0],check.checked,tr));const copilot='https://martincking.github.io/QA-RA-AI-Validation/?q='+encodeURIComponent((r[2]+' '+r[3]).trim());contentCell(tr,'Copilot',copilot,'');contentCell(tr,displayDesignation(r),r[5],q[0]);contentCell(tr,r[3],r[5],q[1]);if(isRecent(recentGroup())){const event=recentRecord(r,recentGroup());if(event){const note=document.createElement('small');note.style.display='block';note.style.opacity='0.8';note.textContent=recentLabel(event);tr.cells[tr.cells.length-1].append(note);}}contentCell(tr,r[4],'',q[2],'abstract');tr.addEventListener('click',e=>{if(!complete()||e.target.closest('a,input,button'))return;check.checked=!check.checked;toggle(r[0],check.checked,tr);});fragment.append(tr);}tbody.append(fragment);displayed=Math.min(filtered.length,displayed+batch);}
function toggle(id,on,tr){if(!complete())return;if(on)selected.add(id);else selected.delete(id);tr.classList.toggle('selected-row',on);updateButtons();if(selectedOnly&&!on)refresh();}
function updateButtons(){$('displaySelected').textContent=(selectedOnly?'Show search results':'Show selected')+' ('+selected.size.toLocaleString()+')';$('displaySelected').disabled=!complete();$('export').disabled=!complete()||!selected.size;$('exportExcel').disabled=$('exportJSON').disabled=!complete()||!filtered.length;$('hideAbstract').disabled=partial()||!ready;}
function statusText(){if(isRecent(recentGroup())){if(recentPhase==='loading'||recentPhase==='idle')return 'Loading recent catalogue changes…';if(recentPhase==='error')return 'Recent catalogue history unavailable. Run the Recent catalogue history workflow, then refresh.';}const name=mode==='isoFull'?'ISO Full · ':$('guidanceDropdown').value==='ISO'?'ISO Lifescience · ':'';const recentName=isRecent(recentGroup())?(recentGroup()==='new-1d'?'Last 24 hours · ':'Last 7 days · '):'';const count=`${recentName}${name}${filtered.length.toLocaleString()} ${selectedOnly?'selected results':'matching entries'} · ${all.length.toLocaleString()} total`;const date=mode==='isoFull'?(snapshotUpstream||snapshotDate?` · ISO data ${String(snapshotUpstream||snapshotDate).slice(0,10)}`:'')+(snapshotSource.includes('relaton-data-iso')?' · via Relaton':''):(snapshotDate?` · snapshot ${snapshotDate.slice(0,10)}`:'');if(partial()&&$('abstractSearch').value.trim())return (phase==='preview-error'?'Abstract search unavailable until the full database loads':'Waiting for full database to search abstracts…')+date;if(phase==='preview')return count+' · Quick index; loading full database…'+date;if(phase==='preview-error')return count+' · Preview only; full database unavailable. Refresh to retry.'+date;if(phase==='cached')return count+' · Cached; checking for updates…'+date;if(phase==='offline')return count+' · Offline cache; may not be current'+date;return count+date+(isRecent(recentGroup())&&recentGenerated?' · changes checked '+new Date(recentGenerated).toLocaleString('en-GB',{timeZone:'Europe/Zurich'}):'');}
function refresh({keepScroll=false}={}){clearTimeout(timer);if(!ready)return;const previous=container.scrollTop;filtered=partial()&&$('abstractSearch').value.trim()?[]:compute();displayed=0;tbody.replaceChildren();appendRows();container.scrollTop=keepScroll?previous:0;$('entriesLoaded').textContent=statusText();updateButtons();}
new IntersectionObserver(entries=>{if(entries.some(e=>e.isIntersecting)&&displayed<filtered.length)appendRows();},{root:container,rootMargin:'700px'}).observe($('sentinel'));
container.addEventListener('scroll',()=>{if(displayed<filtered.length&&container.scrollHeight-container.scrollTop-container.clientHeight<700)appendRows();});
for(const id of ['designationSearch','titleSearch','abstractSearch']){$(id).addEventListener('input',()=>{selectedOnly=false;clearTimeout(timer);timer=setTimeout(refresh,180)});$(id).addEventListener('keydown',e=>{if(e.key==='Enter')refresh();});}
function syncGroupURL(){const url=new URL(location.href);if($('guidanceDropdown').value)url.searchParams.set('dropdownwindow',$('guidanceDropdown').value);else url.searchParams.delete('dropdownwindow');history.replaceState(null,'',url);}
$('guidanceDropdown').onchange=()=>{selectedOnly=false;syncGroupURL();if(isRecent(recentGroup()))loadRecent();if(desiredMode()!==mode||phase==='error')startCatalogue(desiredMode());else refresh();};
$('rankAll').onchange=()=>{selectedOnly=false;refresh();};
sortSelect.onchange=()=>{const url=new URL(location.href);if(sortMode()==='auto')url.searchParams.delete('sort');else url.searchParams.set('sort',sortMode());history.replaceState(null,'',url);refresh();};
$('clearFilters').onclick=()=>{for(const id of ['designationSearch','titleSearch','abstractSearch'])$(id).value='';if(mode!=='isoFull')$('guidanceDropdown').value='';$('rankAll').checked=false;sortSelect.value='auto';const url=new URL(location.href);url.searchParams.delete('sort');history.replaceState(null,'',url);selectedOnly=false;syncGroupURL();refresh();};
$('displaySelected').onclick=()=>{selectedOnly=!selectedOnly;if(selectedOnly){for(const id of ['designationSearch','titleSearch','abstractSearch'])$(id).value='';if(mode!=='isoFull')$('guidanceDropdown').value='';$('rankAll').checked=false;syncGroupURL();}refresh();};
$('clearSelections').onclick=()=>{selected.clear();selectedOnly=false;refresh();};
$('hideAbstract').onclick=()=>{let hidden=document.body.classList.toggle('hide-abstract');$('hideAbstract').textContent=hidden?'Show abstract':'Hide abstract';};
const exportRows=rows=>rows.map(r=>{const values=r.slice(1);values[1]=displayDesignation(r);return values;});
$('export').onclick=()=>{if(!complete())return;const esc=v=>'"'+String(v??'').replace(/"/g,'""')+'"';const csv=[catalogueColumns,...exportRows(all.filter(r=>selected.has(r[0])).map(r=>({r,score:0,hits:0})).sort((a,b)=>compareCatalogue(a,b,'',false,sortMode())).map(x=>x.r))].map(row=>row.map(esc).join(',')).join('\r\n');saveBlob(new Blob(['\ufeff',csv],{type:'text/csv;charset=utf-8'}),'Selected_Standards.csv');};
$('exportExcel').onclick=()=>{if(!complete())return;refresh();if(filtered.length)saveBlob(selectionExcel(exportRows(filtered)),'Standards_Selection.xlsx');};
$('exportJSON').onclick=()=>{if(!complete())return;refresh();if(filtered.length)saveBlob(new Blob([selectionJSON(exportRows(filtered))],{type:'application/json'}),'Standards_Selection.json');};
const query=new URLSearchParams(location.search);for(const [key,id] of [['dropdownwindow','guidanceDropdown'],['designation','designationSearch'],['title','titleSearch'],['abstract','abstractSearch']])if(query.has(key)){let value=query.get(key);if(key==='dropdownwindow'){const normalized=value.trim().toLowerCase().replace(/[\s_-]+/g,'');if(normalized==='new1d')value='NEW-1D';else if(normalized==='new7d')value='NEW-7D';else if(normalized==='isofull')value='ISO-FULL';else if(normalized==='iso'||normalized==='isolifescience'||normalized==='isolifesciences')value='ISO';}$(id).value=value;}
function startCatalogue(nextMode){
  loadController?.abort();const controller=new AbortController();loadController=controller;
  clearTimeout(timer);mode=nextMode;selected=selections[mode];selectedOnly=false;all=[];filtered=[];displayed=0;ready=false;phase='loading';snapshotDate='';snapshotSource='';snapshotUpstream='';
  $('isoAttribution').hidden=mode!=='isoFull';$('entriesLoaded').textContent=mode==='isoFull'?'Loading ISO Full catalogue…':'Loading Standards & Guidance catalogue…';
  tbody.replaceChildren();for(let i=0;i<5;i++){const tr=tbody.insertRow();tr.className='loading-row';tr.setAttribute('aria-hidden','true');for(let j=0;j<5;j++){const td=tr.insertCell();if(j===2||j===3)td.append(document.createElement('i'));if(j===4)td.className='abstract';}}
  container.scrollTop=0;updateButtons();
  progressiveCatalogue(state=>{
    if(loadController!==controller||controller.signal.aborted)return;
    phase=state.phase;
    if(phase==='error'){$('entriesLoaded').textContent=mode==='isoFull'?'ISO Full catalogue unavailable. Select ISO Lifescience or publish the ISO database, then refresh.':'Unable to load database: '+state.error;tbody.replaceChildren();updateButtons();return;}
    snapshotDate=state.exported||'';snapshotSource=state.source||'';snapshotUpstream=state.upstream||'';
    if(state.unchanged&&ready){$('entriesLoaded').textContent=statusText();for(const checkbox of tbody.querySelectorAll('input[type=checkbox]'))checkbox.disabled=false;updateButtons();return;}
    all=state.rows;ready=true;refresh({keepScroll:phase==='full'||phase==='offline'});
  },{mode,signal:controller.signal});
}
if(isRecent(recentGroup()))loadRecent();
startCatalogue(desiredMode());

setInterval(()=>{if(isRecent(recentGroup())&&ready&&recentPhase==='ready')refresh({keepScroll:true});},60000);

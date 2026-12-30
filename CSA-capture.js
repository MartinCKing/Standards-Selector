(function(){
try{
const canonical='https://store.csastandards.org/store/health-care-and-well-being/';
if(location.origin+location.pathname!==canonical||location.search) throw Error('Open the official Health Care and Well-being catalogue first.');
const key='CSA_REFERENCE_CAPTURE_V1';
const filters=[...document.querySelectorAll('input.urlfilter:checked')].map(x=>x.name+':'+x.value).sort();
const active=document.querySelector('input[id="Active"]');
const newest=document.querySelector('#current_editions');
if(!active?.checked || filters.join(',')!=='status_en:Active' || !newest || newest.checked) throw Error('Select only Active. Clear all other filters and uncheck Show Newest Editions Only.');
const num=(x)=>Number(String(x??'').replace(/[^0-9]/g,''));
const total=num(document.querySelector('.nonsearchcount')?.textContent);
const size=num(document.querySelector('#perpage-sel')?.getAttribute('data-id'));
const page=num(document.querySelector('#psnumInput')?.value);
const pg=document.querySelector('#pstol');
const pages=num(pg?.getAttribute('data-page'));
if(size!==100||total<50||pages!==Math.ceil(total/100)||num(pg?.getAttribute('data-total'))!==total||page<1||page>pages) throw Error('Set Items Per Page to 100, wait for results, and start on page 1.');
const clean=x=>String(x??'').replace(/\s+/g,' ').trim();
const inactive=/^(withdrawn|superseded|obsolete|draft|coming soon|forthcoming|pre[- ]?order|new work started)\b/i;
const label=/^(withdrawn|superseded|obsolete|draft|coming soon|forthcoming|pre[- ]?order|new work started)$/i;
const cards=[...document.querySelectorAll('.filter-product-card')];
if(cards.length!==Math.min(size,total-(page-1)*size)) throw Error('Page not fully loaded. Please wait and try again.');
const records=cards.map(c=>{
 const a=c.querySelector('h2 a[id^="card_title"]'),t=c.querySelector('.filter-product-disc'),k=c.querySelector('.filter-black-box span');
 const designation=clean(a?.textContent),title=clean(t?.textContent),type=clean(k?.textContent);
 const link=a?.href;
 if(!designation||!title||!type||!link||!/^https:\/\/(store\.csastandards\.org|www\.csagroup\.org|store\.csagroup\.org)\/store\/product\/[^/]+\/?$/i.test(link))throw Error('Unrecognised publication card: '+designation);
 const excluded=inactive.test(designation)||inactive.test(title)||[...c.querySelectorAll('*')].some(x=>!x.children.length&&label.test(clean(x.textContent)));
 return {designation,title,link,type,status:excluded?'excluded':'active'};
});
let data;
if(page===1){data={format:1,source:'Standards_CSA.csv',source_url:canonical,total,page_size:100,pages:[]};}
else{data=JSON.parse(sessionStorage.getItem(key)||'null');if(!data||data.total!==total||data.pages.length!==page-1)throw Error('Capture every page in order in the same tab, starting at page 1.');}
const seen=new Set(data.pages.flatMap(p=>p.records.map(r=>r.link.replace(/\/$/,''))));
for(const r of records){const k=r.link.replace(/\/$/,'');if(seen.has(k))throw Error('Repeated product detected. Restart capture on page 1.');seen.add(k);}
const captured_at=new Date().toISOString();
data.pages.push({page,total,page_size:size,selected_filters:filters,newest_only:false,captured_at,records});
if(page===pages){
 if(seen.size!==total)throw Error('Reference count does not match the catalogue.');
 data.captured_at=captured_at;
 const blob=new Blob([JSON.stringify(data,null,2)],{type:'application/json'});
 const url=URL.createObjectURL(blob);const link=document.createElement('a');link.href=url;link.download='CSA-reference.json';document.body.appendChild(link);link.click();link.remove();setTimeout(()=>URL.revokeObjectURL(url),1000);
 sessionStorage.removeItem(key);
 alert('CSA reference complete: '+total+' active products. Upload CSA-reference.json to GitHub.');
}else{sessionStorage.setItem(key,JSON.stringify(data));alert('Page '+page+' of '+pages+' captured. Click Next, wait for the new results, then click the capture bookmark again.');}
}catch(e){alert('CSA capture stopped: '+e.message);}
})();
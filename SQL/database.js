const catalogueColumns=['ASD Acronym','Designation','Title of Standard','Abstract','Link','Source'];
async function openCatalogue(file){
  const base=new URL('./',location.href);
  const SQL=await initSqlJs({locateFile:name=>new URL('vendor/'+name,base).href});
  let bytes;
  if(file) bytes=new Uint8Array(await file.arrayBuffer());
  else {const url=new URL('public.sqlite3',base);const response=await fetch(url,{cache:'no-cache'});if(!response.ok)throw new Error('Database not found ('+response.status+')');bytes=new Uint8Array(await response.arrayBuffer());}
  const db=new SQL.Database(bytes);
  try{catalogueRows(db);return db;}catch(e){db.close();throw new Error('Not a Standards Selector database: '+e.message);}
}
function catalogueRows(db){return db.exec('SELECT id,acronym,designation,title,abstract,link,source FROM standards ORDER BY id')[0]?.values||[];}
function safeLink(value){try{return ['http:','https:'].includes(new URL(value).protocol);}catch{return false;}}
function saveBlob(blob,name){const url=URL.createObjectURL(blob),a=document.createElement('a');a.href=url;a.download=name;document.body.append(a);a.click();a.remove();setTimeout(()=>URL.revokeObjectURL(url),30000);}

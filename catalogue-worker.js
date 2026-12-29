/* Decode only the requested public SQLite catalogue off the UI thread. */
self.onmessage=async event=>{
  try{
    const {etag,database='public.sqlite3'}=event.data||{};
    if(!['public.sqlite3','iso-full.sqlite3'].includes(database))throw new Error('Unknown catalogue');
    const headers=etag?{'If-None-Match':etag}:{};
    const response=await fetch(new URL(database,self.location.href),{cache:'no-cache',headers});
    const newTag=response.headers.get('ETag')||'';
    if(response.status===304||(response.ok&&etag&&newTag===etag)){self.postMessage({unchanged:true});return;}
    if(!response.ok)throw new Error('Database unavailable ('+response.status+')');
    const bytes=new Uint8Array(await response.arrayBuffer());
    importScripts('vendor/sql-wasm.js');
    const SQL=await initSqlJs({locateFile:name=>new URL('vendor/'+name,self.location.href).href});
    const db=new SQL.Database(bytes);
    try{
      const rows=db.exec('SELECT id,acronym,designation,title,abstract,link,source FROM standards ORDER BY id')[0]?.values||[];
      const meta=key=>db.exec('SELECT value FROM metadata WHERE key=?',[key])[0]?.values[0]?.[0]||'';
      self.postMessage({rows,exported:meta('exported_utc'),source:meta('iso_source'),upstream:meta('iso_upstream_updated'),etag:newTag});
    }finally{db.close();}
  }catch(e){self.postMessage({error:e.message||String(e)});}
};

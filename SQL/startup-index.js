async function startupIndexBytes(rows,exported){
  const data=JSON.stringify({format:1,exported,rows:rows.map(([id,acronym,designation,title,abstract,link,source])=>[id,acronym,designation,title,'',link,source])});
  const raw=new TextEncoder().encode(data);
  // Older browsers can still publish an uncompressed preview with the same filename.
  // The public reader detects the gzip signature before decoding.
  if(!globalThis.CompressionStream)return raw;
  try{return new Uint8Array(await new Response(new Blob([raw]).stream().pipeThrough(new CompressionStream('gzip'))).arrayBuffer());}catch{return raw;}
}

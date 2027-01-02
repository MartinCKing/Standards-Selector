#!/usr/bin/env python3
"""Capture public MFDS catalogue HTML first. No database or Git writes."""
import argparse, datetime, hashlib, json, re, time, shutil
from pathlib import Path
from urllib.parse import urlsplit, urlencode
from urllib.request import Request, build_opener, HTTPRedirectHandler
from urllib.error import HTTPError, URLError
from urllib.robotparser import RobotFileParser
from lxml import html
BASE='https://www.mfds.go.kr'
UA='Standards-Selector-MFDS-catalogue (+https://github.com/MartinCKing/Standards-Selector)'
# Browse only the official catalogues, not document downloads or product registers.
SOURCES=[
 ('en-sitemap','English sitemap','en','/eng/wpge/m_8/de011043l001.do',False),
 ('en-drug-regulations','Drug regulations','en','/eng/brd/m_18/list.do',True),
 ('en-drug-guidelines','Drug guidelines','en','/eng/brd/m_1127/list.do',True),
 ('en-biologics-herbal-quasi-drugs','Biologics, herbal medicines, quasi-drugs','en','/eng/brd/m_27/list.do',True),
 ('en-cosmetics-regulations','Cosmetics regulations','en','/eng/brd/m_28/list.do',True),
 ('en-device-regulations','Medical device regulations and guidance','en','/eng/brd/m_40/list.do',True),
 ('en-food-regulations','Food regulations','en','/eng/brd/m_15/list.do',True),
 ('en-drug-approval','Drug approval process','en','/eng/wpge/m_17/de011008l001.do',False),
 ('en-bio-approval','Biologics and cosmetics approval process','en','/eng/wpge/m_22/de011012l001.do',False),
 ('en-device-approval','Medical device approval process','en','/eng/wpge/m_39/de011026l001.do',False),
 ('en-testing-inspection','Testing and inspection procedures','en','/eng/wpge/m_55/de011038l001.do',False),
 ('en-innovative-devices','Innovative medical device designation','en','/eng/brd/m_1135/list.do',True),
 ('ko-laws','Laws, enforcement decrees and rules','ko','/brd/m_203/list.do',True),
 ('ko-notifications','Full notifications','ko','/brd/m_211/list.do',True),
 ('ko-directives','Full administrative directives','ko','/brd/m_212/list.do',True),
 ('ko-administrative-rules','Full administrative rules','ko','/brd/m_215/list.do',True),
 ('ko-amended-notifications','New and amended notifications','ko','/brd/m_207/list.do',True),
 ('ko-draft-notices','Legislative and administrative proposals (drafts)','ko','/brd/m_209/list.do',True),
 ('ko-official-guidance','Guidance for government officials','ko','/brd/m_1059/list.do',True),
 ('ko-industry-guidance','Public and industry guidance','ko','/brd/m_1060/list.do',True),
 ('ko-law-amendments','Law amendment status','ko','/brd/m_1087/list.do',True),
]
class Restricted(HTTPRedirectHandler):
 def redirect_request(self,req,fp,code,msg,headers,newurl):
  if not allowed(newurl):raise ValueError('Redirect outside official MFDS host')
  return super().redirect_request(req,fp,code,msg,headers,newurl)
def allowed(u):
 p=urlsplit(u)
 return p.scheme=='https' and p.hostname in ('www.mfds.go.kr','mfds.go.kr') and not p.username and not p.password and p.port in (443,None)
class NetworkFailure(RuntimeError):
 pass
class Fetch:
 def __init__(self,timeout=90):
  self.opener=build_opener(Restricted());self.last=0;self.blocked=False;self.rules=None;self.timeout=timeout
  self.unavailable=False;self.consecutive_failures=0
 def request_once(self,u):
  if not allowed(u):raise ValueError('Disallowed URL')
  time.sleep(max(0,2.5-(time.monotonic()-self.last)));self.last=time.monotonic()
  print(f"Fetching {u} (timeout {self.timeout}s)",flush=True)
  try:
   resp=self.opener.open(Request(u,headers={'User-Agent':UA,'Accept':'text/html,application/xhtml+xml,text/plain,*/*'}),timeout=self.timeout)
  except HTTPError as e:
   if e.code in (401,403,412,429,451,503):self.blocked=True
   raise ValueError(f'HTTP {e.code}: {u}') from None
  except (OSError,URLError) as e:
   raise NetworkFailure(f'Connection/response headers: {u}: {type(e).__name__}: {e}') from e
  with resp:
   if not allowed(resp.geturl()):raise ValueError('Unexpected response host')
   try:data=resp.read(15_000_001)
   except (OSError,URLError) as e:
    raise NetworkFailure(f'Response body read: {u}: {type(e).__name__}: {e}') from e
   if len(data)>15_000_000:raise ValueError('Response exceeds 15 MB')
   return data,resp.geturl(),resp.headers.get_content_type()
 def request(self,u):
  if self.blocked:raise ValueError('Access was denied earlier; no further request')
  if self.unavailable:raise ValueError('Network unavailable after repeated failures; no further request')
  for attempt in range(2):
   try:
    raw=self.request_once(u);self.consecutive_failures=0;return raw
   except NetworkFailure as e:
    print(f'Attempt {attempt+1}/2 failed: {e}',flush=True)
    if attempt==0:
     time.sleep(5)
    else:
     self.consecutive_failures+=1
     if self.consecutive_failures>=2 or urlsplit(u).path=='/robots.txt':self.unavailable=True
     raise
 def get(self,u):
  if self.rules is None:
   r=RobotFileParser()
   try:
    raw,final,mime=self.request(BASE+'/robots.txt')
    if urlsplit(final).path!='/robots.txt' or mime not in ('text/plain','application/octet-stream'):
     self.unavailable=True;raise ValueError('Unexpected robots.txt response; cannot confirm crawl permission')
    r.parse(raw.decode('utf-8','replace').splitlines())
   except ValueError as e:
    if not str(e).startswith(('HTTP 404:','HTTP 410:')):raise
    r.allow_all=True
   self.rules=r
  if not self.rules.can_fetch(UA,u):raise ValueError('robots.txt disallows this page')
  raw,final,mime=self.request(u)
  if not self.rules.can_fetch(UA,final):raise ValueError('robots.txt disallows redirect target')
  if mime not in ('text/html','application/xhtml+xml'):raise ValueError('Not an HTML response: '+mime)
  if urlsplit(final).path!=urlsplit(u).path:raise ValueError('Unexpected redirect path')
  return raw,final
def inspect(raw,lang,board,requested):
 d=html.fromstring(raw)
 title=' '.join(d.xpath('//title/text()'))
 if re.search(r'access denied|forbidden|captcha|just a moment|verify you are human|web page blocked',title,re.I):raise ValueError('Access denial or verification page')
 if not re.search(r'Ministry of Food and Drug Safety|식품의약품안전처',title,re.I):raise ValueError('Unexpected MFDS page title')
 text=' '.join(' '.join(d.xpath('//body//text()[not(ancestor::script) and not(ancestor::style)]')).split())
 if not board:return title,None,None
 pat=r'Total\s*([\d,]+)\s*Articles\s*,?\s*Present\s*Page\s*(\d+)\s*/\s*(\d+)' if lang=='en' else r'전체\s*([\d,]+)\s*건[\s,(]*(?:현재\s*)?페이지\s*(\d+)\s*/\s*(\d+)'
 match=re.search(pat,text,re.I)
 if not match:raise ValueError('Could not verify catalogue pagination; page not treated as valid')
 count,current,pages=map(lambda x:int(x.replace(',','')),match.groups())
 if current!=requested or current>pages or pages<1:raise ValueError('Catalogue returned wrong page')
 return title,count,pages
def capture(out,max_pages,language,fetch):
 report={'authority':'MFDS','captured_utc':datetime.datetime.now(datetime.timezone.utc).isoformat(),'max_pages_per_board':max_pages,'sources':{},'saved':0}
 out.mkdir(parents=True,exist_ok=True)
 for slug,label,lang,path,board in SOURCES:
  if language!='all' and lang!=language:continue
  item={'label':label,'language':lang,'root':BASE+path,'board':board,'files':[],'errors':[],'total_catalogue_pages':None,'total_listed':None}
  report['sources'][slug]=item
  for n in range(1,max_pages+1 if board else 2):
   u=BASE+path+(('?' + urlencode({'page':n})) if n>1 else '')
   try:
    raw,final=fetch.get(u)
    title,count,pages=inspect(raw,lang,board,n)
    if n>1 and (pages!=item['total_catalogue_pages'] or count!=item['total_listed']):raise ValueError('Catalogue size changed mid-capture')
    folder=out/slug;folder.mkdir(exist_ok=True)
    filename=f'{slug}/page-{n:04d}.html';target=out/filename
    digest=hashlib.sha256(raw).hexdigest()
    if any(x['sha256']==digest for x in item['files']):raise ValueError('Repeated HTML page')
    target.write_bytes(raw)
    item['files'].append({'page':n,'file':filename,'requested_url':u,'final_url':final,'title':title,'bytes':len(raw),'sha256':digest})
    item.update(total_catalogue_pages=pages,total_listed=count);report['saved']+=1
    print('Saved',filename,flush=True)
    if not board or n>=pages:break
   except Exception as e:
    item['errors'].append({'page':n,'url':u,'error':str(e)})
    if 'Access denial' in str(e):fetch.blocked=True
    print('Failed',u,str(e),flush=True);break
  item['complete']=not item['errors'] and bool(item['files']) and (not board or len(item['files'])==item['total_catalogue_pages'])
  (out/'capture-report.json').write_text(json.dumps(report,ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
 report['complete']=all(x['complete'] for x in report['sources'].values())
 (out/'capture-report.json').write_text(json.dumps(report,ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
 return report
def validated_capture(root):
 """Return only verified files from the latest capture manifest."""
 report=json.loads((root/'capture-report.json').read_text(encoding='utf-8'))
 if report.get('authority')!='MFDS':raise ValueError('Wrong capture authority')
 expected={slug:(lang,path,board) for slug,label,lang,path,board in SOURCES}
 entries=[]
 for slug,item in report['sources'].items():
  lang,path,board=expected[slug]
  if (item['language'],item['root'],item['board'])!=(lang,BASE+path,board):
   raise ValueError('Manifest source mismatch: '+slug)
  seen=set()
  for n,entry in enumerate(item['files'],1):
   relative=f'{slug}/page-{n:04d}.html'
   if entry['page']!=n or entry['file']!=relative:raise ValueError('Unexpected file path')
   file=root/relative
   if file.is_symlink() or file.parent.is_symlink():raise ValueError('Unexpected symlink')
   raw=file.read_bytes()
   digest=hashlib.sha256(raw).hexdigest()
   if len(raw)!=entry['bytes'] or digest!=entry['sha256'] or digest in seen:raise ValueError('Invalid or duplicate snapshot: '+relative)
   seen.add(digest)
   for key in ('requested_url','final_url'):
    u=entry[key]
    if not allowed(u) or urlsplit(u).path!=path:raise ValueError('Unexpected snapshot URL')
   title,count,pages=inspect(raw,lang,board,n)
   if (count,pages)!=(item['total_listed'],item['total_catalogue_pages']):raise ValueError('Snapshot pagination mismatch')
   entries.append((relative,raw))
 if not entries or len(entries)!=report['saved']:raise ValueError('No valid snapshots or manifest count mismatch')
 return report,entries

def install_capture(source,destination):
 report,entries=validated_capture(source)
 if destination.is_symlink():raise ValueError('Destination must not be a symlink')
 for relative,raw in entries:
  target=destination/relative
  if target.is_symlink() or target.parent.is_symlink():raise ValueError('Unexpected destination symlink')
  target.parent.mkdir(parents=True,exist_ok=True)
  target.write_bytes(raw)
 shutil.copyfile(source/'capture-report.json',destination/'capture-report.json')
 print(f"Installed {len(entries)} validated snapshots in {destination}")

def main():
 p=argparse.ArgumentParser(description=__doc__)
 p.add_argument('--output',type=Path,default=Path('MFDS_HTML'))
 p.add_argument('--install-from',type=Path,help='Install validated snapshots and manifest into repository output folder')
 p.add_argument('--max-pages',type=int,default=5)
 p.add_argument('--timeout',type=int,default=90,help='Connection/read timeout in seconds (default 90)')
 p.add_argument('--language',choices=['all','en','ko'],default='all')
 a=p.parse_args()
 if a.install_from:
  install_capture(a.install_from,a.output)
  return 0
 if not 1<=a.timeout<=120:p.error('timeout must be between 1 and 120 seconds')
 if not 1<=a.max_pages<=200:p.error('max-pages must be between 1 and 200')
 if a.output.exists() and any(a.output.iterdir()):p.error('Output must be empty; use a fresh directory')
 report=capture(a.output,a.max_pages,a.language,Fetch(a.timeout))
 print(f"Saved {report['saved']} HTML files. Complete: {report['complete']}")
 return 0 if report['saved'] else 2
if __name__=='__main__':raise SystemExit(main())

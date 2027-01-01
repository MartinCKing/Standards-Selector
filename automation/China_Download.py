#!/usr/bin/env python3
"""Noninteractive NMPA Chinese HTML snapshots -> GitHub. Requires NMPA.py alongside."""
import argparse,base64,hashlib,json,logging,os,sys,tempfile,time
from pathlib import Path
from urllib.error import HTTPError,URLError
from urllib.request import Request,build_opener,HTTPRedirectHandler
from urllib.parse import urlsplit
from urllib.robotparser import RobotFileParser
from lxml import html,etree
from NMPA import CN_PAGES,cn_parse,cn_snapshot_source,allowed

REPO='MartinCKing/Standards-Selector'
BRANCH='main'
ROOT=Path(__file__).resolve().parent
PREFIX='references/nmpa/'
PAGES={PREFIX+slug+'.html':url for slug,url in CN_PAGES.items()}
ALIASES={
 'medical-devices-cn.html':['Medical Devices CN(1).html','Medical Devices CN.html'],
 'pharmaceuticals-cn.html':['Medicines CN(1).html','Medicines CN.html'],
 'cosmetics-cn.html':['cosmetics CN(1).html','cosmetics CN.html'],
}
class NoRedirects(HTTPRedirectHandler):
    def redirect_request(self,*args,**kwargs):return None

def atomic_write(path,data):
    path.parent.mkdir(parents=True,exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent,delete=False) as f:
        temp=Path(f.name);f.write(data)
    try:os.replace(temp,path)
    finally:temp.unlink(missing_ok=True)

def clean_snapshot(raw,url,slug,from_file):
    doc=cn_snapshot_source(raw,url,require_source=from_file)
    before,_,_=cn_parse(raw,url,slug,require_source=from_file)
    if not before:raise ValueError('No qualifying regulatory article links; may be a challenge page or unverified structure')
    for e in doc.xpath('//script|//iframe|//object|//embed|//form|//input|//meta[@http-equiv="refresh"]|//meta[@name="nmpa-source-url"]'):
        parent=e.getparent()
        if parent is not None:parent.remove(e)
    for e in doc.iter():
        if isinstance(e.tag,str):
            for attr in list(e.attrib):
                if attr.lower().startswith('on') or attr.lower() in ('nonce','srcdoc'):
                    del e.attrib[attr]
    head=doc.find('head')
    if head is None:head=etree.Element('head');doc.insert(0,head)
    for old in head.xpath('.//meta[@charset]|.//meta[translate(@http-equiv,"ABCDEFGHIJKLMNOPQRSTUVWXYZ","abcdefghijklmnopqrstuvwxyz")="content-type"]'):
        old.getparent().remove(old)
    head.insert(0,etree.Element('meta',charset='utf-8'))
    head.append(etree.Element('meta',name='nmpa-source-url',content=url))
    data=html.tostring(doc,encoding='utf-8',method='html',doctype='<!DOCTYPE html>')
    after,offsets,_=cn_parse(data,url,slug)
    if before!=after:raise ValueError('Sanitization changed regulatory metadata')
    return data,offsets,len(after)

def live_capture(context,page,url,timeout):
    response=page.goto(url,wait_until='domcontentloaded',timeout=timeout*1000)
    if response is None or response.status>=400:raise ValueError('HTTP '+str(response.status if response else 'no response'))
    page.wait_for_selector('body',timeout=timeout*1000)
    page.wait_for_timeout(2000)
    if not allowed(page.url) or urlsplit(page.url).hostname not in {'www.nmpa.gov.cn','nmpa.gov.cn'} or urlsplit(page.url).path!=urlsplit(url).path:
        raise ValueError('Unexpected catalogue redirect')
    return page.content().encode('utf-8')

def check_robots(context,url,timeout):
    origin='https://'+urlsplit(url).netloc
    response=context.request.get(origin+'/robots.txt',timeout=timeout*1000,max_redirects=0)
    if response.status in (404,410):return None
    if response.status>=400 or 300<=response.status<400:raise ValueError('robots.txt unavailable: HTTP '+str(response.status))
    robot=RobotFileParser();robot.parse(response.text().splitlines())
    return robot

class APIError(RuntimeError):
    pass


class GitHub:
    def __init__(self, token, timeout):
        self.token = token
        self.timeout = timeout
        self.opener = build_opener(NoRedirects())

    def call(self, method, endpoint, payload=None):
        # Only this fixed API host receives the token; redirects are prohibited.
        url = f"https://api.github.com/repos/{REPO}/{endpoint}"
        body = json.dumps(payload).encode("utf-8") if payload is not None else None
        req = Request(url, data=body, method=method, headers={
            "Authorization": f"Bearer {self.token}",
            "Accept": "application/vnd.github+json",
            "Content-Type": "application/json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "StandardsSelector-China-Downloader/1.0",
        })
        try:
            with self.opener.open(req, timeout=self.timeout) as r:
                raw = r.read(16_000_001)
                if len(raw) > 16_000_000:
                    raise APIError("GitHub returned an unexpectedly large response.")
                return json.loads(raw) if raw else None
        except HTTPError as exc:
            # Never log authorization headers, response bodies or tokens.
            raise APIError(f"GitHub {method} {endpoint}: HTTP {exc.code}. "
                           "Check token permissions, branch rules and repository access.") from None
        except (URLError, TimeoutError, OSError) as exc:
            raise APIError(f"GitHub {method} {endpoint}: connection failed. "
                           "Check GitHub before repeating any write.") from None

    def tree(self, sha):
        result = self.call("GET", f"git/trees/{sha}")
        if result.get("truncated"):
            raise APIError("GitHub tree truncated; stopped rather than overwrite files.")
        return {entry["path"]: entry for entry in result["tree"]}

    def upload(self, feeds):
        if not feeds or any(name not in PAGES for name in feeds):
            raise ValueError("Upload requires configured HTML paths.")
        head = self.call("GET", f"git/ref/heads/{BRANCH}")["object"]["sha"]
        base_tree = self.call("GET", f"git/commits/{head}")["tree"]["sha"]
        existing = {}
        cache = {}
        def entries_for(sha):
            if sha not in cache:
                cache[sha] = self.tree(sha)
            return cache[sha]
        for name in feeds:
            entries = entries_for(base_tree)
            for component in name.split("/")[:-1]:
                e = entries.get(component)
                if e is None:
                    entries = {}
                    break
                if e["type"] != "tree":
                    raise APIError("Destination is not a directory")
                entries = entries_for(e["sha"])
            existing[name] = entries.get(name.split("/")[-1])
        changes = []
        for name, data in sorted(feeds.items()):
            old = existing.get(name)
            if old and (old["type"] != "blob" or old["mode"] != "100644"):
                raise APIError(f"Unexpected Git file type at {name}; stopped.")
            expected = hashlib.sha1(f"blob {len(data)}\0".encode() + data).hexdigest()
            if old and old["sha"] == expected:
                print(f"[UNCHANGED] {name}")
                continue
            changes.append((name, data, expected))
        if not changes:
            print("[OK] All supplied HTML files are unchanged; no commit required.")
            return False
        tree_entries = []
        for name, data, expected in changes:
            blob = self.call("POST", "git/blobs", {
                "content": base64.b64encode(data).decode("ascii"),
                "encoding": "base64",
            })
            if blob["sha"] != expected:
                raise APIError("GitHub blob checksum mismatch.")
            tree_entries.append({"path": f"{name}", "mode": "100644",
                                 "type": "blob", "sha": blob["sha"]})
        new_tree = self.call("POST", "git/trees", {
            "base_tree": base_tree, "tree": tree_entries,
        })["sha"]
        commit = self.call("POST", "git/commits", {
            "message": "Update China regulatory HTML snapshots",
            "tree": new_tree,
            "parents": [head],
        })["sha"]
        # Prevent overwriting a concurrent catalogue update; never force-push.
        result = self.call("PATCH", f"git/refs/heads/{BRANCH}", {
            "sha": commit, "force": False,
        })
        if result["object"]["sha"] != commit:
            raise APIError("GitHub branch update could not be verified.")
        print(f"[COMMITTED] {len(changes)} HTML file(s): {commit}")
        print(f"https://github.com/{REPO}/commit/{commit}")
        return True



def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--download-only',action='store_true')
    p.add_argument('--from-dir',type=Path,help='Folder containing browser-saved HTML or references/nmpa/')
    p.add_argument('--existing-only',action='store_true',help='Skip files not found with --from-dir')
    p.add_argument('--output-dir',type=Path,default=ROOT/'china-html')
    p.add_argument('--max-pages',type=int,default=5)
    p.add_argument('--timeout',type=int,default=45)
    p.add_argument('--show-browser',action='store_true')
    a=p.parse_args()
    if not 1<=a.max_pages<=20 or a.timeout<=0:p.error('max-pages 1–20; positive timeout required')
    if a.existing_only and not a.from_dir:p.error('--existing-only requires --from-dir')
    a.output_dir.mkdir(parents=True,exist_ok=True)
    logging.basicConfig(level=logging.INFO,format='%(asctime)s %(levelname)s %(message)s',handlers=[logging.StreamHandler(sys.stdout),logging.FileHandler(a.output_dir/'run.log',encoding='utf-8')])
    token=os.environ.get('GITHUB_TOKEN','').strip()
    if not a.download_only and not token:logging.error('Set GITHUB_TOKEN before running');return 2
    valid={};failures=[];coverage={}
    def local_path(name):
        paths=[a.from_dir/name,a.from_dir/Path(name).name]+[a.from_dir/x for x in ALIASES.get(Path(name).name,[])]
        return next((p for p in paths if p.is_file()),None)
    def run(context=None,page=None):
        robots={}
        for slug,base in CN_PAGES.items():
            pending={None:base};seen=set();count=0
            if a.from_dir:
                import re
                for directory in [a.from_dir,a.from_dir/PREFIX]:
                    if not directory.is_dir():continue
                    for candidate in directory.glob(slug+'-p*.html'):
                        m=re.fullmatch(re.escape(slug)+r'-p(\d{1,4})\.html',candidate.name)
                        if m:
                            n=int(m.group(1));pending[n]=base.rsplit('/',1)[0]+f'/index_{n}.html'
            while pending and len(seen)<a.max_pages:
                off=next(iter(pending));url=pending.pop(off)
                if off in seen:continue
                seen.add(off)
                name=PREFIX+(slug+'.html' if off is None else f'{slug}-p{off}.html')
                PAGES[name]=url
                try:
                    if a.from_dir:
                        path=local_path(name)
                        if path is None:
                            if a.existing_only:logging.info('Not present: %s',name);continue
                            raise ValueError('Saved HTML missing')
                        with path.open('rb') as f:raw=f.read(8_000_001)
                    else:
                        host=urlsplit(url).hostname
                        if host not in robots:
                            try:robots[host]=check_robots(context,url,a.timeout)
                            except Exception as exc:robots[host]=exc
                        rule=robots[host]
                        if isinstance(rule,Exception):raise ValueError(str(rule))
                        if rule is not None and not rule.can_fetch('Standards-Selector',url):raise ValueError('robots.txt disallows catalogue')
                        raw=live_capture(context,page,url,a.timeout)
                        time.sleep(2.5)
                    data,offsets,n=clean_snapshot(raw,url,slug,bool(a.from_dir))
                    atomic_write(a.output_dir/name,data);valid[name]=data;count+=n
                    logging.info('Saved %s: %s regulatory candidates',name,n)
                    for i,u in offsets.items():
                        if i not in seen:pending[i]=u
                except Exception as exc:
                    failures.append(name);logging.error('Failed %s: %s',name,str(exc).replace(token,'[REDACTED]') if token else str(exc))
            coverage[slug]={'pages_attempted':len(seen),'candidate_occurrences':count,'remaining_linked_pages':len(pending)}
    if a.from_dir:run()
    else:
        try:
            from playwright.sync_api import sync_playwright
            with sync_playwright() as pw:
                browser=pw.chromium.launch(headless=not a.show_browser)
                try:
                    ctx=browser.new_context()
                    try:run(ctx,ctx.new_page())
                    finally:ctx.close()
                finally:browser.close()
        except Exception as exc:logging.error('Browser setup failed: %s',exc);return 2
    atomic_write(a.output_dir/'capture-report.json',json.dumps({'coverage':coverage,'failed':failures,'saved':list(valid)},ensure_ascii=False,indent=2).encode())
    if not valid:logging.error('No validated pages; nothing uploaded');return 2
    if a.download_only:return 2 if failures else 0
    try:GitHub(token,a.timeout).upload(valid)
    except (APIError,ValueError,KeyError) as exc:logging.error('%s',str(exc).replace(token,'[REDACTED]'));return 1
    return 2 if failures else 0
if __name__=='__main__':raise SystemExit(main())

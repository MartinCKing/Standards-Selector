#!/usr/bin/env python3
"""Capture official TİTCK catalogue HTML in normal Chromium. No credentials or challenge bypass."""
import argparse, json, re, time
from pathlib import Path
from urllib.parse import urlsplit
from urllib.robotparser import RobotFileParser
from lxml import html
import TITCK as t

def sanitize(raw,url):
    if not 300<=len(raw)<=8_000_000:raise ValueError('HTML size outside limits')
    doc=html.fromstring(raw,parser=html.HTMLParser(no_network=True,encoding='utf-8'))
    for node in doc.xpath('//script|//iframe|//object|//embed|//input|//base|//link|//style|//img|//video|//audio|//source|//svg'):
        if node.getparent() is not None:node.drop_tree()
    for node in doc.xpath('//form'):node.drop_tag()
    for node in doc.xpath('//*'):
        for k in list(node.attrib):
            if k.lower().startswith('on') or k.lower() in {'srcdoc','style','src','srcset','action','formaction'}:del node.attrib[k]
        if node.tag=='a' and node.get('href','').lower().strip().startswith(('javascript:','data:','vbscript:')):del node.attrib['href']
        if node.tag=='meta' and (str(node.get('http-equiv','')).lower()=='refresh' or node.get('name')=='titck-source-url') and node.getparent() is not None:node.drop_tree()
    head=doc.find('head')
    if head is None:
        from lxml import etree
        head=etree.Element('head');doc.insert(0,head)
    from lxml import etree
    head.insert(0,etree.Element('meta',charset='utf-8'))
    head.insert(1,etree.Element('meta',name='titck-source-url',content=url))
    data=html.tostring(doc,encoding='utf-8',method='html',doctype='<!DOCTYPE html>')
    if len(data)>8_000_000:raise ValueError('Saved HTML exceeds limit')
    return data

class BrowserFetch:
    def __init__(self,browser,folder,timeout):
        self.browser=browser;self.folder=folder;self.timeout=timeout;self.last=0
        self.robots={};self.robot_errors={};self.consecutive_server_errors=0;self.stopped=''
    def get(self,url):
        slug,_=t.catalogue_identity(url)
        if self.stopped:raise ValueError(self.stopped)
        host=urlsplit(url).hostname
        if host in self.robot_errors:raise ValueError(self.robot_errors[host])
        time.sleep(max(0,2.5-(time.monotonic()-self.last)));self.last=time.monotonic()
        context=self.browser.new_context(accept_downloads=False)
        try:
            if host not in self.robots:
                rp=RobotFileParser()
                try:
                    for attempt in range(1, 4):
                        response=context.request.get(
                            'https://'+host+'/robots.txt',
                            timeout=self.timeout*1000, max_redirects=0,
                            headers={'User-Agent': t.UA})
                        status=response.status
                        if status in (500, 502, 503, 504) and attempt < 3:
                            print(f'robots.txt HTTP {status} for {host}; retry {attempt}/2', flush=True)
                            time.sleep(3 * attempt)
                            continue
                        break
                    print(f'robots.txt for {host}: HTTP {status} after {attempt} attempt(s)', flush=True)
                    if status in (404,410):rp.allow_all=True
                    elif status==200:
                        raw=response.body()
                        if len(raw)>250_000 or b'<html' in raw.lower():raise ValueError('Unexpected robots.txt body')
                        rp.parse(raw.decode('utf-8','replace').splitlines())
                    else:raise ValueError(f'robots.txt HTTP {status} after {attempt} attempt(s)')
                except Exception as exc:
                    self.robot_errors[host]='Cannot verify robots.txt: '+str(exc)
                    raise ValueError(self.robot_errors[host]) from exc
                self.robots[host]=rp
            if not self.robots[host].can_fetch(t.UA,url):raise ValueError('robots.txt disallows catalogue')
            page=context.new_page()
            def restrict(route):
                r=route.request
                if r.is_navigation_request() and not (t.allowed(r.url) and t.catalogue_host(r.url)):route.abort()
                elif r.resource_type in ('image','font','media'):route.abort()
                else:route.continue_()
            page.route('**/*',restrict)
            try:
                response=page.goto(url,wait_until='domcontentloaded',timeout=self.timeout*1000)
                if not response or not response.ok:
                    status=response.status if response else 0
                    if status in (403,412,429):self.stopped='Website refused automated access; capture stopped (HTTP '+str(status)+')'
                    if status>=500:
                        self.consecutive_server_errors+=1
                        if self.consecutive_server_errors>=3:self.stopped='Three consecutive server errors; capture stopped'
                    raise ValueError('Catalogue HTTP '+str(status))
                self.consecutive_server_errors=0
                page.wait_for_selector('body',timeout=self.timeout*1000)
                page.wait_for_timeout(2000)
                if t.catalogue_identity(page.url)!=t.catalogue_identity(url):raise ValueError('Unexpected catalogue redirect')
                raw=sanitize(page.content().encode('utf-8'),url)
                # Verify expected regulatory records before writing any reference.
                rows,links,_=t.parse_page(raw,url,slug,t.ROOTS[slug])
                if not rows and not links:raise ValueError('No catalogue records')
                path=self.folder/t.reference_name(url);path.write_bytes(raw)
                print(f'Saved {path.name} ({len(rows)} records)',flush=True)
                return raw,url
            except Exception as exc:
                if re.search(r'Access block|challenge|captcha|verify you are human',str(exc),re.I):
                    self.stopped='Access challenge encountered; capture stopped'
                raise
        finally:context.close()

def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--output',type=Path,required=True)
    p.add_argument('--max-pages',type=int,default=5)
    p.add_argument('--timeout',type=int,default=45)
    p.add_argument('--show-browser',action='store_true')
    a=p.parse_args()
    if not 1<=a.max_pages<=20 or not 1<=a.timeout<=120:p.error('Invalid page or timeout limit')
    out=a.output
    if out.exists():p.error('Use fresh output directory')
    refs=out/'references'/'titck';refs.mkdir(parents=True)
    from playwright.sync_api import sync_playwright
    with sync_playwright() as pw:
        browser=pw.chromium.launch(channel='msedge', headless=not a.show_browser)
        try:rows,sources=t.extract(a.max_pages,BrowserFetch(browser,refs,a.timeout),out)
        finally:browser.close()
    partial=any(x['errors'] or x['remaining_catalogue_links'] for x in sources.values())
    report={'eligible':bool(rows),'partial':partial,'found':len(rows),'sources':sources}
    t.dump(out/'capture-report.json',report)
    if rows:t.dump(refs/'coverage.json',{'partial':partial,'found':len(rows),'sources':sources})
    t.dump(out/'records.json',{'authority':t.NAME,'rows':rows})
    print(json.dumps(report,ensure_ascii=False,indent=2))
    return 0 if rows else 2
if __name__=='__main__':raise SystemExit(main())

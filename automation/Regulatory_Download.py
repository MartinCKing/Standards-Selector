#!/usr/bin/env python3
"""Hosted snapshot capture for TGA, MDA, NPRA and MOH-MY. No credentials required."""
from __future__ import annotations
import argparse, importlib.util, json, re, shutil, time, xml.etree.ElementTree as ET
from pathlib import Path
from urllib.parse import urlsplit, urljoin, parse_qs
from urllib.request import Request, build_opener, HTTPRedirectHandler
from urllib.error import HTTPError
from urllib.robotparser import RobotFileParser
from lxml import html

TGA_HOSTS={'tga.gov.au','www.tga.gov.au'}
FEEDS={
 'guidance.xml':'https://tga.gov.au/feeds/guidance.xml',
 'international.xml':'https://tga.gov.au/feeds/resource/international-scientific-guidelines.xml',
 'compositional.xml':'https://tga.gov.au/feeds/resource/compositional-guidelines.xml',
 'legislation.xml':'https://www.tga.gov.au/feeds/legislation.xml',
}
NPRA='https://www.npra.gov.my/index.php/en/'
COMPLIANCE=NPRA+'guidelines-for-compliance-licensing.html'
MDA={
 'guidance.html':'https://portal.mda.gov.my/index.php/doc-list/guidance-document',
 'guideline.html':'https://portal.mda.gov.my/index.php/doc-list/guideline',
}
NPRA_PAGES={
 'index.html':NPRA+'industry.html',
 'drgd.html':NPRA+'component/sppagebuilder/925-drug-registration-guidance-document-drgd.html',
 'compliance-licensing.html':NPRA+'industry/regulatory-information/compliance-and-licensing.html',
 'directives-circulars.html':NPRA+'directives-circulars',
 'compliance-guidelines.html':COMPLIANCE,
 'compliance-guidelines-10.html':COMPLIANCE+'?start=10',
}
OPTIONAL={'index.html','compliance-licensing.html'}
UA='Standards-Selector metadata catalogue (+https://github.com/MartinCKing/Standards-Selector)'
MAX_BYTES=12_000_000
BLOCK=re.compile(r'just a moment|access denied|verify you are human|captcha|attention required|service unavailable|403 forbidden|500 internal server error',re.I)
ROOT=Path(__file__).resolve().parent

def safe(url,hosts):
    p=urlsplit(url)
    return p.scheme=='https' and p.hostname in hosts and not p.username and not p.password and p.port in (None,443)

class Redirects(HTTPRedirectHandler):
    def __init__(self,hosts):self.hosts=hosts
    def redirect_request(self,req,fp,code,msg,headers,newurl):
        if not safe(newurl,self.hosts):raise ValueError('Unexpected redirect host')
        return super().redirect_request(req,fp,code,msg,headers,newurl)

def validate_xml(data):
    if not data or len(data)>MAX_BYTES:raise ValueError('Invalid RSS size')
    decoded=data.decode('utf-8-sig')
    if re.search(r'<!\s*(?:DOCTYPE|ENTITY)\b',decoded,re.I):raise ValueError('DTD or entity not allowed')
    root=ET.fromstring(data)
    items=root.findall('channel/item')
    if root.tag!='rss' or not items:raise ValueError('No RSS publications')
    for item in items:
        link=(item.findtext('link') or '').strip()
        if not (item.findtext('title') or '').strip() or not safe(link,TGA_HOSTS) or not urlsplit(link).path.strip('/'):
            raise ValueError('Invalid RSS publication')
    return len(items)

def save(path,data):
    path.parent.mkdir(parents=True,exist_ok=True)
    path.write_bytes(data)

def get_tga(url,timeout):
    if not safe(url,TGA_HOSTS):raise ValueError('Unexpected TGA URL')
    opener=build_opener(Redirects(TGA_HOSTS))
    with opener.open(Request(url,headers={'User-Agent':UA,'Accept':'application/rss+xml, application/xml, text/xml'}),timeout=timeout) as r:
        if not safe(r.geturl(),TGA_HOSTS):raise ValueError('Unexpected TGA response')
        if urlsplit(r.geturl()).path!=urlsplit(url).path:raise ValueError('Unexpected RSS redirect path')
        return r.read(MAX_BYTES+1)

def tga(out,timeout):
    items=[]
    for name,url in FEEDS.items():
        try:
            data=get_tga(url,timeout);count=validate_xml(data);save(out/name,data)
            items.append({'file':name,'url':url,'records':count,'ok':True})
        except Exception as e:items.append({'file':name,'url':url,'error':str(e),'ok':False})
        time.sleep(2.5)
    return items,all(x['ok'] for x in items)

def clean_html(raw):
    if not 1000<=len(raw)<=MAX_BYTES:raise ValueError('Invalid HTML size')
    doc=html.fromstring(raw,parser=html.HTMLParser(encoding='utf-8',no_network=True))
    title=' '.join(doc.xpath('//title/text()'))
    if not title or BLOCK.search(title) or len(doc.xpath('//a[@href]'))<10:raise ValueError('Invalid or blocked HTML')
    for node in doc.xpath('//script|//iframe|//object|//embed|//input|//base|//link|//style|//img|//video|//audio|//source|//svg'):
        if node.getparent() is not None:node.drop_tree()
    for node in doc.xpath('//form'):node.drop_tag()
    for node in doc.xpath('//*'):
        for k in list(node.attrib):
            if k.lower().startswith('on') or k.lower() in {'srcdoc','style','src','srcset','action','formaction'}:del node.attrib[k]
        if node.tag=='a' and node.get('href','').lower().strip().startswith(('javascript:','data:')):del node.attrib['href']
        if node.tag=='meta' and str(node.get('http-equiv','')).lower()=='refresh' and node.getparent() is not None:node.drop_tree()
    return html.tostring(doc,encoding='utf-8',method='html',doctype='<!DOCTYPE html>')

def page_identity(u):
    p=urlsplit(u)
    return (p.hostname,p.path.rstrip('/'),parse_qs(p.query))

class BrowserCapture:
    def __init__(self,browser,timeout):
        self.browser=browser;self.timeout=timeout;self.robots={};self.last=0
    def capture(self,url):
        host=urlsplit(url).hostname
        if not safe(url,{'portal.mda.gov.my','www.npra.gov.my','pharmacy.moh.gov.my'}):
            raise ValueError('Unexpected Malaysian government URL')
        time.sleep(max(0,2.5-(time.monotonic()-self.last)));self.last=time.monotonic()
        context=self.browser.new_context(user_agent=UA,accept_downloads=False)
        try:
            page=context.new_page()
            # Refuse unexpected top-level destinations; no challenge solving or access bypass.
            def navigation(route):
                req=route.request
                if req.is_navigation_request() and req.frame==page.main_frame and not safe(req.url,{host}):
                    route.abort()
                else:route.continue_()
            page.route('**/*',navigation)
            # Enforce public robot restrictions with same browser network context.
            if host not in self.robots:
                rp=RobotFileParser()
                r=context.request.get('https://'+host+'/robots.txt',timeout=self.timeout*1000,max_redirects=0)
                if r.status in (404,410):rp.allow_all=True
                elif r.status==200:
                    raw=r.body()
                    if len(raw)>250_000 or b'<html' in raw.lower():raise ValueError('Unexpected robots.txt response')
                    rp.parse(raw.decode('utf-8','replace').splitlines())
                else:raise ValueError('robots.txt HTTP '+str(r.status))
                self.robots[host]=rp
            if not self.robots[host].can_fetch(UA,url):raise ValueError('robots.txt disallows catalogue')
            response=page.goto(url,wait_until='domcontentloaded',timeout=self.timeout*1000)
            if not response or not response.ok:raise ValueError('HTTP '+str(response.status if response else 'no response'))
            page.wait_for_selector('body',timeout=self.timeout*1000)
            page.wait_for_timeout(2000)
            if page_identity(page.url)!=page_identity(url):raise ValueError('Unexpected catalogue redirect')
            return clean_html(page.content().encode('utf-8'))
        finally:context.close()

def module(name):
    spec=importlib.util.spec_from_file_location('capture_'+name.replace('-','_'),ROOT/(name+'.py'))
    if not spec or not spec.loader:raise ValueError('Missing adapter '+name)
    mod=importlib.util.module_from_spec(spec);spec.loader.exec_module(mod);return mod

def capture_group(name,out,cap):
    pages=dict(MDA if name=='mda' else NPRA_PAGES)
    items=[];seen=set()
    queue=list(pages.items())
    while queue:
        filename,url=queue.pop(0)
        if filename in seen:continue
        seen.add(filename)
        try:
            data=cap.capture(url);save(out/filename,data)
            items.append({'file':filename,'url':url,'ok':True})
            if name=='npra' and filename.startswith('compliance-guidelines'):
                doc=html.fromstring(data,parser=html.HTMLParser(encoding='utf-8',no_network=True))
                for a in doc.xpath('//a[@href]'):
                    u=urlsplit(urljoin(COMPLIANCE,a.get('href')));q=parse_qs(u.query)
                    if u.hostname!='www.npra.gov.my' or u.path!=urlsplit(COMPLIANCE).path:continue
                    if len(q.get('start',[]))==1 and re.fullmatch(r'\d{1,5}',q['start'][0]) and int(q['start'][0])>0:
                        n=int(q['start'][0]);fn=f'compliance-guidelines-{n}.html'
                        if fn not in pages:
                            if len([x for x in pages if x.startswith('compliance-guidelines')])>=25:raise ValueError('Pagination limit')
                            pages[fn]=COMPLIANCE+f'?start={n}';queue.append((fn,pages[fn]))
        except Exception as e:items.append({'file':filename,'url':url,'ok':False,'error':str(e)})
    required_ok=all(x['ok'] or name=='npra' and x['file'] in OPTIONAL for x in items)
    try:
        if not required_ok:raise ValueError('Incomplete required snapshot set')
        if name=='npra':
            adapter=module('NPRA');validation=out.parent/(name+'-validation');validation.mkdir(exist_ok=True)
            rows,excluded=adapter.extract_reference(out,validation)
            if not rows:raise ValueError('No valid NPRA records')
        else:
            adapter=module('MDA')
            for filename in MDA:
                category='guidelines' if filename=='guideline.html' else 'guidance'
                rows,excluded,info=adapter.parse_reference(category,out/filename)
                if not rows:raise ValueError('No valid MDA records')
        return items,True
    except Exception as e:
        items.append({'file':'validation','ok':False,'error':str(e)})
        return items,False

def moh(out,cap):
    items=[]
    try:
        from bs4 import BeautifulSoup
        adapter=module('MOH-MY')
        class CaptureFetcher:
            def get(self,url,name):
                data=cap.capture(url);save(out/(name+'.html'),data)
                items.append({'file':name+'.html','url':url,'ok':True})
                return BeautifulSoup(data,'html.parser')
        rows,excluded=adapter.extract(CaptureFetcher())
        if not rows:raise ValueError('No MOH-MY records')
        return items,True
    except Exception as e:
        items.append({'file':'validation/capture','ok':False,'error':str(e)})
        return items,False

def run(args):
    out=args.output
    if out.exists():raise ValueError('Use a new output folder to avoid mixing captures')
    out.mkdir(parents=True)
    captures=out/'captures';ready=out/'ready'
    captures.mkdir();ready.mkdir()
    selected=['tga','mda','npra','moh-my'] if args.scope=='all' else [args.scope]
    report={}
    def record(name,result):
        items,complete=result
        report[name]={'complete':complete,'pages':items}
        if complete:
            dest=ready/('automation/tga-feeds' if name=='tga' else 'references/'+name)
            shutil.copytree(captures/name,dest)
        print(name, 'ready' if complete else 'not published',flush=True)
        (out/'capture-report.json').write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding='utf-8')
    if 'tga' in selected:record('tga',tga(captures/'tga',args.timeout))
    if any(x!='tga' for x in selected):
        try:
            from playwright.sync_api import sync_playwright
            with sync_playwright() as pw:
                browser=pw.chromium.launch()
                try:
                    cap=BrowserCapture(browser,args.timeout)
                    for name in selected:
                        if name=='tga':continue
                        record(name,moh(captures/name,cap) if name=='moh-my' else capture_group(name,captures/name,cap))
                finally:browser.close()
        except Exception as e:
            for name in selected:
                if name not in report:record(name,([{'ok':False,'error':str(e)}],False))
    return 0 if any(x['complete'] for x in report.values()) else 2

if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--scope',choices=['all','tga','mda','npra','moh-my'],default='all')
    p.add_argument('--output',type=Path,required=True)
    p.add_argument('--timeout',type=int,default=45)
    a=p.parse_args()
    if not 1<=a.timeout<=120:p.error('Invalid timeout')
    raise SystemExit(run(a))

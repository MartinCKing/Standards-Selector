#!/usr/bin/env python3
"""Hosted TGA RSS capture. Validates all four official feeds; no GitHub credentials."""
from __future__ import annotations
import argparse, json, re, shutil, time, xml.etree.ElementTree as ET
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import Request, build_opener, HTTPRedirectHandler
TGA_HOSTS={'tga.gov.au','www.tga.gov.au'}
FEEDS={
 'guidance.xml':'https://tga.gov.au/feeds/guidance.xml',
 'international.xml':'https://tga.gov.au/feeds/resource/international-scientific-guidelines.xml',
 'compositional.xml':'https://tga.gov.au/feeds/resource/compositional-guidelines.xml',
 'legislation.xml':'https://www.tga.gov.au/feeds/legislation.xml',
}
UA='Standards-Selector metadata catalogue (+https://github.com/MartinCKing/Standards-Selector)'
MAX_BYTES=12_000_000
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


if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('--output',type=Path,required=True)
    p.add_argument('--timeout',type=int,default=45)
    a=p.parse_args()
    if not 1<=a.timeout<=120:p.error('Invalid timeout')
    if a.output.exists():p.error('Use a fresh output directory')
    a.output.mkdir(parents=True)
    captured=a.output/'captured'
    items,complete=tga(captured,a.timeout)
    report={'complete':complete,'feeds':items}
    (a.output/'capture-report.json').write_text(json.dumps(report,indent=2),encoding='utf-8')
    print(json.dumps(report,indent=2))
    if complete:
        shutil.copytree(captured,a.output/'ready'/'automation'/'tga-feeds')
    raise SystemExit(0 if complete else 2)

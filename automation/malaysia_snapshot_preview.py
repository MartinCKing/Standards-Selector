#!/usr/bin/env python3
"""Read-only inspection of Malaysia reference snapshots. Never writes SQLite."""
import argparse
import json
import re
from pathlib import Path
from urllib.parse import urljoin, urlsplit
from html.parser import HTMLParser

from Malaysia_Download_v2 import PAGES, COMPLIANCE, GENERAL_CIRCULARS, MAX_BYTES, validate, compliance_pagination

class Anchors(HTMLParser):
    def __init__(self):
        super().__init__()
        self.current = None
        self.links = []
    def handle_starttag(self, tag, attrs):
        if tag == "a":
            self.current = (dict(attrs).get("href", ""), [])
    def handle_data(self, data):
        if self.current:
            self.current[1].append(data)
    def handle_endtag(self, tag):
        if tag == "a" and self.current:
            href, chunks = self.current
            self.links.append((href, " ".join(" ".join(chunks).split())))
            self.current = None

def candidate(name, href, text, source):
    url = urljoin(source, href)
    u = urlsplit(url)
    if u.scheme != "https" or not (u.hostname or "").endswith(".gov.my"):
        return None
    path = u.path.lower()
    if not text or re.match(r"^(obsolete|withdrawn|superseded)(?:\b|_)", text, re.I):
        return None
    mda = "/mda/" in name
    if mda:
        if "/documents/" not in path and "/doclink/" not in path:
            return None
        # Signed links expire: use catalogue source in preview, not token URL.
        if "/doclink/" in path:
            key = u.hostname + u.path.rsplit("/", 1)[0]
            return key, {"title":text, "url":source, "note":"Signed link; use catalogue", "source":name}
    elif name.endswith("drgd.html"):
        # Restrict to DRGD publications, not unrelated site-wide menu links.
        if ".pdf" not in path or "drgd" not in path:
            return None
    elif "compliance-guidelines" in name or name.endswith("compliance-licensing.html"):
        if not re.search(r"/guidelines-for-compliance-licensing/\d+-", path):
            return None
    elif name.endswith(("directives-circulars.html","circulars.html")):
        if not (re.search(r"/(?:directive-general|circulars)/\d+-", path) or ".pdf" in path):
            return None
    else:
        return None  # Industry landing page is a navigation source only.
    return (u.hostname.removeprefix("www.") + u.path), {"title":text,"url":url,"source":name}

def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[1])
    p.add_argument("--report", type=Path, default=Path("malaysia-snapshot-preview.json"))
    args=p.parse_args()
    sources=dict(PAGES)
    optional="references/npra/circulars.html"
    if (args.root/optional).is_file(): sources[optional]=GENERAL_CIRCULARS
    queue=list(sources.items())
    snapshots=[]
    candidates={}
    errors=[]
    for name, source in queue:
        try:
            with (args.root/name).open("rb") as f:
                data=f.read(MAX_BYTES+1)
            html=validate(data,name)
            if "compliance-guidelines" in name:
                for dest,url in compliance_pagination(data).items():
                    if dest not in sources:
                        if len([x for x in sources if "compliance-guidelines" in x])>=25:
                            raise ValueError("Pagination limit")
                        sources[dest]=url
                        queue.append((dest,url))
            parser=Anchors()
            parser.feed(html)
            eligible=0
            for href,title in parser.links:
                result=candidate(name,href,title,source)
                if result:
                    key, record=result
                    if key not in candidates: candidates[key]=record
                    eligible+=1
            snapshots.append({"path":name,"bytes":len(data),"candidate_occurrences":eligible})
        except (OSError,ValueError) as exc:
            errors.append({"path":name,"error":str(exc)})
    if not candidates: errors.append({"error":"No candidate guidance links"})
    report={"status":"passed" if not errors else "failed",
            "note":"Candidate links only; not a fully curated database import. MDA withdrawn status may be stored in surrounding table cells; review existing adapter rules. No network requests.",
            "snapshots":snapshots,"unique_candidate_links":len(candidates),
            "candidates":list(candidates.values()),"errors":errors}
    args.report.parent.mkdir(parents=True,exist_ok=True)
    args.report.write_text(json.dumps(report,ensure_ascii=False,indent=2)+"\n",encoding="utf-8")
    print(json.dumps({k:v for k,v in report.items() if k!="candidates"},ensure_ascii=False,indent=2))
    return int(bool(errors))
if __name__=="__main__":
    raise SystemExit(main())

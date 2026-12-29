"""Independent MEDDEV catalogue monitor. Review only; never modifies SQLite."""
from contextlib import closing
import argparse, json, re, sqlite3, time
from pathlib import Path
from urllib.parse import urljoin, urlsplit, urlunsplit
from urllib.request import Request, urlopen
from lxml import html

NAME = 'MEDDEV'
SOURCE = 'Guidance_MEDDEV.csv'
CATALOGUE = 'https://health.ec.europa.eu/medical-devices-sector/guidance-medical-devices_en'
LINK_PATTERN = 'meddev|/document/download/'

EXCLUDE = re.compile(r"\b(?:withdrawn|superseded|obsolete|archived|draft|consultation|concept paper)\b", re.I)

def clean(s):
    return " ".join(s.split())

def norm(url):
    p = urlsplit(url)
    return urlunsplit((p.scheme.lower(), p.netloc.lower(), p.path.rstrip("/"), p.query, ""))

def fetch(url):
    for attempt in range(3):
        try:
            req = Request(url, headers={"User-Agent":"StandardsSelector-CatalogueMonitor/1.0", "Accept":"text/html,application/xhtml+xml"})
            with urlopen(req, timeout=25) as r:
                if "html" not in r.headers.get("Content-Type", "").lower():
                    raise ValueError("Expected HTML catalogue, not document content")
                content = r.read(12_000_001)
                if len(content)>12_000_000: raise ValueError("Catalogue too large")
                return html.fromstring(content), r.geturl()
        except Exception:
            if attempt == 2: raise
            time.sleep(2**attempt)

def links(tree, base, pattern):
    output={}
    for a in tree.xpath("//main//a[@href] | //article//a[@href]"):
        title=clean(a.text_content())
        url=urljoin(base,a.get("href"))
        if urlsplit(url).scheme not in ("https","http") or not re.search(pattern,url,re.I): continue
        if len(title)<8 or EXCLUDE.search(title): continue
        output[norm(url)]={"title":title,"url":url}
    if not output:  # Older catalogues sometimes lack semantic main/article.
        for a in tree.xpath("//a[@href]"):
            title=clean(a.text_content()); url=urljoin(base,a.get("href"))
            if urlsplit(url).scheme in ("https","http") and re.search(pattern,url,re.I) and len(title)>=8 and not EXCLUDE.search(title):
                output[norm(url)]={"title":title,"url":url}
    return list(output.values())

def scan(existing):
    result = {"name": NAME, "source": SOURCE, "catalogue": CATALOGUE,
              "existing": len(existing), "mode": "review-only", "candidates": []}
    try:
        tree, base = fetch(CATALOGUE)
        candidates = links(tree, base, LINK_PATTERN)
        known = {norm(url) for (url,) in existing}
        result.update(status="review" if candidates else "no candidates; existing retained",
                      found=len(candidates),
                      matched=sum(norm(c["url"]) in known for c in candidates),
                      candidates=[c for c in candidates if norm(c["url"]) not in known])
    except Exception as exc:
        result.update(status="failed; existing retained", error=str(exc), found=0)
    return result


def main():
    parser = argparse.ArgumentParser(description=f"{NAME} catalogue monitor (review only)")
    parser.add_argument("--db", type=Path, default=Path("public.sqlite3"))
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(f"{args.db.resolve().as_uri()}?mode=ro", uri=True)) as db:
        existing = db.execute("SELECT link FROM standards WHERE source=?", (SOURCE,)).fetchall()
    if not existing:
        result = {"name": NAME, "source": SOURCE, "catalogue": CATALOGUE,
                  "existing": 0, "mode": "review-only", "candidates": [],
                  "status": "source label absent; existing retained", "found": 0}
    else:
        result = scan(existing)
    report = {"changed": 0, "sources": [result]}
    (args.output / "update-report.json").write_text(
        json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"{NAME}: {result['status']} ({result['found']} discovered links)")


if __name__ == "__main__":
    main()

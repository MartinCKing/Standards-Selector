#!/usr/bin/env python3
"""Unattended Malaysia HTML capture and direct GitHub upload (MDA and NPRA).
Install: python -m pip install playwright
         python -m playwright install chromium
Set GITHUB_TOKEN in your environment. No interactive prompts.
"""
import argparse, base64, hashlib, json, logging, os, re, sys, tempfile, time
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import Request, build_opener, HTTPRedirectHandler
from urllib.parse import urlsplit, urljoin, parse_qs
from html.parser import HTMLParser

REPO = "MartinCKing/Standards-Selector"
BRANCH = "main"
MAX_BYTES = 12_000_000
ROOT = Path(__file__).resolve().parent
NPRA = "https://www.npra.gov.my/index.php/en/"
COMPLIANCE = NPRA + "guidelines-for-compliance-licensing.html"
PAGES = {
    "references/mda/guidance.html": "https://portal.mda.gov.my/index.php/doc-list/guidance-document",
    "references/mda/guideline.html": "https://portal.mda.gov.my/index.php/doc-list/guideline",
    "references/npra/index.html": NPRA + "industry.html",
    "references/npra/drgd.html": NPRA + "component/sppagebuilder/925-drug-registration-guidance-document-drgd.html",
    "references/npra/compliance-licensing.html": NPRA + "industry/regulatory-information/compliance-and-licensing.html",
    "references/npra/directives-circulars.html": NPRA + "directives-circulars",
    "references/npra/compliance-guidelines.html": COMPLIANCE,
    "references/npra/compliance-guidelines-10.html": COMPLIANCE + "?start=10",
}
GENERAL_CIRCULARS = NPRA + "informationen/general-information/circulars.html"
EXTRA = {"moh-my": {"index.html"}}
SAVED_NAMES = {
    "references/mda/guidance.html": "guidance.html",
    "references/mda/guideline.html": "guideline.html",
    "references/npra/index.html": "Industry _ Product Registration & Licensing System QUEST3+.html",
    "references/npra/drgd.html": "Drug Registration Guidance Document.html",
    "references/npra/compliance-licensing.html": "Compliance and Licensing.html",
    "references/npra/directives-circulars.html": "Directives & Circulars.html",
    "references/npra/compliance-guidelines.html": "Guidelines for Compliance & Licensing.html",
    "references/npra/compliance-guidelines-10.html": "Guidelines for Compliance & Licensing - Page #4.html",
}
TITLE_CHECKS = {
    "index.html": "industry",
    "drgd.html": "drug registration guidance document",
    "compliance-licensing.html": "compliance and licensing",
    "directives-circulars.html": "directives & circulars",
}
class NoRedirects(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None

class Inspect(HTMLParser):
    def __init__(self):
        super().__init__()
        self.links = []
        self.tables = 0
        self.title = ""
        self.in_title = False
    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "title": self.in_title = True
        if tag == "table": self.tables += 1
        if tag == "a" and a.get("href"): self.links.append(a["href"])
    def handle_endtag(self, tag):
        if tag == "title": self.in_title = False
    def handle_data(self, data):
        if self.in_title: self.title += data

def safe_url(url):
    u = urlsplit(url)
    return u.scheme == "https" and bool(u.hostname) and u.hostname.endswith(".gov.my") and not u.username and not u.password and u.port in (None, 443)

def validate(data, name):
    if not 1000 <= len(data) <= MAX_BYTES:
        raise ValueError("HTML size outside expected limits")
    html = data.decode("utf-8-sig")
    if not re.search(r"<html\b", html, re.I): raise ValueError("Not HTML")
    info = Inspect()
    info.feed(html)
    if len(info.links) < 10: raise ValueError("Too few links")
    if re.search(r"just a moment|access denied|403 forbidden|verify you are human|captcha|attention required|service unavailable", info.title, re.I):
        raise ValueError("Access challenge/error page")
    if name.startswith("references/mda/"):
        term = "guidance documents" if name.endswith("/guidance.html") else "guideline documents"
        if term not in info.title.lower() or not info.tables or not any("/documents/" in x or "/doclink/" in x for x in info.links):
            raise ValueError("Not the expected MDA catalogue")
    if name.startswith("references/npra/"):
        filename = Path(name).name
        expected = TITLE_CHECKS.get(filename)
        if filename.startswith("compliance-guidelines"):
            expected = "guidelines for compliance & licensing"
            if not compliance_articles(info): raise ValueError("No compliance guidance articles")
        if expected and expected not in info.title.lower():
            raise ValueError("Unexpected title for " + filename)
        if filename == "drgd.html" and not any("drgd" in x.lower() and ".pdf" in x.lower() for x in info.links):
            raise ValueError("No DRGD PDF links")
        if filename == "directives-circulars.html" and not any("directive" in x.lower() or "circular" in x.lower() for x in info.links):
            raise ValueError("No directive links")
    return html

def compliance_articles(info):
    return {urlsplit(urljoin(COMPLIANCE, link)).path for link in info.links
            if re.search(r"/guidelines-for-compliance-licensing/\d+-", urlsplit(urljoin(COMPLIANCE, link)).path)}

def compliance_pagination(data):
    """Discover only actual same-catalogue start=N anchors, never guess offsets."""
    info = Inspect()
    info.feed(data.decode("utf-8"))
    result = {}
    for link in info.links:
        url = urlsplit(urljoin(COMPLIANCE, link))
        if url.hostname != urlsplit(COMPLIANCE).hostname or url.path != urlsplit(COMPLIANCE).path:
            continue
        query = parse_qs(url.query)
        if len(query.get("start", [])) != 1: continue
        offset = query["start"][0]
        if not re.fullmatch(r"[0-9]{1,5}", offset) or int(offset) == 0: continue
        n = int(offset)
        result[f"references/npra/compliance-guidelines-{n}.html"] = COMPLIANCE + f"?start={n}"
    return result

def sanitize(html):
    # Keep static tables and links; omit scripts and form inputs from snapshots.
    html = re.sub(r"<(script|iframe|object|embed)\b[^>]*>.*?</\1\s*>", "", html, flags=re.I|re.S)
    html = re.sub(r"<(?:script|iframe|object|embed|input)\b[^>]*>", "", html, flags=re.I|re.S)
    html = re.sub(r"""\s+on[a-z]+\s*=\s*(?:"[^"]*"|'[^']*'|[^\s>]+)""", "", html, flags=re.I)
    return html.encode("utf-8")

def atomic_write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        temp = Path(f.name)
        f.write(data)
    try: os.replace(temp, path)
    finally: temp.unlink(missing_ok=True)

def load_extra(path):
    if path is None: return
    obj = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(obj, dict): raise ValueError("Config must map repository paths to URLs")
    for name, url in obj.items():
        pieces = name.split("/")
        if len(pieces) != 3 or pieces[0] != "references" or pieces[2] not in EXTRA.get(pieces[1], set()):
            raise ValueError("Unsupported additional path: " + name)
        if not isinstance(url, str) or not safe_url(url):
            raise ValueError("Expected a Malaysian government HTTPS URL for " + name)
        PAGES[name] = url
    for authority, names in EXTRA.items():
        supplied = {n.split("/")[-1] for n in PAGES if n.startswith("references/" + authority + "/")}
        if supplied and supplied != names: raise ValueError("Incomplete configuration for " + authority)
    if len(set(PAGES.values())) != len(PAGES): raise ValueError("Duplicate catalogue URLs")

def capture(page, url, timeout):
    response = page.goto(url, wait_until="domcontentloaded", timeout=timeout*1000)
    if response is None or response.status >= 400:
        raise ValueError("HTTP " + str(response.status if response else "no response"))
    page.wait_for_selector("body", timeout=timeout*1000)
    page.wait_for_timeout(2500)
    actual, target = urlsplit(page.url), urlsplit(url)
    if not safe_url(page.url) or actual.hostname != target.hostname or actual.path.rstrip("/") != target.path.rstrip("/") or (target.query and actual.query != target.query):
        raise ValueError("Unexpected redirect; expected catalogue URL")
    return page.content().encode("utf-8")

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
            "User-Agent": "StandardsSelector-Malaysia-Downloader/1.0",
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
            "message": "Update Malaysia regulatory HTML snapshots",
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
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--download-only", action="store_true")
    p.add_argument("--from-dir", type=Path, help="Import saved HTML from folder")
    p.add_argument("--existing-only", action="store_true", help="With --from-dir, skip files that are absent")
    p.add_argument("--output-dir", type=Path, default=ROOT / "malaysia-html")
    p.add_argument("--authority", choices=["mda", "npra", "moh-my"])
    p.add_argument("--config", type=Path, help="JSON mapping extra repository paths to exact catalogue URLs")
    p.add_argument("--show-browser", action="store_true")
    p.add_argument("--include-general-circulars", action="store_true", help="Optional unverified general circulars catalogue")
    p.add_argument("--timeout", type=int, default=60)
    args = p.parse_args()
    if args.timeout <= 0: p.error("--timeout must be positive")
    if args.existing_only and not args.from_dir: p.error("--existing-only requires --from-dir")
    try: load_extra(args.config)
    except (OSError, ValueError) as exc: p.error(str(exc))
    if args.include_general_circulars: PAGES["references/npra/circulars.html"] = GENERAL_CIRCULARS
    selected = {k:v for k,v in PAGES.items() if not args.authority or k.split("/")[1] == args.authority}
    if not selected: p.error("Authority requires exact URLs in --config")
    args.output_dir.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
        handlers=[logging.StreamHandler(sys.stdout), logging.FileHandler(args.output_dir / "run.log", encoding="utf-8")])
    token = os.environ.get("GITHUB_TOKEN", "").strip()
    if not args.download_only and not token:
        logging.error("Set GITHUB_TOKEN before running. No interactive credential prompt.")
        return 2
    valid, failures = {}, set()
    queue = list(selected.items())
    compliance_seen = set()
    def collect(name, url, page=None):
        authority = name.split("/")[1]
        if args.from_dir:
            path = args.from_dir / name
            if not path.is_file():
                flat = args.from_dir / SAVED_NAMES.get(name, Path(name).name)
                if flat.is_file() and (name in SAVED_NAMES or Path(name).name != "index.html"): path = flat
            if args.existing_only and not path.is_file():
                logging.info("Not present, skipped: %s", name)
                return
        try:
            if args.from_dir:
                with path.open("rb") as f: data = f.read(MAX_BYTES+1)
            else: data = capture(page, url, args.timeout)
            raw_html = validate(data, name)
            if args.from_dir:
                saved = re.search(r"saved from url=\(\d+\)([^\s]+)", raw_html, re.I)
                if saved:
                    actual, expected = urlsplit(saved.group(1)), urlsplit(url)
                    if actual.hostname != expected.hostname or actual.path.rstrip("/") != expected.path.rstrip("/") or parse_qs(actual.query).get("start") != parse_qs(expected.query).get("start"):
                        raise ValueError("Saved-from URL does not match configured page")
            data = sanitize(raw_html)
            validate(data, name)
            for previous, prior in valid.items():
                if authority == previous.split("/")[1] and data == prior:
                    raise ValueError("Identical snapshot to " + previous)
            if Path(name).name.startswith("compliance-guidelines"):
                info = Inspect()
                info.feed(data.decode("utf-8"))
                articles = compliance_articles(info)
                if articles <= compliance_seen:
                    raise ValueError("Pagination returned no new article links")
                compliance_seen.update(articles)
                for destination, discovered_url in compliance_pagination(data).items():
                    if destination not in selected:
                        if len([n for n in selected if "compliance-guidelines" in n]) >= 25:
                            raise ValueError("Compliance pagination exceeds safety limit")
                        PAGES[destination] = discovered_url
                        selected[destination] = discovered_url
                        queue.append((destination, discovered_url))
            atomic_write(args.output_dir / name, data)
            valid[name] = data
            logging.info("Saved %s (%s bytes)", name, len(data))
        except Exception as exc:
            failures.add(authority)
            logging.error("Failed %s: %s", name, str(exc).replace(token, "[REDACTED]") if token else str(exc))
    if args.from_dir:
        for name, url in queue: collect(name, url)
    else:
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            logging.error("Install Playwright: python -m pip install playwright")
            return 2
        try:
            with sync_playwright() as pw:
                browser = pw.chromium.launch(headless=not args.show_browser)
                try:
                    for name, url in queue:
                        context = browser.new_context()
                        try: collect(name, url, context.new_page())
                        finally: context.close()
                        time.sleep(2)
                finally: browser.close()
        except Exception:
            logging.exception("Browser failed. Install Chromium with python -m playwright install chromium")
            return 2
    ready = {name:data for name,data in valid.items() if name.split("/")[1] not in failures}
    if failures: logging.warning("No GitHub changes for failed authorities: %s", ", ".join(sorted(failures)))
    if args.download_only: return 2 if failures or not valid else 0
    if not ready:
        logging.error("No complete validated snapshots to upload.")
        return 2
    try: GitHub(token, args.timeout).upload(ready)
    except (APIError, ValueError, KeyError) as exc:
        logging.error("%s", str(exc).replace(token, "[REDACTED]"))
        return 1
    return 2 if failures else 0

if __name__ == "__main__":
    sys.exit(main())

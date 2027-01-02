#!/usr/bin/env python3
"""Download the four TGA catalogue RSS feeds and commit changed XML to GitHub.

Python 3.9+; standard library only. Run:
  python TGA_Download.py --download-only
  python TGA_Download.py
  python TGA_Download.py --trigger
  python TGA_Download.py --from-dir tga-feeds --trigger

Set GITHUB_TOKEN securely in the process environment for unattended use, or
enter a replacement token at the hidden interactive prompt. Never embed it.
The optional workflow trigger requests a preview only (publish=false).
"""
import argparse
import base64
import getpass
import hashlib
import json
import os
from pathlib import Path
import re
import sys
import tempfile
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlsplit
from urllib.request import Request, build_opener, HTTPRedirectHandler
import xml.etree.ElementTree as ET

REPO = "MartinCKing/Standards-Selector"
BRANCH = "main"
DEST = "automation/tga-feeds"
WORKFLOW = "tga-catalogue.yml"
MAX_BYTES = 12_000_000
FEEDS = {
    "guidance.xml": "https://tga.gov.au/feeds/guidance.xml",
    "international.xml": "https://tga.gov.au/feeds/resource/international-scientific-guidelines.xml",
    "compositional.xml": "https://tga.gov.au/feeds/resource/compositional-guidelines.xml",
    "legislation.xml": "https://www.tga.gov.au/feeds/legislation.xml",
}


def tga_url(url):
    p = urlsplit(url)
    return (p.scheme == "https" and p.hostname in {"tga.gov.au", "www.tga.gov.au"}
            and p.username is None and p.password is None and p.port in (None, 443))


class TGARedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not tga_url(newurl):
            raise ValueError("TGA redirected outside its HTTPS domain")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class NoRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def validate_xml(data):
    if not data or len(data) > MAX_BYTES:
        raise ValueError("Feed empty or exceeds size limit")
    # Official feeds have no DTD; reject declarations and non-UTF-8 encodings.
    decoded = data.decode("utf-8-sig")
    if re.search(r"<!\s*(?:DOCTYPE|ENTITY)\b", decoded, re.IGNORECASE):
        raise ValueError("DTD/entity declarations are not accepted")
    root = ET.fromstring(data)
    if root.tag != "rss" or root.find("channel") is None:
        raise ValueError("Expected an RSS channel, not HTML or an error page")
    items = root.findall("channel/item")
    if not items:
        raise ValueError("RSS channel has no publications")
    for item in items:
        title = (item.findtext("title") or "").strip()
        link = (item.findtext("link") or "").strip()
        if not title or not tga_url(link) or not urlsplit(link).path.strip("/"):
            raise ValueError("RSS item has a missing title or unexpected link")
    return len(items)


def download(url, timeout):
    if not tga_url(url):
        raise ValueError("Unexpected download address")
    req = Request(url, headers={
        "User-Agent": "StandardsSelector-CatalogueMonitor/5.0",
        "Accept": "application/rss+xml, application/xml, text/xml",
    })
    with build_opener(TGARedirects()).open(req, timeout=timeout) as response:
        if not tga_url(response.geturl()):
            raise ValueError("Unexpected final download address")
        return response.read(MAX_BYTES + 1)


def atomic_write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        temp = Path(f.name)
        f.write(data)
    try:
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def collect(args):
    valid = {}
    failures = {}
    for name, url in FEEDS.items():
        try:
            if args.from_dir:
                with (args.from_dir / name).open("rb") as f:
                    content = f.read(MAX_BYTES + 1)
            else:
                content = download(url, args.timeout)
            count = validate_xml(content)
            if not args.from_dir:
                atomic_write(args.output_dir / name, content)
            valid[name] = content
            print(f"[OK] {name}: {count} RSS entries")
        except (OSError, ValueError, ET.ParseError, URLError) as exc:
            failures[name] = str(exc)
            print(f"[FAILED] {name}: {exc}", file=sys.stderr)
    return valid, failures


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
            "X-GitHub-Api-Version": "2026-03-10",
            "User-Agent": "StandardsSelector-TGA-Downloader/1.0",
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

    def destination_entries(self, tree_sha):
        entries = self.tree(tree_sha)
        for component in DEST.split("/"):
            e = entries.get(component)
            if e is None:
                return {}
            if e["type"] != "tree":
                raise APIError(f"{component} is not a regular Git directory.")
            entries = self.tree(e["sha"])
        return entries

    def upload(self, feeds):
        if not feeds or any(name not in FEEDS for name in feeds):
            raise ValueError("Upload requires recognized feed names.")
        head = self.call("GET", f"git/ref/heads/{BRANCH}")["object"]["sha"]
        base_tree = self.call("GET", f"git/commits/{head}")["tree"]["sha"]
        existing = self.destination_entries(base_tree)
        changes = []
        for name, data in sorted(feeds.items()):
            old = existing.get(name)
            if old and (old["type"] != "blob" or old["mode"] != "100644"):
                raise APIError(f"Unexpected Git file type at {DEST}/{name}; stopped.")
            expected = hashlib.sha1(f"blob {len(data)}\0".encode() + data).hexdigest()
            if old and old["sha"] == expected:
                print(f"[UNCHANGED] {name}")
                continue
            changes.append((name, data, expected))
        if not changes:
            print("[OK] All supplied XML files are unchanged; no commit required.")
            return False
        tree_entries = []
        for name, data, expected in changes:
            blob = self.call("POST", "git/blobs", {
                "content": base64.b64encode(data).decode("ascii"),
                "encoding": "base64",
            })
            if blob["sha"] != expected:
                raise APIError("GitHub blob checksum mismatch.")
            tree_entries.append({"path": f"{DEST}/{name}", "mode": "100644",
                                 "type": "blob", "sha": blob["sha"]})
        new_tree = self.call("POST", "git/trees", {
            "base_tree": base_tree, "tree": tree_entries,
        })["sha"]
        commit = self.call("POST", "git/commits", {
            "message": "Update TGA RSS feed snapshots",
            "tree": new_tree,
            "parents": [head],
        })["sha"]
        # Prevent overwriting a concurrent catalogue update; never force-push.
        result = self.call("PATCH", f"git/refs/heads/{BRANCH}", {
            "sha": commit, "force": False,
        })
        if result["object"]["sha"] != commit:
            raise APIError("GitHub branch update could not be verified.")
        print(f"[COMMITTED] {len(changes)} XML file(s): {commit}")
        print(f"https://github.com/{REPO}/commit/{commit}")
        return True

    def trigger_preview(self):
        result = self.call("POST", f"actions/workflows/{quote(WORKFLOW, safe='')}/dispatches",
                           {"ref": BRANCH, "inputs": {"use_local_feeds": "true",
                                                     "publish": "false"}})
        print("[REQUESTED] TGA catalogue preview (publication disabled).")
        if isinstance(result, dict) and result.get("html_url"):
            print(result["html_url"])
        else:
            print(f"https://github.com/{REPO}/actions/workflows/{WORKFLOW}")


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--download-only", action="store_true", help="Save XML locally; do not contact GitHub")
    p.add_argument("--from-dir", type=Path, help="Use already-downloaded XML files instead of fetching TGA")
    p.add_argument("--output-dir", type=Path, 
    default=Path("C:/Users/mking/OneDrive/Standards-Selector/automation/tga-feeds"))
    p.add_argument("--timeout", type=int, default=60, help="HTTP socket timeout in seconds")
    p.add_argument("--allow-partial", action="store_true", help="Upload only successfully validated feeds if others fail")
    p.add_argument("--trigger", action="store_true", help="Request a non-publishing GitHub Actions preview")
    args = p.parse_args(argv)
    if args.download_only and args.trigger:
        p.error("--download-only cannot be combined with --trigger")
    if args.timeout < 1:
        p.error("--timeout must be positive")
    print(f"TGA feed capture | {REPO}/{BRANCH}")
    feeds, failures = collect(args)
    print(f"Validated {len(feeds)}/{len(FEEDS)} feeds.")
    if not feeds:
        print("No valid feeds; nothing uploaded.", file=sys.stderr)
        return 2
    if args.download_only:
        print(f"Local XML: {args.from_dir or args.output_dir}")
        return 2 if failures else 0
    if failures and not args.allow_partial:
        print("Incomplete capture: no GitHub writes. Valid XML was retained locally. "
              "Use --allow-partial explicitly to upload only those feeds.", file=sys.stderr)
        return 2
    token = os.environ.get("GITHUB_TOKEN", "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").strip()
    if not token:
        if not sys.stdin.isatty():
            print("Set GITHUB_TOKEN securely for unattended execution.", file=sys.stderr)
            return 2
        token = getpass.getpass("GitHub token (hidden): ").strip()
    if not token:
        print("Token not supplied; nothing uploaded.", file=sys.stderr)
        return 2
    try:
        gh = GitHub(token, args.timeout)
        gh.upload(feeds)
        if args.trigger:
            gh.trigger_preview()
    except (APIError, ValueError, KeyError) as exc:
        print(f"[ERROR] {str(exc).replace(token, '[REDACTED]')}", file=sys.stderr)
        return 1
    return 2 if failures else 0


if __name__ == "__main__":
    sys.exit(main())

"""Independent TGA updater; approval-gated publication."""
from contextlib import closing
import argparse, datetime as dt, gzip, hashlib, json, os, re, sqlite3, time, subprocess, tempfile
from pathlib import Path
from urllib.parse import urljoin, urlsplit, urlunsplit, urlencode, parse_qs
from urllib.request import Request, urlopen, build_opener, HTTPRedirectHandler
from urllib.error import HTTPError
from lxml import html
NAME = 'TGA'
SOURCE = 'Guidance_TGA.csv'
CATALOGUE = 'https://www.tga.gov.au/resources/guidance'
LINK_PATTERN = '/articles/|/uploads/|\\.pdf'
BUILTIN = 'tga-guidance-v2'

EXCLUDE = re.compile(r"\b(?:withdrawn|superseded|obsolete|archived|draft|consultation|concept paper)\b", re.I)

def clean(s):
    return " ".join(s.split())

def norm(url):
    p = urlsplit(url)
    return urlunsplit((p.scheme.lower(), p.netloc.lower(), p.path.rstrip("/"), p.query, ""))

def fetch(url, diagnostics=None, debug=None):
    import requests
    diagnostics = diagnostics if diagnostics is not None else []
    headers = {"User-Agent": "StandardsSelector-CatalogueMonitor/2.0",
               "Accept": "text/html,application/xhtml+xml",
               "Accept-Language": "en", "Cache-Control": "no-cache"}
    def validate(content, final, content_type, status):
        if debug is not None:
            debug.mkdir(parents=True, exist_ok=True)
            target = debug / f"response-{len(diagnostics):04d}.html"
            target.write_bytes(content)
            diagnostics[-1].update(html_file=str(target.name), bytes=len(content), final_url=final, content_type=content_type)
        if status != 200: raise ValueError(f"HTTP {status}")
        if urlsplit(final).scheme != "https" or urlsplit(final).hostname not in ("www.tga.gov.au", "tga.gov.au"):
            raise ValueError("Unexpected catalogue destination")
        if "html" not in content_type.lower(): raise ValueError("Expected HTML catalogue")
        if not content or len(content)>12_000_000: raise ValueError("Empty or oversized catalogue")
        tree = html.fromstring(content)
        title = clean(' '.join(tree.xpath('//title/text()')))
        diagnostics[-1]['page_title'] = title
        if re.search(r'access denied|just a moment|captcha|request blocked|security check', title, re.I):
            raise PermissionError('Website access challenge; inspect saved response')
        return tree, final
    for method in ("requests", "curl"):
        for attempt in range(1, 3):
            entry = {"method": method, "attempt": attempt}
            diagnostics.append(entry)
            start = time.monotonic()
            try:
                if method == "requests":
                    with requests.get(url, headers=headers, timeout=(10, 60), stream=True) as r:
                        status = r.status_code
                        entry["http_status"] = status
                        if status in (401, 403, 429, 451):
                            raise PermissionError(f"HTTP {status}; access restricted or rate limited")
                        r.raise_for_status()
                        content = bytearray()
                        for chunk in r.iter_content(65536):
                            content.extend(chunk)
                            if len(content)>12_000_000: raise ValueError("Catalogue too large")
                        result = validate(bytes(content), r.url, r.headers.get("Content-Type", ""), status)
                else:
                    with tempfile.TemporaryDirectory() as tmp:
                        target = Path(tmp)/"catalogue.html"
                        cmd = ["curl", "--silent", "--show-error", "--location", "--max-redirs", "5",
                               "--proto", "=https", "--proto-redir", "=https", "--connect-timeout", "10",
                               "--max-time", "75", "--max-filesize", "12000000", "--compressed",
                               "--output", str(target), "--write-out", "%{http_code}\n%{content_type}\n%{url_effective}"]
                        for key, value in headers.items(): cmd.extend(["--header", f"{key}: {value}"])
                        proc = subprocess.run(cmd+[url], capture_output=True, text=True, timeout=80)
                        entry["curl_exit"] = proc.returncode
                        parts = proc.stdout.splitlines()
                        if parts and parts[0].isdigit():
                            status = int(parts[0]); entry["http_status"] = status
                            if status in (401,403,429,451): raise PermissionError(f"HTTP {status}; access restricted or rate limited")
                        if proc.returncode: raise OSError(proc.stderr.strip()[:500] or "curl failed")
                        status, ctype, final = parts
                        result = validate(target.read_bytes(), final, ctype, int(status))
                entry["outcome"] = "success"
                return result
            except PermissionError as exc:
                entry["error"] = str(exc)
                raise
            except Exception as exc:
                entry["error"] = f"{type(exc).__name__}: {exc}"[:500]
                if attempt < 2: time.sleep(2**attempt)
            finally:
                entry["elapsed_seconds"] = round(time.monotonic()-start, 2)
    raise ValueError("Catalogue retrieval failed with requests and curl; inspect retrieval_attempts")



def parse_page(tree, base):
    text=clean(tree.text_content())
    patterns = [
        r'([\d,]+)\s+result(?:\(s\)|s)?\s+found[,.]?\s*displaying\s+([\d,]+)\s+(?:to|[-–])\s+([\d,]+)',
        r'(?:showing|displaying)\s+([\d,]+)\s*(?:to|[-–])\s*([\d,]+)\s+of\s+([\d,]+)(?:\s+results?)?',
    ]
    for i, pattern in enumerate(patterns):
        m = re.search(pattern, text, re.I)
        if m:
            a,b,c = (int(x.replace(',', '')) for x in m.groups())
            total,start,end = (a,b,c) if i == 0 else (c,a,b)
            break
    else: raise ValueError('Missing catalogue result count; inspect diagnostics HTML')
    if not 1 <= start <= end <= total: raise ValueError('Invalid catalogue range')
    rows={}
    for heading in tree.xpath('//h2[a[@href]] | //h3[a[@href]] | //h4[a[@href]]'):
        a=heading.xpath('./a[@href]')[0]; link=norm(urljoin(base,a.get('href'))); u=urlsplit(link)
        if u.scheme!='https' or u.hostname not in ('www.tga.gov.au','tga.gov.au') or u.path.rstrip('/')=='/resources/guidance': continue
        title=clean(a.text_content())
        if not title: continue
        # Find the smallest ancestor containing this heading and its Guidance label.
        for card in heading.iterancestors():
            if len(card.xpath('.//h2[a] | .//h3[a] | .//h4[a]'))!=1: break
            parts=[clean(x) for x in card.xpath('.//text()') if clean(x)]
            if 'Guidance' not in parts: continue
            idx=parts.index('Guidance'); desc=' '.join(parts[idx+1:]);
            if not desc: continue
            row=dict(title=title,link=link,abstract=desc)
            if link in rows and rows[link]!=row: raise ValueError('Conflicting duplicate')
            rows[link]=row; break
    if len(rows)!=end-start+1: raise ValueError(f'Expected {end-start+1} cards, parsed {len(rows)}')
    return list(rows.values()),total,start,end

def extract(result, debug=None):
    docs={}; page=0; expected=None; end=0
    next_url = CATALOGUE
    while True:
        if page>=100: raise ValueError('Pagination limit')
        url=next_url
        tree,base=fetch(url,result.setdefault('retrieval_attempts',[]),debug)
        rows,total,start,last=parse_page(tree,base)
        if expected is None: expected=total
        if total!=expected or start!=end+1: raise ValueError('Catalogue changed or pagination failed')
        for row in rows:
            if row['link'] in docs: raise ValueError('Duplicate across pages')
            docs[row['link']]=row
        end=last; page+=1
        result.update(found=len(docs),pages=page,expected=expected)
        if end==total: break
        next_links = tree.xpath('//a[@rel="next"]/@href | //li[contains(@class,"pager__item--next")]/a/@href | //a[@aria-label="Next page"]/@href')
        next_url = urljoin(base, next_links[0]) if next_links else CATALOGUE+'?'+urlencode({'page':page})
        if urlsplit(next_url).hostname not in ('www.tga.gov.au','tga.gov.au') or urlsplit(next_url).scheme != 'https' or urlsplit(next_url).path.rstrip('/') != '/resources/guidance':
            raise ValueError('Unexpected pagination URL')
        time.sleep(1)
    if not docs or len(docs)!=expected: raise ValueError('Incomplete catalogue')
    result['candidates']=list(docs.values()); return list(docs.values())

def prepare(dbpath,out,candidates,result):
    changes=[]; updates={}; additions=0
    with closing(sqlite3.connect(dbpath.resolve().as_uri()+'?mode=ro',uri=True)) as src, closing(sqlite3.connect(out/'public.sqlite3')) as db:
        if src.execute('PRAGMA integrity_check').fetchall()!=[('ok',)]: raise ValueError('Input integrity failed')
        src.backup(db)
        sql='SELECT id,acronym,designation,title,abstract,link,source FROM standards ORDER BY id'
        before=db.execute(sql).fetchall(); old=[r for r in before if r[6]==SOURCE]; result['existing']=len(old)
        links={norm(r[5]):r for r in old}
        if len(links)!=len(old): raise ValueError('Duplicate existing TGA URLs')
        for c in candidates:
            row=(NAME,'Guidance',c['title'],c['abstract'],c['link'],SOURCE)
            r=links.get(c['link'])
            if r:
                if r[1:]!=row:
                    db.execute('UPDATE standards SET acronym=?,designation=?,title=?,abstract=?,link=?,source=? WHERE id=? AND source=?',row+(r[0],SOURCE)); updates[r[0]]=(r[0],)+row; changes.append(dict(change='updated',id=r[0],before=r[1:],after=row))
            else:
                db.execute('INSERT INTO standards(acronym,designation,title,abstract,link,source) VALUES(?,?,?,?,?,?)',row); additions+=1; changes.append(dict(change='new',after=row))
        after=db.execute(sql).fetchall(); byid={r[0]:r for r in after}
        if len(after)!=len(before)+additions or any(byid.get(r[0])!=updates.get(r[0],r) for r in before): raise ValueError('Unexpected database change')
        if changes: db.execute("INSERT OR REPLACE INTO metadata(key,value) VALUES('exported_utc',?)",(dt.datetime.now(dt.timezone.utc).isoformat(),))
        db.commit()
        (out/'search-index.json.gz').write_bytes(gzip.compress(json.dumps(payload(db),ensure_ascii=False,separators=(',',':')).encode(),mtime=0))
    verify(out)
    (out/'catalogue-changes.json').write_text(json.dumps(changes,ensure_ascii=False,indent=2))
    result.update(new=additions,updated=len(updates),removed=0,unchanged=len(old)-len(updates),status='validated')
    return len(changes)

def payload(db):
    stamp=db.execute("SELECT value FROM metadata WHERE key='exported_utc'").fetchone()[0]
    return {"format":1,"exported":stamp,"rows":[list(r) for r in db.execute("SELECT id,acronym,designation,title,'',link,source FROM standards ORDER BY id")]}

def verify(out):
    for name in ("public.sqlite3","search-index.json.gz"):
        if (out/name).stat().st_size>=95_000_000: raise ValueError("File approaching GitHub size limit")
    with closing(sqlite3.connect((out/"public.sqlite3").resolve().as_uri()+"?mode=ro",uri=True)) as db:
        if db.execute("PRAGMA integrity_check").fetchall()!=[("ok",)]: raise ValueError("SQLite integrity failed")
        expected=payload(db)
    with gzip.open(out/"search-index.json.gz","rt",encoding="utf-8") as f:
        if json.load(f)!=expected: raise ValueError("Fast-load index mismatch")


def main():
    p=argparse.ArgumentParser(); p.add_argument('--db',type=Path,default=Path('public.sqlite3')); p.add_argument('--output',type=Path,required=True); p.add_argument('--verify-only',action='store_true'); args=p.parse_args()
    if args.verify_only: verify(args.output); return
    out=args.output; out.mkdir(parents=True,exist_ok=True)
    identity=hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
    result=dict(name=NAME,source=SOURCE,catalogue=CATALOGUE,mode=BUILTIN,existing=0,found=0)
    report=dict(eligible=False,changed=0,adapter_id=identity,sources=[result])
    try:
        with closing(sqlite3.connect(args.db.resolve().as_uri()+'?mode=ro',uri=True)) as db: result['existing']=db.execute('SELECT count(*) FROM standards WHERE source=?',(SOURCE,)).fetchone()[0]
        candidates=extract(result,out/"diagnostics"); changed=prepare(args.db,out,candidates,result)
        (out/'approval.json').write_text(json.dumps(dict(source=SOURCE,adapter_id=identity),sort_keys=True)+'\n')
        report.update(eligible=True,changed=changed)
    except Exception as exc:
        result.update(status='blocked; existing retained',error=str(exc))
        for n in ('public.sqlite3','search-index.json.gz','approval.json','catalogue-changes.json'): (out/n).unlink(missing_ok=True)
    (out/'update-report.json').write_text(json.dumps(report,ensure_ascii=False,indent=2))
    print(json.dumps({k:v for k,v in result.items() if k!='candidates'},indent=2))
if __name__=='__main__': main()

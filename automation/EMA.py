"""Independent EMA updater; approval-gated publication."""
from contextlib import closing
import argparse, datetime as dt, gzip, hashlib, json, os, re, sqlite3, time, subprocess, tempfile
from pathlib import Path
from urllib.parse import urljoin, urlsplit, urlunsplit
from urllib.request import Request, urlopen, build_opener, HTTPRedirectHandler
from urllib.error import HTTPError
from lxml import html
NAME = 'EMA'
SOURCE = 'Guidance_EMA.csv'
CATALOGUE = 'https://www.ema.europa.eu/en/news-events/whats-new'
LINK_PATTERN = '/articles/|/uploads/|\\.pdf'
BUILTIN = 'ema-documents-incremental-v2'

EXCLUDE = re.compile(r"\b(?:withdrawn|superseded|obsolete|archived|draft|consultation|concept paper)\b", re.I)

def clean(s):
    return " ".join(s.split())

def norm(url):
    p = urlsplit(url)
    return urlunsplit((p.scheme.lower(), p.netloc.lower(), p.path.rstrip("/"), p.query, ""))

def fetch(url, diagnostics=None):
    import requests
    diagnostics = diagnostics if diagnostics is not None else []
    headers = {"User-Agent": "StandardsSelector-CatalogueMonitor/2.0",
               "Accept": "text/html,application/xhtml+xml",
               "Accept-Language": "en", "Cache-Control": "no-cache"}
    def validate(content, final, content_type, status):
        if status != 200: raise ValueError(f"HTTP {status}")
        if urlsplit(final).scheme != "https" or urlsplit(final).hostname not in ("www.ema.europa.eu", "ema.europa.eu"):
            raise ValueError("Unexpected catalogue destination")
        if "html" not in content_type.lower(): raise ValueError("Expected HTML catalogue")
        if not content or len(content)>12_000_000: raise ValueError("Empty or oversized catalogue")
        return html.fromstring(content), final
    for method in ("requests", "curl"):
        for attempt in range(1, 4):
            entry = {"method": method, "attempt": attempt}
            diagnostics.append(entry)
            start = time.monotonic()
            try:
                if method == "requests":
                    with requests.get(url, headers=headers, timeout=(10, 25), stream=True) as r:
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
                               "--max-time", "40", "--max-filesize", "12000000", "--compressed",
                               "--output", str(target), "--write-out", "%{http_code}\n%{content_type}\n%{url_effective}"]
                        for key, value in headers.items(): cmd.extend(["--header", f"{key}: {value}"])
                        proc = subprocess.run(cmd+[url], capture_output=True, text=True, timeout=45)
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
                if attempt < 3: time.sleep(2**attempt)
            finally:
                entry["elapsed_seconds"] = round(time.monotonic()-start, 2)
    raise ValueError("Catalogue retrieval failed with requests and curl; inspect retrieval_attempts")


INCLUDE = re.compile(r'\b(guidelines?|guidance|reflection papers?|questions and answers|Q&A|recommendations?|templates?|position papers?|points to consider)\b', re.I)
EXCLUDE_ADMIN = re.compile(r'\b(agenda|minutes|procurement|grant|budget|vacancy|assessment report|business process description|call for proposals)\b', re.I)
REVIEW = re.compile(r'\b(draft|consultation|concept paper|withdrawn|superseded|obsolete|archived)\b', re.I)
# User-defined designation precedence; whole words, case insensitive.
def designation(title):
    for pattern, label in ((r"\bCECP\b", "Opinion"), (r"\boverview\b", "Overview"),
                           (r"\bhandbooks?\b", "Handbook"),
                           (r"\b(?:guidelines?|guidlines?|guidance|advice|ICH)\b", "Guidance")):
        if re.search(pattern, title, re.I): return label
    return ""

def parse_page(tree, base):
    tables = [t for t in tree.xpath('//table') if all(x in clean(t.text_content()).lower() for x in ('date','content','status'))]
    if len(tables)!=1: raise ValueError('Expected one EMA change table')
    result=[]; total=0
    for tr in tables[0].xpath('.//tr[td]'):
        cells=tr.xpath('./td')
        if len(cells)!=3: raise ValueError('Unexpected table columns')
        date,content,status=[clean(c.text_content()) for c in cells]
        dt.datetime.strptime(date,'%d/%m/%Y')
        if status not in ('New','Updated'): raise ValueError('Unknown change status')
        total+=1
        if not re.match(r'^Document\s*:',content,re.I): continue
        anchors=cells[1].xpath('.//a[@href]')
        if len(anchors)!=1: raise ValueError('Ambiguous document link')
        title=clean(anchors[0].text_content()); link=norm(urljoin(base,anchors[0].get('href')))
        u=urlsplit(link)
        if u.scheme!='https' or u.hostname!='www.ema.europa.eu' or not title: raise ValueError('Invalid document metadata')
        decision='include' if INCLUDE.search(title) or designation(title) else 'review: relevance unclear'
        if EXCLUDE_ADMIN.search(title): decision='exclude: administrative or product-specific'
        elif REVIEW.search(title): decision='review: status unclear'
        result.append(dict(title=title,link=link,date=date,status=status,decision=decision))
    if not total: raise ValueError('Empty change table')
    return result,total

def extract(result):
    url=CATALOGUE; visited=set(); docs={}; count=0
    while url:
        if url in visited or len(visited)>=100: raise ValueError('Pagination loop or limit')
        visited.add(url)
        tree,base=fetch(url,result.setdefault('retrieval_attempts',[]))
        rows,n=parse_page(tree,base); count+=n
        for c in rows: docs.setdefault(c['link'],c)
        nxt=tree.xpath('//a[@rel="next" or contains(@class,"pager__link--next") or @title="Go to next page"]/@href | //li[contains(@class,"pager__item--next")]/a/@href')
        url=urljoin(base,nxt[0]) if nxt else None
        if url and (urlsplit(url).scheme!='https' or urlsplit(url).hostname!='www.ema.europa.eu' or urlsplit(url).path!=urlsplit(CATALOGUE).path): raise ValueError('Unexpected pagination URL')
        if url: time.sleep(1)
    result.update(found=len(docs),listing_rows=count,pages=len(visited),candidates=list(docs.values()),coverage='Visible change listing only; no historical completeness or current-status certification')
    return list(docs.values())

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


def db_unclassified(out):
    with closing(sqlite3.connect(out/'public.sqlite3')) as db:
        return db.execute("SELECT id,title FROM standards WHERE source=? AND COALESCE(designation,'')=''",(SOURCE,)).fetchall()

def prepare(dbpath,out,candidates,result):
    changes=[]; expected_updates={}; additions=0
    with closing(sqlite3.connect(dbpath.resolve().as_uri()+'?mode=ro',uri=True)) as src, closing(sqlite3.connect(out/'public.sqlite3')) as db:
        if src.execute('PRAGMA integrity_check').fetchall()!=[('ok',)]: raise ValueError('Input integrity failed')
        src.backup(db)
        before=db.execute('SELECT * FROM standards ORDER BY id').fetchall()
        old=db.execute('SELECT id,acronym,designation,title,abstract,link,source FROM standards WHERE source=?',(SOURCE,)).fetchall()
        result['existing']=len(old)
        for r in old:
            label=designation(r[3])
            if label and label != r[2]:
                db.execute('UPDATE standards SET designation=? WHERE id=? AND source=?',(label,r[0],SOURCE))
                updated=list(r); updated[2]=label
                expected_updates[r[0]]=(label,r[4])
                changes.append(dict(change='designation',id=r[0],before=list(r[1:]),after=updated[1:]))
        links={norm(r[5]) for r in old}; titles={clean(r[3]).casefold() for r in old}
        for c in candidates:
            if c['decision']!='include': continue
            date=dt.datetime.strptime(c['date'],'%d/%m/%Y').date().isoformat()
            kind='Last updated' if c['status']=='Updated' else 'Published/listed'
            if c['link'] in links or c['title'].casefold() in titles:
                matches=[r for r in old if norm(r[5])==c['link'] and clean(r[3]).casefold()==c['title'].casefold()]
                if len(matches)==1:
                    r=matches[0]; label,abstract=expected_updates.get(r[0],(r[2],r[4]))
                    prior=re.search(r'\b'+re.escape(kind)+r': (\d{4}-\d{2}-\d{2})',abstract)
                    if not prior or date>prior[1]:
                        if prior: abstract=abstract[:prior.start(1)]+date+abstract[prior.end(1):]
                        else: abstract=(kind+': '+date+'. '+abstract).strip()
                        db.execute('UPDATE standards SET abstract=? WHERE id=? AND source=?',(abstract,r[0],SOURCE))
                        expected_updates[r[0]]=(label,abstract)
                        changes.append(dict(change='publisher listing date',id=r[0],date=date,role=kind))
                c['decision']='existing match: review revision manually' if c['status']=='Updated' else 'existing match'
                continue
            row=(NAME,designation(c['title']),c['title'],kind+': '+date+'.',c['link'],SOURCE)
            db.execute('INSERT INTO standards(acronym,designation,title,abstract,link,source) VALUES(?,?,?,?,?,?)',row)
            additions+=1; changes.append(dict(change='new',after=list(row))); links.add(c['link']); titles.add(c['title'].casefold()); c['decision']='proposed addition'
        if not old and not changes: raise ValueError('Initial extraction yielded no eligible documents')
        after=db.execute('SELECT * FROM standards ORDER BY id').fetchall()
        byid={r[0]:r for r in after}
        columns=[c[1] for c in db.execute('PRAGMA table_info(standards)')]
        id_col=columns.index('id'); des_col=columns.index('designation')
        byid={r[id_col]:r for r in after}
        for r in before:
            expected=list(r)
            if r[id_col] in expected_updates: expected[des_col],expected[columns.index('abstract')]=expected_updates[r[id_col]]
            if byid.get(r[id_col])!=tuple(expected): raise ValueError('Unexpected existing record change')
        if len(after)!=len(before)+additions: raise ValueError('Unexpected row count')
        if changes: db.execute("INSERT OR REPLACE INTO metadata(key,value) VALUES('exported_utc',?)",(dt.datetime.now(dt.timezone.utc).isoformat(),))
        db.commit()
        (out/'search-index.json.gz').write_bytes(gzip.compress(json.dumps(payload(db),ensure_ascii=False,separators=(',',':')).encode(),mtime=0))
    verify(out)
    (out/'catalogue-changes.json').write_text(json.dumps(changes,ensure_ascii=False,indent=2))
    result.update(new=additions,updated=len(expected_updates),removed=0,unchanged=len(old)-len(expected_updates),unclassified=[dict(id=r[0],title=r[1]) for r in db_unclassified(out)],status='validated')
    return len(changes)

def main():
    p=argparse.ArgumentParser(); p.add_argument('--db',type=Path,default=Path('public.sqlite3')); p.add_argument('--output',type=Path,required=True); p.add_argument('--verify-only',action='store_true'); args=p.parse_args()
    if args.verify_only: verify(args.output); return
    out=args.output; out.mkdir(parents=True,exist_ok=True)
    identity=hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
    result=dict(name=NAME,source=SOURCE,catalogue=CATALOGUE,mode=BUILTIN,existing=0,found=0)
    report=dict(eligible=False,changed=0,adapter_id=identity,sources=[result])
    try:
        with closing(sqlite3.connect(args.db.resolve().as_uri()+'?mode=ro',uri=True)) as db: result['existing']=db.execute('SELECT count(*) FROM standards WHERE source=?',(SOURCE,)).fetchone()[0]
        candidates=extract(result); changed=prepare(args.db,out,candidates,result)
        (out/'approval.json').write_text(json.dumps(dict(source=SOURCE,adapter_id=identity),sort_keys=True)+'\n')
        report.update(eligible=True,changed=changed)
    except Exception as exc:
        result.update(status='blocked; existing retained',error=str(exc))
        for n in ('public.sqlite3','search-index.json.gz','approval.json','catalogue-changes.json'): (out/n).unlink(missing_ok=True)
    (out/'update-report.json').write_text(json.dumps(report,ensure_ascii=False,indent=2))
    print(json.dumps({k:v for k,v in result.items() if k!='candidates'},indent=2))
if __name__=='__main__': main()

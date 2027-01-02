"""Incremental EDQM FreePub metadata importer; never removes legacy records."""
import argparse, datetime as dt, gzip, hashlib, json, re, sqlite3, sys
from contextlib import closing
from difflib import SequenceMatcher
from pathlib import Path
from urllib.parse import urljoin, urlsplit
from urllib.request import Request, urlopen, build_opener, HTTPRedirectHandler
from lxml import html

NAME = "EDQM"
SOURCE = "Guidance_EDQM.csv"
CATALOGUE = "https://freepub.edqm.eu/publications/"
FIELDS = "id,acronym,designation,title,abstract,link,source"
LIMIT = 8_000_000
DETAIL = re.compile(r"^/publications/([A-Za-z0-9_-]+)/detail/?$")

def clean(s):
    return " ".join((s or "").split())

def key(s):
    return re.sub(r"[^\w]+", " ", clean(s).casefold()).strip()

def dump(p, value):
    p.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")

def pubid(link):
    try:
        p = urlsplit(link or "")
        m = DETAIL.fullmatch(p.path)
        if p.scheme == "https" and p.netloc == "freepub.edqm.eu" and m:
            return m.group(1)
    except ValueError:
        pass
    return None

class SameHost(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        p = urlsplit(newurl)
        if p.scheme != "https" or p.netloc != "freepub.edqm.eu":
            raise ValueError("Unexpected catalogue redirect")
        return super().redirect_request(req, fp, code, msg, headers, newurl)

def download(timeout):
    req = Request(CATALOGUE, headers={"User-Agent":"StandardsSelector-EDQM/1.0", "Accept":"text/html"})
    with build_opener(SameHost()).open(req, timeout=timeout) as response:
        if response.status != 200 or response.headers.get_content_type() != "text/html":
            raise ValueError("Expected HTTP 200 HTML catalogue")
        if response.geturl().rstrip("/") != CATALOGUE.rstrip("/"):
            raise ValueError("Unexpected catalogue response URL")
        data = response.read(LIMIT + 1)
    return data

def parse(data):
    if not 0 < len(data) <= LIMIT:
        raise ValueError("Unexpected catalogue size")
    doc = html.fromstring(data, parser=html.HTMLParser(no_network=True))
    if "free publications from edqm" not in clean(doc.xpath("string(//title)")).casefold():
        raise ValueError("Not the EDQM FreePub catalogue")
    # Compare the displayed total to the full set of publication cards.
    counts = set(int(x) for x in re.findall(r"\b(\d+)\s+publications?\s+found\b", clean(doc.text_content()), flags=re.I))
    cards = doc.xpath('//*[contains(concat(" ",normalize-space(@class)," ")," pub-card ")]')
    if len(counts) != 1 or not cards or len(cards) != next(iter(counts)):
        raise ValueError(f"Incomplete catalogue: displayed totals {counts}, cards {len(cards)}")
    rows = {}
    for card in cards:
        titles = card.xpath(".//h3")
        links = card.xpath('.//a[@href]/@href')
        links = {urljoin(CATALOGUE, u) for u in links if pubid(urljoin(CATALOGUE,u))}
        if len(titles) != 1 or len(links) != 1:
            raise ValueError("Publication card has ambiguous title or detail link")
        title = clean(titles[0].text_content())
        link = next(iter(links))
        ident = pubid(link)
        if not title or ident in rows:
            raise ValueError("Empty title or repeated publication identifier")
        rows[ident] = {"id":ident, "title":title, "link":f"{CATALOGUE}{ident}/detail/"}
    return {"freepub": sorted(rows.values(), key=lambda x:x["id"])}

def payload(db):
    stamp=db.execute("SELECT value FROM metadata WHERE key='exported_utc'").fetchone()[0]
    return {'format':1,'exported':stamp,'rows':[list(r) for r in db.execute("SELECT id,acronym,designation,title,'',link,source FROM standards ORDER BY id")]}
def verify(out):
    for n in ('public.sqlite3','search-index.json.gz'):
        if (out/n).stat().st_size>=95_000_000:raise ValueError('File approaching GitHub size limit')
    with closing(sqlite3.connect((out/'public.sqlite3').resolve().as_uri()+'?mode=ro',uri=True)) as db:
        if db.execute('PRAGMA integrity_check').fetchall()!=[('ok',)]:raise ValueError('SQLite integrity failed')
        p=payload(db)
    with gzip.open(out/'search-index.json.gz','rt',encoding='utf-8') as f:
        if json.load(f)!=p:raise ValueError('Fast-load index mismatch')

def prepare(dbpath, out, scopes):
    out.mkdir(parents=True, exist_ok=True)
    if set(scopes) != {"freepub"} or not scopes["freepub"]:
        raise ValueError("Invalid FreePub snapshot")
    if dbpath.resolve() == (out/"public.sqlite3").resolve():
        raise ValueError("Output must not overwrite input database")
    stats = dict(new=0, updated=0, removed=0, unchanged=0, review=0)
    changes = []
    with closing(sqlite3.connect(dbpath.resolve().as_uri()+"?mode=ro",uri=True)) as src, closing(sqlite3.connect(out/"public.sqlite3")) as db:
        if src.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
            raise ValueError("Input integrity failed")
        src.backup(db)
        before = db.execute(f"SELECT {FIELDS} FROM standards ORDER BY id").fetchall()
        rows = {r[0]: r for r in before if r[6] == SOURCE}
        existing = len(rows)
        maxid = max((r[0] for r in before),default=0)
        seen = set()
        for x in scopes["freepub"]:
            ident, title, link = x["id"], x["title"], x["link"]
            if not title or ident in seen or pubid(link) != ident or link != f"{CATALOGUE}{ident}/detail/":
                raise ValueError("Invalid candidate")
            seen.add(ident)
            tk = key(title)
            matches = [r for r in rows.values() if pubid(r[5]) == ident or key(r[3]) == tk]
            if len(matches) == 1:
                prev = matches[0]
                old_id = pubid(prev[5])
                # Same title and legacy numeric FreePub link: safely modernize URL.
                if key(prev[3]) == tk and old_id and (old_id == ident or old_id.isdigit()):
                    if old_id != ident:
                        db.execute("UPDATE standards SET link=? WHERE id=?", (link,prev[0]))
                        rows[prev[0]] = (*prev[:5],link,prev[6])
                        stats["updated"] += 1
                        changes.append({"change":"updated link","id":prev[0],"candidate":x,"old_link":prev[5]})
                    else:
                        stats["unchanged"] += 1
                    continue
                if key(prev[3]) == tk and old_id is None:
                    stats["unchanged"] += 1
                    continue
            if not matches:
                matches = [r for r in rows.values() if SequenceMatcher(None,tk,key(r[3])).ratio() >= 0.82]
            if matches:
                stats["review"] += 1
                changes.append({"change":"review; existing retained","candidate":x,"existing":[{"id":r[0],"title":r[3],"link":r[5]} for r in matches]})
                continue
            maxid += 1
            row = (maxid,NAME,"EDQM Publication",title,"Official EDQM FreePub catalogue listing.",link,SOURCE)
            db.execute(f"INSERT INTO standards({FIELDS}) VALUES(?,?,?,?,?,?,?)",row)
            rows[maxid] = row
            stats["new"] += 1
            changes.append({"change":"new","candidate":x})
        after = db.execute(f"SELECT {FIELDS} FROM standards ORDER BY id").fetchall()
        if [r for r in after if r[6]!=SOURCE] != [r for r in before if r[6]!=SOURCE]:
            raise ValueError("Unrelated rows changed")
        stats["final_count"] = len(rows)
        if len(rows) != existing+stats["new"]:
            raise ValueError("EDQM count mismatch")
        changed = stats["new"]+stats["updated"]
        if changed:
            db.execute("INSERT OR REPLACE INTO metadata(key,value) VALUES('exported_utc',?)",(dt.datetime.now(dt.timezone.utc).isoformat(),))
        db.commit()
        (out/"search-index.json.gz").write_bytes(gzip.compress(json.dumps(payload(db),ensure_ascii=False,separators=(",",":")).encode(),mtime=0))
    verify(out)
    dump(out/"catalogue-changes.json",changes)
    return changed,stats

def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--db",type=Path,default=Path("public.sqlite3"))
    p.add_argument("--output",type=Path,required=True)
    p.add_argument("--freepub-file",type=Path,help="Use a saved HTML catalogue instead of HTTP")
    p.add_argument("--timeout",type=float,default=90)
    p.add_argument("--verify-only",action="store_true")
    a=p.parse_args()
    out=a.output
    if a.verify_only:
        verify(out)
        return
    if a.db.resolve() == (out/"public.sqlite3").resolve():
        p.error("Output must not overwrite input database")
    out.mkdir(parents=True,exist_ok=True)
    adapter=hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
    s={"name":NAME,"source":SOURCE,"catalogue":CATALOGUE,"mode":"local-preview" if a.freepub_file else "online-freepub","existing":0,"found":0}
    report={"eligible":False,"changed":0,"adapter_id":adapter,"sources":[s]}
    try:
        with closing(sqlite3.connect(a.db.resolve().as_uri()+"?mode=ro",uri=True)) as db:
            s["existing"]=db.execute("SELECT count(*) FROM standards WHERE source=?",(SOURCE,)).fetchone()[0]
        if a.freepub_file:
            if a.freepub_file.stat().st_size > LIMIT:
                raise ValueError("Saved catalogue too large")
            data=a.freepub_file.read_bytes()
        else:
            data=download(a.timeout)
        scopes=parse(data)
        s.update(found=len(scopes["freepub"]),sha256=hashlib.sha256(data).hexdigest())
        (out/"freepub.html").write_bytes(data)
        dump(out/"edqm-snapshot.json",scopes)
        changed,stats=prepare(a.db,out,scopes)
        s.update(stats,status="validated")
        report.update(eligible=True,changed=changed)
        dump(out/"approval.json",{"source":SOURCE,"adapter_id":adapter})
    except Exception as e:
        s.update(status="blocked; existing retained",error=str(e))
        for n in ("public.sqlite3","search-index.json.gz","approval.json"):
            (out/n).unlink(missing_ok=True)
    dump(out/"update-report.json",report)
    print(json.dumps(report,ensure_ascii=False,indent=2),flush=True)

if __name__=="__main__":
    main()

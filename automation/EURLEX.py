#!/usr/bin/env python3
"""Incremental, non-destructive CELLAR catalogue importer. Stage only; never publish."""
from __future__ import annotations
import argparse, datetime as dt, gzip, hashlib, json, re, sqlite3, sys
from contextlib import closing
from pathlib import Path
from urllib.parse import quote, urlsplit
import EURLEX_helpers as p

AUTHORITY="EURLEX"
SOURCE="Guidance_EURLEX.csv"
FIELDS="id,acronym,designation,title,abstract,link,source"
PAGE=150
DETAIL_BATCH=35
DATE_RE=re.compile(r"^\d{4}-\d{2}-\d{2}$")
PREFIX=p.PREFIX+"PREFIX owl: <http://www.w3.org/2002/07/owl#>\n"
SECTORS=p.SECTORS
def dump(path,obj): p.dump(path,obj)
def binding(r,k): return p.binding(r,k)
def iso(value):
    if not DATE_RE.fullmatch(value): raise ValueError("Invalid date "+str(value))
    return dt.date.fromisoformat(value).isoformat()
def official_link(celex): return "https://eur-lex.europa.eu/legal-content/EN/TXT/?uri=CELEX:"+quote(celex)
def adapter_id():
    return hashlib.sha256(Path(__file__).read_bytes()+Path(p.__file__).read_bytes()).hexdigest()
def pages_query(seeds,since,narrower,after,until=None):
    return PREFIX+"SELECT DISTINCT ?celex WHERE {\n"+p.base_pattern(seeds,since,narrower)+("\nFILTER(?date < "+p.lit(until)+"^^xsd:date)" if until else "")+("\nFILTER(STR(?celex) > "+p.lit(after)+")" if after else "")+"\n} ORDER BY STR(?celex) LIMIT "+str(PAGE)
def rdf_celex(term,celex):
    """Preserve the exact RDF literal observed during discovery."""
    if not p.CELEX.fullmatch(celex) or term.get("value")!=celex or term.get("type") not in {"literal","typed-literal"}:
        raise ValueError("Unexpected CELEX RDF term")
    value=p.lit(celex)
    lang=term.get("xml:lang") or term.get("lang")
    datatype=term.get("datatype")
    if lang:
        if not re.fullmatch(r"[A-Za-z]{1,8}(?:-[A-Za-z0-9]{1,8})*",lang):raise ValueError("Invalid RDF language tag")
        return value+"@"+lang
    if datatype:
        if not re.fullmatch(r"https?://[A-Za-z0-9._:/#-]+",datatype):raise ValueError("Invalid RDF datatype")
        return value+"^^<"+datatype+">"
    return value

def detail_query(ids,terms=None,lexical=False):
    terms=terms or {}
    values=" ".join(sorted({rdf_celex(t,k) for k in ids for t in terms.get(k,[{"type":"literal","value":k}])}))
    restriction=("VALUES ?wanted { "+p.vals(ids)+" }\n FILTER(STR(?celex)=?wanted)" if lexical else "VALUES ?celex { "+values+" }")
    return PREFIX+"""SELECT DISTINCT ?celex ?work ?title ?date ?pub ?oldpub ?force WHERE {
 """+restriction+"""
 ?work cdm:resource_legal_id_celex ?celex ; cdm:work_date_document ?date .
 FILTER NOT EXISTS { ?work cdm:do_not_index "true"^^xsd:boolean }
 ?expression cdm:expression_belongs_to_work ?work ; cdm:expression_uses_language """+p.ENG+""" ;
 cdm:expression_title ?title .
 OPTIONAL { ?work cdm:official-journal-act_date_publication ?pub }
 OPTIONAL { ?work cdm:resource_legal_published_in_official-journal ?oj .
            ?oj cdm:publication_general_date_publication ?oldpub }
 OPTIONAL { ?work cdm:resource_legal_in-force ?force }
} ORDER BY ?celex ?title ?work"""
def related_query(works):
    return PREFIX+"""SELECT DISTINCT ?work ?predicate ?related ?related_celex ?related_title ?same WHERE {
 VALUES ?work { """+p.uris(works)+""" }
 { ?work ?predicate ?related . } UNION { ?related ?predicate ?work . }
 FILTER(isIRI(?related) && STRSTARTS(STR(?predicate),"http://publications.europa.eu/ontology/cdm#")
    && REGEX(STR(?predicate),"summar|consolidat","i"))
 OPTIONAL { ?related cdm:resource_legal_id_celex ?related_celex }
 OPTIONAL { ?expr cdm:expression_belongs_to_work ?related ;
             cdm:expression_uses_language """+p.ENG+""" ; cdm:expression_title ?related_title }
 OPTIONAL { ?related owl:sameAs ?same . FILTER(STRSTARTS(STR(?same),"https://eur-lex.europa.eu/") || STRSTARTS(STR(?same),"http://eur-lex.europa.eu/")) }
} ORDER BY ?work ?predicate ?related ?related_celex ?related_title ?same
LIMIT 1000"""
def validate_record(r):
    if not p.CELEX.fullmatch(r["celex"]): raise ValueError("Invalid CELEX")
    if not p.ACT_IRI.fullmatch(r["work"]): raise ValueError("Unexpected work URI")
    if not r["title"] or not r["sectors"] or not set(r["sectors"])<=set(SECTORS): raise ValueError("Invalid act metadata")
    iso(r["document_date"])
    if r["publication_date"]:
        iso(r["publication_date"])
        if r["publication_date"]>dt.date.today().isoformat(): raise ValueError("Future publication date")
    if r["link"]!=official_link(r["celex"]): raise ValueError("Unexpected act URL")
    if r["type"]!=p.classify(r["celex"],r["title"]): raise ValueError("Unexpected act type")
    if r["in_force"] not in {"true","false","unknown"}: raise ValueError("Unexpected legal status")
    for field in ("consolidated","summaries"):
        if not isinstance(r[field],list): raise ValueError("Invalid related metadata")
    for a in r["consolidated"]:
        if not p.CONSOLIDATED.fullmatch(a["celex"]) or a["celex"].split("-")[0][1:]!=r["celex"][1:] or a["link"]!=official_link(a["celex"]):
            raise ValueError("Unverified consolidation identity")
        if not a["title"]:raise ValueError("Missing consolidation title")
        iso(a["version_date"])
        if a["version_date"]!=dt.datetime.strptime(a["celex"].split("-")[-1],"%Y%m%d").date().isoformat():raise ValueError("Consolidation date mismatch")
    for a in r["summaries"]:
        u=urlsplit(a["link"])
        if u.scheme!="https" or u.netloc!="eur-lex.europa.eu" or not ("/summary/" in u.path.lower() or "LEGISSUM:" in a["link"].upper()):
            raise ValueError("Unverified summary URL")
def discover(client,since,narrower,max_pages,report,until=None,rdf_terms=None):
    probe=client.query("connectivity-check",'SELECT ("1" AS ?probe) WHERE {}')
    if len(probe)!=1 or binding(probe[0],"probe")!="1":raise ValueError("Connectivity check failed")
    ids={}
    for sector,terms in SECTORS.items():
        diag={"matched":{},"unresolved":[],"pages":0,"found":0};report["sectors"][sector]=diag
        seeds=client.query(sector+"-seeds",p.concepts_query(terms))
        if len(seeds)>=500:raise ValueError("Seed result cap reached")
        by={}
        for item in seeds:
            label=binding(item,"label").lower();uri=binding(item,"concept")
            if label in terms and p.IRI.fullmatch(uri):by.setdefault(label,set()).add(uri)
        diag["matched"]={k:sorted(v) for k,v in by.items()};diag["unresolved"]=[k for k in terms if k not in by]
        selected=set().union(*by.values()) if by else set()
        if not selected:
            raise ValueError("No resolved EuroVoc concepts for "+sector)
        after=""
        for n in range(max_pages):
            page=client.query(f"{sector}-page-{n+1}",pages_query(selected,since,narrower,after,until))
            keys=[binding(x,"celex") for x in page]
            if len(keys)>PAGE or keys!=sorted(set(keys)) or any(not p.CELEX.fullmatch(k) or k<=after for k in keys):
                raise ValueError("Invalid or repeated pagination for "+sector)
            diag["pages"]+=1;diag["found"]+=len(keys)
            for item,k in zip(page,keys):
                ids.setdefault(k,set()).add(sector)
                if rdf_terms is not None:
                    term=item.get("celex",{})
                    rdf_celex(term,k)
                    if term not in rdf_terms.setdefault(k,[]):rdf_terms[k].append(term)
            if len(keys)<PAGE:break
            after=keys[-1]
        else:raise ValueError("Pagination cap reached for "+sector+"; narrow date range or raise cap")
    if not ids:raise ValueError("No acts returned; refuse empty publication")
    return ids
def records(client,ids,report,terms=None):
    out={};conflicts=[];keys=sorted(ids)
    missing=[];invalid=[];retry_log=[];batch_errors=[]
    report["details"]={"requested":len(keys),"received":0,"validated":0,"missing":[],"invalid":[],"retries":[],"batch_errors":[]}
    details=report["details"]
    # Batches are normally complete. Retry only missing keys, once as a
    # batch with original RDF terms, then individually using lexical matching.
    def retrieve(name,batch,lexical=False):
        try:
            raw=client.query(name,detail_query(batch,terms,lexical))
        except p.AccessRefused:raise
        except Exception as e:
            batch_errors.append({"query":name,"requested":batch,"error":str(e)})
            return {}
        by={}
        for item in raw:
            k=binding(item,"celex")
            if k not in batch:raise ValueError("Unexpected detail CELEX "+k)
            by.setdefault(k,[]).append(item)
        return by
    for i in range(0,len(keys),DETAIL_BATCH):
        batch=keys[i:i+DETAIL_BATCH]
        n=i//DETAIL_BATCH+1
        by=retrieve(f"details-{n}",batch)
        absent=sorted(set(batch)-set(by))
        if absent:
            retry_log.append({"batch":n,"missing_initially":absent})
            by.update(retrieve(f"details-{n}-retry",absent))
            absent=sorted(set(batch)-set(by))
            # Avoid an unbounded retry loop or hammering an unavailable endpoint.
            remaining_budget=max(0,100-sum(x.get("individual_attempts",0) for x in retry_log))
            attempts=absent[:remaining_budget]
            retry_log[-1]["individual_attempts"]=len(attempts)
            for j,k in enumerate(attempts,1):
                by.update(retrieve(f"details-{n}-individual-{j}",[k],True))
            missing.extend(sorted(set(batch)-set(by)))
        details["received"]+=len(by)
        for k,items in by.items():
            try:
                titles={p.binding(x,"title").strip() for x in items};titles={" ".join(x.split()) for x in titles if x}
                dates={iso(binding(x,"date")[:10]) for x in items}
                works={binding(x,"work") for x in items}
                if len(titles)!=1 or len(dates)!=1 or len(works)!=1:
                    conflicts.append({"celex":k,"titles":sorted(titles),"dates":sorted(dates),"works":sorted(works)})
                    continue
                title=next(iter(titles));docdate=next(iter(dates))
                pubs=set()
                for item in items:
                    for fld in ("pub","oldpub"):
                        v=binding(item,fld)
                        if v and DATE_RE.fullmatch(v[:10]):
                            try:pubs.add(iso(v[:10]))
                            except ValueError:pass
                # Conflicting OJ dates do not become a fabricated news date.
                pub=next(iter(pubs)) if len(pubs)==1 else ""
                if pub and (pub<docdate or pub>dt.date.today().isoformat()):pub=""
                if len(pubs)>1:report["date_conflicts"].append({"celex":k,"dates":sorted(pubs)})
                force={ {"1":"true","true":"true","0":"false","false":"false"}.get(binding(x,"force").lower(),"unknown") for x in items }-{"unknown"}
                r={"celex":k,"title":title,"document_date":docdate,"publication_date":pub,"type":p.classify(k,title),
                   "in_force":next(iter(force)) if len(force)==1 else "unknown","work":next(iter(works)),
                   "link":official_link(k),"sectors":sorted(ids[k]),"consolidated":[],"summaries":[]}
                validate_record(r);out[k]=r
            except (ValueError,KeyError,TypeError) as e:
                invalid.append({"celex":k,"error":str(e)})
        details.update(validated=len(out),missing=missing.copy(),invalid=invalid.copy(),retries=retry_log.copy(),batch_errors=batch_errors.copy())
        report["identity_conflicts"]=conflicts.copy()
    return out
def enrich(client,rows,report):
    bywork={r["work"]:r for r in rows.values()}
    if len(bywork)!=len(rows):raise ValueError("Multiple original CELEX IDs for same work")
    works=sorted(bywork);review=[]
    for i in range(0,len(works),20):
        batch=works[i:i+20]
        try:raw=client.query(f"related-{i//20+1}",related_query(batch))
        except p.AccessRefused:raise
        except Exception as e:
            report["relation_errors"].append(str(e));continue
        if len(raw)>=1000:
            report["relation_errors"].append("Relationship query reached cap; batch not imported");continue
        for x in raw:
            original=bywork.get(binding(x,"work"))
            if not original:raise ValueError("Unexpected relationship work")
            c=binding(x,"related_celex");title=" ".join(binding(x,"related_title").split())
            pred=binding(x,"predicate");same=binding(x,"same").replace("http://eur-lex.europa.eu/","https://eur-lex.europa.eu/",1)
            if "consolidat" in pred.lower() and p.CONSOLIDATED.fullmatch(c) and c.split("-")[0][1:]==original["celex"][1:] and title:
                item={"celex":c,"title":title,"version_date":dt.datetime.strptime(c.split("-")[-1],"%Y%m%d").date().isoformat(),"link":official_link(c)}
                if item not in original["consolidated"]:original["consolidated"].append(item)
            elif "summar" in pred.lower() and same.startswith("https://eur-lex.europa.eu/") and ("/summary/" in same.lower() or "LEGISSUM:" in same.upper()) and title:
                item={"title":title,"link":same}
                if item not in original["summaries"]:original["summaries"].append(item)
            else:review.append({"original":original["celex"],"predicate":pred,"related_celex":c,"related":binding(x,"related"),"same":same})
    for r in rows.values():
        if len({x["celex"] for x in r["consolidated"]}) != len(r["consolidated"]):raise ValueError("Conflicting consolidated title metadata")
        r["consolidated"].sort(key=lambda x:x["celex"]);r["summaries"].sort(key=lambda x:x["link"]);validate_record(r)
    report["relationship_review_count"]=len(review)
    return review

def payload(db):
    stamp=db.execute("SELECT value FROM metadata WHERE key='exported_utc'").fetchone()[0]
    return {"format":1,"exported":stamp,"rows":[list(r) for r in db.execute("SELECT id,acronym,designation,title,'',link,source FROM standards ORDER BY id")]}
def verify(out):
    for n in ("public.sqlite3","search-index.json.gz"):
        if not 0<(out/n).stat().st_size<95_000_000:raise ValueError("Unexpected output size")
    with closing(sqlite3.connect((out/"public.sqlite3").resolve().as_uri()+"?mode=ro",uri=True)) as db:
        if db.execute("PRAGMA integrity_check").fetchall()!=[("ok",)]:raise ValueError("SQLite integrity check failed")
        v=payload(db)
        if db.execute("SELECT count(*) FROM eurlex_metadata m LEFT JOIN standards s ON s.id=m.standard_id WHERE s.id IS NULL OR s.source!=? OR s.acronym!=?",(SOURCE,AUTHORITY)).fetchone()[0]:
            raise ValueError("EUR-Lex metadata orphan")
    with gzip.open(out/"search-index.json.gz","rt",encoding="utf-8") as f:
        if json.load(f)!=v:raise ValueError("Index mismatch")
def prepare(dbpath,out,rows):
    if not rows:raise ValueError("No acts")
    out.mkdir(parents=True,exist_ok=True)
    if dbpath.resolve()==(out/"public.sqlite3").resolve():raise ValueError("Must stage outside source database")
    stats={"new":0,"updated":0,"unchanged":0,"removed":0,"review":0,"metadata_changed":0}
    changes=[]; changed_ids=set()
    with closing(sqlite3.connect(dbpath.resolve().as_uri()+"?mode=ro",uri=True)) as src, closing(sqlite3.connect(out/"public.sqlite3")) as db:
        if src.execute("PRAGMA integrity_check").fetchall()!=[("ok",)]:raise ValueError("Input integrity")
        src.backup(db)
        before=db.execute(f"SELECT {FIELDS} FROM standards ORDER BY id").fetchall()
        existing={r[2]:r for r in before if r[6]==SOURCE}
        if len(existing)!=sum(r[6]==SOURCE for r in before):raise ValueError("Duplicate existing EUR-Lex designation")
        if any(r[1]==AUTHORITY and r[6]!=SOURCE for r in before):raise ValueError("Conflicting EURLEX source ownership")
        db.execute("""CREATE TABLE IF NOT EXISTS eurlex_metadata(
          standard_id INTEGER PRIMARY KEY, celex TEXT NOT NULL UNIQUE,
          original_celex TEXT NOT NULL, document_date TEXT NOT NULL,
          publication_date TEXT NOT NULL, version_date TEXT NOT NULL,
          document_type TEXT NOT NULL, in_force TEXT NOT NULL, sectors TEXT NOT NULL,
          related_json TEXT NOT NULL, work TEXT NOT NULL)""")
        maxid=max((r[0] for r in before),default=0);seen=set()
        for original in sorted(rows,key=lambda r:r["celex"]):
            validate_record(original);k=original["celex"]
            if k in seen:raise ValueError("Duplicate CELEX")
            seen.add(k)
            acts=[(k,original["title"],original["link"],original["type"],original["document_date"],original["publication_date"],"",original["in_force"],original["work"],original["consolidated"],original["summaries"])]
            for c in original["consolidated"]:
                acts.append((c["celex"],c["title"],c["link"],"Consolidated text","","",c["version_date"],"unknown","",[],[]))
            for celex,title,link,typ,doc,pub,version,force,work,cons,summ in acts:
                designation="CELEX "+celex
                prev=existing.get(designation)
                rid=prev[0] if prev else maxid+1
                if not prev:maxid=rid
                oldmeta=db.execute("SELECT celex,original_celex,document_date,publication_date,version_date,document_type,in_force,sectors,related_json,work FROM eurlex_metadata WHERE standard_id=?",(rid,)).fetchone()
                if oldmeta:
                    if oldmeta[0]!=celex or oldmeta[1]!=k:raise ValueError("Metadata identity mismatch")
                    # Do not erase verified dates/relations on a partial optional response.
                    pub=pub or oldmeta[3]
                    oldrelated=json.loads(oldmeta[8])
                    cons=sorted({x["celex"]:x for x in oldrelated.get("consolidated",[])+cons}.values(),key=lambda x:x["celex"])
                    summ=sorted({x["link"]:x for x in oldrelated.get("summaries",[])+summ}.values(),key=lambda x:x["link"])
                sectors=json.dumps(sorted(original["sectors"]),ensure_ascii=False)
                rel=json.dumps({"consolidated":cons,"summaries":summ},ensure_ascii=False,sort_keys=True)
                note=f"{typ} | CELEX: {celex} | "
                if doc:note+=f"Document date: {doc} | "
                if pub:note+=f"Official Journal publication date: {pub} | "
                if version:note+=f"Consolidated version date: {version} | Original act: {k} | "
                note+=f"Legal status: {force} | Sectors: "+", ".join(original["sectors"])
                if cons:note+=" | Consolidated versions: "+", ".join(x["celex"] for x in cons)
                if summ:note+=" | Official summaries: "+"; ".join(x["link"] for x in summ)
                row=(rid,AUTHORITY,designation,title,note,link,SOURCE)
                if not prev:
                    db.execute(f"INSERT INTO standards({FIELDS}) VALUES(?,?,?,?,?,?,?)",row);stats["new"]+=1;changed_ids.add(rid);changes.append({"change":"new","celex":celex})
                elif prev!=row:
                    db.execute("UPDATE standards SET acronym=?,designation=?,title=?,abstract=?,link=?,source=? WHERE id=?",(*row[1:],rid));stats["updated"]+=1;changed_ids.add(rid);changes.append({"change":"updated","celex":celex})
                else:stats["unchanged"]+=1
                meta=(celex,k,doc,pub,version,typ,force,sectors,rel,work)
                if oldmeta!=meta:
                    db.execute("INSERT OR REPLACE INTO eurlex_metadata VALUES(?,?,?,?,?,?,?,?,?,?,?)",(rid,*meta));stats["metadata_changed"]+=1;changed_ids.add(rid)
                existing[designation]=row
        after=db.execute(f"SELECT {FIELDS} FROM standards ORDER BY id").fetchall()
        if [r for r in before if r[6]!=SOURCE]!=[r for r in after if r[6]!=SOURCE]:raise ValueError("Unrelated rows changed")
        if len(after)!=len(before)+stats["new"]:raise ValueError("Record count mismatch")
        stats["final_count"]=len(existing)
        changed=len(changed_ids)
        if changed:db.execute("INSERT OR REPLACE INTO metadata(key,value) VALUES('exported_utc',?)",(dt.datetime.now(dt.timezone.utc).isoformat(),))
        db.commit()
        (out/"search-index.json.gz").write_bytes(gzip.compress(json.dumps(payload(db),ensure_ascii=False,separators=(",",":")).encode(),mtime=0))
    verify(out);dump(out/"catalogue-changes.json",changes);return changed,stats

def main():
    a=argparse.ArgumentParser(description=__doc__)
    a.add_argument("--db",type=Path,default=Path("public.sqlite3"));a.add_argument("--output",type=Path,required=True)
    a.add_argument("--since",default="2020-01-01");a.add_argument("--until",help="Exclusive end of document-date window");a.add_argument("--timeout",type=int,default=90)
    a.add_argument("--max-pages",type=int,default=50);a.add_argument("--narrower",action="store_true");a.add_argument("--allow-partial",action="store_true",help="Stage only validated acts; missing and ambiguous acts are excluded and reported. Never delete.")
    a.add_argument("--verify-only",action="store_true")
    args=a.parse_args()
    if args.verify_only:verify(args.output);return 0
    if args.output.resolve()==args.db.resolve().parent: a.error("Output must be a separate directory")
    if args.output.exists():a.error("Use a new output directory")
    iso(args.since)
    if args.until and iso(args.until)<=args.since:a.error("--until must be after --since")
    if not 10<=args.timeout<=120 or not 1<=args.max_pages<=200:a.error("Invalid timeout or page cap")
    for sub in ("queries","responses"):(args.output/sub).mkdir(parents=True,exist_ok=True)
    report={"eligible":False,"changed":0,"authority":AUTHORITY,"source":SOURCE,"adapter_id":adapter_id(),"since":args.since,"until":args.until,"narrower":args.narrower,"sectors":{},"date_conflicts":[],"identity_conflicts":[],"relation_errors":[],"coverage":"Exact EuroVoc preferred-label matches; narrower concepts optional; incremental, no deletion."}
    try:
        with closing(sqlite3.connect(args.db.resolve().as_uri()+"?mode=ro",uri=True)) as db:
            report["existing"]=db.execute("SELECT count(*) FROM standards WHERE source=?",(SOURCE,)).fetchone()[0]
        client=p.Cellar(args.timeout,args.output)
        terms={}
        ids=discover(client,args.since,args.narrower,args.max_pages,report,args.until,terms)
        report["distinct_discovered"]=len(ids)
        rows=records(client,ids,report,terms)
        report["partial"]=len(rows)!=len(ids)
        report["allow_partial"]=args.allow_partial
        # Save validated originals and exclusions even when publication is blocked.
        dump(args.output/"detail-diagnostics.json",report["details"])
        dump(args.output/"original-records.json",list(rows.values()))
        if not rows:raise ValueError("No valid acts after detail retrieval")
        if report["partial"] and not args.allow_partial:
            raise ValueError(f"Incomplete act details: {len(rows)} of {len(ids)} validated. Inspect detail-diagnostics.json and identity_conflicts; explicit partial preview required.")
        review=enrich(client,rows,report)
        dump(args.output/"relationship-review.json",review)
        values=list(rows.values());dump(args.output/"records.json",values)
        dump(args.output/"overlap-review.json",p.audit_db(args.db,values))
        report.update(found=len(values),with_publication_date=sum(bool(x["publication_date"]) for x in values),linked_consolidated=sum(len(x["consolidated"]) for x in values),linked_summaries=sum(len(x["summaries"]) for x in values))
        changed,stats=prepare(args.db,args.output,values);report.update(stats,changed=changed,eligible=True)
        dump(args.output/"approval.json",{"source":SOURCE,"adapter_id":adapter_id(),"narrower":args.narrower})
    except Exception as e:
        report["error"]=str(e)
        for n in ("public.sqlite3","search-index.json.gz","approval.json"):(args.output/n).unlink(missing_ok=True)
    dump(args.output/"update-report.json",report);print(json.dumps(report,ensure_ascii=False,indent=2),flush=True)
    return 0 if report["eligible"] else 1

if __name__=="__main__":sys.exit(main())

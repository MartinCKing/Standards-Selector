#!/usr/bin/env python3
"""Read-only, bounded EU CELLAR metadata discovery. Never stages or publishes SQLite."""
from __future__ import annotations
import argparse, datetime as dt, json, re, sqlite3, time
from pathlib import Path
from urllib.parse import urlencode, urlsplit, parse_qs, unquote, quote
from urllib.request import Request, urlopen
from urllib.error import HTTPError, URLError

ENDPOINT = "https://publications.europa.eu/webapi/rdf/sparql"
PREFIX = """PREFIX cdm: <http://publications.europa.eu/ontology/cdm#>
PREFIX skos: <http://www.w3.org/2004/02/skos/core#>
PREFIX xsd: <http://www.w3.org/2001/XMLSchema#>
"""
SECTORS = {
    "public-health": ["public health", "health policy", "health care", "health protection", "disease prevention", "communicable disease", "patient safety", "health service"],
    "medical-devices": ["medical device", "medical devices", "medical equipment", "medical and surgical equipment", "medical instrument", "in vitro diagnostic medical device", "medical diagnosis", "clinical investigation"],
    "pharmaceuticals": ["medicinal product", "medicinal products", "pharmaceutical product", "pharmaceutical preparations", "pharmaceutical industry", "clinical trial", "pharmacovigilance", "good manufacturing practice", "marketing authorisation"],
    "consumer-protection": ["consumer protection", "consumer rights", "consumer safety", "consumer information", "product liability"],
    "internal-market": ["internal market", "single market", "free movement of goods", "technical standard", "standardisation", "conformity assessment", "market surveillance"],
    "data-protection": ["data protection", "personal data", "protection of privacy", "privacy", "personal data protection", "data processing", "health data"],
    "artificial-intelligence": ["artificial intelligence", "machine learning", "automated decision-making", "algorithm", "robotics"],
    "environmental-legislation": ["environmental protection", "environmental policy", "waste management", "packaging", "ecodesign", "circular economy", "environmental impact", "pollution control"],
    "chemicals-product-safety": ["chemical product", "chemical products", "chemical industry", "hazardous substance", "dangerous substance", "biocide", "product safety", "chemical safety"],
    "food-safety": ["food safety", "food legislation", "food hygiene", "food additive", "food contaminant", "food labelling", "food control", "food product"],
}
CELEX = re.compile(r"^3\d{4}[RLDH]\d{4,6}$")
CONSOLIDATED = re.compile(r"^0\d{4}[RLDH]\d{4,6}-\d{8}$")
ENG = "<http://publications.europa.eu/resource/authority/language/ENG>"
IRI = re.compile(r"^https?://eurovoc\.europa\.eu/[0-9]+$")
ACT_IRI = re.compile(r"^https?://publications\.europa\.eu/resource/cellar/[A-Za-z0-9.-]+$")
class AccessRefused(Exception): pass

def lit(s): return json.dumps(str(s), ensure_ascii=False)
def vals(items): return " ".join(lit(x) for x in sorted(set(items)))
def uris(items): return " ".join("<"+x+">" for x in sorted(set(items)))

def binding(row, key): return row.get(key,{}).get("value","")
def dump(p,data): p.write_text(json.dumps(data,ensure_ascii=False,indent=2)+"\n",encoding="utf-8")

class Cellar:
    def __init__(self,timeout,out):
        self.timeout=timeout;self.out=out;self.last=0
    def query(self,name,query):
        (self.out/"queries"/(name+".rq")).write_text(query,encoding="utf-8")
        params=urlencode({"query":query,"format":"application/sparql-results+json"})
        headers={"Accept":"application/sparql-results+json","User-Agent":"Standards-Selector EU metadata preview (+https://github.com/MartinCKing/Standards-Selector)"}
        # Use the same GET query format verified against the live public endpoint.
        if len(params)<=7000:
            request=Request(ENDPOINT+"?"+params,headers=headers)
        else:
            request=Request(ENDPOINT,data=params.encode(),headers={**headers,"Content-Type":"application/x-www-form-urlencoded"})
        print(f"Query: {name} ({request.get_method()})",flush=True)
        for attempt in range(2):
            time.sleep(max(0,2-(time.monotonic()-self.last)));self.last=time.monotonic()
            try:
                with urlopen(request,timeout=self.timeout) as response:
                    if urlsplit(response.geturl()).hostname != "publications.europa.eu":
                        raise AccessRefused("Unexpected endpoint redirect")
                    raw=response.read(10_000_001)
                    if len(raw)>10_000_000:raise ValueError("Response exceeded 10 MB")
                obj=json.loads(raw)
                rows=obj["results"]["bindings"]
                if not isinstance(rows,list):raise ValueError("Malformed result bindings")
                dump(self.out/"responses"/(name+".json"),obj)
                return rows
            except HTTPError as e:
                if e.code in (401,403,412):
                    raise AccessRefused(f"Endpoint refused access: HTTP {e.code}") from e
                if e.code not in (429,500,502,503,504) or attempt:raise
                retry=e.headers.get("Retry-After","") if e.headers else ""
                if retry.isdigit() and int(retry)>60:raise
                time.sleep(max(5,int(retry) if retry.isdigit() else 0))
            except (URLError,TimeoutError):
                if attempt:raise
                time.sleep(5)

def concepts_query(terms):
    labels=" ".join(lit(x)+"@en" for x in sorted(set(terms)))
    return PREFIX+"""
SELECT DISTINCT ?concept ?label WHERE {
 VALUES ?label { """+labels+""" }
 ?concept skos:prefLabel ?label .
 FILTER(STRSTARTS(STR(?concept),"http://eurovoc.europa.eu/") ||
        STRSTARTS(STR(?concept),"https://eurovoc.europa.eu/"))
} LIMIT 500
"""

def base_pattern(seeds,since,desc):
    values="VALUES ?seed { "+uris(seeds)+" }\n?subject skos:broader* ?seed ." if desc else "VALUES ?subject { "+uris(seeds)+" }"
    return """
 """+values+"""
 ?work cdm:work_is_about_concept_eurovoc ?subject ;
       cdm:resource_legal_id_celex ?celex ;
       cdm:work_date_document ?date .
 FILTER(REGEX(STR(?celex),"^3[0-9]{4}[RLDH][0-9]{4,6}$"))
 FILTER(?date >= """+lit(since)+"""^^xsd:date)
 FILTER NOT EXISTS { ?work cdm:do_not_index "true"^^xsd:boolean }
 ?expression cdm:expression_belongs_to_work ?work ;
             cdm:expression_uses_language """+ENG+""" ;
             cdm:expression_title ?title .
"""

def count_query(seeds,since,desc):
    return PREFIX+"SELECT (COUNT(DISTINCT ?celex) AS ?count) WHERE {"+base_pattern(seeds,since,desc)+"\n}"
def sample_query(seeds,since,desc,limit):
    return PREFIX+"""SELECT DISTINCT ?celex ?work ?title ?date ?type ?force WHERE {"""+base_pattern(seeds,since,desc)+"""
 OPTIONAL { ?work cdm:work_has_resource-type ?type }
 OPTIONAL { ?work cdm:resource_legal_in-force ?force }
} ORDER BY DESC(?date) ?celex ?title ?work ?type ?force
LIMIT """+str(limit)

def link_probe_query(works):
    return PREFIX+"""SELECT DISTINCT ?work ?direction ?predicate ?related ?related_celex ?related_title WHERE {
 VALUES ?work { """+uris(works)+""" }
 { ?work ?predicate ?related . BIND("outgoing" AS ?direction) }
 UNION
 { ?related ?predicate ?work . BIND("incoming" AS ?direction) }
 FILTER(isIRI(?related) && REGEX(STR(?predicate),"summar|consolidat","i"))
 OPTIONAL { ?related cdm:resource_legal_id_celex ?related_celex }
 OPTIONAL {
   ?expression cdm:expression_belongs_to_work ?related ;
      cdm:expression_uses_language """+ENG+""" ; cdm:expression_title ?related_title .
 }
} ORDER BY ?work ?predicate ?related
LIMIT 200
"""

def classify(celex,title):
    if not CELEX.fullmatch(celex):raise ValueError("Outside configured CELEX scope")
    if celex[5]=="R":
        if re.search(r"\bdelegated regulation\b",title,re.I):return "Delegated regulation"
        if re.search(r"\bimplementing regulation\b",title,re.I):return "Implementing regulation"
    return {"R":"Regulation","L":"Directive","D":"Decision","H":"Recommendation"}[celex[5]]

def record(row,sector):
    celex=binding(row,"celex");title=" ".join(binding(row,"title").split())
    date=binding(row,"date")
    if not title or not date:raise ValueError("Missing required title or date")
    dt.date.fromisoformat(date[:10])
    return {"celex":celex,"title":title,"document_date":date[:10],"type":classify(celex,title),
            "resource_type":binding(row,"type"),"in_force":{"1":"true","0":"false","true":"true","false":"false"}.get(binding(row,"force").lower(),"unknown"),
            "work":binding(row,"work"),"link":"https://eur-lex.europa.eu/legal-content/EN/TXT/?uri=CELEX:"+quote(celex),
            "sectors":[sector]}

def audit_db(dbpath,rows):
    """Read only. Link matches are candidates, not equivalent rows (e.g. harmonised standards)."""
    if dbpath is None:return {"available":False}
    celex_hits={};eli_hits={}
    with sqlite3.connect(dbpath.resolve().as_uri()+"?mode=ro",uri=True) as db:
        for rid,source,title,designation,link in db.execute("SELECT id,source,title,designation,link FROM standards"):
            if not link:continue
            try:p=urlsplit(link)
            except ValueError:continue
            if p.hostname not in ("eur-lex.europa.eu","data.europa.eu"):continue
            hit={"id":rid,"source":source,"title":title,"designation":designation}
            m=re.search(r"CELEX:("+CELEX.pattern[1:-1]+r")(?![A-Za-z0-9(-])",unquote(link),re.I)
            if m:celex_hits.setdefault(m[1].upper(),[]).append(hit)
            # ELI link is a reference, not proof the existing record describes the act.
            m=re.search(r"/eli/(reg(?:_del|_impl)?|dir(?:_del|_impl)?|dec(?:_del|_impl)?|reco)/([0-9]{4})/([0-9]+)(?:/|$)",p.path)
            if m:
                code={"reg":"R","dir":"L","dec":"D","reco":"H"}[m[1].split("_")[0]]
                key="3"+m[2]+code+m[3].zfill(4)
                eli_hits.setdefault(key,[]).append(hit)
    return {"available":True,"existing_celex_link_keys":len(celex_hits),"existing_eli_link_keys":len(eli_hits),
            "sample_overlaps":[{"celex":r["celex"],"celex_links":celex_hits.get(r["celex"],[]),
                "eli_link_candidates":eli_hits.get(r["celex"],[])} for r in rows if r["celex"] in celex_hits or r["celex"] in eli_hits]}

def run(a,client):
    report={"mode":"read-only preview","probe_version":2,"endpoint":ENDPOINT,"since":a.since,"sample_rows_per_sector":a.sample,
            "include_narrower_concepts":a.narrower,"counts_requested":a.count,"sectors":{},"errors":[]}
    rows={}; conflicts=[]
    try:
        report["preflight"]={"ok":False}
        probe=client.query("connectivity-check",'SELECT ("1" AS ?probe) WHERE {}')
        if len(probe)!=1 or binding(probe[0],"probe")!="1":
            raise ValueError("Unexpected connectivity check response")
        report["preflight"]={"ok":True}
        for sector,terms in SECTORS.items():
            item={"matched_terms":{},"unresolved_terms":list(terms),"seed_count":0,
                  "count":None,"sample_celex_count":0,"errors":[]}
            report["sectors"][sector]=item
            by_term={}
            try:
                matched=client.query(sector+"-seeds",concepts_query(terms))
                for r in matched:
                    term=binding(r,"label").lower();concept=binding(r,"concept")
                    if term in terms and IRI.fullmatch(concept):by_term.setdefault(term,set()).add(concept)
                if len(matched)>=500:item["errors"].append("Seed discovery reached result cap; review before reusing")
            except AccessRefused:raise
            except Exception as e:
                item["errors"].append("Seed discovery: "+str(e));continue
            seeds=set().union(*(by_term.get(t,set()) for t in terms))
            item.update(matched_terms={t:sorted(by_term[t]) for t in terms if t in by_term},
                        unresolved_terms=[t for t in terms if t not in by_term],seed_count=len(seeds))
            if not seeds:
                item["errors"].append("No matching EuroVoc terms; do not interpret as zero documents");continue
            if a.count:
                try:
                    counts=client.query(sector+"-count",count_query(seeds,a.since,a.narrower))
                    if len(counts)!=1:raise ValueError("Unexpected count result")
                    item["count"]=int(binding(counts[0],"count"))
                    if item["count"]<0:raise ValueError("Negative count")
                except AccessRefused:raise
                except Exception as e:item["errors"].append("Count: "+str(e))
            try:
                sample=client.query(sector+"-sample",sample_query(seeds,a.since,a.narrower,a.sample))
                ids=set()
                for raw in sample:
                    r=record(raw,sector);key=r["celex"];ids.add(key)
                    if key not in rows:rows[key]=r
                    else:
                        old=rows[key];old["sectors"]=sorted(set(old["sectors"]+r["sectors"]))
                        if (old["title"],old["document_date"],old["work"])!=(r["title"],r["document_date"],r["work"]):
                            conflicts.append({"celex":key,"first":old.copy(),"other":r})
                item["sample_celex_count"]=len(ids)
                item["sample_row_cap_reached"]=len(sample)>=a.sample
                if item["count"] is not None and len(ids)>item["count"]:item["errors"].append("Sample exceeds reported count; investigate")
            except AccessRefused:raise
            except Exception as e:item["errors"].append("Sample: "+str(e))
        # Discover relationship predicates on selected real sampled works, not guessed ontology links.
        works=sorted({r["work"] for r in rows.values() if ACT_IRI.fullmatch(r["work"])})[:10]
        if works:
            try:
                links=client.query("consolidation-summary-links",link_probe_query(works))
                report["relationship_probe"]={"sampled_works":len(works),"rows":len(links),
                    "predicates":sorted({binding(x,"predicate") for x in links}),
                    "linked_consolidated_celex":sorted({binding(x,"related_celex") for x in links if CONSOLIDATED.fullmatch(binding(x,"related_celex"))}),
                    "note":"Exploratory links only; no coverage claim for summaries or consolidated texts."}
            except AccessRefused:raise
            except Exception as e:report["relationship_probe"]={"error":str(e)}
    except Exception as e:report["errors"].append(str(e))
    result=sorted(rows.values(),key=lambda r:r["celex"])
    dump(a.output/"sample-records.json",result)
    dump(a.output/"identity-conflicts.json",conflicts)
    try:dump(a.output/"overlap-review.json",audit_db(a.db,result))
    except Exception as e:report["errors"].append("Database overlap audit: "+str(e))
    report["distinct_sampled_acts"]=len(result)
    report["identity_conflicts"]=len(conflicts)
    report["complete_trial"]= (len(report["sectors"])==len(SECTORS) and not report["errors"]
       and all(not s["errors"] for s in report["sectors"].values()) and bool(result))
    report["limitations"]=["Counts cover original acts with matching exact EuroVoc preferred labels, English titles and document dates on or after --since.",
      "Sector counts overlap and must not be added as a unique total.", "Unresolved labels, broader/narrower concept coverage and specialist terminology require review.",
      "Consolidated and summary relations are exploratory; production integration is not implemented.",
      "No data is written to the source database."]
    dump(a.output/"preview-report.json",report);print(json.dumps(report,ensure_ascii=False,indent=2))
    return 0 if report["complete_trial"] else 1

def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--output",required=True,type=Path);p.add_argument("--db",type=Path)
    p.add_argument("--since",default="2020-01-01");p.add_argument("--sample",type=int,default=25)
    p.add_argument("--timeout",type=int,default=60);p.add_argument("--count",action="store_true")
    p.add_argument("--narrower",action="store_true",help="Follow SKOS narrower descendants (may increase query cost)")
    a=p.parse_args()
    try: a.since=dt.date.fromisoformat(a.since).isoformat()
    except ValueError:p.error("since must be an ISO date")
    if not 1<=a.sample<=100 or not 10<=a.timeout<=120:p.error("sample 1–100, timeout 10–120 seconds")
    if a.output.exists():p.error("use a new output directory")
    for name in ("queries","responses"):(a.output/name).mkdir(parents=True,exist_ok=True)
    return run(a,Cellar(a.timeout,a.output))

if __name__=="__main__":raise SystemExit(main())

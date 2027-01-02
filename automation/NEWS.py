#!/usr/bin/env python3
"""Export verified publication dates from existing metadata. Never edit SQLite."""
import argparse, datetime as dt, gzip, json, sqlite3
from contextlib import closing
from pathlib import Path

SOURCES={
    "iso_metadata":("standard_id","publication_date","ISO official metadata"),
    "fda_fr_monitor":("record_id","publication_date","FDA Federal Register"),
    "eurlex_metadata":("standard_id","publication_date","EU Official Journal"),
}
def collect(db):
    tables={r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    found={};conflicts=set()
    for table,(join,date,provenance) in SOURCES.items():
        if table not in tables:continue
        query=f"""SELECT s.id,s.acronym,s.designation,s.title,s.link,s.source,m.{date}
                  FROM {table} m JOIN standards s ON s.id=m.{join} WHERE m.{date}!=''"""
        for rid,acronym,designation,title,link,source,value in db.execute(query):
            # Guard against a stale auxiliary row pointing into a different authority.
            if table=="iso_metadata" and (acronym not in {"ISO","ISO-FULL"} or not source.startswith("Standards_ISO")):continue
            if table=="fda_fr_monitor" and (acronym!="FDA" or source!="Guidance_FDA.csv"):continue
            if table=="eurlex_metadata" and (acronym!="EURLEX" or source!="Guidance_EURLEX.csv"):continue
            try:
                if not isinstance(value,str) or len(value)!=10:continue
                date=dt.date.fromisoformat(value)
                if date.isoformat()!=value or date>dt.date.today():continue
            except ValueError:continue
            r={"id":rid,"acronym":acronym,"designation":designation,"title":title,"link":link,"source":source,
               "publication_date":value,"provenance":provenance}
            if rid in found and found[rid]["publication_date"]!=value:conflicts.add(rid)
            else:found[rid]=r
    stamp=db.execute("SELECT value FROM metadata WHERE key='exported_utc'").fetchone()[0]
    rows=sorted((r for rid,r in found.items() if rid not in conflicts),key=lambda r:(r["publication_date"],r["id"]),reverse=True)
    return {"format":1,"database_exported":stamp,"count":len(rows),"date_conflicts_excluded":len(conflicts),"rows":rows}
def main():
    p=argparse.ArgumentParser(description=__doc__);p.add_argument("--db",type=Path,default=Path("public.sqlite3"));p.add_argument("--output",type=Path,required=True);a=p.parse_args()
    if a.db.resolve()==a.output.resolve():p.error("Cannot overwrite database")
    with closing(sqlite3.connect(a.db.resolve().as_uri()+"?mode=ro",uri=True)) as db:
        data=collect(db)
    a.output.parent.mkdir(parents=True,exist_ok=True)
    a.output.write_bytes(gzip.compress(json.dumps(data,ensure_ascii=False,separators=(",",":")).encode(),mtime=0))
    print(json.dumps({k:v for k,v in data.items() if k!="rows"},indent=2))
if __name__=="__main__":main()

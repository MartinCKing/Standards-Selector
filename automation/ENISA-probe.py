"""Read-only discovery of ENISA corporate-author metadata in EU CELLAR."""
import json, pathlib, sys, requests
OUT=pathlib.Path(sys.argv[1] if len(sys.argv)>1 else 'diagnostics'); OUT.mkdir(parents=True,exist_ok=True)
URL='https://publications.europa.eu/webapi/rdf/sparql'
queries={
'author':'''PREFIX skos: <http://www.w3.org/2004/02/skos/core#>
SELECT DISTINCT ?author ?label WHERE { ?author skos:prefLabel ?label . FILTER(lang(?label)="en") FILTER(CONTAINS(LCASE(STR(?label)), "agency for cybersecurity") || CONTAINS(LCASE(STR(?label)), "network and information security agency")) } LIMIT 100''',
'works':'''PREFIX cdm: <http://publications.europa.eu/ontology/cdm#>
SELECT DISTINCT ?work ?title WHERE { ?work cdm:work_created_by_agent <http://publications.europa.eu/resource/authority/corporate-body/ENISA> . ?expression cdm:expression_belongs_to_work ?work ; cdm:expression_title ?title . FILTER(lang(?title)="en" || lang(?title)="") } LIMIT 1000''',
'count':'''PREFIX cdm: <http://publications.europa.eu/ontology/cdm#>
SELECT (COUNT(DISTINCT ?work) AS ?count) WHERE { ?work cdm:work_created_by_agent <http://publications.europa.eu/resource/authority/corporate-body/ENISA> . }'''}
report={"eligible":False,"changed":0,"endpoint":URL,"queries":{}}
for name,query in queries.items():
    (OUT/(name+'.rq')).write_text(query)
    item={}; report['queries'][name]=item
    try:
        r=requests.get(URL,params={'query':query,'format':'application/sparql-results+json'},headers={'Accept':'application/sparql-results+json','User-Agent':'StandardsSelector-CatalogueMonitor/2.0'},timeout=(15,90))
        item['status']=r.status_code
        (OUT/(name+'.headers.json')).write_text(json.dumps(dict(r.headers),indent=2))
        (OUT/(name+'.response')).write_bytes(r.content)
        r.raise_for_status(); data=r.json(); rows=data['results']['bindings']; item['rows']=len(rows)
        if name!='works': item['results']=rows
    except Exception as e: item['error']=str(e)
    if item.get('status') in (401,403,429,451): break
(OUT/'update-report.json').write_text(json.dumps(report,indent=2)); print(json.dumps(report,indent=2))

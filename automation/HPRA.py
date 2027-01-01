from AuthorityCatalogue import main

SPEC = {'urls': ['https://www.hpra.ie/regulation/medical-devices/documents-and-guidance/guidance-documents'], 'hosts': ['assets.hpra.ie', 'www.hpra.ie'], 'path': '\\.pdf(?:\\?|$)|/docs/default-source/', 'title': 'guide|guidance|guideline|FAQ|medical device|IVD', 'minimum': 3}

if __name__ == "__main__":
    raise SystemExit(main('HPRA', SPEC))

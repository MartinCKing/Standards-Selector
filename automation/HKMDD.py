from AuthorityCatalogue import main

SPEC = {'urls': ['https://www.mdd.gov.hk/en/information-publication/index.html?tab=guidance-notes'], 'hosts': ['www.mdd.gov.hk'], 'path': '/filemanager/.*\\.pdf(?:\\?|$)', 'title': '\\b(?:GN|TR)[- ]?\\d+|guidance notes|technical reference|code of practice', 'minimum': 2}

if __name__ == "__main__":
    raise SystemExit(main('HKMDD', SPEC))

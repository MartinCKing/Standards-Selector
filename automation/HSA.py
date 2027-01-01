from AuthorityCatalogue import main

SPEC = {'urls': ['https://www.hsa.gov.sg/medical-devices/guidance-documents/', 'https://www.hsa.gov.sg/therapeutic-products/guidance-documents/'], 'hosts': ['www.hsa.gov.sg', 'go.gov.sg', 'isomer-user-content.by.gov.sg'], 'path': '\\.pdf(?:\\?|$)|^/[a-zA-Z0-9-]+$|/(?:medical-devices|therapeutic-products)/[^?]+', 'title': '\\b(?:GN|GL)[- ]?\\d+|guidance|guideline|best practices guide|\\bGUIDE-MQA-\\d+', 'minimum': 5}

if __name__ == "__main__":
    raise SystemExit(main('HSA', SPEC))

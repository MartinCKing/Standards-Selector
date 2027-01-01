from AuthorityCatalogue import main

SPEC = {'urls': ['https://www.sfda.gov.sa/en/regulations'], 'hosts': ['www.sfda.gov.sa', 'sfda.gov.sa'], 'path': '/en/(?:regulations|guide)/\\d+$', 'title': 'medical device|in vitro diagnostic|\\bMDS[- ](?:G|REQ)', 'minimum': 2}

if __name__ == "__main__":
    raise SystemExit(main('SFDA', SPEC))

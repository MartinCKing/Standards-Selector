from AuthorityCatalogue import main

SPEC = {'urls': ['https://www.pmda.go.jp/english/review-services/reviews/0004.html', 'https://www.pmda.go.jp/english/safety/info-services/devices/0007.html'], 'hosts': ['www.pmda.go.jp', 'pmda.go.jp'], 'path': '\\.pdf(?:\\?|$)|/english/review-services/[^?]+\\.html$', 'title': 'guidance|guideline|regulation|notification|administrative notice|medical device|essential principles|approval|certification', 'minimum': 2}

if __name__ == "__main__":
    raise SystemExit(main('PMDA', SPEC))

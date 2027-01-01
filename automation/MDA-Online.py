from AuthorityCatalogue import main

SPEC = {'urls': ['https://portal.mda.gov.my/index.php/doc-list/guidance-document', 'https://portal.mda.gov.my/index.php/doc-list/guideline'], 'hosts': ['portal.mda.gov.my'], 'path': '\\.pdf(?:\\?|$)|/index\\.php/(?:documents|doc-list)/[^?]+', 'title': 'guid(?:ance|eline|e)s?\\b|regulation|requirements?|technical reference|code of practice|policy|clinical trial|medical device|in vitro diagnostic|IVD|good (?:manufacturing|clinical|distribution) practice', 'minimum': 3}

if __name__ == "__main__":
    raise SystemExit(main('MDA', SPEC))

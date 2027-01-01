from AuthorityCatalogue import main

SPEC = {'urls': ['https://cdsco.gov.in/opencms/opencms/en/Medical-Device-Diagnostics/Medical-Device-Diagnostics/'], 'hosts': ['cdsco.gov.in'], 'path': '\\.pdf(?:\\?|$)|/opencms/resources/[^?]+', 'title': 'guid(?:ance|eline|e)s?\\b|regulation|requirements?|technical reference|code of practice|policy|clinical trial|medical device|in vitro diagnostic|IVD|good (?:manufacturing|clinical|distribution) practice', 'minimum': 3}

if __name__ == "__main__":
    raise SystemExit(main('CDSCO', SPEC))

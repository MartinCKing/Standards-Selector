from AuthorityCatalogue import main

SPEC = {'urls': ['https://www.fda.gov.tw/ENG/law.aspx?cid=5063&cr=302920029&p=1', 'https://www.fda.gov.tw/ENG/law.aspx?cid=5063&p=2'], 'hosts': ['www.fda.gov.tw'], 'path': '/eng/lawContent\\.aspx\\?.*\\bid=\\d+', 'title': 'guid(?:ance|eline|e)s?\\b|regulation|requirements?|technical reference|code of practice|policy|clinical trial|medical device|in vitro diagnostic|IVD|good (?:manufacturing|clinical|distribution) practice', 'minimum': 2}

if __name__ == "__main__":
    raise SystemExit(main('TFDA', SPEC))

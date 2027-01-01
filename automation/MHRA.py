from AuthorityCatalogue import main

SPEC = {'urls': ['https://www.gov.uk/government/collections/regulatory-guidance-for-medical-devices', 'https://www.gov.uk/government/collections/medical-devices-safety-guidance', 'https://www.gov.uk/government/collections/medical-devices-guidance-for-manufacturers-on-vigilance'], 'hosts': ['www.gov.uk'], 'path': '/(?:guidance|government/publications)/[^/]+$', 'title': 'guid(?:ance|eline|e)s?\\b|regulation|requirements?|technical reference|code of practice|policy|clinical trial|medical device|in vitro diagnostic|IVD|good (?:manufacturing|clinical|distribution) practice', 'minimum': 3}

if __name__ == "__main__":
    raise SystemExit(main('MHRA', SPEC))

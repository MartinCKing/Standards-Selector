from AuthorityCatalogue import main

SPEC = {'urls': ['https://www.canada.ca/en/health-canada/services/drugs-health-products/medical-devices/application-information/guidance-documents.html', 'https://www.canada.ca/en/health-canada/services/drugs-health-products/drug-products/applications-submissions/guidance-documents.html'], 'hosts': ['www.canada.ca'], 'path': '/en/health-canada/services/drugs-health-products/(?:medical-devices|drug-products)/.*guidance-documents/[^?]+\\.html$', 'title': 'guid(?:ance|eline|e)s?\\b|regulation|requirements?|technical reference|code of practice|policy|clinical trial|medical device|in vitro diagnostic|IVD|good (?:manufacturing|clinical|distribution) practice', 'minimum': 5}

if __name__ == "__main__":
    raise SystemExit(main('HealthCanada', SPEC))

from AuthorityCatalogue import main

SPEC = {'urls': ['https://www.who.int/teams/health-product-and-policy-standards/assistive-and-medical-technology/medical-devices/management-use/tech-specs'], 'hosts': ['www.who.int'], 'path': '/publications/(?:i/item|b)/[^?]+$', 'title': 'technical specification|medical device|guidance|guideline|oxygen|equipment|procurement', 'minimum': 2}

if __name__ == "__main__":
    raise SystemExit(main('WHO', SPEC))

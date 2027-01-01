from AuthorityCatalogue import main

SPEC = {'urls': ['https://www.medsafe.govt.nz/regulatory/DevicesNew/industry.asp'], 'hosts': ['www.medsafe.govt.nz', 'medsafe.govt.nz'], 'path': '/regulatory/devicesnew/[^?]+\\.asp$', 'title': 'medical device|IVD|in.vitro diagnostic|labelling|policy statement|clinical trial|advertising|contraceptive device', 'minimum': 2}

if __name__ == "__main__":
    raise SystemExit(main('Medsafe', SPEC))

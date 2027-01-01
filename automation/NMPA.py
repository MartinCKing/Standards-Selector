from AuthorityCatalogue import main

SPEC = {'urls': ['https://english.nmpa.gov.cn/Regulations.html'], 'hosts': ['english.nmpa.gov.cn'], 'path': '/\\d{4}-\\d{2}/\\d{2}/c_\\d+\\.htm$', 'title': 'regulation|provisions|measures|guidance|requirements|medical device|drug|pharmaceutical', 'minimum': 3}

if __name__ == "__main__":
    raise SystemExit(main('NMPA', SPEC))

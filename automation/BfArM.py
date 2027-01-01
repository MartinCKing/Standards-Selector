from AuthorityCatalogue import main

SPEC = {'urls': ['https://www.bfarm.de/EN/Medical-devices/Tasks/Risk-assessment-and-research/BfArM-recommendations/_node.html'], 'hosts': ['www.bfarm.de'], 'path': '/EN/Medical-devices/Tasks/Risk-assessment-and-research/BfArM-recommendations/[^?]+\\.html', 'title': 'medical device|recommendation|risk|safety|implant|catheter|equipment|prosthe|damage|device', 'minimum': 2}

if __name__ == "__main__":
    raise SystemExit(main('BfArM', SPEC))

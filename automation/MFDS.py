from AuthorityCatalogue import main

SPEC = {'urls': ['https://www.mfds.go.kr/eng/brd/m_40/list.do', 'https://www.mfds.go.kr/eng/brd/m_40/list.do?itm_seq_1=0&itm_seq_2=0&multi_itm_seq=0&page=2'], 'hosts': ['www.mfds.go.kr', 'mfds.go.kr'], 'path': '/eng/brd/m_40/view\\.do\\?.*\\bseq=\\d+', 'title': 'guid(?:ance|eline|e)s?\\b|regulation|requirements?|technical reference|code of practice|policy|clinical trial|medical device|in vitro diagnostic|IVD|good (?:manufacturing|clinical|distribution) practice', 'minimum': 3}

if __name__ == "__main__":
    raise SystemExit(main('MFDS', SPEC))

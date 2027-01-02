import hashlib,json,sys,tempfile,subprocess
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'automation'))
import MFDS_Download as dl
import MFDS
class FakeFetch:
    blocked=False
    def get(self,url):
        slug,label,lang,path,board=next(s for s in dl.SOURCES if s[3]==dl.urlsplit(url).path)
        title='Ministry of Food and Drug Safety' if lang=='en' else '식품의약품안전처'
        info='Total 1 Articles, Present Page 1 / 1' if lang=='en' else '전체 1 건 현재 페이지 1 / 1'
        doc='Medical device regulatory guidance' if lang=='en' else '의료기기 규제 지침'
        raw=f'<html><head><meta charset="utf-8"><title>{title}</title></head><body>{info if board else ""}<ul><li><div class="center_column"><a class="title" href="./view.do?seq=12345&amp;page=1">{doc}</a></div><div class="right_column">2026-02-11</div></li></ul></body></html>'.encode()
        return raw,url
with tempfile.TemporaryDirectory() as tmp:
    tmp=Path(tmp);cap=tmp/'capture';repo=tmp/'references'/'mfds';out=tmp/'stage';out.mkdir()
    report=dl.capture(cap,5,'all',FakeFetch())
    assert report['saved']==21 and report['complete']
    dl.install_capture(cap,repo)
    (repo/'en-device-regulations'/'page-0099.html').write_text('stale')
    rows,sources=MFDS.extract_snapshots(repo,out)
    assert len(rows)==13, len(rows)
    assert {r['language'] for r in rows}=={'en','ko'}
    assert all(r['date']=='2026-02-11' for r in rows)
    db=Path(sys.argv[1])
    result=MFDS.stage(db,out,rows,[])
    repeat=tmp/'repeat';repeat.mkdir()
    assert MFDS.stage(out/'public.sqlite3',repeat,rows,[])['changed']==0
    print('Staged against existing schema:',result['changed'],'changes; second run 0 changes')
    (repo/'en-device-regulations'/'page-0001.html').write_text('bad content')
    try:dl.validated_capture(repo)
    except ValueError:pass
    else:raise AssertionError('Tampered HTML accepted')
    print('PASS: manifest verification, stale file exclusion, date and language extraction, SQLite and search-index staging, idempotence')

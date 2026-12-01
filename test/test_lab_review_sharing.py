"""Shared reports keep sealed source proofs without exposing the owner's workflow."""
from fastapi.testclient import TestClient

from api import lab_dispatch
from api import runtime_bindings
from api.pdf_files import local_pdf_path
from storage.db_models import PaperDocumentRecord
from test.test_lab_workspace import ORIGIN, PDF, database_client, lab_http, workspace


def finished(client, response):
    assert response.status_code == 202, response.text
    assert lab_dispatch.run_once()
    task = client.get('/api/v1/tasks/'+response.json()['task_id']).json()
    assert task['status']=='succeeded', task
    return task


def test_review_share_view_files_citations_and_withdrawal(lab_http, monkeypatch):
    a,b,login,_,state,Session = lab_http
    author,reader = login(a,'alpha'),login(b,'bravo')
    catalog = '/api/v1/reviews/shared'
    assert b.get(catalog).json() == {'items': [], 'next_cursor': None}
    analyses = [finished(a,a.post('/api/v1/analyses',headers=author,json={'paper_id':paper_id}))
                for paper_id in (1,2)]
    task = finished(a,a.post('/api/v1/reviews',headers=author,json={
        'topic':'比较方法与实验条件。','paper_ids':[1,2],'analysis_ids':[row['result_id'] for row in analyses]}))
    other_task = finished(a, a.post('/api/v1/reviews', headers=author, json={
        'topic':'比较研究局限。', 'paper_ids':[1,2], 'analysis_ids':[row['result_id'] for row in analyses]}))
    report_id = task['result_id']
    original = '/api/v1/reviews/'+report_id
    sharing = original+'/sharing'
    assert a.get(original).json()['can_manage_share'] is True
    assert b.get(original).status_code==404 and b.get(sharing).status_code==404
    assert b.get(catalog).json()['items'] == []
    before = len(state['requests'])

    # Sharing an already-checked report is independent of whether its former model runtime is available.
    def forbid_restore(*args,**kwargs):
        raise AssertionError('sharing must not restore the historical model')
    monkeypatch.setattr(runtime_bindings,'restore',forbid_restore)
    preview = a.get(sharing)
    assert preview.status_code==200,preview.text
    snapshot = preview.json()
    report = snapshot['preview']
    assert report['paper_ids']==[1,2] and report['citation_index']
    assert all(not any(row['analysis'].values()) for row in report['matrix'])
    assert a.post(sharing,headers=author,json={'preview_sha256':'0'*64}).status_code==409
    approval = {'preview_sha256':snapshot['preview_sha256']}
    published=a.post(sharing,headers=author,json=approval)
    assert published.status_code==200,published.text
    share_id=published.json()['active_share_id']
    shared='/api/v1/reviews/'+share_id
    assert a.post(sharing,headers=author,json=approval).json()['active_share_id']==share_id
    view=b.get(shared)
    assert view.status_code==200,view.text
    assert view.json()['lab_share']['author']=='alpha'
    assert view.json()['draft']==report['draft'] and view.json()['citation_index']==report['citation_index']
    assert view.headers['cache-control']=='private, no-store'
    assert report_id not in view.text and task['id'] not in view.text
    for field in ('source_task_id','synthesis_request','input_snapshots','analysis_ids','runtime_bindings','publication_gate'):
        assert field not in view.json()
    assert all(row['result_id'] not in view.text for row in analyses)
    assert b.get(shared+'/sharing').status_code==404
    listing = b.get(catalog)
    summary = {'id':share_id, 'title':report['draft']['title'], 'topic':report['topic'],
               'paper_count':2, 'lab_share':view.json()['lab_share']}
    assert listing.json() == {'items':[summary], 'next_cursor':None}
    assert listing.headers['cache-control'] == 'private, no-store'
    assert report_id not in listing.text and task['id'] not in listing.text
    assert a.get(catalog).json()['items'] == [{**summary, 'owned_review_id':report_id}]

    other_sharing = '/api/v1/reviews/'+other_task['result_id']+'/sharing'
    other_approval = {'preview_sha256':a.get(other_sharing).json()['preview_sha256']}
    other_share = a.post(other_sharing, headers=author, json=other_approval).json()['active_share_id']
    first_page = b.get(catalog, params={'limit':1}).json()
    assert [item['id'] for item in first_page['items']] == [other_share]
    assert first_page['next_cursor'] == other_share
    next_page = {'limit':1, 'after':other_share}
    assert b.get(catalog, params=next_page).json() == {'items':[summary], 'next_cursor':None}
    assert a.post(other_sharing+'/revoke', headers=author, json={'share_id':other_share}).status_code == 200
    assert b.get(catalog, params=next_page).json() == {'items':[summary], 'next_cursor':None}

    ref=next(ref for ref in report['citation_index'] if ref.startswith('P1:'))
    evidence_url=shared+'/evidence/'+ref
    evidence=b.get(evidence_url)
    assert evidence.status_code==200,evidence.text
    citation=report['citation_index'][ref]
    assert evidence.json()['page_number']==citation['page_number']
    assert all(quote in evidence.json()['quote'] for quote in citation['quotes'])
    pdf_url=evidence.json()['pdf_file_url']
    assert pdf_url==evidence_url+'/pdf' and b.get(pdf_url).content==PDF
    assert b.get(shared+'/evidence/P2:'+ref.split(':')[1]).status_code==404
    files={fmt: b.get(shared+'/files/'+fmt) for fmt in ('md','csv','json')}
    assert all(response.status_code==200 for response in files.values())
    assert '[^evidence-' in files['md'].text and ref in files['md'].text
    assert '综述比较结论' in files['csv'].text
    assert files['json'].json()==view.json()
    with TestClient(a.app,base_url=ORIGIN) as guest:
        assert all(guest.get(url).status_code==401 for url in (catalog,shared,evidence_url,pdf_url,shared+'/files/md'))

    revoke=sharing+'/revoke'
    assert b.post(revoke,headers=reader,json={'share_id':share_id}).status_code==404
    assert a.post(revoke,headers=author,json={'share_id':'lab_review_'+'0'*32}).status_code==409
    assert a.post(revoke,headers=author,json={'share_id':share_id}).status_code==200
    assert b.get(catalog).json() == {'items':[], 'next_cursor':None}
    for url in (shared,evidence_url,pdf_url,*(shared+'/files/'+fmt for fmt in files)):
        denied=b.get(url)
        assert denied.status_code==404 and denied.json()['detail']['code']=='LAB_REVIEW_SHARE_UNAVAILABLE'
    assert a.get(original).status_code==200
    assert a.get(original+'/files/csv').status_code==200
    again=a.post(sharing,headers=author,json=approval).json()['active_share_id']
    assert again!=share_id and b.get(shared).status_code==404
    second='/api/v1/reviews/'+again
    assert b.get(second).status_code==200
    assert [item['id'] for item in b.get(catalog).json()['items']] == [again]

    with Session() as db:
        frozen_pdf = local_pdf_path(db.get(PaperDocumentRecord, 10))
    assert frozen_pdf is not None
    original_bytes = frozen_pdf.read_bytes()
    unavailable_paths = (second, second+'/files/md', second+'/evidence/'+ref, second+'/evidence/'+ref+'/pdf')
    for new_bytes in (None, original_bytes + b'\nchanged'):
        if new_bytes is None:
            frozen_pdf.unlink()
        else:
            frozen_pdf.write_bytes(new_bytes)
        assert b.get(catalog).json() == {'items':[], 'next_cursor':None}
        for path in unavailable_paths:
            denied = b.get(path)
            assert denied.status_code == 404
            assert denied.json()['detail']['code'] == 'LAB_REVIEW_SHARE_UNAVAILABLE'
    frozen_pdf.write_bytes(original_bytes)
    assert b.get(second+'/evidence/'+ref+'/pdf').content == original_bytes

    with Session.begin() as db:
        db.get(PaperDocumentRecord,10).content += '\n原文解析版本已变化'
    assert b.get(second).status_code==404
    assert b.get(catalog).json() == {'items':[], 'next_cursor':None}
    assert b.get(second+'/files/md').status_code==404
    assert b.get(second+'/evidence/'+ref+'/pdf').status_code==404
    assert a.post(revoke,headers=author,json={'share_id':again}).status_code==200
    assert len(state['requests'])==before

"""Check PDF intake across member workspaces and preserve evidence ownership."""
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from threading import Lock

import pytest
from sqlalchemy import select

from api import documents, lab_auth, lab_dispatch, tasks, uploads
from storage import document_repository, lab
from storage.db_models import PaperDocumentRecord, PaperRecord
from test.test_api_uploads import pdf_bytes
from test.test_lab_workspace import database_client, lab_http, workspace


def count_parses(monkeypatch):
    calls, lock = [], Lock()
    parser = uploads.parse_pdf

    def parse(path):
        with lock:
            calls.append(path)
        return parser(path)

    monkeypatch.setattr(uploads, 'parse_pdf', parse)
    return calls


def test_members_reuse_pdf_and_parse_with_separate_evidence_for_other_papers(lab_http, pdf_bytes, monkeypatch):
    a, b, login, _, _, _ = lab_http
    a.app.include_router(uploads.router)
    monkeypatch.setattr(document_repository, 'make_db', documents.make_db)
    calls = count_parses(monkeypatch)
    headers_a, headers_b = login(a, 'alpha'), login(b, 'bravo')

    def submit(client, headers, paper_id, filename):
        response = client.post(f'/api/v1/papers/{paper_id}/documents', headers=headers,
                               files={'file': (filename, pdf_bytes, 'application/pdf')},
                               data={'confirmed': 'true'})
        assert response.status_code == 202, response.text
        return '/api/v1/tasks/' + response.json()['task_id']

    first = submit(a, headers_a, 2, 'first.pdf')
    second = submit(b, headers_b, 2, 'same.pdf')
    assert lab_dispatch.run_once() and lab_dispatch.run_once()
    first_task, repeated = a.get(first).json(), b.get(second).json()
    assert first_task['status'] == repeated['status'] == 'succeeded'
    document_id = first_task['result_id']
    assert repeated['result_id'] == document_id
    assert a.get(second).status_code == b.get(first).status_code == 404
    chunks_url = f'/api/v1/documents/{document_id}/chunks'
    chunks = a.get(chunks_url).json()['items']
    assert b.get(chunks_url).json()['items'] == chunks

    alias = submit(b, headers_b, 3, 'alias.pdf')
    assert lab_dispatch.run_once()
    alias_task = b.get(alias).json()
    alias_id = alias_task['result_id']
    assert alias_task['status'] == 'succeeded' and alias_id != document_id
    other_chunks = b.get(f'/api/v1/documents/{alias_id}/chunks').json()['items']
    assert {c['paper_id'] for c in chunks} == {2}
    assert {c['paper_id'] for c in other_chunks} == {3}
    assert {c['evidence_id'] for c in chunks}.isdisjoint(c['evidence_id'] for c in other_chunks)
    assert [c['text'] for c in chunks] == [c['text'] for c in other_chunks]
    assert len(calls) == 1
    blobs = list((uploads.upload_root() / 'blobs').rglob('*.pdf'))
    assert len(blobs) == 1 and blobs[0].read_bytes() == pdf_bytes


@pytest.mark.parametrize('interrupted', [False, True])
def test_terminal_upload_cleans_staged_file(lab_http, pdf_bytes, interrupted):
    client, _, login, _, _, Session = lab_http
    client.app.include_router(uploads.router)
    headers = login(client, 'alpha')
    response = client.post('/api/v1/papers/2/documents', headers=headers,
                           files={'file': ('sample.pdf', pdf_bytes, 'application/pdf')},
                           data={'confirmed':'true'})
    assert response.status_code == 202
    task_url = '/api/v1/tasks/' + response.json()['task_id']
    staging = uploads.upload_root() / '.staging'
    staged, = staging.glob('*.pdf')
    assert staged.read_bytes() == pdf_bytes
    if interrupted:
        dispatch = lab_dispatch.claim()
        with Session.begin() as db:
            db.get(lab.Dispatch, dispatch[0]).lease_until = 0
    else:
        assert client.post(task_url + '/cancel', headers=headers).status_code == 202

    lab_dispatch.reconcile()
    expected = 'failed' if interrupted else 'cancelled'
    assert client.get(task_url).json()['status'] == expected
    assert not staged.exists()
    lab_dispatch.reconcile()
    assert not staged.exists()


@pytest.mark.parametrize('runtime_change', [False, True])
def test_queued_upload_distinguishes_documentation_and_runtime_changes(lab_http, pdf_bytes, tmp_path,
                                                                  monkeypatch, runtime_change):
    from agent import runtime_snapshot

    client, _, login, _, _, _ = lab_http
    client.app.include_router(uploads.router)
    monkeypatch.setattr(document_repository, 'make_db', documents.make_db)
    headers = login(client, 'alpha')
    readme, code = tmp_path / 'README.md', tmp_path / 'backend.py'
    readme.write_text('Initial documentation')
    code.write_text('RUN = True')
    original_manifest = runtime_snapshot.code_manifest
    git_output = {'rev-parse':b'1' * 40, 'ls-files':b'README.md\0backend.py\0', 'status':b''}
    monkeypatch.setattr(runtime_snapshot.subprocess, 'check_output', lambda command, **_: git_output[command[3]])
    monkeypatch.setattr(runtime_snapshot, 'code_manifest', lambda: original_manifest(tmp_path))

    response = client.post('/api/v1/papers/2/documents', headers=headers,
                           files={'file':('sample.pdf', pdf_bytes, 'application/pdf')},
                           data={'confirmed':'true'})
    assert response.status_code == 202
    (code if runtime_change else readme).write_text('Changed content')
    assert lab_dispatch.run_once()
    lab_dispatch.reconcile()
    task = client.get('/api/v1/tasks/' + response.json()['task_id']).json()
    if runtime_change:
        assert task['status'] == 'failed'
        assert task['error']['code'] == 'RUNTIME_SNAPSHOT_UNAVAILABLE'
    else:
        assert task['status'] == 'succeeded'
    assert not list((uploads.upload_root() / '.staging').glob('*.pdf'))


def test_postgres_concurrent_intake_parses_once(isolated_database_url, pdf_bytes, tmp_path, monkeypatch):
    monkeypatch.setenv('DATABASE_URL', isolated_database_url)
    monkeypatch.setenv('RESEARCHPILOT_LAB_MODE', 'true')
    monkeypatch.setenv('RESEARCHPILOT_LAB_STATE_DIR', str(tmp_path / 'lab'))
    calls = count_parses(monkeypatch)
    with lab.transaction() as session:
        paper = PaperRecord(title='Shared paper')
        session.add(paper)
        session.flush()
        paper_id = paper.id
    staging = uploads.upload_root() / '.staging'
    staging.mkdir(parents=True)
    digest = sha256(pdf_bytes).hexdigest()
    jobs = []
    for name in ('alpha', 'bravo'):
        actor = lab.Actor(lab_auth.create_member(name, 'test member password'), name, 'member')
        path = staging / f'{name}.pdf'
        path.write_bytes(pdf_bytes)
        with lab.scope(actor):
            task_id = tasks.create_task(paper_id)['id']
        jobs.append((actor, task_id, path))

    def run(job):
        actor, task_id, path = job
        with lab.scope(actor):
            uploads.process_pdf(task_id, paper_id, path, digest)
            return tasks.get_task(task_id)

    with ThreadPoolExecutor(max_workers=2) as executor:
        first, second = executor.map(run, jobs)
    assert first['status'] == second['status'] == 'succeeded'
    assert first['result_id'] == second['result_id']
    assert len(calls) == 1
    with lab.transaction() as session:
        assert session.scalars(select(PaperDocumentRecord.id)).all() == [int(first['result_id'])]

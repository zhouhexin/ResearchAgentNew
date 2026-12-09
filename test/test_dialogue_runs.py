"""End-to-end dialogue with a real API and a controlled model transport."""
from hashlib import sha256
from importlib import import_module

import json

import pytest
from sqlalchemy import event
from sqlalchemy.exc import OperationalError

from api import analysis_results, coverage, dialogue_runs as dialogue, documents, rereads, report_checks, tasks
from storage.db_models import DocumentChunkRecord, PaperDocumentRecord, PaperRecord
from test.test_research_planning import GOAL, proposal
from test.test_research_runtime_provenance import database_client, post, workspace


@pytest.fixture
def chat(workspace, monkeypatch, tmp_path):
    client, state, Session = workspace
    for module in (dialogue, coverage, rereads, report_checks):
        client.app.include_router(module.router)
    monkeypatch.setattr(dialogue.materials, 'make_db', documents.make_db)
    monkeypatch.setattr(import_module('api.plan_reports'), 'RUN_ROOT', tmp_path / 'reports', raising=False)
    monkeypatch.setattr('api.review_drafts.ROOT', tmp_path / 'drafts', raising=False)
    with Session.begin() as session:
        for paper_id in (1, 2, 3):
            paper = session.get(PaperRecord, paper_id)
            paper.year = 2024
            paper.abstract = 'Robot vision accuracy benchmark.'
        for index in range(1, 6):
            content = 'Another method.' * (index + 1)
            document = session.get(PaperDocumentRecord, 20)
            document.content = content
            document.content_sha256 = sha256(content.encode()).hexdigest()
            session.add(DocumentChunkRecord(document_id=20, chunk_index=index, text='Another method.',
                start_char=index*15, end_char=(index+1)*15, page_number=1))
    def answer(payload):
        ids = [item['evidence_id'] for item in payload['evidence'][:2]]
        if state.pop('bad_reference_once', False):
            ids = ['P99:E999']
        return {'claims': [{'statement': '第一段描述了这一方法。', 'evidence_ids': ids}],
                'gaps': ['缺少能耗指标。'] if state.get('gap') else []}
    def verify(payload):
        return {'verdicts': [{'claim_index': i, 'verdict': state.get('dialogue_verdict', 'supported'),
                'reason': '核对所给原文片段。'} for i, _ in enumerate(payload['claims'])], 'uncovered': []}
    state['extra_schemas'] = {
        'Intent': lambda payload: {'deliverable': state.get('deliverable', 'answer'),
            'terms': ['robot vision', 'method'],
            'clarification': 'research_topic' if payload['request'] in {'帮我研究', '只用文献库里的论文'} else None},
        'SelectPapers': lambda payload: {'paper_ids': [item['paper_id'] for item in payload['candidates']
            if item['paper_id'] != 3][:state.get('select_limit', 3)]},
        'Answer': answer,
        'Verification': verify,
    }
    return client, state


def start(client, message, request_id=None):
    response = client.post('/api/v1/agent/runs', json={'message': message, 'request_id': request_id})
    assert response.status_code == 202, response.text
    return load(client, response.json()['task_id'])


def load(client, identifier):
    response = client.get('/api/v1/agent/runs/' + identifier)
    assert response.status_code == 200, response.text
    return response.json()


def reply(client, run, action, **kwargs):
    return client.post(f"/api/v1/agent/runs/{run['id']}/reply",
        json={'action': action, 'prompt_id': run['pending']['id'] if run['pending'] else None, **kwargs})


@pytest.mark.parametrize(('failure', 'code'), [
    ('http', 'MODEL_HTTP_ERROR'),
    ('connection', 'MODEL_CONNECTION_ERROR'),
    ('timeout', 'MODEL_TIMEOUT'),
    ('structure', 'DIALOGUE_STRUCTURE_INVALID'),
])
def test_dialogue_preserves_model_failure_diagnosis(chat, failure, code):
    client, state = chat
    if failure == 'http':
        state['fail_schema'] = 'Intent'
    elif failure == 'structure':
        state['extra_schemas']['Intent'] = lambda _: {'deliverable': 'unsupported format'}
    else:
        def network_error(schema):
            assert schema == 'Intent'
            request = state['requests'][-1][0]
            http = import_module(type(request).__module__.split('.')[0])
            error = http.ConnectError if failure == 'connection' else http.ReadTimeout
            raise error('fixture raw model error', request=request)

        state['hook'] = network_error

    run = start(client, GOAL)
    assert run['status'] == 'failed' and run['calls_used'] == 1
    assert run['error']['code'] == code
    if failure != 'structure':
        call = client.get(f"/api/v1/tasks/{run['id']}").json()['model_requests'][-1]
        assert call['status'] == 'failed' and call['error_code'].endswith('Error')
    if failure == 'http':
        assert run['error']['diagnostic']['http_status'] == 503
    elif failure in {'connection', 'timeout'}:
        assert run['error']['diagnostic']['phase'] == ('connect' if failure == 'connection' else 'read')
    assert 'controlled failure' not in str(run['error']) and 'fixture raw model error' not in str(run['error'])


def test_library_batches_candidate_lookups_and_preserves_fixed_versions(chat, workspace):
    client, _ = chat
    _, _, Session = workspace
    paper_ids = list(range(101, 141))
    content = 'Synthetic robot vision evidence.'
    digest = sha256(content.encode()).hexdigest()

    def document(identifier, paper_id, source_type='pdf'):
        return PaperDocumentRecord(id=identifier, paper_id=paper_id, source_url=f'fixture:{identifier}',
            source_type=source_type, parser='controlled', content=content, content_sha256=digest, page_count=1)

    with Session.begin() as db:
        db.add_all([PaperRecord(id=pid, title=f'Robot vision {pid}', year=2025) for pid in paper_ids])
        db.flush()
        db.add_all([document(pid*10+version, pid, 'web' if version == 2 else 'pdf')
                    for pid in paper_ids for version in (0,1,2)])
        db.flush()
        db.add_all([DocumentChunkRecord(id=pid*10+version, document_id=pid*10+version, chunk_index=0,
            text=content,start_char=0,end_char=len(content),page_number=1)
            for pid in paper_ids for version in (0,1,2)])
    with tasks.connection() as db:
        analysis_results.initialize(db)
        for pid in paper_ids[:20]:
            for version in (0,1):
                identifier = f'analysis_{pid}_{version}'
                stored_date = f'2026-01-0{version+1}'
                analysis = {'id':identifier,'created_at':stored_date,'paper':{'id':pid},
                    'document':{'id':pid*10+version,'content_sha256':digest if not version else 'stale'},
                    'evidence_index':{f'E{pid*10+version}':{}}}
                db.execute('INSERT INTO analyses VALUES (?,?,?,?)', (identifier,pid,stored_date,json.dumps(analysis)))

    statements = []
    engine = Session.kw['bind']
    def record(_connection, _cursor, statement, _params, _context, _many):
        statements.append(statement)

    event.listen(engine, 'before_cursor_execute', record)
    try:
        for count in (1, 10, 40):
            statements.clear()
            selected = dialogue.materials.library({}, [], paper_ids[:count], fixed_text=True)
            assert [row['paper_id'] for row in selected] == list(reversed(paper_ids[:count]))
            assert len(statements) == 4
            for row in selected:
                pid = row['paper_id']
                assert row['document_id'] == pid*10 + int(pid > 120)
                assert row['analysis_id'] == (f'analysis_{pid}_0' if pid <= 120 else None)
                assert row['document_text_sha256'] == digest
    finally:
        event.remove(engine, 'before_cursor_execute', record)

    with Session.begin() as db:
        db.add(document(1403, 140))
    assert not dialogue.materials.library({}, [], [140])
    assert dialogue.materials.library({}, [], [101])[0]['document_id'] == 1010
    assert client.get('/api/v1/evidence/E1010').json()['text'] == content


def test_answer_citations_retry_and_frozen_child_calls(chat, monkeypatch):
    client, state = chat
    state['bad_reference_once'] = True
    state['hook'] = lambda schema: monkeypatch.setenv('LLM_MODEL', 'model-B') if schema == 'Intent' else None
    result = start(client, GOAL + '用 P1、P2、P3 回答。', 'same-request')
    root = tasks.get_task(result['id'])
    assert result['status'] == 'succeeded', root
    assert result['calls_used'] == 5
    assert result['result']['paper_ids'] == [3, 2, 1]
    assert all(k.startswith('P') and ':E' in k for k in result['result']['evidence'])
    assert all(e['text'] and 'start_char' in e for e in result['result']['evidence'].values())
    assert [schema for _, schema, _ in state['requests']] == [
        'Intent', 'ResearchPlan', 'Answer', 'Answer', 'Verification']
    assert all(req.url.host == 'a.example' for req, _, _ in state['requests'])
    assert root['model_requests'][1]['task_id'] != root['id']
    replay = start(client, GOAL + '用 P1、P2、P3 回答。', 'same-request')
    assert replay['id'] == root['id'] and replay['calls_used'] == 5


@pytest.mark.parametrize('outcome', ['more_claims_loses_coverage', 'fewer_claims_improves', 'comparison_unavailable'])
def test_reread_selection_uses_question_coverage(chat, outcome):
    client, state = chat
    plan = proposal()
    plan['scope'].update(requested_paper_count=None, count_evidence='',
                         start_year=None, end_year=None, year_basis='unspecified', year_evidence='')
    plan['research_questions'] = ['方法和精度如何比较？', '泛化和成本如何比较？']
    state['extra_schemas']['ResearchPlan'] = lambda _: plan
    calls = 0
    before_claims = 5
    after_claims = 8 if outcome == 'more_claims_loses_coverage' else 3

    def answer(payload):
        nonlocal calls
        calls += 1
        count = before_claims if calls == 1 else after_claims
        return {'claims': [{'statement':f'第 {calls} 轮的结论 {i}',
            'evidence_ids':[payload['evidence'][-1]['evidence_id']]} for i in range(count)],
            'gaps':['旧版缺少部分比较。'] if calls == 1 else
                   ['新版缺少泛化和成本。'] if outcome == 'more_claims_loses_coverage' else []}

    def compare(payload):
        assert len(payload['before']['claims']) == before_claims
        assert len(payload['after']['claims']) == after_claims
        partial = {'status':'partial','claim_indices':[0]}
        answered = {'status':'answered','claim_indices':[1]}
        if outcome == 'comparison_unavailable':
            return {'questions':[], 'preserves_supported_findings':True}
        return {'questions':[
            {'question_id':'Q1','before':partial,'after':answered,'reason':'方法和精度得到了补充。'},
            {'question_id':'Q2','before':answered,
             'after':partial if outcome == 'more_claims_loses_coverage' else answered,
             'reason':'核对泛化和成本。'}], 'preserves_supported_findings':True}

    state['extra_schemas'].update(Answer=answer, AnswerComparison=compare)
    goal = '只用文献库 P2，禁止外部搜索。比较机器人视觉方法、精度、泛化和成本。'
    run = start(client, goal)
    assert calls == 2, run
    selected_new = outcome == 'fewer_claims_improves'
    assert len(run['result']['claims']) == (after_claims if selected_new else before_claims)
    assert run['result']['gaps'] == ([] if selected_new else ['旧版缺少部分比较。'])
    comparison = tasks.get_task(run['id'])['dialogue']['steps']['initial_reread_coverage_compare']
    assert comparison['decision'] == {'more_claims_loses_coverage':'regression',
        'fewer_claims_improves':'improved', 'comparison_unavailable':'comparison_unavailable'}[outcome]
    assert not state['fetches']


def test_supplement_does_not_publish_gaps_from_rejected_answer(chat, monkeypatch):
    client, state = chat
    state['select_limit'] = 1
    original_evidence_for = dialogue.materials.evidence_for
    monkeypatch.setattr(dialogue.materials, 'evidence_for',
        lambda selection, terms, exclude=(): [] if exclude else original_evidence_for(selection,terms))
    monkeypatch.setattr(dialogue.Run, 'external', lambda _run, original, limit, query, paper_ids:
        dialogue.materials.library(original['plan']['scope'], [query], [1]))

    def answer(payload):
        supplemental = len({item['paper_id'] for item in payload['evidence']}) == 2
        ref = payload['evidence'][-1]['evidence_id']
        return {'claims': [{'statement':'补检索候选结论' if supplemental else '原版已核验结论','evidence_ids':[ref]}],
                'gaps':['候选独有的缺口。'] if supplemental else ['原版需要进一步证据。']}

    state['extra_schemas'].update(Answer=answer, AnswerComparison=lambda _: {
        'preserves_supported_findings':False, 'questions':[
            {'question_id':'Q1','before':{'status':'partial','claim_indices':[0]},
             'after':{'status':'unanswered','claim_indices':[]},'reason':'遗漏了部分原有信息。'}]})
    waiting = start(client, GOAL)
    assert waiting['pending']['kind'] == 'external'
    assert reply(client, waiting, 'allow_external').status_code == 202
    run = load(client, waiting['id'])
    assert run['result']['claims'][0]['statement'] == '原版已核验结论'
    assert '原版需要进一步证据。' in run['result']['gaps']
    assert '候选独有的缺口。' not in run['result']['gaps']
    assert all(row['paper_id'] == 2 for row in run['result']['evidence'].values())
    compare = tasks.get_task(run['id'])['dialogue']['steps']['initial_supplement_coverage_compare']
    assert compare['decision'] == 'regression'


@pytest.mark.parametrize('action', ['local_only', 'allow_external'])
def test_external_wait_restart_and_single_resume(chat, action):
    client, state = chat
    state.update(gap=True, select_limit=1)
    result = start(client, GOAL)
    assert result['status'] == 'waiting', tasks.get_task(result['id'])
    assert result['pending']['kind'] == 'external'
    assert not state['fetches']
    calls = result['calls_used']
    tasks.recover_interrupted_tasks()
    assert load(client, result['id'])['pending'] == result['pending']
    assert reply(client, result, action).status_code == 202
    outcome = load(client, result['id'])
    assert outcome['status'] == 'partial', tasks.get_task(result['id'])
    assert outcome['result']['claims']
    assert len(state['fetches']) == (1 if action == 'allow_external' else 0)
    if action == 'local_only':
        assert outcome['calls_used'] == calls
    else:
        assert outcome['calls_used'] > calls
    assert reply(client, result, action).status_code == 409


def test_clarification_and_unsupported_claim(chat):
    client, state = chat
    first = start(client, '只用文献库里的论文')
    assert first['pending']['kind'] == 'clarify'
    assert first['pending']['question'] == '你想研究哪个主题，或比较哪些论文？'
    assert first['steps'] == ['initial_intent']
    assert reply(client, first, 'clarify', message=GOAL + '请只用已有论文。').status_code == 202
    final = load(client, first['id'])
    assert final['status'] == 'partial'
    assert final['result']['claims']
    state['dialogue_verdict'] = 'insufficient'
    rejected = start(client, GOAL + '不用搜索 arxiv。')
    assert rejected['status'] == 'partial'
    assert rejected['result']['claims'] == []
    assert not state['fetches']


@pytest.mark.parametrize('library_outcome', ['matching', 'empty', 'database_error'])
def test_complete_local_only_request_reaches_library(chat, workspace, monkeypatch, library_outcome):
    client, state = chat
    _, _, Session = workspace
    goal = '只用文献库里的论文，比较单目和双目深度估计在 Jetson 上的精度与速度，并标明实验条件和原文出处。'
    plan = proposal()
    plan['topic'] = 'Jetson 上的深度估计'
    plan['objective'] = '比较单目和双目方法的精度与速度。'
    plan['research_questions'] = ['在 Jetson 上，单目和双目深度估计的精度和速度有什么差异？']
    plan['scope'].update(start_year=None, end_year=None, year_basis='unspecified', year_evidence='',
                         requested_paper_count=None, count_evidence='')
    plan['search_queries'] = ['Jetson depth estimation']
    plan['clarification_questions'] = ['请提供可检索的文献库或确认当前已连接的文献库。']
    state['extra_schemas']['ResearchPlan'] = lambda payload: plan
    state['extra_schemas']['Intent'] = lambda payload: {
        'deliverable': 'answer', 'terms': ['Jetson', 'depth estimation'], 'clarification': None,
    }
    if library_outcome == 'matching':
        with Session.begin() as session:
            session.get(PaperRecord, 1).abstract = 'Jetson monocular and stereo depth estimation.'
    elif library_outcome == 'database_error':
        def unavailable(_):
            raise OperationalError(None, None, RuntimeError('private connection details'))
        monkeypatch.setattr(dialogue.materials, 'make_db', unavailable)

    result = start(client, goal)
    assert result['pending'] is None
    assert not state['fetches']
    assert state['requests'][0][2]['request'] == goal
    contract = json.loads(state['requests'][0][0].content)['response_format']['json_schema']['schema']
    assert contract['properties']['clarification']['anyOf'][0]['enum'] == ['research_topic', 'research_goal']
    if library_outcome == 'matching':
        assert result['status'] == 'succeeded'
        assert result['result']['paper_ids'] == [1]
        assert result['result']['claims']
    elif library_outcome == 'empty':
        assert result['status'] == 'partial'
        assert '站内文献库没有找到' in result['result']['gaps'][0]
    else:
        assert result['status'] == 'failed'
        assert result['error']['code'] == 'LIBRARY_QUERY_FAILED'
        assert 'private connection details' not in result['error']['message']


def test_shared_budget_stops_before_unreserved_call(chat, monkeypatch):
    client, state = chat
    monkeypatch.setattr(dialogue, 'CALLS', 2)
    result = start(client, GOAL)
    assert result['status'] == 'failed'
    assert result['error']['code'] == 'EXPERIMENT_BUDGET_EXHAUSTED'
    assert result['calls_used'] == len(state['requests']) == 2


@pytest.mark.parametrize('verdict,has_report', [('supported', True), ('insufficient', False)])
def test_formal_report_uses_existing_publication_gate(chat, verdict, has_report):
    client, state = chat
    state.update(deliverable='report', report_verdict=verdict)
    result = start(client, GOAL + '只使用文献库。')
    root = tasks.get_task(result['id'])
    assert result['result'].get('claims'), root
    assert result['execution_id'], (result['error'], root['dialogue'].get('inflight'))
    assert bool(result['result'].get('report_id')) is has_report, root
    if has_report:
        report = client.get('/api/v1/reviews/' + result['result']['report_id']).json()
        assert report['publication_gate']['result_id']
    else:
        assert result['result']['draft_id'].startswith('review_draft_')
        assert result['result']['stop_reason'] == 'REPORT_REVIEW_BLOCKED'
    assert any(schema == 'ReferenceClaimReview' for _, schema, _ in state['requests'])
    assert not state['fetches']


def test_restart_resumes_safe_boundary_without_repeating_completed_steps(chat, monkeypatch):
    client, state = chat
    scheduled = []
    worker = dialogue.worker
    monkeypatch.setattr(dialogue, 'worker', scheduled.append)
    queued = start(client, GOAL)
    assert scheduled == [queued['id']]
    tasks.recover_interrupted_tasks()
    stopped = load(client, queued['id'])
    assert stopped['can_resume'] and stopped['status'] == 'failed'
    monkeypatch.setattr(dialogue, 'worker', worker)
    assert reply(client, stopped, 'resume').status_code == 202
    finished = load(client, queued['id'])
    assert finished['calls_used'] == len(state['requests'])
    assert not finished['can_resume']


def test_approval_does_not_apply_to_manually_revised_scope(chat):
    client, state = chat
    state.update(gap=True, select_limit=1)
    waiting = start(client, GOAL)
    assert waiting['pending']['kind'] == 'external'
    url = '/api/v1/agent/plans/' + waiting['plan_id']
    record = client.get(url).json()
    plan = record['plan']
    plan['search_queries'] = ['another topic']
    assert client.put(url, json={'plan': plan, 'expected_revision': record['revision']}).status_code == 200
    assert reply(client, waiting, 'allow_external').status_code == 202
    outcome = load(client, waiting['id'])
    assert not state['fetches']
    assert outcome['status'] == 'partial' and outcome['result']['claims']
    assert '其他页面修改' in outcome['error']['message']



def test_report_rereads_unseen_chunks_before_publication(chat, workspace):
    client, state = chat
    _, _, Session = workspace
    with Session.begin() as session:
        document = session.get(PaperDocumentRecord, 20)
        document.content = 'Another method.' * 24
        document.content_sha256 = sha256(document.content.encode()).hexdigest()
        for index in range(6, 24):
            session.add(DocumentChunkRecord(document_id=20, chunk_index=index, text='Another method.',
                start_char=index*15, end_char=(index+1)*15, page_number=1))
    state['deliverable'] = 'report'
    result = start(client, GOAL + '只使用文献库。')
    assert result['execution_id'].startswith('execution_reread_'), result['error']
    report = client.get('/api/v1/reviews/' + result['result']['report_id']).json()
    coverage_rows = report['research_context']['reading_coverage']
    assert coverage_rows[0]['scope'] == 'supplemental'
    reading = coverage_rows[0]['reading_selection']
    assert reading['reread_evidence_ids']
    assert not set(reading['reread_evidence_ids']) & set(reading['previous_evidence_ids'])
    assert [schema for _, schema, _ in state['requests']].count('CoverageDraft') == 2

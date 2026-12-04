"""Exercise personal memory writes and recalls through authenticated research dialogue."""
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from agent import personal_memory
from agent.runtime_snapshot import fingerprint
from agent.personal_memory import AUTOMATIC_PREFIX, EXPLICIT_PREFIX, explicit_passages, grounded_brief
from api import dialogue_runs, lab_dispatch, lab_memory, tasks
from storage import lab
from test.test_lab_workspace import GOAL as BASE_GOAL, database_client, lab_http, memory_intent, workspace

RUNS = '/api/v1/agent/runs'
MEMORY = '/api/v1/memory'
GOAL = BASE_GOAL + '只使用 P1，禁止外部搜索。'


@pytest.mark.parametrize(('message', 'expected'), [
    ('请记住：之后用中文写摘要。比较实验设置。', ['请记住：之后用中文写摘要。']),
    ('请记住：\n长期研究 Jetson 上的立体视觉。', ['长期研究 Jetson 上的立体视觉。']),
    ('请记住以下几点：\n- 先核对单位\n- 再说明样本数\n还有一个临时问题。', ['- 先核对单位','- 再说明样本数']),
    ('以后都先解释术语。', ['以后都先解释术语。']),
    ('先核对单位，这一点务必记住。', ['先核对单位，这一点务必记住。']),
    ('比较中的 **同步条件** 很关键。', ['同步条件']),
    ('请不要记住这条。请记住：用中文。', ['请记住：用中文。']),
    ('如何在对话里使用「记住」？', []),
    ('请保留小数位。', []),
    ('请记住：这篇综述用英文。以后都先核对单位。', ['以后都先核对单位。']),
    ('这篇综述用英文， 请记住：以后默认中文。', ['请记住：以后默认中文。']),
])
def test_explicit_emphasis_extracts_authored_passages(message, expected):
    assert explicit_passages(message) == expected


def test_brief_preserves_sentence_boundary_and_negation():
    quote = 'Atlas 的正式报告不采用预印本。可以另存作后续阅读。'
    assert grounded_brief(quote, 'Atlas 的正式报告不采用预印本。')
    assert grounded_brief(quote, '可以另存作后续阅读。')
    assert not grounded_brief(quote, '采用预印本。')
    assert not grounded_brief(quote, 'Atlas 的正式报告不采用')


def submit(client, headers, message, **params):
    response = client.post(RUNS, headers=headers, json={'message':message, **params})
    assert response.status_code == 202, response.text
    return response.json()['task_id']


def set_consent(client, headers, *, automatic=True, explicit=False):
    endpoint = MEMORY + '/consent'
    revision = client.get(endpoint).json()['revision']
    response = client.put(endpoint, headers=headers, json={'automatic_capture':automatic,
        'compare_explicit':explicit, 'expected_revision':revision})
    assert response.status_code == 200, response.text
    return response.json()


def test_explicit_message_is_saved_before_model_and_only_for_owner(lab_http, monkeypatch):
    a, b, login, ids, state, _ = lab_http
    headers = login(a, 'alpha')
    login(b, 'bravo')
    set_consent(a, headers, automatic=False, explicit=True)
    monkeypatch.setattr(lab_memory, 'MAX_ENTRIES', 1)
    manual = a.post(MEMORY, headers=headers, json={'kind':'preference','title':'旧偏好','content':'保留小数。'})
    assert manual.status_code == 201
    state['fail_schema'] = 'Intent'
    explicit = '请记住：以后比较时写清楚实验条件。'
    task = submit(a, headers, GOAL + explicit, request_id='remember-explicit')
    assert not state['requests']
    saved = a.get(MEMORY).json()['items']
    note = next(row for row in saved if row['id'].startswith(EXPLICIT_PREFIX))
    assert len(saved) == 2 and note['note']['content'] == explicit
    assert a.get(f'{RUNS}/{task}').json()['explicit_memory_write']['ids'] == [note['id']]
    assert b.get(MEMORY).json()['items'] == []
    assert submit(a, headers, GOAL + explicit, request_id='remember-explicit') == task
    assert len(a.get(MEMORY).json()['items']) == 2
    assert note['status'] == 'pending'
    assert lab_dispatch.run_once()
    assert a.get(f'{RUNS}/{task}').json()['status'] == 'failed'
    assert note['id'] in {row['id'] for row in a.get(MEMORY).json()['items']}
    with lab.scope(lab.Actor(id=ids['alpha'], username='alpha', role='member')):
        assert lab_memory.freeze('比较实验设置')['entries'][0]['id'] == note['id']


def test_model_chooses_from_user_words_and_repeated_capture_respects_revocation(lab_http):
    a, b, login, _, state, _ = lab_http
    headers = login(a, 'alpha')
    login(b, 'bravo')
    set_consent(a, headers)
    quote = '我长期比较 Jetson 上的单目和双目深度估计。'
    rejected = '我已验证了所有模型。'
    state['extra_schemas']['MemorySelections'] = lambda body: {'selections':[
        selection(quote, topic='Jetson'),
        selection(rejected, topic='Jetson'),
        {**selection(quote, topic='Jetson'), 'message_index':1},
    ]}
    task = submit(a, headers, GOAL + quote)
    assert lab_dispatch.run_once()
    run = a.get(f'{RUNS}/{task}').json()
    assert run['status'] == 'partial' and run['result']['claims']
    assert b.get(MEMORY).json()['items'] == []
    note, = a.get(MEMORY).json()['items']
    assert note['id'].startswith(AUTOMATIC_PREFIX) and note['note']['content'] == quote
    calls = [(request, payload) for request, schema, payload in state['requests'] if schema == 'MemorySelections']
    assert len(calls) == 1 and calls[0][1] == {'messages':[{'message_index':0,'text':GOAL+quote}]}
    assert a.get(f'/api/v1/tasks/{task}').json()['automatic_memory_write']['ids'] == [note['id']]
    assert a.post(f'{MEMORY}/{note["id"]}/revoke', headers=headers, json={'expected_revision':1}).status_code == 200
    again = submit(a, headers, GOAL + quote)
    assert lab_dispatch.run_once()
    assert a.get(f'{RUNS}/{again}').json()['status'] == 'partial'
    assert [item['status'] for item in a.get(MEMORY).json()['items']] == ['revoked']


def test_automatic_model_failure_keeps_research_and_explicit_note(lab_http):
    a, _, login, _, state, _ = lab_http
    headers = login(a, 'alpha')
    set_consent(a, headers)
    state['fail_schema'] = 'MemorySelections'
    task = submit(a, headers, GOAL+'请记住：回答时先注明单位。')
    assert lab_dispatch.run_once()
    run = a.get(f'{RUNS}/{task}').json()
    assert run['status'] == 'partial' and run['result']['claims'] and run['error'] is None
    assert len(run['explicit_memory_write']['ids']) == 1
    record = a.get(f'/api/v1/tasks/{task}').json()
    assert record['automatic_memory_write']['status'] == 'failed'
    assert [call['operation'] for call in record['model_requests']].count('dialogue_memory_capture') == 0
    assert len(a.get(MEMORY).json()['items']) == 1


def test_explicit_clarification_is_saved_before_resume(lab_http):
    a, _, login, ids, state, _ = lab_http
    headers = login(a, 'alpha')
    set_consent(a, headers, automatic=False, explicit=True)
    state['extra_schemas']['Intent'] = lambda body: {
        'deliverable':'answer', 'terms':['robot vision'], 'clarification':'research_topic'}
    task = submit(a, headers, '只用文献库。')
    assert lab_dispatch.run_once()
    path = f'{RUNS}/{task}'
    pending = a.get(path).json()['pending']
    response = a.post(path+'/reply', headers=headers, json={
        'action':'clarify', 'prompt_id':pending['id'], 'message':GOAL+'请记住：我在研究低延迟视觉。'})
    assert response.status_code == 202, response.text
    note, = a.get(MEMORY).json()['items']
    assert note['note']['content'] == '请记住：我在研究低延迟视觉。'
    # The first worker may finish its memory check after the reply is queued.
    with lab.scope(lab.Actor(ids['alpha'], 'alpha', 'member')):
        tasks.update_task(task, memory_check_pending=False)
        assert dialogue_runs.claim(task)['memory_check_pending']


def test_explicit_credentials_are_not_written_to_memory(lab_http):
    a, _, login, _, state, _ = lab_http
    headers = login(a, 'alpha')
    message = GOAL + '请记住：测试密码是 demo-sensitive-value。请记住：先说明实验条件。'
    task = submit(a, headers, message)
    note, = a.get(MEMORY).json()['items']
    assert note['note']['content'] == '请记住：先说明实验条件。'
    assert a.get(f'{RUNS}/{task}').json()['explicit_memory_write']['withheld'] == 1
    assert lab_dispatch.run_once()
    assert 'MemorySelections' not in [schema for _, schema, _ in state['requests']]


def original_preference(client, headers):
    note = {'kind':'preference', 'title':'长期综述语言', 'content':'以后综述默认用中文。'}
    response = client.post(MEMORY, headers=headers, json=note)
    assert response.status_code == 201
    return response.json()


def relation(candidate, reference, kind, *, reference_type='memory'):
    return {'candidate_index':candidate, 'reference_type':reference_type,
            'reference_index':reference, 'relation':kind}


def selection(quote, *, kind='progress', topic='Atlas', brief=''):
    return {'message_index':0, 'quote':quote, 'brief':brief, 'kind':kind, 'title':topic, 'topics':[topic]}


@pytest.mark.parametrize(('action', 'explicit'), [
    ('memory_this_dialogue', True),
    ('memory_update', False),
    ('stale_then_this_dialogue', True),
])
def test_dialogue_conflict_requires_owner_decision(lab_http, action, explicit):
    a, b, login, _, state, _ = lab_http
    headers, other = login(a, 'alpha'), login(b, 'bravo')
    set_consent(a, headers, automatic=not explicit, explicit=explicit)
    old = original_preference(a, headers)
    quote = '请记住：以后综述默认改用英文。' if explicit else '我长期用英文写综述。'
    state['extra_schemas']['MemoryMatches'] = lambda body: {'matches':[
        relation(i, j, 'conflict')
        for i, item in enumerate(body['candidates']) for j, prior in enumerate(body['memories'])
        if item['text'] == quote and prior['text'] == old['note']['content']]}
    if not explicit:
        state['extra_schemas']['MemorySelections'] = lambda body: {'selections':[
            selection(quote, kind='preference', topic='综述语言')]}
    task_id = submit(a, headers, GOAL + quote)
    assert lab_dispatch.run_once()
    path = f'{RUNS}/{task_id}'
    run = a.get(path).json()
    assert run['result']['claims'] and not run['memory_check_pending']
    conflict, = run['memory_conflicts']
    assert conflict['incoming'] == quote and conflict['previous'] == [old['note']['content']]
    assert [item['id'] for item in a.get(MEMORY).json()['items'] if item['status'] == 'active'] == [old['id']]
    if action == 'stale_then_this_dialogue':
        changed = {**old['note'], 'title':'已编辑的长期综述语言'}
        assert a.patch(f'{MEMORY}/{old["id"]}', headers=headers, json={
            'expected_revision':old['revision'], 'status':'active', 'note':changed}).status_code == 200
        refused = a.post(path+'/reply', headers=headers, json={'action':'memory_update','prompt_id':conflict['id']})
        assert refused.status_code == 409
        assert a.get(path).json()['memory_conflicts'][0]['decision'] is None
        action = 'memory_this_dialogue'
    body = {'action':action, 'prompt_id':conflict['id']}
    assert b.post(path+'/reply', headers=other, json=body).status_code == 404
    assert a.post(path+'/reply', headers=headers, json=body).status_code == 202
    updated = a.get(path).json()
    assert not lab_dispatch.run_once() and updated['result'] == run['result']
    assert updated['memory_conflicts'][0]['decision'] == ('this_dialogue' if explicit else 'update')
    active, = [item for item in a.get(MEMORY).json()['items'] if item['status'] == 'active']
    assert active['note']['content'] == (old['note']['content'] if explicit else quote)
    assert a.post(path+'/reply', headers=headers, json=body).status_code == 409


def test_clear_current_only_clause_is_never_a_long_term_candidate(lab_http):
    a, _, login, _, state, _ = lab_http
    headers = login(a, 'alpha')
    set_consent(a, headers)
    old = original_preference(a, headers)
    local = '请记住：这篇综述用英文。'
    state['extra_schemas']['MemorySelections'] = lambda body: {'selections':[
        selection('这篇综述用英文。', kind='preference', topic='综述语言')]}
    task_id = submit(a, headers, GOAL + local, use_personal_memory=True)
    assert lab_dispatch.run_once()
    run = a.get(f'{RUNS}/{task_id}').json()
    assert run['memory_conflicts'] == [] and run['messages'][0]['text'].endswith(local)
    calls = [payload for _, schema, payload in state['requests'] if schema == 'MemorySelections']
    assert calls and all(local not in item['text'] for call in calls for item in call['messages'])
    assert a.get(MEMORY).json()['items'] == [old]


def test_ordinary_memory_deduplicates_against_saved_notes_and_same_message(lab_http):
    a, _, login, _, state, _ = lab_http
    headers = login(a, 'alpha')
    set_consent(a, headers)
    old = original_preference(a, headers)
    same_as_old = '我的综述通常用中文写。'
    first = '我习惯在图表中注明测量单位。'
    same_as_first = '给图和表标上测量单位是我的习惯。'
    state['extra_schemas']['MemorySelections'] = lambda body: {'selections':[
        selection(text, kind='preference', topic='写作') for text in [same_as_first, same_as_old, first]]}

    def compare(body):
        assert [item['text'] for item in body['candidates']] == [same_as_old, first, same_as_first]
        assert [item['text'] for item in body['memories']] == [old['note']['content']]
        return {'matches':[relation(0, 0, 'duplicate'), relation(2, 1, 'duplicate', reference_type='candidate')]}

    state['extra_schemas']['MemoryMatches'] = compare
    task = submit(a, headers, GOAL + same_as_old + first + same_as_first)
    assert lab_dispatch.run_once()
    memory = {row['id']:row for row in a.get(MEMORY).json()['items']}
    assert memory.pop(old['id']) == old
    added, = memory.values()
    assert added['note']['content'] == first
    assert a.get(f'{RUNS}/{task}').json()['memory_conflicts'] == []
    assert sum(schema == 'MemoryMatches' for _, schema, _ in state['requests']) == 1


def test_progress_updates_same_record_without_changing_frozen_context(lab_http):
    a, _, login, ids, state, _ = lab_http
    headers = login(a, 'alpha')
    set_consent(a, headers)
    first = 'Atlas 的论文筛选已完成初筛。'
    next_step = 'Atlas 的论文筛选已完成全文筛选。'
    latest = 'Atlas 的论文筛选已完成最终纳入。'
    stale = '上周 Atlas 的论文筛选还处在标题筛选阶段。'
    unrelated = 'Atlas 的硬件测试已完成第一轮。'
    state['extra_schemas']['MemorySelections'] = lambda body: {'selections':[selection(first)]}
    submit(a, headers, GOAL + first)
    assert lab_dispatch.run_once()
    old, = a.get(MEMORY).json()['items']
    actor = lab.Actor(ids['alpha'], 'alpha', 'member')
    with lab.scope(actor):
        frozen = lab_memory.freeze('Atlas')
    state['extra_schemas']['MemorySelections'] = lambda body: {'selections':[
        selection(text) for text in [next_step, latest, stale]]}
    state['extra_schemas']['MemoryMatches'] = lambda body: {'matches':[
        relation(0, 0, 'progress_update'), relation(1, 0, 'progress_update', reference_type='candidate'),
        relation(2, 1, 'outdated_progress', reference_type='candidate')]}
    task = submit(a, headers, GOAL + next_step + latest + stale)
    assert lab_dispatch.run_once()
    revised, = a.get(MEMORY).json()['items']
    assert revised['id'] == old['id'] and revised['revision'] == 2
    assert revised['note']['content'] == latest and revised['status'] == 'active'
    assert a.get(f'{RUNS}/{task}').json()['memory_conflicts'] == []
    with lab.scope(actor):
        assert lab_memory.freeze('Atlas')['entries'][0]['revision'] == 2
        assert lab_memory.prompt_context(frozen)[0]['content'] == first
    state['extra_schemas']['MemorySelections'] = lambda body: {'selections':[selection(stale), selection(unrelated)]}
    state['extra_schemas']['MemoryMatches'] = lambda body: {'matches':[relation(0, 0, 'outdated_progress')]}
    submit(a, headers, GOAL + stale + unrelated)
    assert lab_dispatch.run_once()
    assert {row['note']['content'] for row in a.get(MEMORY).json()['items']} == {latest, unrelated}


def test_ordinary_progress_keeps_a_manually_edited_record(lab_http):
    a, _, login, _, state, _ = lab_http
    headers = login(a, 'alpha')
    set_consent(a, headers)
    first = 'Atlas 的论文筛选已完成初筛。'
    updated = 'Atlas 的论文筛选已完成全文筛选。'
    state['extra_schemas']['MemorySelections'] = lambda body: {'selections':[selection(first)]}
    submit(a, headers, GOAL + first)
    assert lab_dispatch.run_once()
    old, = a.get(MEMORY).json()['items']
    response = a.patch(f'{MEMORY}/{old["id"]}', headers=headers, json={'expected_revision':old['revision'],
        'status':'active', 'note':{**old['note'], 'title':'人工校对的初筛'}})
    assert response.status_code == 200
    state['extra_schemas']['MemorySelections'] = lambda body: {'selections':[selection(updated)]}
    state['extra_schemas']['MemoryMatches'] = lambda body: {'matches':[relation(0, 0, 'progress_update')]}
    submit(a, headers, GOAL + updated)
    assert lab_dispatch.run_once()
    rows = {row['id']:row for row in a.get(MEMORY).json()['items']}
    assert rows.pop(old['id']) == response.json()
    assert [row['note']['content'] for row in rows.values()] == [updated]


def test_on_demand_recall_uses_brief_and_opens_fixed_original_only_when_requested(lab_http, monkeypatch):
    a, b, login, _, state, _ = lab_http
    headers, other = login(a, 'alpha'), login(b, 'bravo')
    set_consent(a, headers)
    brief = 'Atlas 已完成全文筛选。'
    original = brief + 'Atlas 排除未说明纳入样本来源的研究。' * 9
    state['extra_schemas']['MemorySelections'] = lambda body: {'selections':[selection(original, brief=brief)]}
    submit(a, headers, GOAL + original)
    assert lab_dispatch.run_once()
    saved, = a.get(MEMORY).json()['items']
    assert saved['note']['content'] == original and '_brief' not in saved['note']
    state['extra_schemas']['MemorySelections'] = lambda body: {'selections':[]}

    full_reads = []
    metadata_reads = []
    read_full, read_metadata = lab_memory.prompt_context, lab_memory.recall_rows

    def record_full(snapshot, **kwargs):
        if snapshot and snapshot['entries'] and not kwargs.get('public'):
            full_reads.append(snapshot['entries'][0]['revision'])
        return read_full(snapshot, **kwargs)

    def record_metadata(*args):
        metadata_reads.append(True)
        return read_metadata(*args)

    monkeypatch.setattr(lab_memory, 'prompt_context', record_full)
    monkeypatch.setattr(lab_memory, 'recall_rows', record_metadata)
    unrelated = submit(a, headers, GOAL+'什么是立体匹配？', use_personal_memory=True)
    assert lab_dispatch.run_once()
    run = a.get(f'{RUNS}/{unrelated}').json()
    assert run['personal_memory']['entries'] == [] and run['memory_input_tokens_estimate'] == 0
    assert not full_reads and not metadata_reads

    state['extra_schemas']['MemoryIntent'] = lambda body:memory_intent('research', 'Atlas')
    resume = submit(a, headers, GOAL+'继续 Atlas 的筛选。', use_personal_memory=True)
    assert lab_dispatch.run_once()
    run = a.get(f'{RUNS}/{resume}').json()
    used = [(schema, payload['personal_memory']) for _, schema, payload in state['requests']
            if 'personal_memory' in payload]
    assert [schema for schema, _ in used] == ['ResearchPlan', 'Answer']
    assert all(notes == [{'kind':'progress','title':'Atlas','content':brief}] for _, notes in used)
    assert metadata_reads and not full_reads
    assert run['personal_memory']['entries'][0]['sha256'] == saved['sha256']
    original_note = {key:saved['note'][key] for key in ('kind','title','content')}
    baseline = len(used) * lab_memory.personal_usage(run['personal_memory'], [original_note])[
        'personal_memory_input_tokens_estimate']
    assert 0 < run['memory_input_tokens_estimate'] < baseline

    state['extra_schemas']['MemoryIntent'] = lambda body:memory_intent('original', 'Atlas')
    lookup = submit(a, headers, 'Atlas 当时的排除条件是什么？', use_personal_memory=True)
    assert a.patch(f'{MEMORY}/{saved["id"]}', headers=headers, json={'expected_revision':1, 'status':'active',
        'note':{**saved['note'], 'content':'Atlas 已进入复核阶段。'}}).status_code == 200
    assert lab_dispatch.run_once()
    assert not full_reads
    path = f'{RUNS}/{lookup}'
    expanded = a.get(path).json()
    assert expanded['result']['memory_lookup'] and expanded['memory_originals'] == [original_note]
    assert expanded['personal_memory']['entries'][0]['revision'] == 1
    assert expanded['calls_used'] == 1 and expanded['memory_input_tokens_estimate'] == 0
    assert full_reads == [1]
    assert original not in a.get(f'/api/v1/tasks/{lookup}').text
    assert b.get(path).status_code == 404
    assert a.post(f'{MEMORY}/{saved["id"]}/revoke', headers=headers, json={'expected_revision':2}).status_code == 200
    after = a.get(path).json()
    assert after['memory_originals'] == [] and after['memory_originals_error']


def local_timestamp(day, hour=0, minute=0):
    return datetime(2026, 11, day, hour, minute, tzinfo=ZoneInfo('Asia/Shanghai')).timestamp()


def test_relative_memory_dates_use_a_frozen_local_calendar():
    anchor = local_timestamp(30, 0, 30)
    clock = personal_memory.memory_clock(anchor, 'Asia/Shanghai')
    assert personal_memory.recall_time({'period':'last_week'}, clock) == {
        'kind':'as_of','date':'2026-11-29','timezone':'Asia/Shanghai','before':local_timestamp(30)}
    assert personal_memory.recall_time({'period':'yesterday'}, clock)['date'] == '2026-11-29'
    assert personal_memory.recall_time({'period':'last_month'}, clock)['date'] == '2026-10-31'
    assert personal_memory.recall_time({'period':'date','date':'2026-11-30'}, clock)['before'] == anchor
    assert personal_memory.recall_time({'period':'date','date':'2026-12-01'}, clock) is None
    assert personal_memory.recall_time({'period':'date','date':'2026-11-31'}, clock) is None


def test_temporal_memory_reads_current_status_then_expands_as_of_version(lab_http, monkeypatch):
    a, b, login, _, state, _ = lab_http
    headers, other = login(a, 'alpha'), login(b, 'bravo')
    anchor = local_timestamp(30, 0, 30)
    clock = personal_memory.memory_clock
    monkeypatch.setattr(personal_memory, 'memory_clock', lambda _, zone:clock(anchor, zone))
    zone = {'use_personal_memory':True,'memory_timezone':'Asia/Shanghai'}
    now = local_timestamp(20, 9)
    monkeypatch.setattr(lab_memory, 'time', lambda:now)
    initial = 'Atlas 完成初筛。'
    last_week = 'Atlas 完成全文筛选。'
    final = 'Atlas 完成最终纳入。'
    body = {'kind':'progress','title':'Atlas 筛选','topics':['atlas'],'content':initial}
    created = a.post(MEMORY, headers=headers, json=body)
    assert created.status_code == 201
    address = f'{MEMORY}/{created.json()["id"]}'
    assert a.post(MEMORY, headers=headers, json={**body,'kind':'hypothesis',
        'content':'Atlas 的一个待验证假设。'}).status_code == 201

    def edit(revision, content, status='active'):
        response = a.patch(address, headers=headers, json={
            'expected_revision':revision, 'status':status, 'note':{**body,'content':content}})
        assert response.status_code == 200, response.text
        return response.json()

    now = local_timestamp(29, 23, 45)
    older = edit(1, last_week)
    now = local_timestamp(30, 0, 10)
    latest = edit(2, final)
    now = anchor

    state['extra_schemas']['MemoryIntent'] = lambda body:memory_intent('status', 'Atlas')
    current = submit(a, headers, 'Atlas 现在做到哪一步？', **zone)
    assert lab_dispatch.run_once()
    result = a.get(f'{RUNS}/{current}').json()
    assert result['memory_summaries'][0]['content'] == final
    assert result['personal_memory']['entries'][0]['sha256'] == latest['sha256']
    assert 'memory_originals' not in result and result['calls_used'] == 1

    state['extra_schemas']['MemoryIntent'] = lambda body:memory_intent('status', 'Atlas', period='last_week')
    past = submit(a, headers, 'Atlas 上周做到哪一步？', **zone)
    now = local_timestamp(30, 0, 45)
    edit(3, 'Atlas 已开始撰写报告。')
    assert lab_dispatch.run_once()
    path = f'{RUNS}/{past}'
    result = a.get(path).json()
    assert result['personal_memory']['time']['date'] == '2026-11-29'
    reference, = result['personal_memory']['entries']
    assert reference['revision'] == 2 and reference['sha256'] == older['sha256']
    assert reference['recorded_at'] == local_timestamp(29, 23, 45)
    assert result['memory_summaries'][0]['content'] == last_week
    assert result['calls_used'] == 1 and result['memory_input_tokens_estimate'] == 0
    originals = path+'/memory-originals'
    assert a.get(originals).json()['items'][0]['content'] == last_week
    assert b.get(originals).status_code == 404

    state['extra_schemas']['MemoryIntent'] = lambda body:memory_intent('original', 'Atlas', period='previous')
    previous = submit(a, headers, 'Atlas 上一个版本的原话是什么？', **zone)
    assert lab_dispatch.run_once()
    previous_run = a.get(f'{RUNS}/{previous}').json()
    assert previous_run['memory_originals'][0]['content'] == final
    assert all(payload['memory_clock'] == {'local_date':'2026-11-30','timezone':'Asia/Shanghai'}
               for _, schema, payload in state['requests'] if schema == 'MemoryIntent')

    state['extra_schemas']['MemoryIntent'] = lambda body:memory_intent('original', 'Atlas',
        period='date', date='2026-11-19')
    none = submit(a, headers, 'Atlas 11 月 19 日的原话是什么？', **zone)
    assert lab_dispatch.run_once()
    no_result = a.get(f'{RUNS}/{none}').json()
    assert no_result['memory_originals'] == [] and '没有找到' in no_result['result']['message']
    assert {schema for _, schema, _ in state['requests']} == {'MemoryIntent'}

    assert a.post(address+'/revoke', headers=headers, json={'expected_revision':4}).status_code == 200
    assert a.get(originals).status_code == 409
    assert a.get(path).json()['memory_summaries'] == []
    assert a.get(f'{RUNS}/{previous}').json()['memory_originals'] == []


def test_historical_recall_preserves_legacy_active_revisions_and_blocks_previous_access_epoch(lab_http, monkeypatch):
    a, _, login, ids, _, session = lab_http
    headers = login(a, 'alpha')
    now = local_timestamp(20, 9)
    monkeypatch.setattr(lab_memory, 'time', lambda:now)
    note = {'kind':'progress','title':'Atlas 筛选','topics':['atlas'],'content':'Atlas 已完成初筛。'}
    created = a.post(MEMORY, headers=headers, json=note)
    assert created.status_code == 201
    identifier = created.json()['id']
    with session.begin() as db:
        legacy = db.get(lab.MemoryRevision, (identifier, 1))
        legacy.payload = {key:value for key, value in legacy.payload.items() if key != '_access_epoch'}
        legacy.content_sha256 = fingerprint(legacy.payload)

    def edit(expected, content, status):
        response = a.patch(f'{MEMORY}/{identifier}', headers=headers, json={
            'expected_revision':expected,'status':status,'note':{**note,'content':content}})
        assert response.status_code == 200, response.text

    actor = lab.Actor(ids['alpha'], 'alpha', 'member')
    now = local_timestamp(21, 9)
    edit(1, 'Atlas 已完成全文筛选。', 'active')
    previous = {'kind':'previous','timezone':'Asia/Shanghai'}
    with lab.scope(actor):
        entries = lab_memory.capture_personal_catalogue()
        snapshot = lab_memory.select_personal_recall(entries, 'status', 'Atlas', ['atlas'], previous)
        assert snapshot['entries'][0]['revision'] == 1
        assert lab_memory.personal_recall_context(snapshot, original=True)[0]['content'] == note['content']

    now = local_timestamp(22, 9)
    edit(2, '仅停用期间的内容。', 'disabled')
    edit(3, 'Atlas 已重新开启。', 'active')
    with lab.scope(actor):
        entries = lab_memory.capture_personal_catalogue()
        assert lab_memory.select_personal_recall(entries, 'status', 'Atlas', ['atlas'], previous)['entries'] == []
        with pytest.raises(lab_memory.MemoryUnavailable):
            lab_memory.personal_recall_context(snapshot, original=True)
    now = local_timestamp(23, 9)
    edit(4, 'Atlas 已开始复核。', 'active')
    with lab.scope(actor):
        entries = lab_memory.capture_personal_catalogue()
        resumed = lab_memory.select_personal_recall(entries, 'status', 'Atlas', ['atlas'], previous)
        assert resumed['entries'][0]['revision'] == 4


def test_unclear_memory_time_is_confirmed_in_dialogue(lab_http):
    a, _, login, _, state, _ = lab_http
    headers = login(a, 'alpha')
    state['extra_schemas']['MemoryIntent'] = lambda body:memory_intent(
        'status', 'Atlas', period='last_week' if '上周' in body['request'] else 'unclear')
    task = submit(a, headers, 'Atlas 以前的筛选进度是什么？', use_personal_memory=True)
    assert lab_dispatch.run_once()
    path = f'{RUNS}/{task}'
    waiting = a.get(path).json()
    assert waiting['status'] == 'waiting' and '哪个日期' in waiting['pending']['question']
    assert waiting['personal_memory'] is None
    response = a.post(path+'/reply', headers=headers, json={
        'action':'clarify','prompt_id':waiting['pending']['id'],'message':'查上周。'})
    assert response.status_code == 202, response.text
    assert lab_dispatch.run_once()
    result = a.get(path).json()
    assert result['status'] == 'succeeded' and result['result']['memory_lookup']
    assert result['personal_memory']['time']['kind'] == 'as_of'
    assert result['memory_summaries'] == [] and result['calls_used'] == 2


@pytest.mark.parametrize('automatic,recall', [(False,False),(False,True),(True,False),(True,True)])
def test_capture_and_recall_consent_are_independent(lab_http, automatic, recall):
    a, b, login, _, state, _ = lab_http
    headers, other = login(a, 'alpha'), login(b, 'bravo')
    assert a.get(MEMORY+'/consent').json() == {
        'automatic_capture':False,'compare_explicit':False,'revision':0}
    if automatic:
        set_consent(a, headers)
    assert not b.get(MEMORY+'/consent', headers=other).json()['automatic_capture']
    original_preference(a, headers)
    state['extra_schemas']['MemoryIntent'] = lambda _:memory_intent('preference')
    quote = 'Atlas 的筛选工作进入人工复核。'
    state['extra_schemas']['MemorySelections'] = lambda _: {'selections':[selection(quote)]}
    task = submit(a, headers, GOAL+quote, use_personal_memory=recall)
    assert lab_dispatch.run_once()
    schemas = [schema for _, schema, _ in state['requests']]
    assert ('MemorySelections' in schemas) == automatic
    assert ('MemoryMatches' in schemas) == automatic
    assert any('personal_memory' in body for _, _, body in state['requests']) == recall
    assert any(row['note']['content'] == quote for row in a.get(MEMORY).json()['items']) == automatic
    assert a.get(f'{RUNS}/{task}').json()['result']['claims']


def test_revoking_capture_invalidates_queued_and_inflight_capture(lab_http):
    a, _, login, _, state, _ = lab_http
    headers = login(a, 'alpha')
    original_preference(a, headers)
    quote = 'Atlas 的筛选工作进入人工复核。'
    set_consent(a, headers)
    queued = submit(a, headers, GOAL+quote)
    set_consent(a, headers, automatic=False)
    set_consent(a, headers)
    assert lab_dispatch.run_once()
    assert 'MemorySelections' not in [schema for _, schema, _ in state['requests']]
    assert a.get(f'{RUNS}/{queued}').json()['result']['claims']

    def revoke_during_extraction(_):
        set_consent(a, headers, automatic=False)
        return {'selections':[selection(quote)]}

    state['extra_schemas']['MemorySelections'] = revoke_during_extraction
    inflight = submit(a, headers, GOAL+quote)
    assert lab_dispatch.run_once()
    assert 'MemorySelections' in [schema for _, schema, _ in state['requests']]
    assert 'MemoryMatches' not in [schema for _, schema, _ in state['requests']]
    assert a.get(f'{RUNS}/{inflight}').json()['result']['claims']
    assert len(a.get(MEMORY).json()['items']) == 1


def test_explicit_note_is_saved_without_sending_old_memories_by_default(lab_http):
    a, _, login, _, state, _ = lab_http
    headers = login(a, 'alpha')
    old = original_preference(a, headers)
    explicit = '请记住：以后综述默认改用英文。'
    task = submit(a, headers, GOAL+explicit)
    assert lab_dispatch.run_once()
    items = a.get(MEMORY).json()['items']
    pending, = [row for row in items if row['status'] == 'pending']
    assert pending['note']['content'] == explicit
    assert old in items
    assert not {'MemorySelections','MemoryMatches'} & {schema for _, schema, _ in state['requests']}
    assert a.get(f'{RUNS}/{task}').json()['explicit_memory_write']['pending_ids'] == [pending['id']]

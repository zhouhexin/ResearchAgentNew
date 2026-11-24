"""真实业务发布入口、隔离数据库与受控模型；不把模型标签当人工金标。"""
from copy import deepcopy
import json
import pytest
from fastapi import BackgroundTasks
from api import reviews, tasks, report_checks, review_drafts
from api.review_results import complete_review
from evaluation.report_export import handoff
from storage.research_experiments import get
from test.test_research_runtime_provenance import workspace
from test.test_api_documents import client as database_client
from test.test_api_analyses import client as analysis_client, model as analysis_model
from test.test_api_reviews import client, model, generate
from test.test_report_checks import permission, requirements


def test_review_is_mandatory_and_unsupported_draft_is_not_published(client,model):
    model['review_verdict']='insufficient'
    task=generate(client)
    assert task['status']=='failed' and task['result_id'] is None
    assert task['error']['code']=='REPORT_REVIEW_BLOCKED',task
    assert model['calls']==model['review_calls']==1
    source=review_drafts.load(task['draft_id'])
    assert source['generation_status']=='validated'
    assert client.get('/api/v1/reviews/drafts/'+source['id']).status_code==200
    assert client.get('/api/v1/reviews/'+source['id']).status_code==404
    assert client.get('/api/v1/reviews/'+source['id']+'/files/md').status_code==404
    with tasks.connection() as db:assert db.execute('SELECT count(*) FROM reviews').fetchone()[0]==0
    fake=deepcopy(source);fake['publication_gate']={'passed':True}
    with pytest.raises(review_drafts.PublicationBlocked):complete_review(task['id'],fake,'fake','fake')
    result=report_checks.detail(source['id'],task['publication_check_id'])
    exported=handoff(source['id'],[result['id']],permission(),requirements())
    assert exported['issues'] and not exported['human_review_completed']


def test_success_has_verified_gate_and_original_draft_link(client,model):
    task=generate(client)
    assert task['status']=='succeeded' and model['review_calls']==1
    value=reviews.get_review(task['result_id'])
    assert value['publication_gate']['policy']==review_drafts.POLICY
    assert value['draft_source_id']==task['draft_id']
    review_drafts.verify_gate(value)
    assert value['publication_gate']['result_id'] in client.get('/api/v1/reviews/'+value['id']+'/files/md').text
    audit=report_checks.detail(value['id'],value['publication_gate']['result_id'])
    assert audit['complete'] and not audit['human_review_completed']
    assert audit['id'] in {r['result_id'] for r in report_checks.history(value['id'])['items']}


def test_review_retry_uses_same_budget_without_regenerating_and_publication_is_idempotent(client,model):
    model['review_exception']=RuntimeError('controlled review outage')
    first=generate(client)
    assert first['status']=='failed' and first['result_id'] is None
    original=review_drafts.load(first['draft_id'])
    model['review_exception']=None
    response=client.post('/api/v1/reviews/drafts/'+first['draft_id']+'/publish')
    assert response.status_code==202,response.text
    resumed=tasks.get_task(response.json()['task_id'])
    assert resumed['status']=='succeeded',resumed
    assert model['calls']==1 and model['review_calls']==2
    assert tasks.get_task(first['id'])['status']=='failed'
    result=report_checks.detail(first['draft_id'],resumed['publication_check_id'])
    assert result['usage']['calls_reserved']==2
    assert review_drafts.load(first['draft_id'])==original
    again=client.post('/api/v1/reviews/drafts/'+first['draft_id']+'/publish')
    repeated=tasks.get_task(again.json()['task_id'])
    assert repeated['result_id']==resumed['result_id']
    assert model['calls']==1 and model['review_calls']==2
    with tasks.connection() as db:assert db.execute('SELECT count(*) FROM reviews').fetchone()[0]==1


def test_generation_failure_has_replay_and_direct_evolution_handoff_without_report_id(client,model):
    model['mode']='single_comparison_claim'
    failed=generate(client)
    assert failed['status']=='failed' and failed['result_id'] is None
    assert not model.get('review_calls')
    source=review_drafts.load(failed['draft_id'])
    assert source['generation_status']=='failed' and source['draft']
    assert source['synthesis_request']==failed['synthesis_request']
    assert client.post('/api/v1/reviews/drafts/'+source['id']+'/publish').status_code==422
    denied=permission(False)
    from agent.runtime_snapshot import RuntimeUnavailable
    with pytest.raises(RuntimeUnavailable):handoff(source['id'],[],denied,requirements())
    exported=handoff(source['id'],[],permission(),requirements())
    case=get(exported['dataset_artifact_id'],'task_dataset')['cases'][0]
    assert case['review_request']==source['synthesis_request'] and case['source_feedback']['issues']
    assert not exported['experiment_started'] and exported['production_decision']=='retain_baseline'
    model['mode']='valid'
    response=client.post('/api/v1/reviews/'+source['id']+'/checks',json={'kind':'original_replay'})
    assert response.status_code==202,response.text
    checked=tasks.get_task(response.json()['task_id'])
    assert checked['status']=='succeeded',checked
    result=report_checks.detail(source['id'],checked['result_id'])
    assert result['items'][0]['result']['mode']=='frozen_original_protocol'
    assert not result['items'][0]['result']['same_draft']
    assert review_drafts.load(source['id'])==source and tasks.get_task(failed['id'])['status']=='failed'
    assert client.get('/api/v1/reviews/'+source['id']+'/files/md').status_code==404
    with tasks.connection() as db:assert db.execute('SELECT count(*) FROM reviews').fetchone()[0]==0


def test_exhausted_review_budget_does_not_reset_on_resume(client,model,monkeypatch):
    monkeypatch.setenv('REPORT_REVIEW_MAX_CALLS','1')
    model['review_exception']=RuntimeError('controlled failure')
    failed=generate(client)
    assert failed['status']=='failed'
    model['review_exception']=None
    monkeypatch.setenv('REPORT_REVIEW_MAX_CALLS','100')
    response=client.post('/api/v1/reviews/drafts/'+failed['draft_id']+'/publish')
    task=tasks.get_task(response.json()['task_id'])
    assert task['status']=='failed' and task['result_id'] is None
    assert model['calls']==model['review_calls']==1
    assert report_checks.detail(failed['draft_id'],task['publication_check_id'])['stop_error']['code']=='EXPERIMENT_BUDGET_EXHAUSTED'


def test_supported_with_contradicting_evidence_does_not_pass_publication(client,model):
    model['review_relation']='contradicts'
    task=generate(client)
    assert task['status']=='failed' and task['error']['code']=='REPORT_REVIEW_BLOCKED'
    result=report_checks.detail(task['draft_id'],task['publication_check_id'])
    assert result['items'][0]['result']['review']['verdict']=='supported'
    assert result['items'][0]['result']['diagnostics']


def test_storage_entry_cannot_bypass_review_by_omitting_request(client,model):
    task=generate(client)
    with pytest.raises(review_drafts.PublicationBlocked):
        complete_review(task['id'], {'draft':{},'paper_ids':[1,3]}, 'fake','fake')


def test_cli_file_inputs_use_the_same_mandatory_publication_gate(client,model,tmp_path,monkeypatch):
    import run_literature_review as cli
    from api import documents
    monkeypatch.setattr('review.db_guard.make_db', documents.make_db)
    snapshots,_=reviews.prepare_selection(reviews.ReviewSelection(paper_ids=[1,3]))
    files=[]
    for i,s in enumerate(snapshots):
        path=tmp_path/f'analysis_{i}.json';path.write_text(json.dumps(s));files.append(str(path))
    out=tmp_path/'export'
    monkeypatch.setattr('sys.argv',['run_literature_review.py',*files,'--out',str(out),'--topic','方法比较'])
    cli.main()
    assert model['calls']==model['review_calls']==1
    assert json.loads((out/'literature_review.json').read_text())['title']
    provenance=json.loads((out/'literature_review_provenance.json').read_text())
    review_drafts.verify_gate(provenance)
    assert provenance['input_snapshots'] and (out/'literature_review.md').exists()
    assert all(key.startswith('file_snapshot_') for key in provenance['analysis_ids'])


@pytest.fixture
def planned(workspace):
    return workspace


def test_resumed_publication_adds_plan_branch_without_rewriting_original_failure(planned):
    from test.test_research_runtime_provenance import begin,post
    client,state,_,=planned
    from api import review_drafts
    client.app.include_router(review_drafts.router)
    planning,search=begin(client)
    response,executed=post(client,f'/api/v1/agent/plans/{planning["result_id"]}/executions',{
        'expected_revision':1,'search_run_id':search['id'],
        'candidate_ids':[c['candidate_id'] for c in search['candidates']]})
    assert executed['status']=='succeeded'
    base=f'/api/v1/agent/plans/{planning["result_id"]}/executions/{response["execution_id"]}'
    state['verdict']='insufficient'
    original,failed=post(client,base+'/reports',{'research_question':'方法怎样比较？','comparison_dimensions':['方法']})
    assert failed['status']=='failed'
    records=client.get(base+'/reports').json()['items']
    generation=tasks.get_task(records[0]['review_task_id'])
    assert generation['draft_id']
    # 将第一次检查明确保留为不支持；其成功缓存不能被重复调用消掉。
    # 另一个真实执行失败的审查场景用于原预算续跑和计划分支恢复。
    state['verdict']='supported'
    state['fail_schema']='ReferenceClaimReview'
    _,second=post(client,base+'/reports',{'research_question':'实验条件怎样比较？','comparison_dimensions':['条件']})
    assert second['status']=='failed'
    records=client.get(base+'/reports').json()['items']
    generation=tasks.get_task(records[0]['review_task_id'])
    state['fail_schema']=None
    resumed=client.post('/api/v1/reviews/drafts/'+generation['draft_id']+'/publish')
    published=tasks.get_task(resumed.json()['task_id'])
    assert published['status']=='succeeded',published
    records=client.get(base+'/reports').json()['items']
    assert any(r['status']=='succeeded' and r.get('review_id')==published['result_id'] for r in records)
    assert tasks.get_task(second['id'])['status']=='failed'


def test_draft_storage_outage_still_finishes_task_without_publishing(client,model,monkeypatch):
    from agent.runtime_snapshot import RuntimeUnavailable
    def unavailable(*args,**kwargs):raise RuntimeUnavailable('controlled storage failure private-upstream-secret')
    monkeypatch.setattr(review_drafts,'save',unavailable)
    task=generate(client)
    assert task['status']=='failed' and task['result_id'] is None
    assert task['error']['code']=='REVIEW_DRAFT_STORAGE_ERROR'
    assert 'private-upstream-secret' not in json.dumps(task)
    assert model['calls']==1 and not model.get('review_calls')
    assert task['synthesis_request'] and task.get('finished_at')

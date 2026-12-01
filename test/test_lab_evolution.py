"""Controlled checks for laboratory consent, strict gate and the real dialogue rollout."""
import json
from time import time
from uuid import uuid4

import pytest

from agent.runtime_snapshot import RuntimeUnavailable, fingerprint
from api import lab_auth, lab_dispatch
from evaluation import evolution, lab_contributions, lab_gate, lab_release
from evaluation.replay_jobs import permission_check
from evaluation.task_quality import Dataset, Requirement
from manage_lab_evolution import register_baseline
from storage import lab
from storage.research_experiments import get, offline_namespace, put
from test.test_lab_workspace import GOAL, database_client, lab_http, workspace

ROOT = '/api/v1/lab-evaluation'
GUIDANCE = '优先把可比较的实验条件与原文证据写全。'
REASON = '已核对版本和独立人工评分记录。'


def submit(client, headers, **options):
    response = client.post('/api/v1/agent/runs', headers=headers, json={
        'message':GOAL+'只使用 P1，禁止外部搜索。', **options})
    assert response.status_code == 202, response.text
    return response.json()['task_id']


def test_private_dialogue_contribution_requires_explicit_owner_consent(lab_http):
    a,b,login,_,state,_ = lab_http
    alpha,bravo = login(a,'alpha'),login(b,'bravo')
    task = submit(a,alpha)
    path = ROOT+'/contributions'
    assert a.get(path).json()['items'] == []
    assert a.post(path,headers=alpha,json={'task_id':task,'confirmed':False}).status_code == 422
    assert a.post(path,headers=alpha,json={'task_id':task,'confirmed':True}).status_code == 409
    assert b.post(path,headers=bravo,json={'task_id':task,'confirmed':True}).status_code == 404
    assert lab_dispatch.run_once()
    response = a.post(path,headers=alpha,json={'task_id':task,'confirmed':True})
    assert response.status_code == 201, response.text
    contribution = response.json()
    assert a.post(path,headers=alpha,json={'task_id':task,'confirmed':True}).json() == contribution
    assert a.get(path).json()['items'] == [contribution]
    assert b.get(path).json()['items'] == []
    assert b.post(f'{path}/{contribution["id"]}/revoke',headers=bravo).status_code == 404
    assert a.post(f'{path}/{contribution["id"]}/revoke',headers=alpha).json()['revoked_at']
    with lab.transaction() as db:
        with pytest.raises(RuntimeUnavailable,match='撤回'):
            lab_contributions.checked(db,contribution['id'])
    assert not state['fetches']


def cohort(lab_http, split, start, *, same_owner=False, topic_group=None):
    *_, ids, state, Session = lab_http
    ids = list(ids.values())
    samples = []
    with Session.begin() as db:
        for index,domain in enumerate(('CV','NLP')):
            paper = start+index
            payload = {'question':f'核对研究问题 {paper}。','questions':['有哪些对照条件？'],
                       'status':'succeeded','error_code':None,'evidence':[
                           {'evidence_id':f'P{paper}:E{paper}','paper_id':paper,
                            'document_sha256':fingerprint(['document',paper]),
                            'text':f'固定实验条件 {paper}。','page_number':1,'paper_title':f'论文 {paper}'}]}
            identifier='contribution_'+uuid4().hex
            db.add(lab.EvaluationContribution(id=identifier,owner_id=ids[0 if same_owner else index],
                task_id=uuid4().hex,payload=payload,content_sha256=fingerprint(payload),created_at=time()))
            samples.append(lab_contributions.Enrollment(contribution_id=identifier,
                domain=domain,topic_group=topic_group or f'topic-{paper}',group_id=f'group-{paper}',difficulty='medium',
                requirements=[Requirement(id='proof',description='对照条件有证据。',author='curator',rationale='固定条件')],
                semantic_requirements=['proof']))
    return lab_contributions.Selection(id=split,revision='r1',annotation_version='human-r1',split=split,samples=samples)


def test_contributor_balance_persistent_split_and_withdrawal(lab_http):
    a,_,login,_,_,_ = lab_http
    alpha=login(a,'alpha')
    with offline_namespace():
        with pytest.raises(RuntimeUnavailable,match='一半'):
            lab_contributions.enroll(cohort(lab_http,'development',15,same_owner=True))
        holdout=cohort(lab_http,'holdout',25,topic_group='same-topic')
        held_id=lab_contributions.enroll(holdout)
        overlap=cohort(lab_http,'development',35,topic_group='Same-Topic')
        with pytest.raises(RuntimeUnavailable,match='另一集合'):
            lab_contributions.enroll(overlap)
        with pytest.raises(RuntimeUnavailable,match='另一集合'):
            lab_contributions.enroll(holdout.model_copy(update={'split':'development'}))
        dataset=Dataset.model_validate(get(held_id,'task_dataset'))
        permission_check(held_id,dataset)
    with pytest.raises(RuntimeUnavailable,match='命名空间'):
        permission_check(held_id,dataset)
    assert a.post(f'{ROOT}/contributions/{holdout.samples[0].contribution_id}/revoke',headers=alpha).status_code == 200
    with offline_namespace(), pytest.raises(RuntimeUnavailable,match='撤回'):
        permission_check(held_id,dataset)


def comparison_rows(dataset, flags):
    return [{'case_id':case.id,'repetition':turn,'source_status':'passed','status':'succeeded',
        'error_code':None,'usage':{'seconds':1.0,'calls':1,'tokens':None,'cost':None},'dialogue_checks':{'shape':True},
        'human_judgments':[{'requirement_id':'proof','verdict':'met' if flags[case.topic] else 'unmet',
                            'context':'independent'}]}
        for case in dataset.cases for turn in (1,2)]


def test_gate_checks_domain_anchor_source_coverage_and_gain(lab_http):
    with offline_namespace():
        identifier=lab_contributions.enroll(cohort(lab_http,'regression',55))
        dataset=Dataset.model_validate(get(identifier,'task_dataset'))
    policy=lab_gate.Policy(revision='freeze',required_domains=['CV','NLP'])
    base=comparison_rows(dataset,{'CV':False,'NLP':False})
    strong=comparison_rows(dataset,{'CV':True,'NLP':True})
    rows={'baseline':base,'anchor':base,'candidate':strong}
    assert lab_gate.assess(dataset,rows,policy)[1] == []
    weak=comparison_rows(dataset,{'CV':False,'NLP':True})
    _, reasons=lab_gate.assess(dataset,rows|{'candidate':weak,'anchor':strong},policy)
    assert any('CV' in message and 'anchor' in message for message in reasons)
    bad = [{**strong[0],'source_status':'not_checked'},*strong[1:]]
    assert any('来源' in message for message in lab_gate.assess(dataset,rows|{'candidate':bad},policy)[1])
    assert any('最小收益' in message for message in lab_gate.assess(dataset,rows|{'candidate':base},policy)[1])
    bad = [{**strong[0],'error_code':'CROSS_SCOPE_LEAK'},*strong[1:]]
    assert any('权限' in message for message in lab_gate.assess(dataset,rows|{'candidate':bad},policy)[1])


def freeze_fixture(lab_http, *, skills=None):
    with offline_namespace():
        splits = {split:lab_contributions.enroll(cohort(lab_http,split, index*10+70))
                  for index,split in enumerate(('development','regression','holdout'))}
        baseline = register_baseline()
        _, strategy, _ = lab_gate.strategy_binding(baseline)
        candidate = evolution.Candidate(hypothesis='将实验条件与引用一同展示。',
            rationale='利用更明确的证据约束改善当前回答。',parent_binding_id=baseline,
            strategy=strategy.model_copy(update={'instructions':GUIDANCE,'skills':skills or []}),author='curator')
        candidate_id=evolution.register_candidate(candidate)
        gate_id=lab_gate.freeze(lab_gate.Freeze(development_id=splits['development'],
            regression_id=splits['regression'],holdout_id=splits['holdout'],
            baseline_binding_id=baseline,anchor_binding_id=baseline,candidate_id=candidate_id,
            policy=lab_gate.Policy(revision='round-one',required_domains=['CV','NLP'])))
        frozen=get(gate_id,'lab_gate_freeze')
        decision_id=put('lab_gate_decision',{'gate_id':gate_id,'eligible':True,'results':{},
            'reasons':[],'candidate_binding_id':frozen['candidate_binding_id'],'metrics':{},
            'policy_sha256':fingerprint(frozen['policy'])})
    return gate_id,decision_id,splits


def test_approved_rollout_pins_actual_prompt_and_rollback_only_changes_new_tasks(lab_http):
    a,b,login,ids,state,_=lab_http
    lab_auth.update_member('bravo',role='admin')
    alpha,bravo=login(a,'alpha'),login(b,'bravo')
    gate_id,decision_id,splits=freeze_fixture(lab_http)
    with offline_namespace():
        assert set(lab_gate.prepare_comparisons(gate_id)) == {'regression'}
        assert set(lab_gate.prepare_comparisons(gate_id,allow_holdout=True)) == {'regression','holdout'}
    path=ROOT+'/release'
    body={'decision_id':decision_id,'expected_revision':0,'percent':25,'reason':REASON}
    assert a.post(path+'/publish',headers=alpha,json=body).status_code == 403
    assert b.post(path+'/publish',headers=bravo,json={**body,'percent':100}).status_code == 409
    published=b.post(path+'/publish',headers=bravo,json=body)
    assert published.status_code == 200, published.text
    assert b.post(path+'/publish',headers=bravo,json=body).status_code == 409
    request_id=next(f'roll-{i}' for i in range(1000) if int(fingerprint([ids['alpha'],f'roll-{i}'])[:8],16)%100<25)
    queued=submit(a,alpha,request_id=request_id)
    release=a.get('/api/v1/tasks/'+queued).json()['runtime_bindings']['dialogue_answer']['lab_release']
    assert release['variant']=='candidate'
    assert b.post(path+'/rollback',headers=bravo,json={'expected_revision':1}).status_code == 200
    fresh=submit(a,alpha)
    assert 'lab_release' not in a.get('/api/v1/tasks/'+fresh).json()['runtime_bindings']['dialogue_answer']
    assert lab_dispatch.run_once() and lab_dispatch.run_once()
    prompts=[json.loads(request.content)['messages'][0]['content'] for request,schema,_ in state['requests'] if schema=='Answer']
    assert len(prompts)==2 and GUIDANCE in prompts[0] and GUIDANCE not in prompts[1]
    assert a.get('/api/v1/tasks/'+queued).json()['runtime_bindings']['dialogue_answer']['lab_release']==release
    assert b.post(path+'/publish',headers=bravo,json=body|{'expected_revision':2}).status_code == 200
    with offline_namespace():
        contribution=Dataset.model_validate(get(splits['holdout'],'task_dataset')).cases[0].id
    withdrew=a.post(f'{ROOT}/contributions/{contribution}/revoke',headers=alpha)
    assert withdrew.status_code == 200, withdrew.text
    assert b.get(path).json()['canary'] is None
    assert b.post(path+'/publish',headers=bravo,json=body|{'expected_revision':4}).status_code == 409


def test_real_replay_registry_binds_the_independent_gate_to_frozen_jobs(lab_http, tmp_path, monkeypatch):
    from evaluation import dialogue_replay, replay_jobs
    from evaluation.task_quality import Run

    def controlled_answer(case, binding, *, before_invoke, after_invoke):
        from types import SimpleNamespace
        before_invoke()
        after_invoke({'raw':SimpleNamespace(response_metadata={'token_usage':{
            'total_tokens':25,'currency':'USD','cost':'0.001'}})})
        ref=case.materials[0].id
        return dialogue_replay.materialize(case,{'claims':[{'statement':'对照条件有原文记录。',
            'evidence_ids':[ref]}],'gaps':[]},[ref])

    monkeypatch.setattr(replay_jobs,'execute_case',controlled_answer)
    identifier,_,_=freeze_fixture(lab_http)
    with offline_namespace():
        jobs=lab_gate.prepare_comparisons(identifier,allow_holdout=True)
        results={}
        for split,roles in jobs.items():
            results[split]={}
            for role,job in roles.items():
                raw_id=replay_jobs.run_job(job,tmp_path/'replay.sqlite3')
                source=Run.model_validate(get(raw_id,'task_replay_result')['run']).model_dump()
                assert all(item['tokens']==25 and item['cost']==0.001 for item in source['outcomes'])
                graded={**source,'outcomes':[{**outcome,'human_judgments':[{
                    'requirement_id':'proof','verdict':'met' if role=='candidate' else 'unmet',
                    'assessor':'fixture-reviewer','reason':'受控验证用例','context':'independent',
                    'previous_verdict':None}]} for outcome in source['outcomes']]}
                results[split][role]=put('task_run_annotations',{'source_result_id':raw_id,
                    'source_run_fingerprint':fingerprint(source),'run':graded})
        verdict=get(lab_gate.decide(identifier,results),'lab_gate_decision')
        assert verdict['eligible'], verdict['reasons']
        stale={**results,'holdout':{**results['holdout'],'candidate':results['regression']['candidate']}}
        with pytest.raises(RuntimeUnavailable,match='指定比较作业'):
            lab_gate.decide(identifier,stale)


def test_postgres_competing_release_approvals_use_one_revision(isolated_database_url, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    monkeypatch.setenv('DATABASE_URL',isolated_database_url)
    monkeypatch.setenv('RESEARCHPILOT_LAB_MODE','true')
    admins = [lab.Actor(lab_auth.create_member(name,'test member password',role='admin'),name,'admin')
              for name in ('admin_a','admin_b')]
    decision = 'experiment_'+'b'*48
    frozen = {'anchor_binding_id':'anchor','baseline_binding_id':'plain','policy':{}}
    release = {'decision_id':decision,'binding_id':'candidate','strategy':{},'runtime':{},
               'grant_ids':[], 'baseline_strategy':{'instructions':None,'skills':[]}}
    monkeypatch.setattr(lab_release,'study',lambda *_:(frozen,dict(release)))
    monkeypatch.setattr(lab_gate,'strategy_binding',lambda _:None)
    barrier=Barrier(2)
    approval=lab_release.Approval(decision_id=decision,expected_revision=0,percent=10,reason=REASON)

    def approve(admin):
        barrier.wait(timeout=5)
        try:
            return lab_release.publish(admin,approval)['revision']
        except RuntimeUnavailable as exc:
            assert '修订' in str(exc)
            return 0

    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(approve,admins)) == [0,1]


def test_monitoring_needed_for_full_release_and_hard_error_rolls_back(lab_http):
    from datetime import datetime, timezone

    _, b, login, ids, _, Session = lab_http
    lab_auth.update_member('bravo',role='admin')
    admin = login(b,'bravo')
    _, decision_id, _ = freeze_fixture(lab_http)
    path=ROOT+'/release'
    body={'decision_id':decision_id,'expected_revision':0,'percent':25,'reason':REASON}
    result=b.post(path+'/publish',headers=admin,json=body)
    assert result.status_code==200, result.text
    first=cohort(lab_http,'monitoring',101)
    second=cohort(lab_http,'monitoring',201)
    with Session.begin() as db:
        for variant, cohort_ in [('baseline',first),('candidate',second)]:
            for item in cohort_.samples:
                row=db.get(lab.EvaluationContribution,item.contribution_id)
                row.payload={**row.payload,'rollout':{'decision_id':decision_id,'variant':variant},
                             'reviewed_output':{'claims':[{'statement':'条件有证据。'}]}}
                row.content_sha256=fingerprint(row.payload)
                db.add(lab.AnswerObservation(task_id=row.task_id,decision_id=decision_id,variant=variant,
                    status='succeeded',calls=1,seconds=1.0))
            for _ in range(3):
                db.add(lab.AnswerObservation(task_id=uuid4().hex,decision_id=decision_id,variant=variant,
                    status='succeeded',calls=1,seconds=1.0))
    samples=first.samples+second.samples
    with offline_namespace():
        dataset_id=lab_contributions.enroll(first.model_copy(update={'samples':samples}))
        review_id=lab_contributions.assess_monitoring(lab_contributions.MonitoringReview(
            dataset_id=dataset_id,decision_id=decision_id,reviewer='operator',judgments=[
              lab_contributions.MonitoringJudgment(case_id=item.contribution_id,met=True,reason='已核对') for item in samples]))
    expansion={**body,'expected_revision':1,'percent':100}
    assert b.post(path+'/publish',headers=admin,json=expansion).status_code==409
    result=b.post(path+'/publish',headers=admin,json={**expansion,'monitoring_review_id':review_id})
    assert result.status_code==200, result.text
    actor=lab.Actor(ids['bravo'],'bravo','admin')
    assert lab_release.choose(actor,'new-run')['variant']=='candidate'
    now=datetime.now(timezone.utc).isoformat()
    lab_release.observe({'id':uuid4().hex,'status':'failed','finished_at':now,'started_at':now,
       'runtime_bindings':{'dialogue_answer':{'lab_release':{'decision_id':decision_id,'variant':'candidate'}}},
       'model_requests':[{'operation':'dialogue_answer'}],
       'dialogue':{'status':'failed'},'error':{'code':'DIALOGUE_CITATION_INVALID'}})
    assert b.get(path).json()['active'] is None
    assert b.post(path+'/publish',headers=admin,json={**body,'expected_revision':3}).status_code==409

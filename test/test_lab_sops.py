"""SOP allowlist, actual scoped execution and version lifecycle."""
from hashlib import sha256
import json

import pytest

from agent.sop_protocol import TEMPLATES
from api import lab_auth, lab_dispatch
from storage.db_models import PaperDocumentRecord, PaperRecord
from test.test_lab_workspace import GOAL, database_client, lab_http, workspace

PATH='/api/v1/sops'
TEMPLATE='builtin_close_read'


def draft(scope='personal', template=TEMPLATE, **changes):
    data = {**TEMPLATES[template], **changes}
    return {'scope':scope,'share':scope=='lab','yaml':json.dumps(data,ensure_ascii=False)}


def create(client, headers, **options):
    response=client.post(PATH,headers=headers,json=draft(**options))
    assert response.status_code==201,response.text
    return response.json()


def action(client, headers, version, name, **options):
    return client.post(f'{PATH}/{version["id"]}/revisions/{version["revision"]}/{name}',
                       headers=headers,json={'expected_active':version['active_revision'],**options})


def start(client, headers, identifier, revision=1, papers=(1,), preview=False, message=GOAL):
    return client.post('/api/v1/agent/runs',headers=headers,json={'message':message,
        'sop':{'id':identifier,'revision':revision,'paper_ids':list(papers),'preview':preview}})


def result(client, task_id):
    return client.get(f'/api/v1/agent/runs/{task_id}').json()


def test_sop_yaml_scope_and_builtin_selection(lab_http):
    a,b,login,_,state,_=lab_http
    author,other=login(a,'alpha'),login(b,'bravo')
    assert len(a.get(PATH).json()['templates']) == 4
    for data in (draft(steps=['plan','download','answer','verify']),
                 {'scope':'personal','yaml':'title: &label value\nworkflow: *label'},
                 {**draft('lab'),'share':False}):
        assert a.post(PATH,headers=author,json=data).status_code==422
    private=create(a,author)
    assert b.get(PATH).json()['items']==[]
    assert start(b,other,private['id'],preview=True).status_code==409
    assert start(a,author,TEMPLATE,papers=(1,2)).status_code==409
    assert start(a,author,TEMPLATE,message=GOAL+'只使用 P2。').status_code==422
    response=start(a,author,TEMPLATE,message=GOAL+'可以外部搜索。')
    assert response.status_code==202,response.text
    assert lab_dispatch.run_once()
    done=result(a,response.json()['task_id'])
    assert done['status']=='succeeded',done
    assert done['sop']['id']==TEMPLATE and done['budget']['max_supplements']==0
    assert done['result']['paper_ids']==[1]
    assert [schema for _,schema,_ in state['requests']]==['ResearchPlan','Answer','Verification']
    assert not state['fetches']


def test_queued_sop_uses_pinned_skills_after_activation_and_can_rollback(lab_http):
    a,_,login,_,state,_=lab_http
    headers=login(a,'alpha')
    one=create(a,headers,skills=['experimental_conditions'],max_calls=8)
    active=action(a,headers,one,'activate')
    assert active.status_code==200,active.text
    pending=start(a,headers,one['id'])
    assert pending.status_code==202,pending.text
    response=a.post(f'{PATH}/{one["id"]}/revisions',headers=headers,json={
        **draft(skills=['conflicting_evidence'],max_calls=8),'expected_revision':1})
    assert response.status_code==201,response.text
    two=response.json()
    assert action(a,headers,two,'activate').status_code==200
    assert start(a,headers,one['id']).status_code==409
    next_run=start(a,headers,two['id'],revision=2)
    assert next_run.status_code==202,next_run.text
    assert lab_dispatch.run_once() and lab_dispatch.run_once()
    prompts=[json.loads(request.content)['messages'][0]['content'] for request,schema,_ in state['requests'] if schema=='Answer']
    assert len(prompts)==2
    assert 'experimental_conditions@1' in prompts[0] and 'conflicting_evidence@1' in prompts[1]
    saved=result(a,pending.json()['task_id'])
    assert saved['status']=='succeeded' and saved['sop']['revision']==1 and saved['budget']['max_calls']==8
    rollback=action(a,headers,{**one,'active_revision':2},'activate')
    assert rollback.status_code==200 and rollback.json()['active_revision']==1
    disabled=a.post(f'{PATH}/{one["id"]}/disable',headers=headers,json={'expected_active':1})
    assert disabled.status_code==200
    assert start(a,headers,one['id']).status_code==409


@pytest.mark.parametrize('event',['revoke','document_change'])
def test_sop_stops_before_new_calls_when_inputs_or_permissions_change(lab_http,event):
    a,_,login,_,state,Session=lab_http
    headers=login(a,'alpha')
    item=create(a,headers)
    assert action(a,headers,item,'activate').status_code==200
    pending=start(a,headers,item['id'])
    assert pending.status_code==202,pending.text
    if event=='revoke':
        assert action(a,headers,{**item,'active_revision':1},'revoke').status_code==200
        assert action(a,headers,item,'activate').status_code==409
    else:
        with Session.begin() as db:
            db.get(PaperDocumentRecord,10).content += '\n新版原文'
    assert lab_dispatch.run_once()
    done=result(a,pending.json()['task_id'])
    assert done['status']=='failed' and done['error']['code'] in {'LAB_SOP_UNAVAILABLE','RUNTIME_SNAPSHOT_UNAVAILABLE'},done
    assert state['requests']==[]


def test_shared_sop_needs_independent_matched_trials(lab_http):
    a,b,login,_,state,_=lab_http
    lab_auth.update_member('bravo',role='admin')
    author,reviewer=login(a,'alpha'),login(b,'bravo')
    candidate=create(a,author,scope='lab',skills=['numerical_comparison'])
    assert action(a,author,candidate,'activate').status_code==403
    assert action(b,reviewer,candidate,'activate').status_code==409
    assert start(a,author,candidate['id']).status_code==409
    pairs=[]
    for topic in ('先核对精度。','再核对能耗。'):
        pair=[]
        for identifier,preview in ((TEMPLATE,False),(candidate['id'],True)):
            response=start(b,reviewer,identifier,preview=preview,message=GOAL+topic)
            assert response.status_code==202,response.text
            assert lab_dispatch.run_once()
            identifier=response.json()['task_id']
            done=result(b,identifier)
            assert done['status']=='succeeded',done
            pair.append(identifier)
        pairs.append({'baseline_task':pair[0],'candidate_task':pair[1],'baseline_quality':2,
                      'candidate_quality':3,'reason':'已分别核对实验条件及原文引用。'})
    repeated=action(b,reviewer,candidate,'activate',pairs=[pairs[0],pairs[0]])
    assert repeated.status_code==409,repeated.text
    passed=action(b,reviewer,candidate,'activate',pairs=pairs)
    assert passed.status_code==200,passed.text
    assert start(a,author,candidate['id']).status_code==202
    assert not state['fetches']


def test_experience_withdrawal_invalidates_sop_dependency(lab_http):
    a,b,login,_,state,_=lab_http
    lab_auth.update_member('bravo',role='admin')
    author,reviewer=login(a,'alpha'),login(b,'bravo')
    memory='/api/v1/memory/lab'
    response=a.post(memory,headers=author,json={'consent':True,'note':{
        'kind':'experience','title':'核对实验条件','content':'比较前先核对实验条件。','topics':['视觉']}})
    assert response.status_code==201,response.text
    experience=response.json()
    approved=b.post(f'{memory}/{experience["id"]}/review',headers=reviewer,json={
        'expected_revision':1,'decision':'approve','reason':'已审核经验的适用范围。'})
    assert approved.status_code==200,approved.text
    saved=a.post(PATH,headers=author,json={**draft(),'experiences':[experience['id']]})
    assert saved.status_code==201,saved.text
    item=saved.json()
    assert item['experience'][0]['revision']==2
    assert action(a,author,item,'activate').status_code==200
    pending=start(a,author,item['id'])
    assert pending.status_code==202,pending.text
    assert a.post(f'{memory}/{experience["id"]}/revoke',headers=author,json={'expected_revision':2}).status_code==200
    assert lab_dispatch.run_once()
    assert result(a,pending.json()['task_id'])['error']['code']=='LAB_SOP_UNAVAILABLE'
    assert state['requests']==[]


def test_evolution_can_only_supply_a_fixed_candidate_while_grants_remain_valid(lab_http):
    from evaluation.task_quality import Dataset
    from storage.research_experiments import get, offline_namespace
    from test.test_lab_evolution import ROOT, freeze_fixture

    a,b,login,_,_,_=lab_http
    lab_auth.update_member('bravo',role='admin')
    author,reviewer=login(a,'alpha'),login(b,'bravo')
    _, decision, splits=freeze_fixture(lab_http,skills=['experimental_conditions'])
    body={**draft('lab',skills=['experimental_conditions']),'based_on_decision':decision}
    assert a.post(PATH,headers=author,json=body).status_code==403
    created=b.post(PATH,headers=reviewer,json=body)
    assert created.status_code==201,created.text
    item=created.json()
    assert item['state']=='candidate' and item['active_revision'] is None
    assert item['evolution']['decision_id']==decision
    assert start(a,author,item['id']).status_code==409
    with offline_namespace():
        source=Dataset.model_validate(get(splits['holdout'],'task_dataset')).cases[0].id
    assert a.post(f'{ROOT}/contributions/{source}/revoke',headers=author).status_code==200
    assert start(b,reviewer,item['id'],preview=True).status_code==409


@pytest.mark.parametrize('workflow',['compare','coverage','review'])
def test_builtin_workflows_use_existing_analysis_coverage_and_review(lab_http,workflow):
    a,_,login,_,state,Session=lab_http
    headers=login(a,'alpha')
    with Session.begin() as db:
        for key in (10,20):
            doc=db.get(PaperDocumentRecord,key)
            doc.content_sha256=sha256(doc.content.encode()).hexdigest()
        db.get(PaperRecord,2).year=2024
    response=start(a,headers,f'builtin_{workflow}',papers=(1,2))
    assert response.status_code==202,response.text
    assert lab_dispatch.run_once()
    done=result(a,response.json()['task_id'])
    assert done.get('result') and done['result']['claims'],done
    assert done['result']['paper_ids']==[1,2]
    assert bool(done['result'].get('coverage_id')) == (workflow!='compare'),done
    assert bool(done['result'].get('report_id')) == (workflow=='review'),done
    assert not state['fetches']

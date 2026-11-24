"""Check stage replay through the actual bounded Harness and fixed evaluator."""
from contextlib import contextmanager
import json

import pytest

from agent.runtime_snapshot import RuntimeUnavailable, fingerprint
from evaluation import dialogue_replay, evolution_agent
from evaluation.evolution import GatePolicy
from evaluation.harness_contracts import AUXILIARY_REVIEW_PROMPT, EVOLUTION_PROMPT
from evaluation.report_protocol import check_binding
from evaluation.task_quality import Dataset, InvalidEvaluation
from evaluation.task_replay import Strategy, register, restore
from storage.research_experiments import get, put
from test.test_api_documents import client as database_client
from test.test_research_runtime_provenance import workspace


def sample():
    question = '只查站内文献库，比较两种方法在同一实验条件下的速度。'
    materials = [{'id':ref,'paper_key':'P1','document_sha256':'a'*64,
                  'text':text,'text_sha256':fingerprint(text),'page_number':page}
                 for ref, text, page in [('P1:E1','GPU time for method A was 5 ms.',1),
                                          ('P1:PDF4','Platform settings and precision.',4)]]
    common = {'revision':'1','group_id':'one-paper','split':'development','kind':'synthetic',
        'topic':'Controlled benchmark','question':question,'scope':'Use the fixed benchmark.',
        'permission':{'allowed':True,'basis':'controlled fixture','granted_by':'test','granted_at':'test'},
        'materials':materials,'requirements':[{'id':'r','description':'Private evaluation requirement.',
        'author':'test','rationale':'Controlled criteria.'}]}
    requests = {
        'dialogue':{'body':{'request':question},'baseline_refs':[]},
        'dialogue_answer':{'body':{'questions':[question]},'baseline_refs':['P1:E1'],
                           'priority_refs':['P1:PDF4'],'expected_refs':['P1:PDF4']},
        'dialogue_verify':{'body':{'questions':[question],'claims':[
            {'claim_index':0,'statement':'Method A GPU timing was 5 ms.','evidence_ids':['P1:E1']}]},
            'baseline_refs':['P1:E1']},
    }
    return Dataset.model_validate({'id':'synthetic-dialogue','revision':'1','annotation_version':'test',
        'cases':[{**common,'id':stage,'task_type':stage,'dialogue_request':{'stage':stage,**request}}
                 for stage,request in requests.items()]})


def test_stage_citations_are_restricted_to_materials_actually_sent():
    case = sample().cases[1]
    _, data, _, ids = dialogue_replay.request_for(case,Strategy())
    assert [row['evidence_id'] for row in data['evidence']] == ['P1:E1']
    with pytest.raises(InvalidEvaluation,match='超出'):
        dialogue_replay.materialize(case,{'claims':[{'statement':'x','evidence_ids':['P1:PDF4']}],
                                           'gaps':[]},ids)


@pytest.mark.parametrize('claims', [
    3, {}, [], ['not a claim'],
    [{'claim_index':False,'statement':'A result','evidence_ids':['P1:E1']}],
    [{'claim_index':0,'statement':'A result','evidence_ids':'P1:E1'}],
    [{'claim_index':0,'statement':'A result','evidence_ids':['P1:E1','P1:E1']}],
])
def test_malformed_verification_is_a_validation_error(claims):
    with pytest.raises(ValueError):
        dialogue_replay.Request.model_validate({'stage':'dialogue_verify',
            'body':{'questions':['Review the result.'],'claims':claims},'baseline_refs':['P1:E1']})


def test_dialogue_replay_rejects_material_owned_by_another_paper():
    value = sample().model_dump()
    value['cases'][1]['materials'][0]['paper_key'] = 'P2'
    with pytest.raises(ValueError, match='论文归属'):
        Dataset.model_validate(value)


def test_harness_compares_real_stage_contracts_and_does_not_publish(workspace, monkeypatch, tmp_path):
    dataset = sample()
    generic = register(Strategy())
    with pytest.raises(RuntimeUnavailable,match='对应'):
        check_binding(dataset.cases[0],restore(generic)[0])
    parent = register(Strategy(),protocol=dialogue_replay.PROTOCOL)
    controller, reviewer = (evolution_agent.register_role(parent,role) for role in ('controller','reviewer'))
    spec = evolution_agent.AutonomousSpec(dataset_artifact_id=put('task_dataset',dataset.model_dump()),
        baseline_binding_id=put('task_replay_binding',parent),controller_binding_id=controller,
        reviewer_binding_id=reviewer,policy_id=put('gate_policy',GatePolicy(revision='dialogue-test',
            author='test',frozen_before_experiment=True).model_dump()),max_calls=24,max_steps=8,
            exercise_candidate=True)
    calls = []

    class Model:
        def with_structured_output(self,schema,**kwargs):
            self.schema = schema
            return self

        def invoke(self,messages):
            prompt = messages[0][1]
            body = json.loads(messages[1][1])
            calls.append((self.schema.__name__,body))
            assert 'Private evaluation requirement' not in messages[1][1]
            assert 'expected_refs' not in messages[1][1]
            if prompt == EVOLUTION_PROMPT:
                step = len(body['history'])
                tool = ['read_feedback','propose_candidate','run_probe','finish'][step]
                value = {'tool':tool,'reason':'Compare under the frozen contract.'}
                if tool == 'propose_candidate':
                    value['proposal'] = {'hypothesis':'Clear defaults should preserve the requested deliverable.',
                        'rationale':'Apply this broad rule and preserve assessment conditions.',
                        'strategy':{'profile':'conditions_first','instructions':'Keep the requested deliverable and cross check the exact evidence.'}}
                if tool == 'run_probe':
                    value['candidate_id'] = body['history'][1]['observation']['result']['candidate_id']
                return value
            if prompt == AUXILIARY_REVIEW_PROMPT:
                material = body['materials'][0]
                return {'source_support':'supported','answer_completeness':'answered',
                    'reason':'Controlled auxiliary judgment.',
                    'findings':[{'statement':'A finding.','references':[
                        {'material_id':material['material_id'],'span_ids':[material['spans'][0]['span_id']]}]}]}
            candidate = '离线候选通用指令' in prompt
            if self.schema.__name__ == 'Intent':
                return {'deliverable':'answer' if candidate else 'report','terms':['method'],'clarification':None}
            if self.schema.__name__ == 'Verification':
                assert body['claims'][0]['evidence'][0]['evidence_id'] == 'P1:E1'
                return {'verdicts':[{'claim_index':0,'verdict':'supported' if candidate else 'contradicted',
                                     'reason':'Check the measurement.'}],'uncovered':[]}
            assert self.schema.__name__ == 'Answer'
            return {'claims':[{'statement':'Experimental condition.',
                               'evidence_ids':[body['evidence'][0]['evidence_id']]}],'gaps':[]}

    @contextmanager
    def fake_model(**kwargs):
        yield Model()

    monkeypatch.setattr(evolution_agent,'analysis_llm',fake_model)
    job = evolution_agent.prepare(spec)
    result = get(evolution_agent.execute(job,tmp_path/'dialogue.sqlite'),'autonomous_evolution_result')
    comparison, = result['comparisons']
    assert comparison['dialogue_stage_check_delta'] == 3
    assert comparison['dialogue_stage_check_denominator'] == 4
    assert comparison['recommend_for_independent_validation']
    assert result['production_decision'] == 'retain_baseline'
    assert result['checkpoint']['calls_reserved'] == len(calls) == 12

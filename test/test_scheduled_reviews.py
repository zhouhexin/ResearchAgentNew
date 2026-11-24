"""Exercise the existing worker, draft contracts, call accounting and review with a controlled model."""
from contextlib import contextmanager
from copy import deepcopy
import json
from time import time

import pytest

from api import reviews, review_drafts
from evaluation import operations, scheduled_reviews
from storage.research_experiments import get
from test.test_api_analyses import client as analysis_client, model as analysis_model
from test.test_api_documents import client as database_client
from test.test_api_reviews import client, generate, model


@pytest.mark.parametrize('max_calls', [5, 3])
def test_worker_repairs_once_and_independently_reviews_candidate(client, model, monkeypatch, tmp_path, max_calls):
    model['mode'] = 'single_comparison_claim'
    original = generate(client, topic='比较两篇论文')
    assert original['status'] == 'failed'
    draft = review_drafts.load(original['draft_id'])
    path = tmp_path / 'schedule.sqlite3'
    calls = []

    class FakeModel:
        def with_structured_output(self, schema, **kwargs):
            self.schema = schema.__name__
            return self

        def invoke(self, messages):
            prompt, payload = messages[0][1], json.loads(messages[1][1])
            calls.append((self.schema, prompt, payload))
            if self.schema == 'Decision':
                return {'action':'repair_citations','reason':'主题句需要直接引用双方依据。'}
            if self.schema == 'ReviewDraft':
                repaired = deepcopy(draft['draft'])
                repaired['comparisons'][0]['claim'] = '两篇论文提供了可比较的研究发现。'
                repaired['comparisons'][0]['evidence_refs'] = draft['synthesis_request']['allowed_refs']
                return repaired
            return {'item_id':payload['sample_id'],'verdict':'supported','reason':'受控判断。',
                    'evidence_assessments':[{'evidence_id':e['evidence_id'],'relation':'supports',
                        'reason':'原文支持。','span_ids':[e['spans'][0]['span_id']]} for e in payload['evidence']]}

    @contextmanager
    def factory(*, runtime_snapshot):
        assert runtime_snapshot.retries == 0
        yield FakeModel()

    monkeypatch.setattr('agent.llm_runtime.analysis_llm', factory)
    job_id = scheduled_reviews.prepare(scheduled_reviews.ReviewJob(draft_ids=[draft['id']],max_calls=max_calls))
    operations.save_schedule(operations.Schedule(id='review-test',job_id=job_id,job_kind=scheduled_reviews.JOB_KIND,
        interval_seconds=60,max_runs=1,max_total_calls=max_calls,expires_at=time()+120,actor='operator'))
    assert operations.dispatch_once('worker',path) == {'dispatched':False}
    assert calls == []
    operations.set_enabled('review-test',True,'operator')
    outcome = operations.dispatch_once('worker',path)
    assert outcome['error'] is None, outcome
    result = get(outcome['result_id'],'scheduled_review_result')
    expected = ['Decision','ReviewDraft','ReferenceClaimReview','ReferenceClaimReview'][:max_calls]
    assert [name for name,_,_ in calls] == expected
    assert calls[1][2] == draft['synthesis_request']['payload']
    if max_calls == 3:
        assert result['status'] == 'incomplete'
        assert result['error']['code'] == 'EXPERIMENT_BUDGET_EXHAUSTED'
        assert result['candidate_review']['denominator'] == 2
        assert len(result['candidate_review']['items']) == 1
    else:
        assert result['status'] == 'candidate_ready_for_review'
    assert result['calls_reserved'] == len(calls)
    assert result['source_unchanged'] and review_drafts.load(draft['id']) == draft
    assert operations.schedule_status('review-test')['calls_reserved'] == max_calls
    assert operations.dispatch_once('worker',path) == {'dispatched':False}
    assert scheduled_reviews.execute(job_id,0,path) == outcome['result_id']
    assert len(calls) == len(expected)
    assert reviews.tasks.get_task(original['id'])['result_id'] is None


def test_proposed_acceptance_cannot_override_missing_review_or_invalid_citations(client, model, monkeypatch, tmp_path):
    model['mode'] = 'single_comparison_claim'
    original = generate(client,topic='验收已有失败')
    job_id = scheduled_reviews.prepare(scheduled_reviews.ReviewJob(draft_ids=[original['draft_id']],max_calls=1))

    class Judge:
        def with_structured_output(self, schema, **kwargs):
            assert schema == scheduled_reviews.Decision
            return self

        def invoke(self, messages):
            return {'action':'accept','reason':'受控模型误判。'}

    @contextmanager
    def factory(**kwargs):
        yield Judge()

    monkeypatch.setattr('agent.llm_runtime.analysis_llm', factory)
    result = get(scheduled_reviews.execute(job_id,0,tmp_path/'checks.sqlite3'),'scheduled_review_result')
    assert result['decision']['action'] == 'accept'
    assert result['status'] == 'needs_human_review'
    assert result['calls_reserved'] == 1

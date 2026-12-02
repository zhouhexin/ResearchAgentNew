"""Freeze expressly authorized dialogue inputs for offline fixed-material evaluation."""
from datetime import datetime, timezone
from collections import defaultdict, deque
import re
from time import time
from typing import Literal
from uuid import uuid4

from pydantic import Field
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from agent.runtime_snapshot import RuntimeUnavailable, fingerprint, safe_manifest
from evaluation.dialogue_replay import Request
from evaluation.task_quality import Case, Dataset, LabOrigin, Material, Permission, Requirement, Strict
from storage import lab
from storage.lab_operations import audit


def snapshot(task):
    from api import dialogue_materials, dialogue_runs, tasks
    if task['type'] != dialogue_runs.TYPE or tasks.public_task(task).get('dialogue') is None:
        raise RuntimeUnavailable('此任务无法贡献给评测。')
    if task['dialogue']['status'] not in {'succeeded', 'partial', 'failed'}:
        raise RuntimeUnavailable('请等科研对话结束后再授权。')
    if task.get('sop'):
        raise RuntimeUnavailable('SOP 试跑与常规回答分别评测。')
    if ((task['dialogue'].get('result') or {}).get('memory_lookup')
            or any(task.get(key) and task[key]['entries'] for key in ('personal_memory', 'lab_memory'))):
        raise RuntimeUnavailable('该任务绑定了记忆记录，请使用未绑定记忆的任务。')
    state = task['dialogue']
    prefix = 'clarified' if state.get('clarified') else 'initial'
    evidence = dialogue_runs.answer_materials(state['steps'].get(prefix+'_read', []))
    dialogue_materials.verify_evidence(evidence)
    plan = state['steps'].get(prefix+'_plan', {}).get('plan', {})
    error = (task.get('error') or {}).get('code') or (state.get('result') or {}).get('stop_reason')
    if error and not re.fullmatch(r'[A-Za-z0-9_]{1,80}', error):
        error = 'OTHER_FAILURE'
    question = '\n'.join(item['text'] for item in state['messages']
                         if item['role'] == 'user' and not item.get('approval'))
    payload = {'question':question, 'questions':plan.get('research_questions', []),
               'status':state['status'], 'error_code':error, 'evidence':evidence}
    route = task.get('runtime_bindings',{}).get('dialogue_answer',{}).get('lab_release')
    if route:
        result = state.get('result') or {}
        sources = result.get('evidence',{})
        dialogue_materials.verify_evidence(list(sources.values()))
        payload['rollout'] = {key:route[key] for key in ('decision_id','variant')}
        payload['reviewed_output'] = {'claims':result.get('claims',[]), 'evidence':sources}
    return safe_manifest(payload)


def grant(task, actor):
    payload = snapshot(task)
    with lab.transaction() as db:
        member = db.get(lab.Member, actor.id, with_for_update=True)
        if not member or not member.active or task.get('owner_id') != actor.id:
            raise RuntimeUnavailable('只能授权本人的科研对话。')
        existing = db.scalar(select(lab.EvaluationContribution).where(
            lab.EvaluationContribution.owner_id == actor.id, lab.EvaluationContribution.task_id == task['id'],
            lab.EvaluationContribution.revoked_at.is_(None)))
        if existing:
            return project(existing)
        row = lab.EvaluationContribution(id='contribution_'+uuid4().hex, owner_id=actor.id, task_id=task['id'],
            payload=payload, content_sha256=fingerprint(payload), created_at=time())
        db.add(row)
        audit(db, 'grant_lab_evaluation', row.id, actor=f'member:{actor.id}')
        return project(row)


def project(row):
    return {'id':row.id, 'task_id':row.task_id, 'created_at':row.created_at, 'revoked_at':row.revoked_at}


def revoke(identifier, actor):
    from evaluation.lab_release import channel_row, pause_for_withdrawal
    with lab.transaction() as db:
        channel = channel_row(db)
        row = db.scalar(select(lab.EvaluationContribution).where(
            lab.EvaluationContribution.id == identifier, lab.EvaluationContribution.owner_id == actor.id).with_for_update())
        if row is None:
            return None
        if row.revoked_at is None:
            row.revoked_at = time()
            audit(db, 'revoke_lab_evaluation', row.id, actor=f'member:{actor.id}')
            pause_for_withdrawal(db, channel, identifier, actor)
        return project(row)


def checked(db, identifier, sha=None, *, lock=False):
    row = db.get(lab.EvaluationContribution, identifier, with_for_update=lock)
    if (not row or row.revoked_at is not None or (sha is not None and row.content_sha256 != sha)
            or fingerprint(row.payload) != row.content_sha256):
        raise RuntimeUnavailable('贡献已撤回、缺失或来源指纹不符。')
    return row


class Enrollment(Strict):
    contribution_id: str
    domain: str = Field(min_length=1, max_length=80)
    topic_group: str = Field(min_length=1, max_length=100)
    group_id: str = Field(min_length=1, max_length=100)
    difficulty: Literal['easy', 'medium', 'hard']
    requirements: list[Requirement] = Field(min_length=1, max_length=30)
    semantic_requirements: list[str] = Field(min_length=1, max_length=30)


class Selection(Strict):
    id: str = Field(min_length=1, max_length=100)
    revision: str = Field(min_length=1, max_length=100)
    annotation_version: str = Field(min_length=1, max_length=100)
    split: Literal['development','regression','holdout','monitoring']
    samples: list[Enrollment] = Field(min_length=1, max_length=100)
    max_samples: int | None = Field(default=None,ge=2,le=100)


SCOPE = '已授权的站内对话第一轮阅读材料。离线回放固定材料的回答阶段。'


def case_materials(payload):
    return [Material(id=row['evidence_id'], paper_key=f"P{row['paper_id']}",
        document_sha256=row['document_sha256'], text=row['text'], text_sha256=fingerprint(row['text']),
        page_number=row['page_number'], paper_title=row.get('paper_title')) for row in payload['evidence']]


def case_request(payload, materials):
    return Request(stage='dialogue_answer', body={'questions':payload['questions']},
                   baseline_refs=[material.id for material in materials]).model_dump()


def partition_keys(case):
    keys = [('source',case.id),('group',case.group_id.strip().casefold()),
            ('topic',case.lab_origin.topic_group.strip().casefold())]
    keys += [(key,value) for material in case.materials for key,value in (
        ('paper',material.paper_key),('document',material.document_sha256),('text',material.text_sha256))]
    return keys


def reserve_partitions(db,dataset,split):
    for identifier in sorted({fingerprint(key) for case in dataset.cases for key in partition_keys(case)}):
        row = db.get(lab.EvaluationPartition,identifier)
        if not row:
            try:
                with db.begin_nested():
                    db.add(lab.EvaluationPartition(id=identifier,split=split))
                    db.flush()
            except IntegrityError:
                pass
            row = db.get(lab.EvaluationPartition,identifier)
        if row.split != split:
            raise RuntimeUnavailable('论文、主题或同源材料已冻结至另一集合。')


def validate_cases(db, dataset, *, lock=False, monitoring=False):
    rows = {}
    for case in sorted(dataset.cases, key=lambda item:item.id):
        origin = case.lab_origin
        if not origin or origin.partition != ('monitoring' if monitoring else case.split):
            raise RuntimeUnavailable('实验室评测包仅接受已登记贡献。')
        row = checked(db, origin.contribution_id, origin.content_sha256, lock=lock)
        expected = case_materials(row.payload)
        if (case.id != row.id or case.question != row.payload['question'] or case.scope != SCOPE
                or case.kind != 'natural' or case.task_type != 'dialogue_answer' or case.review_request
                or case.source_feedback or case.materials != expected
                or case.dialogue_request != case_request(row.payload, expected)
                or len(set(origin.semantic_requirements)) != len(origin.semantic_requirements)
                or set(origin.semantic_requirements) - {item.id for item in case.requirements}):
            raise RuntimeUnavailable('评测输入和人工要求不符合授权快照。')
        for key in partition_keys(case):
            partition=db.get(lab.EvaluationPartition,fingerprint(key))
            if not partition or partition.split != origin.partition:
                raise RuntimeUnavailable('材料未固定到此集合或与其他集合重叠。')
        rows[case.id] = row.owner_id
    balance(rows.values())
    return rows


def balance(owners):
    from collections import Counter
    counts = Counter(owners)
    if not counts or max(counts.values()) * 2 > sum(counts.values()):
        raise RuntimeUnavailable('任一成员的贡献不得超过该集合的一半。')


def stratified(rows, limit):
    if limit is None:
        return rows
    members = defaultdict(lambda:defaultdict(deque))
    for case, owner_id, status in rows:
        key = (case.topic, case.lab_origin.difficulty, status)
        members[owner_id][key].append((case,owner_id,status))
    queues = {}
    for owner_id, strata in sorted(members.items()):
        queue = deque()
        while any(strata.values()):
            for bucket in strata.values():
                if bucket:
                    queue.append(bucket.popleft())
        queues[owner_id] = queue
    picked = []
    while len(picked) < limit and any(queues.values()):
        for queue in queues.values():
            if queue and len(picked) < limit:
                picked.append(queue.popleft())
    return picked


def enroll(spec):
    from storage.research_experiments import put
    rows = []
    if len({sample.contribution_id for sample in spec.samples}) != len(spec.samples):
        raise RuntimeUnavailable('评测选择中包含重复的贡献。')
    with lab.transaction() as db:
        for sample in spec.samples:
            row = checked(db, sample.contribution_id)
            payload = row.payload
            if not payload['questions'] or not payload['evidence']:
                raise RuntimeUnavailable('该案例只有失败线索，尚无可回放的固定材料。')
            if spec.split == 'monitoring' and not payload.get('rollout'):
                raise RuntimeUnavailable('监控集合仅接受可追溯到实际灰度的授权任务。')
            if spec.split != 'monitoring' and payload.get('rollout'):
                raise RuntimeUnavailable('灰度观测只能进入监控集合。')
            if any(not field.strip() for field in (sample.domain,sample.group_id,sample.topic_group)):
                raise RuntimeUnavailable('贡献须指定领域、主题分组及独立材料组。')
            sources = case_materials(payload)
            scope = spec.split if spec.split != 'monitoring' else 'regression'
            case = Case(id=row.id, revision=spec.revision, group_id=sample.group_id.strip(), split=scope,
                kind='natural', topic=sample.domain.strip(), task_type='dialogue_answer', question=payload['question'], scope=SCOPE,
                permission=Permission(allowed=True, basis='成员授权用于离线评测及演化', granted_by=row.owner_id,
                    granted_at=datetime.fromtimestamp(row.created_at,timezone.utc).isoformat()),
                materials=sources, requirements=sample.requirements, dialogue_request=case_request(payload,sources),
                lab_origin=LabOrigin(contribution_id=row.id,content_sha256=row.content_sha256,
                    topic_group=sample.topic_group.strip(), partition=spec.split, difficulty=sample.difficulty,
                    semantic_requirements=sample.semantic_requirements))
            rows.append((case,row.owner_id,payload['status']))
        selected = stratified(rows,spec.max_samples)
        cases = [case for case,_,_ in selected]
        dataset = Dataset(id=spec.id, revision=spec.revision, annotation_version=spec.annotation_version, cases=cases)
        balance(owner_id for _,owner_id,_ in selected)
        reserve_partitions(db,dataset,spec.split)
        validate_cases(db, dataset, monitoring=spec.split=='monitoring')
    kind = 'lab_monitoring_dataset' if spec.split == 'monitoring' else 'task_dataset'
    return put(kind, dataset.model_dump())


class MonitoringJudgment(Strict):
    case_id: str
    met: bool
    reason: str = Field(min_length=1,max_length=500)


class MonitoringReview(Strict):
    dataset_id: str
    decision_id: str
    reviewer: str = Field(min_length=1,max_length=100)
    judgments: list[MonitoringJudgment] = Field(min_length=2,max_length=100)


def assess_monitoring(spec):
    from storage.research_experiments import get, put
    get(spec.decision_id,'lab_gate_decision')
    dataset = Dataset.model_validate(get(spec.dataset_id,'lab_monitoring_dataset'))
    reviews = {item.case_id:item for item in spec.judgments}
    if len(reviews) != len(spec.judgments) or set(reviews) != {item.id for item in dataset.cases}:
        raise RuntimeUnavailable('人工监控结论必须覆盖每个监控案例。')
    votes = {key:[] for key in ('candidate','baseline')}
    with lab.transaction() as db:
        validate_cases(db,dataset,monitoring=True)
        for case in dataset.cases:
            contribution = checked(db,case.id)
            observation = db.get(lab.AnswerObservation,contribution.task_id)
            result = reviews[case.id]
            if (not observation or observation.decision_id != spec.decision_id
                    or contribution.payload['rollout'] != {'decision_id':spec.decision_id,'variant':observation.variant}):
                raise RuntimeUnavailable('人工复核案例必须属于实际运行的同轮灰度。')
            if result.met and not contribution.payload['reviewed_output']['claims']:
                raise RuntimeUnavailable('缺少可核对结论的任务不能计为人工达标。')
            votes[observation.variant].append(result.met)
    if min(map(len,votes.values())) < 2:
        raise RuntimeUnavailable('人工复核须各覆盖至少两个候选及基线任务。')
    rates = {role:sum(values)/len(values) for role,values in votes.items()}
    return put('lab_monitoring_review',safe_manifest({**spec.model_dump(),'rates':rates,
        'eligible':rates['candidate'] >= rates['baseline']}))

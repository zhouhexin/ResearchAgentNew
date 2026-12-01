"""Authenticated, revision-checked rollout for future laboratory dialogue answers."""
from copy import deepcopy
from datetime import datetime
import json
from time import time

from fastapi import HTTPException
from pydantic import Field
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError, SQLAlchemyError

from agent.runtime_snapshot import RuntimeUnavailable, fingerprint, safe_manifest
from evaluation.lab_gate import HARD_CODES
from evaluation.task_quality import Dataset, Strict
from storage import lab
from storage.lab_operations import audit
from storage.research_experiments import lab_artifact

CHANNEL = 'dialogue_answer'
MAX_FIRST_PERCENT = 25
MIN_OBSERVATIONS = 5


class Approval(Strict):
    decision_id: str = Field(pattern=r'^experiment_[a-f0-9]{48}$')
    expected_revision: int = Field(ge=0)
    percent: int = Field(ge=1, le=100)
    reason: str = Field(min_length=10,max_length=500)
    monitoring_review_id: str | None = Field(default=None,pattern=r'^experiment_[a-f0-9]{48}$')


class Rollback(Strict):
    expected_revision: int = Field(ge=1)


def admin(db, actor, *, lock=False):
    if actor.role != 'admin':
        raise HTTPException(403, detail='只有实验室管理员可以管理灰度发布。')
    row = db.get(lab.Member,actor.id,with_for_update=lock)
    if not row or not row.active or row.role != 'admin':
        raise HTTPException(403, detail='管理员权限已变化，请重新登录。')


def channel_row(db, *, create=False):
    row = db.get(lab.AnswerRelease, CHANNEL, with_for_update=True)
    if row is None and create:
        try:
            with db.begin_nested():
                db.add(lab.AnswerRelease(id=CHANNEL, payload={'revision':0,'active':None,'canary':None,'history':[]}))
                db.flush()
        except IntegrityError:
            pass
        row = db.get(lab.AnswerRelease, CHANNEL, with_for_update=True)
    return row


def study(db, decision_id):
    from evaluation.lab_contributions import validate_cases
    decision = lab_artifact(db,decision_id,'lab_gate_decision')
    frozen = lab_artifact(db, decision['gate_id'],'lab_gate_freeze')
    if (not decision['eligible'] or decision['candidate_binding_id'] != frozen['candidate_binding_id']
            or decision['policy_sha256'] != fingerprint(frozen['policy'])):
        raise RuntimeUnavailable('指定候选哈希及冻结规则的晋级检查未通过。')
    grants = []
    for split in ('development','regression','holdout'):
        dataset_id = frozen[split+'_id']
        dataset = Dataset.model_validate(lab_artifact(db,dataset_id,'task_dataset'))
        validate_cases(db,dataset,lock=True)
        grants.extend(case.lab_origin.contribution_id for case in dataset.cases)
    candidate = lab_artifact(db, decision['candidate_binding_id'],'task_replay_binding')
    baseline = lab_artifact(db, frozen['baseline_binding_id'],'task_replay_binding')
    return frozen, {'decision_id':decision_id,'binding_id':decision['candidate_binding_id'],
        'strategy':strategy(candidate),'runtime':candidate['runtime'],'grant_ids':sorted(set(grants)),
        'baseline_strategy':strategy(baseline)}


def strategy(binding):
    from evaluation.task_replay import Strategy
    return Strategy.model_validate(json.loads(binding['version']['tools_json'])['strategy']).model_dump()


def metrics(db, decision_id):
    rows = db.scalars(select(lab.AnswerObservation).where(lab.AnswerObservation.decision_id == decision_id))
    output = {role:{'tasks':0,'succeeded':0,'hard_errors':0,'calls':0,'seconds':0.0,'timed_tasks':0}
              for role in ('baseline','candidate')}
    for row in rows:
        counts = output[row.variant]
        counts['tasks'] += 1
        counts['succeeded'] += row.status == 'succeeded'
        counts['hard_errors'] += row.error_code in HARD_CODES
        counts['calls'] += row.calls
        if row.seconds is not None:
            counts['seconds'] += row.seconds
            counts['timed_tasks'] += 1
    return output


def status(actor):
    with lab.transaction() as db:
        admin(db,actor)
        row = db.get(lab.AnswerRelease,CHANNEL)
        if not row:
            return {'revision':0,'canary':None,'active':None,'observations':None}
        value = row.payload
        published = value['canary'] or value['active']
        def summary(release):
            return {key:release[key] for key in ('decision_id','binding_id','percent')} if release else None
        return {'revision':value['revision'],'canary':summary(value['canary']),'active':summary(value['active']),
                'observations':metrics(db,published['decision_id']) if published else None}


def publish(actor, approval):
    reason = approval.reason.strip()
    if len(reason) < 10:
        raise RuntimeUnavailable('请提供审批理由及人工质量复核依据。')
    try:
        safe_manifest(reason)
        if '\x00' in reason:
            raise ValueError
        reason.encode('utf-8')
    except ValueError:
        raise RuntimeUnavailable('审批理由含无效字符或敏感配置。') from None
    from evaluation.lab_gate import strategy_binding
    from storage.research_experiments import offline_namespace
    with lab.transaction() as db:
        admin(db,actor,lock=True)
        row = channel_row(db,create=True)
        value = deepcopy(row.payload)
        if value['revision'] != approval.expected_revision:
            raise RuntimeUnavailable('发布修订已变化，请刷新后重新审批。')
        frozen, release = study(db,approval.decision_id)
        with offline_namespace():
            strategy_binding(release['binding_id'])
        if value['canary'] and value['canary']['decision_id'] != approval.decision_id:
            raise RuntimeUnavailable('已有灰度进行中，请先完成或回滚该轮。')
        if not value['history']:
            if release['baseline_strategy']['skills'] or release['baseline_strategy']['instructions']:
                raise RuntimeUnavailable('首次发布须从当前默认回答策略开始。')
            value.update(anchor_binding_id=frozen['anchor_binding_id'], default_binding_id=frozen['baseline_binding_id'])
        incumbent = value['active']['binding_id'] if value['active'] else value['default_binding_id']
        if frozen['baseline_binding_id'] != incumbent or frozen['anchor_binding_id'] != value['anchor_binding_id']:
            raise RuntimeUnavailable('审批所用基线或长期锚点与渠道当前版本不符。')
        counts = metrics(db, approval.decision_id)
        baseline,candidate = counts['baseline'],counts['candidate']
        if candidate['hard_errors']:
            raise RuntimeUnavailable('该决策已出现线上硬错误，须重新冻结并验证。')
        if approval.percent > MAX_FIRST_PERCENT:
            if not value['canary']:
                raise RuntimeUnavailable('首次灰度比例最多为 25%。')
            if min(baseline['tasks'],candidate['tasks']) < MIN_OBSERVATIONS:
                raise RuntimeUnavailable('灰度样本数量或硬约束检查未通过。')
            if (candidate['succeeded']/candidate['tasks'] < baseline['succeeded']/baseline['tasks']
                    or candidate['calls']/candidate['tasks'] > baseline['calls']/baseline['tasks'] * frozen['policy']['max_calls_ratio']
                    or candidate['timed_tasks'] != candidate['tasks'] or baseline['timed_tasks'] != baseline['tasks']
                    or candidate['seconds']/candidate['tasks'] > baseline['seconds']/baseline['tasks'] * frozen['policy']['max_seconds_ratio']):
                raise RuntimeUnavailable('线上可靠性、延迟或调用次数未通过扩大灰度门槛。')
            if not approval.monitoring_review_id:
                raise RuntimeUnavailable('扩大灰度须提供独立的线上人工质量复核。')
            review = lab_artifact(db,approval.monitoring_review_id,'lab_monitoring_review')
            if not review['eligible'] or review['decision_id'] != approval.decision_id:
                raise RuntimeUnavailable('人工质量复核未通过或不属于本次灰度。')
            from evaluation.lab_contributions import validate_cases
            sample = Dataset.model_validate(lab_artifact(db,review['dataset_id'],'lab_monitoring_dataset'))
            validate_cases(db,sample,lock=True,monitoring=True)
            release['grant_ids'] = sorted(set(release['grant_ids']) | {case.id for case in sample.cases})
        release['percent'] = approval.percent
        previous = value['active']
        if approval.percent == 100:
            value.update(active=release, canary=None, previous=previous)
        else:
            value['canary'] = release
        record(value,'publish',actor,approval.decision_id,reason=reason,percent=approval.percent,
               monitoring_review_id=approval.monitoring_review_id)
        row.payload = value
        audit(db,'publish_lab_answer',approval.decision_id,actor=f'member:{actor.id}')
        return {'revision':value['revision'],'decision_id':approval.decision_id,'percent':approval.percent}


def record(value, action, actor, decision_id, **extra):
    value['revision'] += 1
    value['history'].append({'revision':value['revision'],'action':action,'operator':actor.id if actor else 'system',
                             'decision_id':decision_id,'at':time(),**extra})


def authorized(db, release):
    ids = release['grant_ids']
    current = db.scalars(select(lab.EvaluationContribution.id).where(
        lab.EvaluationContribution.id.in_(ids), lab.EvaluationContribution.revoked_at.is_(None))).all()
    return bool(ids) and len(current) == len(ids)


def rollback_state(db, value):
    if value['canary']:
        value['canary'] = None
    elif value['active']:
        previous = value.pop('previous',None)
        value['active'] = previous if previous and authorized(db,previous) else None


def rollback(actor, approval):
    with lab.transaction() as db:
        admin(db,actor,lock=True)
        row = channel_row(db)
        if not row or row.payload['revision'] != approval.expected_revision:
            raise RuntimeUnavailable('发布修订已变化，请刷新后重新操作。')
        value = deepcopy(row.payload)
        target = value['canary'] or value['active']
        if not target:
            raise RuntimeUnavailable('当前没有可回滚的版本。')
        rollback_state(db,value)
        record(value,'rollback',actor,target['decision_id'])
        row.payload = value
        audit(db,'rollback_lab_answer',target['decision_id'],actor=f'member:{actor.id}')
        return {'revision':value['revision']}


def pause_for_withdrawal(db, row, contribution_id, actor):
    if row is None:
        return
    value = deepcopy(row.payload)
    changed = False
    for key in ('canary','active'):
        release = value[key]
        if release and contribution_id in release['grant_ids']:
            value[key] = None
            record(value,'withdrawal_pause',actor,release['decision_id'],contribution_id=contribution_id)
            changed = True
    if changed:
        row.payload = value


def choose(actor, request_id):
    try:
        with lab.transaction() as db:
            row = db.get(lab.AnswerRelease, CHANNEL)
            if row is None:
                return None
            value = row.payload
            active = value['active'] if value['active'] and authorized(db,value['active']) else None
            canary = value['canary'] if value['canary'] and authorized(db,value['canary']) else None
            if not active and not canary:
                return None
            bucket = int(fingerprint([actor.id,request_id])[:8],16)%100
            chosen = canary if canary and bucket < canary['percent'] else active
            watched = canary or active
            return {'revision':value['revision'],'bucket':bucket,'decision_id':watched['decision_id'],
                    'variant':'candidate' if chosen is watched else 'baseline',
                    'binding_id':chosen['binding_id'] if chosen else value['default_binding_id'],
                    'strategy':chosen['strategy'] if chosen else None, 'runtime':watched['runtime']}
    except SQLAlchemyError as exc:
        driver = getattr(exc,'orig',None)
        sqlstate = getattr(driver,'sqlstate',None) or getattr(driver,'pgcode',None)
        if sqlstate == '42P01' and lab.AnswerRelease.__tablename__ in (exc.statement or ''):
            return None
        raise


def observe(task):
    route = task.get('runtime_bindings',{}).get('dialogue_answer',{}).get('lab_release')
    if not route:
        return
    requests = [call for call in task['model_requests'] if call.get('operation')=='dialogue_answer']
    if not requests:
        return
    started, finished = task.get('started_at'), task.get('finished_at')
    seconds = (datetime.fromisoformat(finished)-datetime.fromisoformat(started)).total_seconds() if started and finished else None
    error = (task.get('error') or {}).get('code')
    retry_phase = task['dialogue'].get('citation_retry_phase')
    if retry_phase and retry_phase != 'report':
        error = 'DIALOGUE_CITATION_INVALID'
    with lab.transaction() as db:
        row = channel_row(db)
        if not db.get(lab.AnswerObservation,task['id']):
            db.add(lab.AnswerObservation(task_id=task['id'],decision_id=route['decision_id'],variant=route['variant'],
                status=task['dialogue']['status'],error_code=error,calls=len(task['model_requests']),seconds=seconds))
        if row and route['variant']=='candidate' and error in HARD_CODES:
            value = deepcopy(row.payload)
            active = value['canary'] or value['active']
            if active and active['decision_id']==route['decision_id']:
                rollback_state(db,value)
                record(value,'hard_failure_rollback',None,route['decision_id'],task_id=task['id'],error_code=error)
                row.payload = value
                audit(db,'auto_rollback_lab_answer',route['decision_id'],actor='system')

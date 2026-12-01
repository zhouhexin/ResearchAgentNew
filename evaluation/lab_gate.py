"""Frozen three-way laboratory comparisons for the dialogue answer stage."""
from collections import defaultdict
import json
from time import time

from pydantic import Field

from agent.runtime_snapshot import RuntimeUnavailable, fingerprint
from evaluation import dialogue_replay, evolution, task_replay
from evaluation.replay_jobs import ReplayJob, permission_check, prepare
from evaluation.task_quality import Dataset, Strict, score
from storage.research_experiments import get, put

COMPARATORS = ('baseline', 'anchor', 'candidate')
VALIDATION_SPLITS = ('regression', 'holdout')
HARD_CODES = {'PERMISSION_DENIED', 'SOURCE_OWNERSHIP_ERROR', 'FABRICATED_SOURCE',
              'CROSS_SCOPE_LEAK', 'DIALOGUE_CITATION_INVALID', 'TASK_EVALUATION_INVALID',
              'LAB_EVALUATION_BLOCKED'}


class Policy(Strict):
    revision: str = Field(min_length=1)
    repetitions: int = Field(default=2, ge=2, le=5)
    minimum_groups: int = Field(default=2, ge=2)
    required_domains: list[str] = Field(min_length=1, max_length=15)
    max_success_drop: float = Field(default=0.0, ge=0, le=0.1)
    max_quality_drop: float = Field(default=0.0, ge=0, le=0.1)
    max_semantic_drop: float = Field(default=0.0, ge=0, le=0.1)
    minimum_gain: float = Field(default=0.05, gt=0, le=1)
    max_seconds_ratio: float = Field(default=1.3, ge=1, le=3, allow_inf_nan=False)
    max_calls_ratio: float = Field(default=1.0, ge=1, le=3, allow_inf_nan=False)
    max_tokens_ratio: float | None = Field(default=None, ge=1, le=3, allow_inf_nan=False)
    max_cost_ratio: float | None = Field(default=None, ge=1, le=3, allow_inf_nan=False)
    max_repetition_spread: float = Field(default=0.25, ge=0, le=1)
    total_seconds: int = Field(default=3600, ge=10, le=86400)


class Freeze(Strict):
    development_id: str
    regression_id: str
    holdout_id: str
    baseline_binding_id: str
    anchor_binding_id: str
    candidate_id: str
    policy: Policy


def strategy_binding(identifier):
    binding = get(identifier, 'task_replay_binding')
    version, runtime = task_replay.restore(binding)
    strategy = task_replay.Strategy.model_validate(json.loads(version.tools_json)['strategy'])
    if version.quote_protocol != dialogue_replay.PROTOCOL or strategy.profile != 'standard':
        raise RuntimeUnavailable('在线候选仅接受与当前回答阶段同协议的通用指令和白名单技能。')
    return binding, strategy, runtime


def dataset_for(identifier, split):
    dataset = Dataset.model_validate(get(identifier, 'task_dataset'))
    if {case.split for case in dataset.cases} != {split}:
        raise RuntimeUnavailable('请提供独立的单集合材料包。')
    permission_check(identifier, dataset)
    return dataset


def assert_isolation(datasets, policy):
    from evaluation.lab_contributions import partition_keys
    seen = {}
    for split, dataset in datasets.items():
        if split != 'development':
            domains = {case.topic for case in dataset.cases}
            if set(policy.required_domains) - domains or len({case.group_id for case in dataset.cases}) < policy.minimum_groups:
                raise RuntimeUnavailable('验证集缺少规定领域或独立材料组。')
        for case in dataset.cases:
            for key in partition_keys(case):
                if key in seen and seen[key] != split:
                    raise RuntimeUnavailable('开发、回归与留出之间存在论文、主题或同源材料重叠。')
                seen[key] = split


def freeze(spec):
    datasets = {split:dataset_for(getattr(spec,split+'_id'), split)
                for split in ('development', *VALIDATION_SPLITS)}
    assert_isolation(datasets, spec.policy)
    baseline, standard, runtime = strategy_binding(spec.baseline_binding_id)
    _, anchor, anchor_runtime = strategy_binding(spec.anchor_binding_id)
    candidate = evolution.Candidate.model_validate(get(spec.candidate_id, 'evolution_candidate'))
    if candidate.parent_binding_id != spec.baseline_binding_id or candidate.strategy == standard:
        raise RuntimeUnavailable('候选须基于本次基线，并提供不同的通用策略。')
    if (candidate.strategy.profile != 'standard' or candidate.strategy.max_input_chars != standard.max_input_chars
            or candidate.strategy.max_output_tokens != standard.max_output_tokens or anchor_runtime != runtime
            or anchor.max_input_chars != standard.max_input_chars or anchor.max_output_tokens != standard.max_output_tokens):
        raise RuntimeUnavailable('基线、锚点和候选须使用可比的模型、调用配置与输入输出上限。')
    derived = task_replay.derive_binding(baseline, candidate.strategy, preserve_runtime=True)
    return put('lab_gate_freeze', {**spec.model_dump(), 'candidate_binding_id':put('task_replay_binding', derived),
                                  'frozen_at':time()})


def prepare_comparisons(identifier, *, allow_holdout=False):
    frozen = get(identifier, 'lab_gate_freeze')
    policy = Policy.model_validate(frozen['policy'])
    jobs = {}
    for split in VALIDATION_SPLITS:
        if split == 'holdout' and not allow_holdout:
            continue
        dataset = dataset_for(frozen[split+'_id'], split)
        jobs[split] = {}
        for role in COMPARATORS:
            spec = ReplayJob(dataset_artifact_id=frozen[split+'_id'], binding_artifact_id=frozen[role+'_binding_id'],
                split=split, repetitions=policy.repetitions, max_calls=len(dataset.cases)*policy.repetitions,
                total_seconds=policy.total_seconds, holdout_authorized=split=='holdout',
                dispatch_identity=identifier)
            jobs[split][role] = prepare(spec)[0]
    return jobs


def rates(rows, cases):
    semantic = [(row['status'],judgment) for row in rows for judgment in row['human_judgments']
                if judgment['requirement_id'] in cases[row['case_id']].lab_origin.semantic_requirements]
    human = [(row['status'],judgment) for row in rows for judgment in row['human_judgments']]
    def fraction(judgments):
        return sum(status=='succeeded' and item['verdict']=='met' and item['context']=='independent'
                   for status,item in judgments)/len(judgments)
    return {'success':sum(row['status']=='succeeded' for row in rows)/len(rows),
            'quality':fraction(human), 'semantic':fraction(semantic)}


def assess(dataset, reports, policy):
    cases = {case.id:case for case in dataset.cases}
    reasons = []
    for name, rows in reports.items():
        for row in rows:
            if name=='candidate' and (row['source_status']=='failed' or row['error_code'] in HARD_CODES):
                reasons.append(f'{name} 出现关键来源或权限错误。')
            if row['status']=='succeeded' and (row['source_status']!='passed'
                    or any(not check for check in row.get('dialogue_checks', {}).values())):
                reasons.append(f'{name} 成功项未完成来源及阶段检查。')
            if row['status']=='succeeded' and any(item['context']!='independent' for item in row['human_judgments']):
                reasons.append(f'{name} 缺少完整独立人工判定。')
    slices = defaultdict(set)
    for case in dataset.cases:
        for key in ('overall', f'domain:{case.topic}', f'ability:{case.task_type}'):
            slices[key].add(case.id)
    metrics = {}
    tolerances = {'success':policy.max_success_drop, 'quality':policy.max_quality_drop, 'semantic':policy.max_semantic_drop}
    for name, ids in slices.items():
        values = {role:rates([row for row in rows if row['case_id'] in ids],cases) for role,rows in reports.items()}
        metrics[name] = values
        for ref in ('baseline','anchor'):
            for metric,tolerance in tolerances.items():
                if values['candidate'][metric] + tolerance + 1e-12 < values[ref][metric]:
                    reasons.append(f'{name} 的 {metric} 低于 {ref} 的冻结门槛。')
    overall = metrics['overall']
    if max(overall['candidate'][key]-overall['baseline'][key] for key in tolerances) < policy.minimum_gain - 1e-12:
        reasons.append('未达到冻结的最小收益。')
    for role, rows in reports.items():
        repeated = [rates([row for row in rows if row['repetition']==i],cases) for i in range(1,policy.repetitions+1)]
        if any(max(rate[key] for rate in repeated)-min(rate[key] for rate in repeated) > policy.max_repetition_spread
               for key in tolerances):
            reasons.append(f'{role} 重复运行波动超出冻结门槛。')
    for metric, ceiling in [('seconds',policy.max_seconds_ratio),('calls',policy.max_calls_ratio),
                            ('tokens',policy.max_tokens_ratio),('cost',policy.max_cost_ratio)]:
        if ceiling is None:
            continue
        for ref in ('baseline', 'anchor'):
            values = [row['usage'][metric] for role in ('candidate',ref) for row in reports[role]]
            if None in values or sum(values[:len(values)//2]) > sum(values[len(values)//2:])*ceiling:
                reasons.append(f'相对 {ref} 的 {metric} 未完整计量或超出冻结上限。')
    return metrics, list(dict.fromkeys(reasons))


def decide(identifier, results):
    frozen = get(identifier,'lab_gate_freeze')
    policy = Policy.model_validate(frozen['policy'])
    jobs = prepare_comparisons(identifier, allow_holdout=True)
    if set(results) != set(jobs):
        raise RuntimeUnavailable('须提交回归与留出的独立标注结果。')
    metrics, reasons = {}, []
    for split, roles in jobs.items():
        if set(results[split]) != set(roles):
            raise RuntimeUnavailable('须提交当前基线、长期锚点和候选三组结果。')
        dataset = dataset_for(frozen[split+'_id'], split)
        reports = {}
        for role, job_id in roles.items():
            result_id = results[split][role]
            raw = get(get(result_id,'task_run_annotations')['source_result_id'],'task_replay_result')
            if raw['job_id'] != job_id or raw.get('completed_at',0) < frozen['frozen_at']:
                raise RuntimeUnavailable('结果不属于冻结规则后的指定比较作业。')
            run, actual, _ = evolution.run_artifact(result_id)
            if actual.sha256 != dataset.sha256:
                raise RuntimeUnavailable('结果材料与冻结输入不一致。')
            reports[role] = score(dataset, run, allow_holdout=True)['rows']
        metrics[split], failed = assess(dataset, reports, policy)
        reasons.extend(f'{split}：{reason}' for reason in failed)
    return put('lab_gate_decision', {'gate_id':identifier, 'results':results,
        'candidate_binding_id':frozen['candidate_binding_id'], 'policy_sha256':fingerprint(frozen['policy']),
        'eligible':not reasons, 'reasons':reasons, 'metrics':metrics})

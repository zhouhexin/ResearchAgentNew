"""Restricted local operator entry point for laboratory evaluation and Evolution."""
import argparse
import json
import os
from pathlib import Path

from dotenv import load_dotenv
from pydantic import ValidationError
from sqlalchemy import select

from agent.runtime_snapshot import RuntimeUnavailable
from evaluation import dialogue_replay, evolution, evolution_agent, lab_contributions, lab_gate, task_replay
from evaluation.task_quality import Dataset
from storage import lab
from storage.research_experiments import get, offline_namespace, put


def read_json(path):
    return json.loads(path.read_text(encoding='utf-8'))


def write_private(path, value):
    path.parent.mkdir(parents=True,exist_ok=True,mode=0o700)
    with open(path,'x',encoding='utf-8',opener=lambda name,flags:os.open(name,flags,0o600)) as stream:
        json.dump(value,stream,ensure_ascii=False,indent=2)
        stream.write('\n')


def source_list():
    with lab.transaction() as db:
        return [{**lab_contributions.project(row),'status':row.payload['status'],
                 'error_code':row.payload['error_code'],'evidence_count':len(row.payload['evidence'])}
                for row in db.scalars(select(lab.EvaluationContribution)
                    .order_by(lab.EvaluationContribution.created_at.desc()))]


def register_baseline():
    from api import runtime_bindings
    bundle = runtime_bindings.capture_bundle(('dialogue_answer',))
    binding = runtime_bindings.restore(bundle,'dialogue_answer')
    if binding.settings['method'] != 'json_schema':
        raise RuntimeUnavailable('灰度需要回答阶段使用 JSON Schema。')
    runtime = binding.runtime.model_copy(update={'retries':0})
    strategy = task_replay.Strategy(max_output_tokens=runtime.max_output_tokens or 4000)
    return put('task_replay_binding',task_replay.register(strategy,protocol=dialogue_replay.PROTOCOL,runtime=runtime))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--schema')
    parser.add_argument('--state-dir',type=Path)
    commands = parser.add_subparsers(dest='command',required=True)
    commands.add_parser('sources')
    commands.add_parser('register-baseline')
    commands.add_parser('development-policy')
    for name in ('enroll','candidate','freeze','autonomous','monitoring-assess'):
        command = commands.add_parser(name)
        command.add_argument('spec',type=Path)
        if name=='autonomous':
            command.add_argument('--confirm-model-calls',action='store_true')
    command = commands.add_parser('prepare')
    command.add_argument('gate_id')
    command.add_argument('--allow-holdout',action='store_true')
    command = commands.add_parser('execute')
    command.add_argument('job_id')
    command.add_argument('--confirm-model-calls',action='store_true',required=True)
    command = commands.add_parser('annotate')
    command.add_argument('result_id')
    command.add_argument('judgments',type=Path)
    command = commands.add_parser('decide')
    command.add_argument('gate_id')
    command.add_argument('results',type=Path)
    for name in ('read','source'):
        command = commands.add_parser(name)
        command.add_argument('id')
        command.add_argument('--output',type=Path,required=True)
    args = parser.parse_args(argv)
    load_dotenv(Path(__file__).resolve().parent/'.env')
    if bool(args.schema) != bool(args.state_dir):
        parser.error('--schema 与 --state-dir 须一并提供。')
    if args.schema:
        from manage_lab import restored_environment
        os.environ.update(restored_environment(args.schema,args.state_dir))
        with lab.transaction() as db:
            lab.assert_restored_target(db.connection(),args.schema)
    if not lab.enabled():
        parser.error('请在目标实验室库的配置下执行。')
    if not args.schema:
        lab.verify_restore_configuration()
    with offline_namespace():
        result = run(args)
    if result is not None:
        print(json.dumps(result,ensure_ascii=False))
    return 0


def run(args):
    from evaluation.replay_jobs import permission_check, run_job
    checkpoints = lab.state_dir()/'evaluation'/'checkpoints.sqlite3'
    command = args.command
    if command=='sources':
        return {'items':source_list()}
    if command=='register-baseline':
        return {'binding_id':register_baseline()}
    if command=='development-policy':
        policy = evolution.GatePolicy(revision='lab-development-v1',author='fixed-development-policy',
                                     frozen_before_experiment=True)
        return {'policy_id':put('gate_policy',policy.model_dump())}
    if command=='enroll':
        return {'dataset_id':lab_contributions.enroll(lab_contributions.Selection.model_validate(read_json(args.spec)))}
    if command=='monitoring-assess':
        return {'monitoring_review_id':lab_contributions.assess_monitoring(
            lab_contributions.MonitoringReview.model_validate(read_json(args.spec)))}
    if command=='candidate':
        return {'candidate_id':evolution.register_candidate(evolution.Candidate.model_validate(read_json(args.spec)))}
    if command=='freeze':
        return {'gate_id':lab_gate.freeze(lab_gate.Freeze.model_validate(read_json(args.spec)))}
    if command=='prepare':
        return {'jobs':lab_gate.prepare_comparisons(args.gate_id,allow_holdout=args.allow_holdout)}
    if command=='execute':
        return {'result_id':run_job(args.job_id,checkpoints)}
    if command=='annotate':
        value = get(args.result_id,'task_replay_result')
        job = get(value['job_id'],'task_replay_job')
        permission_check(job['dataset_artifact_id'],Dataset.model_validate(get(job['dataset_artifact_id'],'task_dataset')))
        from manage_research_evaluation import main as evaluation_cli
        evaluation_cli(['annotate',args.result_id,str(args.judgments)])
        return None
    if command=='decide':
        identifier=lab_gate.decide(args.gate_id,read_json(args.results))
        decision=get(identifier,'lab_gate_decision')
        return {'decision_id':identifier,'eligible':decision['eligible'],'reasons':decision['reasons']}
    if command=='autonomous':
        spec=read_json(args.spec)
        parent=get(spec['baseline_binding_id'],'task_replay_binding')
        spec['controller_binding_id']=evolution_agent.register_role(parent,'controller')
        spec['reviewer_binding_id']=evolution_agent.register_role(parent,'reviewer')
        job=evolution_agent.prepare(evolution_agent.AutonomousSpec.model_validate(spec))
        result=evolution_agent.execute(job,checkpoints) if args.confirm_model_calls else None
        return {'job_id':job,'result_id':result}
    if command=='source':
        with lab.transaction() as db:
            row=lab_contributions.checked(db,args.id)
            value={**lab_contributions.project(row),'snapshot':row.payload}
    else:
        value=get(args.id)
        if value.get('protocol') == 'task-dataset-v1':
            dataset=Dataset.model_validate(value)
            if any(case.lab_origin and case.lab_origin.partition=='monitoring' for case in dataset.cases):
                with lab.transaction() as db:
                    lab_contributions.validate_cases(db,dataset,monitoring=True)
            else:
                permission_check(args.id,dataset)
        elif 'run' in value:
            source=get(value['source_result_id'],'task_replay_result') if 'source_result_id' in value else value
            job=get(source['job_id'],'task_replay_job')
            permission_check(job['dataset_artifact_id'],Dataset.model_validate(get(job['dataset_artifact_id'],'task_dataset')))
        elif 'job_id' in value:
            job=get(value['job_id'],'autonomous_evolution_job')
            permission_check(job['dataset_artifact_id'],Dataset.model_validate(get(job['dataset_artifact_id'],'task_dataset')))
        elif 'dataset_artifact_id' in value:
            dataset_id=value['dataset_artifact_id']
            permission_check(dataset_id,Dataset.model_validate(get(dataset_id,'task_dataset')))
    write_private(args.output,value)
    return {'output':str(args.output)}


if __name__=='__main__':
    try:
        raise SystemExit(main())
    except RuntimeUnavailable as exc:
        print(json.dumps({'code':exc.code,'message':str(exc)},ensure_ascii=False))
        raise SystemExit(1) from None
    except (ValidationError, ValueError, OSError) as exc:
        print(json.dumps({'code':'LAB_EVALUATION_COMMAND_FAILED','error_type':type(exc).__name__}))
        raise SystemExit(1) from None

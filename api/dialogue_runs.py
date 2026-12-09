"""Conversational orchestration of the existing research business tools."""
import json
import logging
import re
from datetime import datetime
from time import time
from typing import Literal
from uuid import uuid4

from api.lab_dispatch import submit as dispatch_task
from fastapi import APIRouter, BackgroundTasks, HTTPException
from openai import (APIConnectionError, APIStatusError, APITimeoutError, ContentFilterFinishReasonError,
                    LengthFinishReasonError)
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from agent import dialogue_protocol as protocol, personal_memory
from agent.codex_model import CodexExecutionError
from agent.dialogue_budget import ACTIVE, MEMORY_REFERENCES, RunBudget
from agent.model_diagnostics import model_connection_diagnostic, model_timeout_diagnostic
from agent.research_planner import ACTION_LABELS, ResearchPlan
from agent.runtime_snapshot import RuntimeUnavailable, canonical
from agent.sop_protocol import SopRun
from api import (coverage, dialogue_materials as materials, dialogue_memory, fulltext, lab_memory, papers, plan_reports,
                 rereads, research_execution, research_plans, research_search, runtime_bindings, tasks)
from api import lab_sops
from api.schemas import PaperBatchRequest, PaperToSave
from evaluation.evolution_agent import CallFailed, parse_response
from storage import lab
from storage.research_experiments import ExperimentStopped
from tools.execution_config import scope as tool_scope

router = APIRouter(prefix='/api/v1/agent/runs', tags=['对话式科研'])
logger = logging.getLogger(__name__)
CALLS, SECONDS, PAPERS = 100, 1800, 5
TYPE = 'research_dialogue'
NO_EXTERNAL = re.compile(
    r'(?:不要|禁止|不允许|不可以|无需|不用|不必).{0,12}(?:补搜|补检索|搜索|检索|查找|外部|联网|网上|arxiv|openalex)'
    r'|(?:只|仅)(?:能|需)?(?:用|使用|基于|看|查阅)?(?:已有的?|本地|当前)?(?:文献库|已有论文|本地文献)'
    r'|\b(?:offline|library only|no external search|do not search|don.t search)\b', re.I)
ALLOW_EXTERNAL = re.compile(
    r'(?:^|[，。；,;\n])\s*(?:若有缺口[，,]\s*)?(?:必要时\s*)?'
    r'(?:允许|可以|请|帮我)?(?:在必要时|必要时|直接)?\s*'
    r'(?:补搜|补检索|联网检索|联网搜索|搜索公开文献|外部检索|外部搜索|'
    r'(?:搜索|检索)\s*(?:arxiv|openalex)|search arxiv|allow external search)', re.I)
EXPLICIT_PAPERS = re.compile(r'(?<![A-Za-z0-9])P([1-9][0-9]{0,9})(?![A-Za-z0-9])',re.I)


def answer_materials(evidence):
    ordered = []
    papers_seen = set()
    for row in evidence:
        if row['paper_id'] not in papers_seen:
            ordered.append(row)
            papers_seen.add(row['paper_id'])
    first = {row['evidence_id'] for row in ordered}
    ordered.extend(row for row in evidence if row['evidence_id'] not in first)
    chosen, size = [], 0
    for row in ordered:
        size += len(row['text'])
        if size > 48000:
            break
        chosen.append(row)
    return chosen


class Submit(BaseModel):
    model_config = ConfigDict(extra='forbid',str_strip_whitespace=True)
    message: str = Field(min_length=2,max_length=4500)
    request_id: str | None = Field(default=None,pattern=r'^[A-Za-z0-9_-]{1,80}$')
    use_personal_memory: bool = False
    memory_timezone: str = Field(default='UTC', min_length=1, max_length=80)
    use_lab_memory: bool = False
    sop: SopRun | None = None


class Reply(BaseModel):
    model_config = ConfigDict(extra='forbid',str_strip_whitespace=True)
    action: Literal['clarify','allow_external','local_only','resume','memory_this_dialogue','memory_update']
    prompt_id: str | None = None
    message: str | None = Field(default=None,min_length=1,max_length=1000)


class ChildStopped(Exception):
    def __init__(self, task):
        self.task = task


def read_task(identifier):
    value = tasks.get_task(identifier)
    if value['type'] != TYPE:
        raise HTTPException(404, detail='对话研究任务不存在。')
    return value


def describe(value):
    run = value['dialogue']
    fixed = value.get('sop')
    definition = fixed['definition'] if fixed else {}
    can_resume = (value['status']=='failed' and not run.get('inflight')
                  and run['status'] in {'queued','running'})
    def memory_operations(scope):
        return list(dict.fromkeys(request['operation'] for request in value['model_requests']
            if request.get(scope) and request['status'] == 'completed'))
    memory = value.get('personal_memory')
    lookup = {}
    if (run.get('result') or {}).get('memory_lookup'):
        original = memory['mode'] == 'original'
        field = 'memory_originals' if original else 'memory_summaries'
        try:
            lookup[field] = lab_memory.personal_recall_context(memory, original=original, preview=not original)
        except lab_memory.MemoryUnavailable:
            lookup[field] = []
            error_field = 'memory_originals_error' if original else 'memory_lookup_error'
            lookup[error_field] = '个人记忆已失效，请发起新对话。'
    return {**lookup, 'id':value['id'],'status':'failed' if can_resume else run['status'],
            'stage':value['stage'],'messages':run['messages'],
            'pending':run.get('pending'),'result':run.get('result'),'error':value.get('error'),
            'plan_id':run.get('plan_id'),'execution_id':run.get('execution_id'),
            'steps':list(run['steps']), 'calls_used':len(value['model_requests']),
            'personal_memory':memory,
            'memory_operations':memory_operations('personal_memory'),
            'memory_input_tokens_estimate':sum(
                request.get('personal_memory_input_tokens_estimate', 0) for request in value['model_requests']),
            'explicit_memory_write':value.get('explicit_memory_write'),
            'memory_conflicts':dialogue_memory.describe_conflicts(value),
            'memory_check_pending':bool(value.get('memory_check_pending') and
                time() - datetime.fromisoformat(value['updated_at']).timestamp() < 90),
            'lab_memory':value.get('lab_memory'),
            'lab_memory_operations':memory_operations('lab_memory'),
            'sop':{key:fixed[key] for key in ('id','revision','sha256','preview','definition')} if fixed else None,
            'can_resume':can_resume,
            'budget':{'max_calls':definition.get('max_calls',CALLS),'active_seconds':definition.get('max_seconds',SECONDS),
                      'max_papers':len(fixed['papers']) if fixed else PAPERS,'max_supplements':0 if fixed else 1}}


@router.post('',status_code=202)
def start(body:Submit, background_tasks:BackgroundTasks):
    try:
        memory_clock = personal_memory.memory_clock(time(), body.memory_timezone) if body.use_personal_memory else None
        answer_release = None
        if lab.enabled() and not (body.use_personal_memory or body.use_lab_memory or body.sop):
            from evaluation.lab_release import choose
            answer_release = choose(lab.actor(), body.request_id or uuid4().hex)
        settings = {'answer_release':answer_release} if answer_release else {}
        sop = None
        if body.sop:
            if body.use_personal_memory or body.use_lab_memory:
                raise HTTPException(422,detail='SOP 按独立固定输入运行，请关闭记忆选项。')
            mentioned = {int(key) for key in EXPLICIT_PAPERS.findall(body.message)}
            if mentioned and mentioned != set(body.sop.paper_ids):
                raise HTTPException(422,detail='请让问题中的论文编号与所选 SOP 论文一致。')
            sop=lab_sops.freeze(body.sop)
            if sop['skills']:
                settings['answer_skills']=sop['skills']
        consent = lab_memory.memory_consent() if lab.enabled() else {}
        automatic = consent.get('automatic_capture', False) and not sop
        compare = automatic or consent.get('compare_explicit', False)
        operations = [operation for operation in runtime_bindings.OPERATIONS
                      if (operation != personal_memory.OPERATION or automatic)
                      and (operation != personal_memory.COMPARE_OPERATION or compare)
                      and (operation != 'dialogue_compare_answers' or not sop)
                      and (operation != 'dialogue_memory_intent' or body.use_personal_memory)]
        bundle = runtime_bindings.capture_bundle(operations, **settings)
        policy = 'local_only' if sop or NO_EXTERNAL.search(body.message) else (
            'allowed' if ALLOW_EXTERNAL.search(body.message) else 'ask')
        run = {'status':'queued','messages':[{'role':'user','text':body.message}],
               'external':policy,'steps':{},'pending':None}
        catalogue = lab_memory.capture_personal_catalogue() if body.use_personal_memory else None
        public_memory = lab_memory.freeze(body.message, public=True) if body.use_lab_memory else None
        task = tasks.create_task(task_type=TYPE,stage='等待理解需求',deduplicate=bool(body.request_id),
            dedup_key=body.request_id,dedup_finished=True,metadata={'research_goal':body.message,'dialogue':run,'model_requests':[],
                                               'personal_memory':None, 'personal_memory_catalogue':catalogue,
                                               'personal_memory_clock':memory_clock,
                                               'memory_consent':consent,
                                               'lab_memory':public_memory,'sop':sop,
                                               'memory_check_pending':bool(compare),
                                               **runtime_bindings.metadata(bundle,'dialogue')})
        memory_enabled = task.get('personal_memory_catalogue') is not None or bool(task.get('personal_memory'))
        prior_clock = task.get('personal_memory_clock')
        if (task['research_goal'] != body.message or memory_enabled != body.use_personal_memory
                or (prior_clock and prior_clock['timezone'] != body.memory_timezone)
                or bool(task.get('lab_memory')) != body.use_lab_memory
                or sop_selection(task.get('sop')) != (body.sop.model_dump() if body.sop else None)):
            raise HTTPException(409,detail='提交编号已用于另一项需求、记忆设置或 SOP 版本。')
        if lab.enabled() and (not task.get('_reused') or task.get('explicit_memory_write', {}).get('failed')):
            dialogue_memory.remember_explicit(task)
        if not task.get('_reused') or task['status']=='queued':
            dispatch_task(background_tasks, worker,task['id'])
        return {'task_id':task['id']}
    except RuntimeUnavailable as exc:
        raise runtime_bindings.unavailable(exc) from None
    except ValueError as exc:
        raise HTTPException(422,detail=str(exc)) from None


@router.get('/{identifier}')
def detail(identifier:str):
    return describe(read_task(identifier))


@router.get('/{identifier}/memory-originals')
def memory_originals(identifier: str):
    task = read_task(identifier)
    snapshot = task.get('personal_memory')
    if (not (task['dialogue'].get('result') or {}).get('memory_lookup')
            or not snapshot or snapshot['mode'] != 'status'):
        raise HTTPException(404, detail='本轮没有可展开的进度记录。')
    try:
        return {'items':lab_memory.personal_recall_context(snapshot, original=True)}
    except lab_memory.MemoryUnavailable as exc:
        raise runtime_bindings.unavailable(exc) from None


def sop_selection(snapshot):
    if not snapshot:
        return None
    return {**{key:snapshot[key] for key in ('id','revision','preview')},
            'paper_ids':[row['paper_id'] for row in snapshot['papers']]}


@router.post('/{identifier}/reply',status_code=202)
def reply(identifier:str, body:Reply, background_tasks:BackgroundTasks):
    read_task(identifier)
    if body.action in {'memory_this_dialogue', 'memory_update'}:
        if not lab.enabled() or not body.prompt_id or body.message is not None:
            raise HTTPException(422, detail='请确认当前对话中的一条个人记忆冲突。')
        dialogue_memory.reply(identifier, body.prompt_id, update=body.action == 'memory_update')
        return {'task_id':identifier}
    with tasks.connection() as db:
        db.execute('BEGIN IMMEDIATE')
        value = json.loads(db.execute('SELECT payload FROM tasks WHERE id=?',(identifier,)).fetchone()[0])
        run = value['dialogue']
        pending = run.get('pending')
        if body.action == 'resume':
            if not describe(value)['can_resume']:
                raise HTTPException(409,detail='此任务没有可安全继续的阶段。')
        else:
            if run['status']!='waiting' or not pending or body.prompt_id!=pending['id']:
                raise HTTPException(409,detail='这条确认已经处理，请刷新任务。')
            if pending['kind']=='external' and body.action in {'allow_external','local_only'}:
                run['external'] = 'allowed' if body.action=='allow_external' else 'local_only'
                message = '同意按所列范围补搜并读取公开全文。' if body.action=='allow_external' else '使用已有材料交付。'
            elif pending['kind']=='clarify' and body.action=='clarify' and body.message:
                message = body.message
                run['clarified'] = True
                if NO_EXTERNAL.search(message):
                    run['external'] = 'local_only'
                elif run['external'] == 'ask' and ALLOW_EXTERNAL.search(message):
                    run['external'] = 'allowed'
            else:
                raise HTTPException(422,detail='回复与当前确认事项不匹配。')
            run['messages'].append({'role':'user','text':message,'approval':pending['kind']=='external'})
            run['deadline'] = time()+run.pop('remaining_seconds')
            run['pending'] = None
        run['status'] = 'queued'
        value.update(status='queued',error=None,stage='等待继续研究',updated_at=tasks.now())
        value['memory_check_pending'] = personal_memory.COMPARE_OPERATION in value.get('runtime_bindings', {})
        db.execute('UPDATE tasks SET payload=? WHERE id=?',(json.dumps(value,ensure_ascii=False),identifier))
    if lab.enabled() and body.action == 'clarify':
        dialogue_memory.remember_explicit(value)
    dispatch_task(background_tasks, worker,identifier)
    return {'task_id':identifier}


class Run:
    def __init__(self, task):
        self.id = task['id']
        self.state = task['dialogue']
        self.bundle = task['runtime_bindings']
        self.memory = task.get('personal_memory')
        self.memory_catalogue = task.get('personal_memory_catalogue')
        self.memory_clock = task.get('personal_memory_clock')
        self.public_memory = task.get('lab_memory')
        self.sop = task.get('sop')
        definition = self.sop['definition'] if self.sop else {}
        self.state.setdefault('deadline',time()+definition.get('max_seconds',SECONDS))
        self.budget = RunBudget(self.id,self.state['deadline'],definition.get('max_calls',CALLS))

    def save(self, title, **changes):
        tasks.update_task(self.id, dialogue=self.state,stage=title,**changes)

    def check_context(self):
        if self.sop:
            lab_sops.check_fixed(self.sop)
        return {'personal_memory':lab_memory.personal_recall_context(self.memory),
                'lab_memory':lab_memory.prompt_context(self.public_memory, public=True)}

    def recall_personal(self, tag, intent, goal, window):
        if self.memory_catalogue is None or self.state.get('personal_recall_stage') == tag:
            return
        self.memory = lab_memory.select_personal_recall(
            self.memory_catalogue, intent['recall'], goal, intent['memory_terms'], window)
        self.state['personal_recall_stage'] = tag
        self.save('已判断本轮记忆需求', personal_memory=self.memory)

    def once(self, name, title, action):
        if name in self.state['steps']:
            return self.state['steps'][name]
        self.budget.remaining()
        self.check_context()
        self.state['inflight'] = name
        self.save(title)
        value = action()
        self.state['steps'][name] = value
        self.state.pop('inflight')
        self.save(title)
        return value

    def child(self, starter):
        queue = BackgroundTasks()
        submitted = starter(queue)
        identifier = submitted['task_id']
        value = tasks.get_task(identifier)
        if value.get('root_task_id') != self.id and value['status'] != 'succeeded':
            raise ChildStopped({'error':{'code':'RESEARCH_CHILD_BUSY','message':'已有相关任务在运行。'}})
        with tasks.task_scope(identifier):
            for job in queue.tasks:
                self.budget.remaining()
                job.func(*job.args,**job.kwargs)
            self.budget.remaining()
        return submitted, tasks.get_task(identifier)

    def ask(self, kind, question):
        self.state.update(status='waiting',pending={'id':uuid4().hex,'kind':kind,'question':question},
                          remaining_seconds=self.budget.remaining())
        self.state['messages'].append({'role':'assistant','text':question})
        self.save('等待你的回复')

    def complete(self, result, *, partial=False):
        self.check_context()
        if self.sop:
            materials.verify_selection(self.sop['papers'])
        status = 'partial' if partial else 'succeeded'
        self.state.update(status=status,result=result,pending=None)
        artifacts = [{'kind':'dialogue_result','id':self.id,'relation':'output'}]
        if result.get('report_id'):
            artifacts.append({'kind':'review','id':result['report_id'],'relation':'output'})
        if result.get('draft_id'):
            artifacts.append({'kind':'review_draft','id':result['draft_id'],'relation':'output'})
        if result.get('coverage_id'):
            artifacts.append({'kind':'coverage','id':result['coverage_id'],'relation':'output'})
        self.save('已交付部分结果' if partial else '研究已完成',status='failed' if partial else 'succeeded',
                  progress=100,error=None,result_id=result.get('report_id'),execution_artifacts=artifacts)

    def model(self, operation, body):
        context = self.check_context()
        references = {}
        if operation in {'dialogue', 'dialogue_memory_intent', 'dialogue_answer'}:
            supplied = {scope:notes for scope, notes in context.items() if notes}
            if operation == 'dialogue_memory_intent':
                supplied.pop('personal_memory', None)
                body = {**body, 'memory_clock':{key:self.memory_clock[key] for key in ('local_date','timezone')}}
            body = {**body, **supplied}
            for scope, snapshot in (('personal_memory', self.memory), ('lab_memory', self.public_memory)):
                if scope in supplied:
                    references[scope] = snapshot['entries']
            if 'personal_memory' in supplied:
                references.update(lab_memory.personal_usage(self.memory, supplied['personal_memory']))
        _, schema = protocol.CONTRACTS[operation]
        binding = runtime_bindings.restore(self.bundle,operation)
        prompt = binding.version.contract(operation)['prompt']
        strategy = binding.tools.get('answer_strategy')
        if strategy and len(canonical(body)) > strategy['max_input_chars']:
            raise RuntimeUnavailable('本轮输入超过已固定灰度策略的评测范围。')
        method = binding.settings['method']
        token = MEMORY_REFERENCES.set(references)
        try:
            with binding.llm() as llm:
                response = llm.with_structured_output(schema,method=method,
                    strict=True if method=='json_schema' else None,include_raw=True).invoke([
                        ('system',prompt),('human',json.dumps(body,ensure_ascii=False))])
        finally:
            MEMORY_REFERENCES.reset(token)
        self.check_context()
        return parse_response(response,schema).model_dump()

    def plan(self, goal):
        snapshot = self.memory if self.memory and self.memory['policy'] == lab_memory.RECALL_POLICY else None
        request = research_plans.PlanRequest(goal=goal)
        if snapshot and snapshot['entries']:
            starter = lambda q:research_plans.start_planning_with_memory(request, q, snapshot)
        else:
            starter = lambda q:research_plans.start_planning(request, q)
        _, child = self.child(starter)
        if child['status']!='succeeded':
            raise ChildStopped(child)
        return research_plans.get_plan(child['result_id'])

    def revision(self, record, actions, query=None):
        expected = self.state.get('active_plan_revision', record['revision'])
        value = ResearchPlan.model_validate(record['plan']).model_dump()
        value['search_queries'] = [query] if query else value['search_queries'][:1]
        if 'analyze_papers' not in actions:
            value['deliverables'] = ['paper_list']
        elif 'generate_review' not in actions:
            value['deliverables'] = ['paper_list','paper_analysis','comparison_matrix']
        value['steps'] = [dict(number=i,action=action,title=ACTION_LABELS[action],
            purpose=value['objective'],inputs=['固定研究范围'],outputs=['当前步骤结果'],depends_on=[i-1] if i>1 else [])
            for i,action in enumerate(actions,1)]
        revised = research_plans.save_plan_revision(record['id'], research_plans.PlanUpdate(
            expected_revision=expected,plan=ResearchPlan.model_validate(value)),edited_by_user=False)
        self.state['active_plan_revision'] = revised['revision']
        self.record_plan(revised)
        return revised

    def record_plan(self, record):
        self.state['plan_id'] = record['id']
        tasks.update_task(self.id,dialogue=self.state,plan_id=record['id'],plan_revision=record['revision'],
            plan_snapshot_id=record.get('plan_snapshot_id'),research_questions=record['plan']['research_questions'],
            research_scope=record['plan']['scope'])

    def external(self, plan, slots, query, existing_ids):
        if not slots:
            return []
        record = self.revision(plan,['search_papers','screen_papers'],query)
        submitted, task = self.child(lambda q:research_search.start_search(
            record['id'],research_search.SearchRequest(expected_revision=record['revision'],per_query=8),q))
        if task['status']!='succeeded':
            raise ChildStopped(task)
        run = research_search.get_search(record['id'],submitted['run_id'])['run']
        candidates = [candidate for candidate in run['candidates']
                      if run['screenings'].get(candidate['candidate_id'],{}).get('decision')=='included']
        allowed = set(PaperToSave.model_fields)
        result = []
        search_binding = runtime_bindings.restore(self.bundle,'search')
        config = search_binding.tools['search']
        acquired = 0
        for item in candidates:
            if len(result) >= min(2, slots) or acquired >= min(2, slots):
                break
            remaining = self.budget.remaining()
            settings = {key:min(val,remaining) for key,val in config['pdf_download'].items()}
            with tool_scope(dict(config,pdf_download=settings)):
                response = papers.save_papers_batch(PaperBatchRequest(papers=[
                    {key:value for key,value in item.items() if key in allowed}]))
                paper_id = response['results'][0]['paper_id']
                if not paper_id or paper_id in existing_ids or any(row['paper_id']==paper_id for row in result):
                    continue
                local = materials.library(plan['plan']['scope'],[],[paper_id])
                if not local:
                    acquired += 1
                    _, task = self.child(lambda q:fulltext.fetch_fulltext(paper_id,q))
                    if task['status']!='succeeded':
                        continue
                    local = materials.library(plan['plan']['scope'],[],[paper_id])
                result.extend(local)
        return result

    def selections(self, candidates, goal, plan, explicit, limit):
        if explicit:
            return [row for row in candidates if row['paper_id'] in explicit][:limit]
        if not candidates:
            return []
        body = {'question':goal,'criteria':plan['scope'],'limit':limit,'candidates':[
            {key:row[key] for key in ('paper_id','title','year','abstract','analysis_id')}
            for row in candidates]}
        ids = self.model('dialogue_select',body)['paper_ids']
        by_id = {p['paper_id']:p for p in candidates}
        if len(ids)>limit or len(ids)!=len(set(ids)) or set(ids)-by_id.keys():
            raise ValueError('选文超出本轮候选。')
        return [by_id[identifier] for identifier in ids]

    def answer(self, key, questions, evidence):
        if not evidence:
            return {'claims':[],'gaps':questions,'evidence':{},'stop_reason':'missing_fulltext'}
        # Preserve at least one fragment per paper while bounding each request.
        chosen = answer_materials(evidence)
        offered = {row['evidence_id']:row for row in chosen}
        body = {'questions':questions,'evidence':[
            {k:r[k] for k in ('evidence_id','paper_id','paper_title','text','page_number')} for r in chosen]}
        def write():
            request = dict(body)
            if self.state.get('citation_retry_phase') == key:
                request['feedback'] = '上一份回答引用格式无效。请逐字复制给出的 evidence_id，去重并核对归属。'
            try:
                draft = self.model('dialogue_answer',request)
            except ValidationError as exc:
                raise InvalidCitation() from exc
            for claim in draft['claims']:
                refs = claim['evidence_ids']
                if not claim['statement'].strip() or set(refs)-offered.keys() or len(refs)!=len(set(refs)):
                    raise InvalidCitation()
            return draft
        try:
            step = key+'_answer_retry' if self.state.get('citation_retry_phase')==key else key+'_answer'
            draft = self.once(step,'正在生成带引用的回答',write)
        except InvalidCitation:
            if self.state.get('citation_retry'):
                raise
            self.state.update(citation_retry=True,citation_retry_phase=key)
            self.state.pop('inflight',None)
            self.save('引用校验未通过，正在用同一材料重试')
            draft = self.once(key+'_answer_retry','正在重新检查引用',write)
        if not draft['claims']:
            return {'claims':[],'gaps':draft['gaps'] or questions,'evidence':{}}
        by_ref = {item['evidence_id']:item for item in body['evidence']}
        review_input = {'questions':questions,'claims':[
            {'claim_index':index,'statement':claim['statement'],
             'evidence':[by_ref[ref] for ref in claim['evidence_ids']]}
            for index,claim in enumerate(draft['claims'])]}
        verdict = self.once(key+'_verify','正在独立核验回答',lambda:self.model('dialogue_verify',review_input))
        indices = sorted(item['claim_index'] for item in verdict['verdicts'])
        if indices != list(range(len(draft['claims']))):
            raise ValueError('独立核验未覆盖所有结论。')
        claims, gaps = [], [*draft['gaps'],*verdict['uncovered']]
        for item in verdict['verdicts']:
            claim = draft['claims'][item['claim_index']]
            if item['verdict']=='supported':
                claims.append(claim)
            else:
                gaps.append('尚未核实：'+claim['statement'])
        accepted = {ref:offered[ref] for claim in claims for ref in claim['evidence_ids']}
        materials.verify_evidence(list(accepted.values()))
        return {'claims':claims,'gaps':list(dict.fromkeys(gaps)),'evidence':accepted}

    def prefers_answer(self, key, questions, before, after):
        if self.sop:
            return len(after['claims']) >= len(before['claims'])
        if not after['claims'] or before == after:
            return False
        def compare():
            payload = {'questions':[{'question_id':f'Q{i}', 'question':question}
                                    for i, question in enumerate(questions, 1)],
                       'before':{field:before[field] for field in ('claims','gaps')},
                       'after':{field:after[field] for field in ('claims','gaps')}}
            try:
                report = self.model('dialogue_compare_answers', payload)
                decision = protocol.coverage_decision(report, questions, len(before['claims']), len(after['claims']))
            except Exception as exc:
                logger.warning('回答覆盖比较未完成 task=%s error_type=%s', self.id, type(exc).__name__)
                return {'decision':'comparison_unavailable', 'error_type':type(exc).__name__}
            return {**report, 'decision':decision}
        result = self.once(key+'_coverage_compare','正在比较新旧回答对原问题的覆盖',compare)
        return result['decision'] == 'improved'

    def execution(self, plan, selected):
        if len(selected)<2:
            return None
        actions = ['select_library_papers','analyze_papers','compare_papers']
        if not self.sop or self.sop['definition']['workflow']=='review':
            actions.append('generate_review')
        record = self.revision(plan,actions)
        submitted, task = self.child(lambda q:research_execution.start_library_execution(record['id'],
            research_execution.LibraryExecutionRequest(expected_revision=record['revision'],
                papers=[{'paper_id':row['paper_id'],'analysis_id':row['analysis_id'],
                         **({'expected_document_id':row['document_id'],
                             'expected_document_sha256':row['document_sha256']} if self.sop else {})} for row in selected],
                analysis_scope='fast'),q))
        self.state['execution_id'] = submitted['execution_id']
        if task['status']!='succeeded':
            raise ChildStopped(task)
        source_run = coverage.source_run if self.sop and self.sop['definition']['workflow']=='coverage' else plan_reports.source_run
        execution = source_run(record['id'],submitted['execution_id'])
        fixed = {row['paper_id']:(row['document_id'],row['document_sha256']) for row in selected}
        for paper in execution['papers']:
            source = paper['fulltext']
            if fixed.get(paper['paper_id']) != (source['document_id'],source['content_sha256']):
                raise RuntimeUnavailable('综述的分析输入与已固定的全文版本不一致，请重新研究。')
        return {'plan_id':record['id'],'execution_id':submitted['execution_id']}

    def cover(self, search):
        _, task = self.child(lambda q:coverage.start_coverage(search['plan_id'],search['execution_id'],
            coverage.CoverageRequest(),q))
        if task['status']!='succeeded':
            raise ChildStopped(task)
        return coverage.read(task['result_id'])

    def refine_report(self, assessed):
        """Use the existing fixed-context reread and coverage branch for one local gap."""
        for question in assessed['report']['questions']:
            if question['status'] == 'answered':
                continue
            for index, suggestion in enumerate(question['suggestions']):
                if suggestion['action'] != 'read_existing':
                    continue
                for paper_id in suggestion['paper_ids']:
                    preview = rereads.preview(assessed['id'], rereads.PreviewRequest(
                        question_id=question['question_id'], suggestion_index=index, paper_id=paper_id))
                    evidence_ids = [row['evidence_id'] for row in preview['candidates'] if not row['already_read']][:3]
                    if not evidence_ids:
                        continue
                    remaining = int(self.budget.remaining())
                    if remaining < 10:
                        raise ExperimentStopped('EXPERIMENT_DEADLINE_EXCEEDED')
                    _, task = self.child(lambda q:rereads.confirm(rereads.ConfirmRequest(
                        preview_id=preview['id'], evidence_ids=evidence_ids, total_seconds=remaining),q))
                    if task['status'] != 'succeeded':
                        return None
                    branch, check = self.child(lambda q:rereads.recheck(task['id'],q))
                    if check['status'] != 'succeeded':
                        return None
                    self.state['execution_id'] = branch['execution_id']
                    return {'plan_id':branch['plan_id'], 'execution_id':branch['execution_id'],
                            'coverage':coverage.read(check['result_id'])}
        return None

    def report(self, search, plan):
        dimensions = plan['comparison_dimensions'] or ['方法与适用条件']
        question = '；'.join(plan['research_questions'])[:1000]
        _, task = self.child(lambda q:plan_reports.start_report(search['plan_id'],search['execution_id'],
            plan_reports.ReportRequest(research_question=question,
                comparison_dimensions=list(dict.fromkeys(d[:150] for d in dimensions))[:10]),q))
        if task['status']=='succeeded':
            return {'report_id':task['result_id']}
        with tasks.connection() as db:
            drafts = [value for row in db.execute('SELECT payload FROM tasks')
                      if (value:=json.loads(row[0])).get('parent_task_id')==task['id'] and value.get('draft_id')]
        reason = task.get('error') or {}
        return {'draft_id':drafts[-1]['draft_id'] if drafts else None,'stop_reason':reason.get('code'),
                'message':reason.get('message')}


class InvalidCitation(ValueError):
    pass


def run_research(run):
    state = run.state
    goal = '\n'.join(item['text'] for item in state['messages']
                     if item['role']=='user' and not item.get('approval'))
    if run.sop:
        original=run.once('sop_plan','正在制定 SOP 研究计划',lambda:run.plan(goal))
        if state.get('plan_id')!=original['id']:
            run.record_plan(original)
        workflow=run.sop['definition']['workflow']
        selected=run.sop['papers']
        specific=[row['paper_id'] for row in selected]
        terms=materials.terms_for({'terms':[]},original['plan'])
        return finish_research(run,'sop',{'deliverable':workflow},original,selected,terms,specific,len(specific))
    tag = 'clarified' if state.get('clarified') else 'initial'
    operation = 'dialogue_memory_intent' if run.memory_catalogue is not None else 'dialogue'
    intent = run.once(tag+'_intent','正在理解你的需求',lambda:run.model(operation,{'request':goal}))
    mode = intent.get('recall')
    window = None
    if mode:
        selection = intent['memory_time'] if mode != 'none' else {'period':'current'}
        window = personal_memory.recall_time(selection, run.memory_clock)
        if window is None:
            question = '你想查哪个日期、时段或版本的个人记忆？可以回复「上周」、「上一版本」或具体日期。'
            if not state.get('clarified'):
                return run.ask('clarify', question)
            return run.complete({'gaps':[question]}, partial=True)
    if mode in {'status', 'original'}:
        run.recall_personal(tag, intent, goal, window)
        if run.memory['entries']:
            message = '以下是匹配的个人记忆原话。' if mode == 'original' else '以下是匹配的进度记录。'
        elif window['kind'] != 'current':
            message = '没有找到这个时间或版本的可用记忆。'
        else:
            message = '没有匹配的个人记忆。可在新对话里补充事项名称。'
        return run.complete({'memory_lookup':True, 'message':message})
    if intent['clarification']:
        question = protocol.CLARIFICATION_QUESTIONS[intent['clarification']]
        if not state.get('clarified'):
            return run.ask('clarify',question)
        return run.complete({'gaps':[question]},partial=True)
    run.recall_personal(tag, intent, goal, window)
    original = run.once(tag+'_plan','正在制定研究计划',lambda:run.plan(goal))
    if state.get('plan_id') != original['id']:
        run.record_plan(original)
    plan = original['plan']
    scope = plan['scope']
    specific = list(dict.fromkeys(int(p) for p in EXPLICIT_PAPERS.findall(goal) if int(p)<=2147483647))
    count = scope.get('requested_paper_count')
    if (max(len(specific),count or 0)>PAPERS or (intent['deliverable']=='report' and count==1)):
        if not state.get('clarified'):
            return run.ask('clarify','本轮最多使用 5 篇论文，跨论文报告至少需要 2 篇。请指定符合范围的论文或改为普通问答。')
        return run.complete({'gaps':['所需篇数超出当前任务范围。']},partial=True)
    limit = count or PAPERS
    terms = materials.terms_for(intent,plan)
    selected = run.once(tag+'_selection','正在搜索文献库并选择论文',lambda:run.selections(
        materials.library(scope,terms,specific),goal,plan,specific,limit))
    return finish_research(run,tag,intent,original,selected,terms,specific,limit)


def finish_research(run, tag, intent, original, selected, terms, specific, limit):
    state = run.state
    plan = original['plan']
    questions = plan['research_questions']
    is_report = intent['deliverable']=='report'
    needs_coverage = is_report or intent['deliverable']=='coverage' or intent['deliverable']=='review'
    is_report = is_report or intent['deliverable']=='review'
    allows_reread = not run.sop or run.sop['definition']['rereads']>0
    paper_ids = [row['paper_id'] for row in selected]
    missing = [f'指定文献 P{p} 缺少符合范围的可读全文。' for p in specific if p not in paper_ids]
    expected = len(specific) if run.sop else plan['scope'].get('requested_paper_count')
    if expected and len(selected)<expected:
        missing.append(f'当前只有 {len(selected)} 篇符合条件的可读论文，原需求为 {expected} 篇。')
    evidence = run.once(tag+'_read','正在读取已有论文原文',lambda:materials.evidence_for(selected,terms))
    verified = run.answer(tag+'_local',questions,evidence)
    state['result'] = {**verified, 'paper_ids': paper_ids}
    run.save('已保存首轮核验结果')
    gaps = [*verified['gaps'],*missing]
    initial_execution = None
    coverage_id = None
    coverage_attempted_reread = False
    if needs_coverage and len(selected)>=2:
        initial_execution, assessed = run_report_inputs(run,tag,original,selected)
        coverage_id = assessed['id'] if assessed else None
        coverage_gaps = uncovered(assessed)
        if coverage_gaps and allows_reread:
            coverage_attempted_reread = True
            refined = run.once(tag+'_report_reread','正在补读并复核综述的证据缺口',
                               lambda:run.refine_report(assessed))
            if refined:
                initial_execution = refined
                coverage_id = refined['coverage']['id']
                coverage_gaps = uncovered(refined['coverage'])
        gaps.extend(coverage_gaps)
    elif is_report:
        gaps.append('跨论文综述至少需要两篇有可读全文的论文。')

    if gaps and allows_reread and not (run.sop and coverage_attempted_reread):
        more = run.once(tag+'_reread','正在补读相关原文',lambda:materials.evidence_for(
            selected,terms,[r['evidence_id'] for r in evidence]))
        if more:
            evidence = [*evidence,*more]
            reread = run.answer(tag+'_reread',questions,evidence)
            if run.prefers_answer(tag+'_reread',questions,verified,reread):
                verified = reread
                gaps = [*verified['gaps'],*missing]
                if is_report and initial_execution is None:
                    gaps.append('跨论文综述至少需要两篇有可读全文的论文。')
                elif needs_coverage:
                    gaps.extend(coverage_gaps)
                state['result'] = {**verified, 'paper_ids': paper_ids}
                run.save('已保存补读核验结果')

    # External queries must not fall back to terms inferred from memory notes.
    uses_memory = any(snapshot and snapshot['entries'] for snapshot in (run.memory, run.public_memory))
    fallback_query = None if uses_memory else next(iter(terms), None)
    query = next(iter(plan.get('search_queries', [])), fallback_query)
    can_search = bool(gaps and not specific and len(selected)<limit and query)
    if can_search and state['external']=='ask':
        scope = plan['scope']
        sources = scope.get('venue_slugs') or scope.get('requested_sources') or (
            [scope['venue_slug']] if scope.get('venue_slug') else ['arXiv'])
        dates = f"{scope.get('start_year') or '不限'} 至 {scope.get('end_year') or '不限'}"
        return run.ask('external',f"当前材料仍有缺口。是否允许用「{query}」在 "
                       f"{'、'.join(sources)}（{dates}）补搜一次，并保存、读取符合条件的公开全文？")

    if can_search and state['external']=='allowed':
        added = run.once(tag+'_external','正在补搜并读取公开全文',lambda:run.external(
            original,limit-len(selected),query,paper_ids))
        actual = [row for row in added if row['paper_id'] not in paper_ids]
        if not actual:
            gaps.append('本轮补检索未取得新的合格全文。')
        else:
            selected = [*selected,*actual]
            paper_ids = [r['paper_id'] for r in selected]
            extra = run.once(tag+'_external_read','正在读取新增原文',
                             lambda:materials.evidence_for(actual,terms))
            revised = run.answer(tag+'_supplement',questions,[*evidence,*extra])
            if run.prefers_answer(tag+'_supplement',questions,verified,revised):
                verified = revised
            gaps = [*verified['gaps']]
            if expected and len(selected)<expected:
                gaps.append(f'只取得 {len(selected)} 篇可读论文，原需求为 {expected} 篇。')
            state['result'] = {**verified, 'paper_ids': paper_ids}
            run.save('新增材料核验完成')
            if is_report and len(selected)>=2:
                initial_execution, assessed = run_report_inputs(run,tag+'_supplement',original,selected)
                coverage_id = assessed['id'] if assessed else None
                gaps.extend(uncovered(assessed))

    if not paper_ids and not specific:
        gaps.insert(0,'站内文献库没有找到符合本轮范围且有可读全文的论文。')
    result = {**verified,'gaps':list(dict.fromkeys(gaps)),'paper_ids':paper_ids}
    if run.sop and coverage_id:
        result['coverage_id']=coverage_id
    if is_report and initial_execution:
        report = run.once(tag+'_report','正在生成综述并进行发布前独立审查',
            lambda:run.report(initial_execution,plan))
        if report.get('stop_reason') == 'REVIEW_VALIDATION_FAILED' and (
                state.get('citation_retry_phase')=='report' or not state.get('citation_retry')):
            state.update(citation_retry=True,citation_retry_phase='report')
            run.save('引用结构未通过，正在用同一材料重新生成')
            report = run.once(tag+'_report_retry','正在重新生成并独立审查',
                              lambda:run.report(initial_execution,plan))
        result.update(report)
    if is_report and not result.get('report_id'):
        result.setdefault('stop_reason','report_not_ready')
    run.complete(result,partial=bool(result['gaps'] or not result['claims'] or result.get('stop_reason')))


def run_report_inputs(run, key, original, selected):
    # One checkout per library revision. An explicit restart never regenerates an unknown child request.
    execution = run.once(key+'_execution','正在分析选定论文',lambda:run.execution(
        original,selected))
    if not execution:
        return None, None
    assessed = run.once(key+'_coverage','正在检查研究问题覆盖',lambda:run.cover(execution))
    return execution, assessed


def uncovered(assessed):
    if not assessed:
        return ['无法准备跨论文分析。']
    return [question['question']+'：'+('；'.join(question.get('gaps',[])) or '证据待补充')
            for question in assessed['report']['questions'] if question['status']!='answered']


def claim(identifier):
    with tasks.connection() as db:
        db.execute('BEGIN IMMEDIATE')
        row = db.execute('SELECT payload FROM tasks WHERE id=?',(identifier,)).fetchone()
        task = json.loads(row[0])
        if task['status']!='queued' or task['dialogue']['status']!='queued':
            return None
        task['status'] = 'running'
        task['dialogue']['status'] = 'running'
        task['memory_check_pending'] = personal_memory.COMPARE_OPERATION in task.get('runtime_bindings', {})
        task['started_at'] = task.get('started_at') or tasks.now()
        db.execute('UPDATE tasks SET payload=? WHERE id=?',(json.dumps(task,ensure_ascii=False),identifier))
    return task


def worker(identifier):
    task = claim(identifier)
    if task is None:
        return
    run = Run(task)
    token = ACTIVE.set(run.budget)
    try:
        if run.state.get('inflight') or any(r['status']=='pending' for r in task['model_requests']):
            raise RuntimeUnavailable('上一调用状态未知，请查看已保留的执行结果。')
        with tasks.task_scope(identifier):
            runtime_bindings.restore(run.bundle,'dialogue')
            run.check_context()
            if run.sop:
                materials.verify_selection(run.sop['papers'])
            run.save('正在恢复研究步骤')
            run_research(run)
    except Exception as exc:
        if isinstance(exc,ChildStopped):
            error = exc.task.get('error') or {'code':'RESEARCH_STEP_INCOMPLETE','message':'子任务未完成。'}
        elif isinstance(exc,InvalidCitation):
            error = {'code':'DIALOGUE_CITATION_INVALID','message':'回答引用未通过原文归属校验。'}
        elif isinstance(exc,materials.LibraryQueryError):
            error = {'code':'LIBRARY_QUERY_FAILED','message':str(exc)}
        elif isinstance(exc,ExperimentStopped):
            error = {'code':exc.code,'message':'本轮研究的时间或模型调用预算已用完。'}
        elif isinstance(exc,RuntimeUnavailable):
            error = {'code':exc.code,'message':str(exc)}
        elif isinstance(exc, CodexExecutionError):
            error = {'code':exc.code,'message':str(exc), 'diagnostic':exc.diagnostic}
        elif isinstance(exc, APITimeoutError):
            diagnostic = model_timeout_diagnostic(exc, None)
            error = {'code':'MODEL_TIMEOUT','message':diagnostic['message'],'diagnostic':diagnostic}
        elif isinstance(exc, APIConnectionError):
            diagnostic = model_connection_diagnostic(exc)
            error = {'code':'MODEL_CONNECTION_ERROR','message':diagnostic['message'],'diagnostic':diagnostic}
        elif isinstance(exc, APIStatusError):
            error = {'code':'MODEL_HTTP_ERROR',
                     'message':f'模型服务返回 HTTP {exc.status_code}，请检查模型配置、权限、额度和服务状态。',
                     'diagnostic':{'reason':'http','http_status':exc.status_code}}
        elif isinstance(exc, (CallFailed, ContentFilterFinishReasonError, LengthFinishReasonError)):
            error = {'code':'DIALOGUE_RESPONSE_INCOMPLETE','message':'模型输出被截断或拒绝，已保留执行记录。'}
        elif isinstance(exc, ValidationError):
            error = {'code':'DIALOGUE_STRUCTURE_INVALID','message':'当前步骤的数据未通过结构校验，已保留执行记录。'}
        elif isinstance(exc, HTTPException) and isinstance(exc.detail, (str, dict)):
            error = exc.detail if isinstance(exc.detail, dict) else {
                'code':'DIALOGUE_STEP_FAILED', 'message':exc.detail}
        else:
            error = {'code':'DIALOGUE_STEP_FAILED','message':'当前研究步骤未完成，已保留执行记录。',
                     'diagnostic':{'step':run.state.get('inflight'),'error_type':type(exc).__name__}}
        logger.warning('科研对话中止 task=%s step=%s error_type=%s code=%s', identifier,
                       run.state.get('inflight'), type(exc).__name__, error.get('code'))
        result = run.state.get('result')
        if result and result.get('evidence'):
            try:
                materials.verify_evidence(list(result['evidence'].values()))
            except Exception:
                result = None
                run.state.pop('result', None)
        run.state.update(status='partial' if result and result.get('claims') else 'failed',pending=None)
        run.save('已保留核验结果' if run.state['status']=='partial' else '研究任务停止',
                 status='failed',error=error)
    finally:
        ACTIVE.reset(token)
        if lab.enabled() and run.bundle.get('dialogue_answer',{}).get('lab_release'):
            try:
                from evaluation.lab_release import observe
                current = tasks.get_task(identifier)
                if current['dialogue']['status'] in {'succeeded','partial','failed'}:
                    observe(current)
            except Exception as exc:
                logger.warning('实验室灰度观测写入失败 task=%s error_type=%s',identifier,type(exc).__name__)
        if lab.enabled():
            try:
                current = tasks.get_task(identifier)
                if current.get('explicit_memory_write', {}).get('failed'):
                    dialogue_memory.remember_explicit(current)
                dialogue_memory.remember_automatically(current)
            except Exception as exc:
                logger.warning('对话记忆记录不可用 task=%s error_type=%s', identifier, type(exc).__name__)
            try:
                tasks.update_task(identifier, memory_check_pending=False)
            except Exception as exc:
                logger.warning('对话记忆检查状态未能写入 task=%s error_type=%s', identifier, type(exc).__name__)

"""Versioned personal and reviewed laboratory SOPs."""
from contextlib import contextmanager
from datetime import datetime
from time import time
from typing import Literal
from uuid import uuid4

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
import yaml

from agent.runtime_snapshot import RuntimeUnavailable, fingerprint, safe_manifest
from agent.sop_protocol import Definition, TEMPLATES, skills_snapshot
from api import dialogue_materials, lab_memory, tasks
from storage import lab
from storage.lab_operations import audit

router = APIRouter(prefix='/api/v1/sops', tags=['科研 SOP'])


class SopUnavailable(RuntimeUnavailable):
    code = 'LAB_SOP_UNAVAILABLE'


class Strict(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True, str_strip_whitespace=True)


class Draft(Strict):
    yaml: str = Field(min_length=1,max_length=10000)
    scope: Literal['personal','lab']
    share: bool = False
    experiences: list[str] = Field(default_factory=list,max_length=5)
    based_on_decision: str | None = Field(default=None,pattern=r'^experiment_[0-9a-f]{48}$')


class Edit(Draft):
    expected_revision: int = Field(ge=1)


class Pair(Strict):
    baseline_task: str = Field(pattern=r'^[0-9a-f]{32}$')
    candidate_task: str = Field(pattern=r'^[0-9a-f]{32}$')
    baseline_quality: int = Field(ge=0,le=3)
    candidate_quality: int = Field(ge=0,le=3)
    reason: str = Field(min_length=8,max_length=500)


class Activate(Strict):
    expected_active: int | None
    pairs: list[Pair] = Field(default_factory=list,max_length=10)


class Change(Strict):
    expected_active: int | None


class UniqueLoader(yaml.SafeLoader):
    def construct_mapping(self, node, deep=False):
        keys = [self.construct_object(key, deep=deep) for key,_ in node.value]
        if any(not isinstance(key,str) for key in keys) or len(keys) != len(set(keys)):
            raise yaml.YAMLError('SOP YAML 的字段应使用唯一的字符串。')
        return super().construct_mapping(node,deep=deep)


def parse_definition(text):
    try:
        if any(isinstance(token,(yaml.tokens.AnchorToken,yaml.tokens.AliasToken,yaml.tokens.TagToken))
               for token in yaml.scan(text)):
            raise yaml.YAMLError('SOP YAML 不支持锚点、别名或自定义标签。')
        return safe_manifest(Definition.model_validate(yaml.load(text,Loader=UniqueLoader)).model_dump())
    except (yaml.YAMLError, ValueError, TypeError, RecursionError):
        raise HTTPException(422,detail='SOP YAML 无效，请核对字段、预算和模板规定的步骤顺序。') from None


def actor():
    if not lab.enabled():
        raise HTTPException(404,detail='SOP 在实验室工作台中使用。')
    return lab.actor()


def is_admin(db, member, *, lock=False):
    if member.role != 'admin':
        return False
    row = db.get(lab.Member,member.id,with_for_update=lock)
    return bool(row and row.active and row.role=='admin')


def role_can_edit(db, member, entry):
    return entry.owner_id == member.id or (entry.scope=='lab' and is_admin(db,member))


def get_version(db, identifier, revision, member, *, preview=False, pinned=False):
    entry = db.get(lab.ResearchSop,identifier)
    row = db.get(lab.ResearchSopRevision,(identifier,revision))
    if not entry or not row:
        raise SopUnavailable('找不到该 SOP 版本。')
    private = entry.scope=='personal'
    if private and entry.owner_id != member.id:
        raise SopUnavailable('找不到该 SOP 版本。')
    if preview and (row.state not in ({'candidate','approved'} if pinned else {'candidate'})
                    or not role_can_edit(db,member,entry)):
        raise SopUnavailable('只有作者或审核管理员可试跑候选。')
    if not preview and (row.state!='approved' or (not pinned and entry.active_revision != revision)):
        raise SopUnavailable('该 SOP 版本已撤回或未启用。')
    if fingerprint(row.payload) != row.content_sha256:
        raise SopUnavailable('SOP 内容指纹已变化，请重新建立任务。')
    return row


def check_experience(db, reference):
    entry = db.get(lab.PublicMemoryEntry,reference['id'])
    revision = db.get(lab.PublicMemoryRevision,(reference['id'],reference['revision']))
    if (not entry or entry.status!='active' or entry.revision!=reference['revision'] or not revision
            or revision.content_sha256!=reference['sha256'] or fingerprint(revision.payload)!=reference['sha256']
            or revision.payload['kind']!='experience' or lab_memory.expired(revision.payload,time())
            or not lab_memory.source_current(db,revision.payload)):
        raise SopUnavailable('关联的已审核经验不可用或版本已变化。')


def candidate_origin(db, identifier, member, definition):
    from evaluation.lab_release import metrics, study
    from storage.research_experiments import lab_artifact
    if not is_admin(db,member):
        raise HTTPException(403,detail='由实验室管理员导入 Evolution 候选。')
    frozen, release = study(db,identifier)
    if metrics(db,identifier)['candidate']['hard_errors']:
        raise SopUnavailable('该候选出现过线上硬错误，需要重新评测。')
    candidate = lab_artifact(db,frozen['candidate_id'],'evolution_candidate')
    if not definition['skills'] or definition['skills'] != candidate['strategy']['skills']:
        raise SopUnavailable('请使用此候选已评测的白名单技能组合。')
    return {'decision_id':identifier, 'candidate_id':frozen['candidate_id'],'grant_ids':release['grant_ids']}


def check_origins(db,payload):
    for reference in payload['experience']:
        check_experience(db,reference)
    if payload['evolution']:
        from evaluation.lab_release import authorized, metrics
        origin=payload['evolution']
        if not authorized(db,origin):
            raise SopUnavailable('Evolution 的材料授权已撤回，需要重新评测。')
        if metrics(db,origin['decision_id'])['candidate']['hard_errors']:
            raise SopUnavailable('Evolution 候选出现线上硬错误，需要重新评测。')


def payload_for(db, body, member):
    if body.scope=='lab' and not body.share:
        raise HTTPException(422,detail='请同意审核通过后共享此 SOP。')
    definition=parse_definition(body.yaml)
    references = []
    for identifier in dict.fromkeys(body.experiences):
        entry = db.get(lab.PublicMemoryEntry,identifier)
        row = db.get(lab.PublicMemoryRevision,(identifier,entry.revision)) if entry else None
        if not row:
            raise SopUnavailable('找不到选择的公共经验。')
        reference = {'id':identifier,'revision':row.revision,'sha256':row.content_sha256}
        check_experience(db,reference)
        references.append(reference)
    origin = candidate_origin(db,body.based_on_decision,member,definition) if body.based_on_decision else None
    return {'definition':definition,'skills':skills_snapshot(definition),'experience':references,'evolution':origin}


def render(entry,row,member,admin):
    return {'id':entry.id,'scope':entry.scope,'owner':entry.owner_id==member.id,
        'manage':entry.owner_id==member.id or (entry.scope=='lab' and admin),
        'latest_revision':entry.revision,'active_revision':entry.active_revision,
        'revision':row.revision,'state':row.state,'definition':row.payload['definition'],
        'experience':row.payload['experience'],'sha256':row.content_sha256,
        'evolution':{k:row.payload['evolution'][k] for k in ('decision_id','candidate_id')}
                    if row.payload['evolution'] else None}


@contextmanager
def mutation():
    try:
        with lab.transaction() as db:
            yield db
    except SopUnavailable as error:
        raise HTTPException(409,detail={'code':error.code,'message':str(error)}) from None


@router.get('')
def listing():
    member=actor()
    with lab.transaction() as db:
        admin=is_admin(db,member)
        rows=db.scalars(select(lab.ResearchSop).where(
            (lab.ResearchSop.owner_id==member.id) | (lab.ResearchSop.scope=='lab')).order_by(lab.ResearchSop.updated_at.desc()))
        items=[]
        for entry in rows:
            manage=entry.owner_id==member.id or (entry.scope=='lab' and admin)
            if not manage and entry.active_revision is None:
                continue
            stmt=select(lab.ResearchSopRevision).where(lab.ResearchSopRevision.sop_id==entry.id)
            if not manage:
                stmt=stmt.where(lab.ResearchSopRevision.revision==entry.active_revision)
            for row in db.scalars(stmt.order_by(lab.ResearchSopRevision.revision.desc())):
                items.append(render(entry,row,member,admin))
        return {'templates':[{'id':key,'revision':1,'definition':value} for key,value in TEMPLATES.items()],
                'items':items}


def add_revision(db,entry,payload,member):
    entry.updated_at=time()
    row=lab.ResearchSopRevision(sop_id=entry.id,revision=entry.revision,state='candidate',payload=payload,
        content_sha256=fingerprint(payload),created_at=entry.updated_at)
    db.add(row)
    audit(db,'submit_sop_candidate',entry.id,actor=f'member:{member.id}')
    return render(entry,row,member,is_admin(db,member))


@router.post('',status_code=201)
def create(body:Draft):
    member=actor()
    with mutation() as db:
        payload=payload_for(db,body,member)
        entry=lab.ResearchSop(id='sop_'+uuid4().hex,owner_id=member.id,scope=body.scope,
                              revision=1,updated_at=time())
        db.add(entry)
        db.flush()
        return add_revision(db,entry,payload,member)


@router.post('/{identifier}/revisions',status_code=201)
def revise(identifier:str,body:Edit):
    member=actor()
    with mutation() as db:
        entry=db.get(lab.ResearchSop,identifier,with_for_update=True)
        if not entry or entry.owner_id!=member.id:
            raise HTTPException(404,detail='找不到个人维护的 SOP。')
        if body.scope!=entry.scope or body.expected_revision!=entry.revision:
            raise SopUnavailable('SOP 版本已变化，请刷新。变更共享范围须另建 SOP。')
        payload=payload_for(db,body,member)
        entry.revision+=1
        return add_revision(db,entry,payload,member)


def evaluation_pairs(identifier, revision, definition, pairs):
    from api import runtime_bindings
    if len(pairs)<2:
        raise SopUnavailable('共享 SOP 须由另一名管理员提供至少两组独立对照。')
    seen=set()
    inputs=set()
    saved=[]
    for pair in pairs:
        left,right=(tasks.get_task(key) for key in (pair.baseline_task,pair.candidate_task))
        base,test=left.get('sop'),right.get('sop')
        if any(task['id'] in seen for task in (left,right)) or left['id']==right['id']:
            raise SopUnavailable('对照任务不能重复。')
        seen.update((left['id'],right['id']))
        if (not base or not test or base['id']!='builtin_'+definition['workflow']
                or test['id']!=identifier or test['revision']!=revision or not test['preview']
                or left['research_goal']!=right['research_goal'] or base['papers']!=test['papers']
                or any(base['definition'][key]!=definition[key] for key in ('max_calls','max_seconds'))
                or {k:v['runtime_snapshot_id'] for k,v in left['runtime_bindings'].items()} !=
                   {k:v['runtime_snapshot_id'] for k,v in right['runtime_bindings'].items()}):
            raise SopUnavailable('用相同问题、论文版本、运行配置及预算试跑默认模板和当前候选。')
        input_sha256=fingerprint([left['research_goal'],base['papers']])
        if input_sha256 in inputs:
            raise SopUnavailable('两组对照须使用不同研究问题或论文。')
        inputs.add(input_sha256)
        for task in (left,right):
            runtime_bindings.restore(task['runtime_bindings'],'dialogue_answer')
            info=task['dialogue']
            if (info['status'] not in {'succeeded','partial'} or task.get('error') or info.get('citation_retry')
                    or not info.get('result') or not info['result'].get('claims')):
                raise SopUnavailable('对照必须有已独立核验的回答，且引用校验完整。')
            if definition['workflow']=='review' and not info['result'].get('report_id'):
                raise SopUnavailable('综述对照须有已审查的综述。')
            if definition['workflow']=='coverage' and not info['result'].get('coverage_id'):
                raise SopUnavailable('对照须保存实际覆盖检查结果。')
            dialogue_materials.verify_evidence(list(info['result']['evidence'].values()))
        elapsed=[(datetime.fromisoformat(task['finished_at'])-
                  datetime.fromisoformat(task['started_at'])).total_seconds() for task in (left,right)]
        if (pair.candidate_quality<pair.baseline_quality or pair.candidate_quality==0
                or len(right['model_requests'])>len(left['model_requests'])*1.5
                or elapsed[1]>elapsed[0]*1.5+3):
            raise SopUnavailable('候选的人工质量、调用次数或耗时未达到发布门槛。')
        try:
            if '\x00' in pair.reason:
                raise ValueError('无效字符')
            saved.append(safe_manifest({**pair.model_dump(),'seconds':elapsed,
                'source_hashes':[fingerprint(task['dialogue']['result']) for task in (left,right)],
                'candidate_sha256':test['sha256']}))
        except ValueError:
            raise SopUnavailable('审批记录包含不可保存的内容。') from None
    if (len({entry['candidate_sha256'] for entry in saved})!=1
            or not any(pair.candidate_quality>pair.baseline_quality for pair in pairs)):
        raise SopUnavailable('只有经相同候选版本验证并有人工收益的版本才可共享。')
    return saved


@router.post('/{identifier}/revisions/{revision}/activate')
def activate(identifier:str,revision:int,body:Activate):
    member=actor()
    with mutation() as db:
        entry=db.get(lab.ResearchSop,identifier,with_for_update=True)
        admin=is_admin(db,member)
        if not entry or not role_can_edit(db,member,entry):
            raise HTTPException(404,detail='找不到此 SOP。')
        if entry.active_revision!=body.expected_active:
            raise SopUnavailable('启用版本已变化，请刷新。')
        row=db.get(lab.ResearchSopRevision,(identifier,revision),with_for_update=True)
        if not row or row.state=='revoked':
            raise SopUnavailable('此 SOP 版本已撤回或不存在。')
        check_origins(db,row.payload)
        if entry.scope=='lab' and not admin:
            raise HTTPException(403,detail='共享 SOP 由管理员审核启用或回滚。')
        if row.state=='candidate':
            records=[]
            if entry.scope=='lab':
                if entry.owner_id==member.id:
                    raise HTTPException(403,detail='请由另一名管理员审核共享候选。')
                records=evaluation_pairs(identifier,revision,row.payload['definition'],body.pairs)
                if any(record['candidate_sha256']!=row.content_sha256 for record in records):
                    raise SopUnavailable('审批和实际试跑版本的指纹不一致。')
            row.state='approved'
            row.approval={'reviewer_id':member.id,'at':time(),'pairs':records}
        entry.active_revision,entry.updated_at=revision,time()
        audit(db,'activate_sop_revision',f'{identifier}:{revision}',actor=f'member:{member.id}')
        return render(entry,row,member,admin)


@router.post('/{identifier}/revisions/{revision}/revoke')
def revoke(identifier:str,revision:int,body:Change):
    member=actor()
    with mutation() as db:
        entry=db.get(lab.ResearchSop,identifier,with_for_update=True)
        if not entry or not role_can_edit(db,member,entry):
            raise HTTPException(404,detail='找不到此 SOP。')
        if entry.active_revision!=body.expected_active:
            raise SopUnavailable('启用版本已变化，请刷新。')
        row=db.get(lab.ResearchSopRevision,(identifier,revision),with_for_update=True)
        if not row:
            raise SopUnavailable('找不到该 SOP 版本。')
        if row.state!='revoked':
            row.state='revoked'
            if entry.active_revision==revision:
                entry.active_revision=None
            entry.updated_at=time()
            audit(db,'revoke_sop_revision',f'{identifier}:{revision}',actor=f'member:{member.id}')
        return render(entry,row,member,is_admin(db,member))


@router.post('/{identifier}/disable')
def disable(identifier:str, body:Change):
    member=actor()
    with mutation() as db:
        entry=db.get(lab.ResearchSop,identifier,with_for_update=True)
        if not entry or not role_can_edit(db,member,entry):
            raise HTTPException(404,detail='找不到此 SOP。')
        if entry.active_revision is None or entry.active_revision!=body.expected_active:
            raise SopUnavailable('启用版本已变化，请刷新。')
        entry.active_revision,entry.updated_at=None,time()
        audit(db,'disable_sop',identifier,actor=f'member:{member.id}')
        return {'id':identifier,'active_revision':None}


def freeze(request):
    member=actor()
    if request.id in TEMPLATES:
        if request.revision!=1 or request.preview:
            raise SopUnavailable('请选择支持的默认 SOP 版本。')
        payload={'definition':TEMPLATES[request.id],'skills':[],'experience':[],'evolution':None}
    else:
        with lab.transaction() as db:
            row=get_version(db,request.id,request.revision,member,preview=request.preview)
            payload=row.payload
            check_origins(db,payload)
    workflow=payload['definition']['workflow']
    if len(request.paper_ids) < (1 if workflow=='close_read' else 2) or (
            workflow=='close_read' and len(request.paper_ids)!=1):
        raise SopUnavailable('单篇精读须选择一篇，其余 SOP 须选择两至五篇有可读全文的论文。')
    papers=dialogue_materials.library({},[],request.paper_ids,fixed_text=True)
    by_id={row['paper_id']:row for row in papers}
    if set(by_id)!=set(request.paper_ids):
        raise SopUnavailable('所选论文缺少可读的库内全文。')
    return {'id':request.id,'revision':request.revision,'preview':request.preview,**payload,
            'sha256':fingerprint(payload),'papers':[by_id[key] for key in request.paper_ids]}


def check_fixed(snapshot):
    if snapshot['id'] in TEMPLATES:
        expected={'definition':TEMPLATES[snapshot['id']],'skills':[],'experience':[],'evolution':None}
        if snapshot['sha256']!=fingerprint(expected) or any(snapshot[key]!=value for key,value in expected.items()):
            raise SopUnavailable('默认 SOP 定义已更新。')
    else:
        member=actor()
        with lab.transaction() as db:
            row=get_version(db,snapshot['id'],snapshot['revision'],member,preview=snapshot['preview'],pinned=True)
            if row.content_sha256!=snapshot['sha256'] or row.payload!={
                    key:snapshot[key] for key in ('definition','skills','experience','evolution')}:
                raise SopUnavailable('SOP 固定版本未通过指纹核验。')
            check_origins(db,row.payload)
    if snapshot['skills']!=skills_snapshot(snapshot['definition']):
        raise SopUnavailable('原技能版本不可用，请重新发起。')

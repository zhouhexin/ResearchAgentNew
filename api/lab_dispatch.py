"""Durable PostgreSQL dispatch for existing research handlers in laboratory mode."""
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import fields, is_dataclass
from datetime import date
from importlib import import_module
import logging
from pathlib import Path
import re
from threading import Event, Thread
from time import time
from uuid import uuid4

from sqlalchemy import func, select, text

from agent.runtime_snapshot import RuntimeUnavailable
from storage import lab
from storage import lab_operations as ops

LEASE_SECONDS = 45
JOB_SECONDS = 3600
MAX_ACTIVE = 2
MAX_QUEUED = 12
MAX_CALLS = 250
ACTIVE_STATES = ('queued', 'running')
RECOVERY_STATES = ('interrupted', 'cancelling')
EXECUTION = ContextVar('lab_execution', default=None)
FENCED = ContextVar('lab_fenced_storage', default=False)
logger = logging.getLogger(__name__)
UPLOAD_HANDLER = 'api.uploads:process_pdf'


class DailyLimitReached(RuntimeUnavailable):
    code = 'LAB_DAILY_CALL_LIMIT'

# Handler names are server-defined. Queue data cannot choose any other callable.
HANDLERS = {
    'api.abstract_translations:run_translation': 1,
    'api.analyses:run_analysis': 0,
    'api.claim_reviews:run_job': 1,
    'api.coverage:worker': 0,
    'api.dialogue_runs:worker': 0,
    'api.fulltext:acquire_fulltext': 0,
    'api.model_checks:run_model_check': 0,
    'api.plan_reports:worker': 0,
    'api.report_checks:worker': 0,
    'api.rereads:worker': 0,
    'api.research_execution:run_execution': 0,
    'api.research_plans:run_planning': 0,
    'api.research_search:run_search': 0,
    'api.review_drafts:resume_worker': 0,
    'api.reviews:run_question_suggestions': 0,
    'api.reviews:run_review': 0,
    'api.search_queries:worker': 0,
    'api.supplement_search:worker': 0,
    UPLOAD_HANDLER: 0,
}
TYPES = {
    'agent.agent_version:AgentVersion', 'agent.runtime_snapshot:RuntimeSnapshot',
    'agent.analysis_validator:EvidenceSource', 'agent.analysis_validator:PaperContext',
    'agent.analysis_schema:PaperAnalysis', 'review.loader:ReviewPaper',
}


def named(key):
    module, name = key.split(':')
    return getattr(import_module(module), name)


def type_key(value):
    return type(value).__module__ + ':' + type(value).__name__


def pack(value):
    if value is None or type(value) in (str, int, float, bool):
        return value
    if isinstance(value, (list, tuple)):
        return {'type':'tuple' if isinstance(value, tuple) else 'list', 'value':[pack(v) for v in value]}
    if isinstance(value, dict) and all(isinstance(k, str) for k in value):
        return {'type':'dict', 'value':{k:pack(v) for k,v in value.items()}}
    if isinstance(value, date):
        return {'type':'date', 'value':value.isoformat()}
    if isinstance(value, Path):
        return {'type':'path', 'value':str(value)}
    key = type_key(value)
    if key in TYPES:
        data = {f.name:getattr(value,f.name) for f in fields(value)} if is_dataclass(value) else value.model_dump()
        return {'type':key, 'value':pack(data)}
    raise ValueError('后台任务包含不支持的运行参数。')


def unpack(item):
    if not isinstance(item, dict):
        return item
    kind, value = item['type'], item['value']
    if kind == 'dict':
        return {k:unpack(v) for k,v in value.items()}
    if kind == 'list':
        return [unpack(v) for v in value]
    if kind == 'tuple':
        return tuple(unpack(v) for v in value)
    if kind == 'path':
        path = Path(value).resolve()
        from api.uploads import upload_root
        if not path.is_relative_to((upload_root() / '.staging').resolve()):
            raise ValueError('上传暂存路径无效。')
        return path
    if kind == 'date':
        return date.fromisoformat(value)
    if kind in TYPES:
        cls = named(kind)
        return cls(**unpack(value)) if is_dataclass(cls) else cls.model_validate(unpack(value))
    raise ValueError('后台任务的固定参数版本不可用。')


def submit(background, function, *args, **kwargs):
    who = lab.actor()
    if who is None or EXECUTION.get() is not None:
        background.add_task(function, *args, **kwargs)
        return
    from fastapi import HTTPException
    from api import tasks
    key = function.__module__ + ':' + function.__name__
    if key not in HANDLERS:
        raise RuntimeError('实验室队列未登记该任务类型。')
    argument = args[HANDLERS[key]]
    task_id = argument['task_id'] if isinstance(argument, dict) else argument
    already_queued = False
    try:
        from agent.runtime_snapshot import fingerprint, code_manifest
        payload = {'handler':key, 'args':pack(args), 'kwargs':pack(kwargs),
                   'code_sha256':code_manifest()['content_fingerprint']}
        # These utility handlers do not otherwise persist their model identity.
        if key in {'api.model_checks:run_model_check','api.abstract_translations:run_translation'}:
            from agent.runtime_snapshot import capture_runtime
            snapshot = capture_runtime(read_timeout=kwargs['timeout'] if 'timeout' in kwargs else args[2]['timeout'],
                retries=0, http_backend=kwargs.get('backend'), max_output_tokens=8000 if 'timeout' not in kwargs else None)
            payload['utility_runtime'] = snapshot.model_dump()
        with lab.transaction() as db:
            ops.intake_lock(db)
            member = db.get(lab.Member, who.id, with_for_update=True)
            if not member or not member.active:
                raise HTTPException(401, detail='成员账号已停用。')
            count = db.scalar(select(func.count()).select_from(lab.Dispatch).where(
                lab.Dispatch.member_id == who.id, lab.Dispatch.state == 'queued'))
            existing = db.scalar(select(lab.Dispatch).where(lab.Dispatch.member_id == who.id,
                lab.Dispatch.task_id == task_id, lab.Dispatch.state == 'queued'))
            if existing:
                already_queued = True
                if existing.payload != payload:
                    raise RuntimeUnavailable('排队任务的固定参数已变化。')
                return
            if ops.paused(db):
                raise HTTPException(503, detail={'code':'LAB_INTAKE_PAUSED', 'message':'实验室已暂停接收新任务。'})
            if count >= MAX_QUEUED:
                raise HTTPException(429, detail='排队任务已达每人上限。')
            db.add(lab.Dispatch(id=uuid4().hex, task_id=task_id, member_id=who.id, payload=payload,
                                state='queued', created_at=time()))
    except Exception as exc:
        task = tasks.get_task(task_id)
        if not already_queued and task['status'] == 'queued':
            changes = {}
            if task.get('dialogue'):
                changes['dialogue'] = {**task['dialogue'], 'status':'failed', 'pending':None}
            error = exc.detail if isinstance(exc, HTTPException) and isinstance(exc.detail, dict) else {
                'code':'LAB_ENQUEUE_FAILED','message':'请重新发起任务。'}
            tasks.update_task(task_id, status='failed', stage='未能进入实验室队列', error=error, **changes)
        if isinstance(exc, HTTPException):
            raise
        raise HTTPException(503, detail='无法登记实验室后台任务。') from None


def revoke_member(db, member_id):
    for row in db.scalars(select(lab.Dispatch).where(lab.Dispatch.member_id == member_id,
            lab.Dispatch.state.in_(ACTIVE_STATES)).with_for_update()):
        row.state, row.lease_until = 'interrupted', time()


def cancellable(task_ids):
    who = lab.actor()
    if who is None or not task_ids:
        return set()
    with lab.transaction() as db:
        return set(db.scalars(select(lab.Dispatch.task_id).where(lab.Dispatch.member_id == who.id,
            lab.Dispatch.task_id.in_(task_ids), lab.Dispatch.state.in_(ACTIVE_STATES))))


def cancel(task_id):
    who = lab.actor()
    with lab.transaction() as db:
        rows = db.scalars(select(lab.Dispatch).where(lab.Dispatch.member_id == who.id,
            lab.Dispatch.task_id == task_id, lab.Dispatch.state.in_((*ACTIVE_STATES, 'cancelling'))).with_for_update()).all()
        for row in rows:
            if row.state != 'cancelling':
                row.state, row.lease_until = 'cancelling', time()
        return bool(rows)


def claim():
    with lab.transaction() as db:
        # Serialise allocation of the small lab-wide running quota across workers.
        if db.bind.dialect.name == 'postgresql':
            db.execute(text('SELECT pg_advisory_xact_lock(194324581)'))
        now = time()
        # An expired row may still be locked by a final write. Release its quota only after reconciliation revokes it.
        occupied = db.scalars(select(lab.Dispatch.member_id).where(lab.Dispatch.state == 'running')).all()
        if len(occupied) >= MAX_ACTIVE:
            return None
        interrupted = select(lab.Dispatch.member_id).where(lab.Dispatch.state.in_(RECOVERY_STATES))
        row = db.scalar(select(lab.Dispatch).join(lab.Member).where(lab.Dispatch.state == 'queued',
            lab.Member.active.is_(True), lab.Dispatch.member_id.not_in(occupied),
            lab.Dispatch.member_id.not_in(interrupted)).order_by(
            lab.Dispatch.created_at, lab.Dispatch.id).limit(1).with_for_update(of=lab.Dispatch, skip_locked=True))
        if not row:
            return None
        row.state, row.lease = 'running', uuid4().hex
        row.lease_until, row.deadline = now + LEASE_SECONDS, now + JOB_SECONDS
        member = db.get(lab.Member, row.member_id)
        return (row.id, row.lease, row.task_id, row.payload, lab.Actor(member.id, member.username, member.role))


def leased(db, execution):
    row = db.get(lab.Dispatch, execution[0], with_for_update=True)
    now = time()
    if (not row or row.lease != execution[1] or row.state != 'running'
            or row.lease_until <= now or row.deadline <= now):
        raise RuntimeUnavailable('后台任务租约已结束，已保存的进度保留。')
    return row


@contextmanager
def fence():
    execution = EXECUTION.get()
    if execution is None or FENCED.get():
        yield
        return
    with lab.transaction() as db:
        leased(db, execution)
        token = FENCED.set(True)
        try:
            yield
        finally:
            FENCED.reset(token)


def fixed_runtime():
    execution = EXECUTION.get()
    value = execution[3].get('utility_runtime') if execution else None
    if value:
        from agent.runtime_snapshot import RuntimeSnapshot
        return RuntimeSnapshot.model_validate(value)
    return None


class CountedModel:
    def __init__(self, model, provider, name, *, unwrap=False):
        self.model = model
        self.provider = provider
        self.name = name
        self.unwrap = unwrap

    def with_structured_output(self, schema, *, include_raw=False, **kwargs):
        return CountedModel(self.model.with_structured_output(schema, include_raw=True, **kwargs),
                            self.provider, self.name, unwrap=not include_raw)

    def invoke(self, *args, **kwargs):
        call = reserve_call(self.provider, self.name)
        try:
            reply = self.model.invoke(*args, **kwargs)
        except Exception:
            ops.finish_call(call, 'failed')
            raise
        parsing_error = reply.get('parsing_error') if isinstance(reply, dict) else None
        ops.finish_call(call, 'failed' if parsing_error else 'succeeded', reply)
        remaining()
        if self.unwrap:
            if parsing_error:
                raise parsing_error
            return reply['parsed']
        return reply


def account_model(model, provider, name):
    return CountedModel(model, provider, name) if EXECUTION.get() is not None else model


def remaining():
    execution = EXECUTION.get()
    if execution is None:
        return None
    if FENCED.get():
        raise RuntimeUnavailable('模型调用须在产物保存事务外执行。')
    with lab.transaction() as db:
        row = leased(db, execution)
        return max(0.001, row.deadline - time())


def reserve_call(provider, model):
    if FENCED.get():
        raise RuntimeUnavailable('模型调用须在产物保存事务外执行。')
    execution = EXECUTION.get()
    identifier = uuid4().hex
    with lab.transaction() as db:
        member = db.get(lab.Member, execution[4].id, with_for_update=True)
        if not member or not member.active:
            raise RuntimeUnavailable('成员账号已停用。')
        row = leased(db, execution)
        if row.calls >= MAX_CALLS:
            raise RuntimeUnavailable('本次任务的模型调用额度已用完。')
        now = time()
        day = ops.utc_day(now)
        if ops.daily_calls(db, member.id, day) >= ops.daily_limit(db, member.id):
            raise DailyLimitReached('当日模型调用额度已用完，按 UTC 日期重置。已保存进度保留。')
        row.calls += 1
        db.add(lab.ModelCall(id=identifier, member_id=member.id, dispatch_id=row.id, day=day,
                             provider=provider, model=(model or 'default')[:200], started_at=now, outcome='pending'))
    return identifier


def heartbeat(stop, execution):
    while not stop.wait(LEASE_SECONDS / 3):
        try:
            with lab.transaction() as db:
                row = leased(db, execution)
                row.lease_until = time() + LEASE_SECONDS
        except Exception:
            logger.warning('实验室任务无法续租 dispatch=%s', execution[0])
            return


def interrupt(task_id, before, *, cancelled=False):
    from api import tasks
    tasks.recover_interrupted_tasks(task_id, before=before, cancelled=cancelled)


def discard_staged_upload(payload):
    if payload.get('handler') != UPLOAD_HANDLER:
        return
    try:
        packed = payload['args']['value'][2]
        if packed['type'] != 'path':
            return
        path = Path(packed['value'])
    except (KeyError, IndexError, TypeError, ValueError):
        return
    from api.uploads import upload_root
    staging = upload_root().resolve() / '.staging'
    if (path.is_absolute() and re.fullmatch(r'[a-f0-9]{32}\.pdf', path.name)
            and path.parent.resolve() == staging):
        # Unlink the staged entry itself, even if it later became a symlink.
        path.unlink(missing_ok=True)


def reconcile():
    now = time()
    with lab.transaction() as db:
        rows = db.scalars(select(lab.Dispatch).where(
            ((lab.Dispatch.state == 'running') & ((lab.Dispatch.lease_until <= now) | (lab.Dispatch.deadline <= now)))
            | lab.Dispatch.state.in_(RECOVERY_STATES)).limit(30).with_for_update(skip_locked=True)).all()
        records = []
        for row in rows:
            if row.state == 'running':
                row.state, row.lease_until = 'interrupted', now
            member = db.get(lab.Member, row.member_id)
            records.append((row.id, row.task_id, row.lease_until, row.state, lab.Actor(member.id, member.username, member.role)))
    for identifier, task_id, before, state, who in records:
        with lab.scope(who):
            interrupt(task_id, before, cancelled=state == 'cancelling')
        with lab.transaction() as db:
            row = db.get(lab.Dispatch, identifier, with_for_update=True)
            if row is None or row.state != state:
                continue
            try:
                discard_staged_upload(row.payload)
            except OSError as exc:
                # Keep the recovery state so a later pass can retry the cleanup.
                logger.warning('上传暂存文件清理失败 dispatch=%s error_type=%s', identifier, type(exc).__name__)
                continue
            row.state = 'cancelled' if state == 'cancelling' else 'reconciled'


def recover_orphans():
    """Report tasks abandoned between local artifact creation and queue registration."""
    from api import tasks
    with lab.transaction() as db:
        members = db.scalars(select(lab.Member)).all()
        identities = [lab.Actor(m.id, m.username, m.role) for m in members]
    for who in identities:
        with lab.scope(who), lab.transaction() as db:
            if not tasks.database_path().is_file():
                continue
            if db.bind.dialect.name == 'postgresql':
                db.execute(text('SELECT pg_advisory_xact_lock(194324581)'))
            db.get(lab.Member, who.id, with_for_update=True)
            pending = db.execute(select(lab.Dispatch.task_id, lab.Dispatch.state).where(
                lab.Dispatch.member_id == who.id, lab.Dispatch.state.in_((*ACTIVE_STATES, *RECOVERY_STATES)))).all()
            if not any(state != 'queued' for _, state in pending):
                tasks.recover_interrupted_tasks(orphan_exclusions={identifier for identifier, _ in pending})


def run_once():
    from api import tasks
    from agent.runtime_snapshot import code_manifest
    reconcile()
    execution = claim()
    if execution is None:
        return False
    _, _, task_id, payload, who = execution
    stop = Event()
    renew = Thread(target=heartbeat, args=(stop, execution), daemon=True)
    renew.start()
    token = EXECUTION.set(execution)
    final = 'done'
    try:
        with lab.scope(who):
            task = tasks.get_task(task_id)
            if task['status'] in {'queued','running'} and task.get('dialogue', {}).get('status') != 'waiting':
                if payload['code_sha256'] != code_manifest()['content_fingerprint']:
                    tasks.recover_interrupted_tasks(task_id, code_changed=True)
                    final = 'interrupted'
                else:
                    key = payload['handler']
                    if key not in HANDLERS:
                        raise RuntimeUnavailable('后台任务类型已不可用。')
                    named(key)(*unpack(payload['args']), **unpack(payload['kwargs']))
                    task = tasks.get_task(task_id)
                    if task['status'] in {'queued','running'} and task.get('dialogue', {}).get('status') != 'waiting':
                        final = 'interrupted'
    except Exception as exc:
        final = 'interrupted'
        logger.warning('实验室后台任务中断 dispatch=%s error_type=%s', execution[0], type(exc).__name__)
    finally:
        EXECUTION.reset(token)
        stop.set()
        renew.join()
        with lab.transaction() as db:
            try:
                row = leased(db, execution)
            except RuntimeUnavailable:
                pass
            else:
                row.state = final
                if final == 'interrupted':
                    row.lease_until = time()
    return True

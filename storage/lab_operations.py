"""Laboratory admission, operator events, and provider-reported usage."""
from contextlib import contextmanager
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
import logging
import os
import pwd
import re
from time import time
from uuid import uuid4

from sqlalchemy import func, select, text
from sqlalchemy.exc import SQLAlchemyError

from storage import lab

DEFAULT_DAILY_CALLS = 500
INTAKE_LOCK = 194324582


def audit(db, action, target, outcome='succeeded', *, actor=None):
    if actor is None:
        actor = f'os:{pwd.getpwuid(os.geteuid()).pw_name}'
    db.add(lab.AuditEvent(id=uuid4().hex, actor=actor, action=action,
                          target=target, outcome=outcome, occurred_at=time()))


def record_export(action, identifier):
    member = lab.actor()
    if member is not None:
        with lab.transaction() as db:
            audit(db, action, identifier, actor=f'member:{member.id}')


@contextmanager
def file_action(action, target):
    with lab.transaction() as db:
        audit(db, action, target, 'started')
    try:
        yield
    except Exception:
        try:
            with lab.transaction() as db:
                audit(db, action, target, 'failed')
        except SQLAlchemyError:
            logging.getLogger(__name__).warning('无法保存本次运维操作失败的审计记录。')
        raise
    else:
        with lab.transaction() as db:
            audit(db, action, target)


def intake_lock(db, *, exclusive=False):
    if db.bind.dialect.name == 'postgresql':
        function = 'pg_advisory_xact_lock' if exclusive else 'pg_advisory_xact_lock_shared'
        db.execute(text(f'SELECT {function}(:key)'), {'key':INTAKE_LOCK})


def paused(db):
    row = db.get(lab.Intake, 1)
    return bool(row and row.paused)


def set_intake(value, *, restore_schema=None):
    with lab.transaction() as db:
        if restore_schema is not None:
            lab.assert_restored_target(db.connection(), restore_schema)
        intake_lock(db, exclusive=True)
        db.merge(lab.Intake(id=1, paused=value))
        audit(db, 'pause_intake' if value else 'resume_intake', 'lab')
        if restore_schema is not None:
            db.flush()
            actual = db.scalar(select(lab.Intake.paused).where(lab.Intake.id == 1))
            if actual != value:
                raise ValueError('恢复环境的任务接收状态未写入。')


def require_quiet(db):
    intake_lock(db)
    if not paused(db) or db.scalar(select(lab.Dispatch.id).where(
            lab.Dispatch.state.in_(('queued', 'running', 'interrupted', 'cancelling'))).limit(1)):
        raise ValueError('请先暂停接收并排空队列，再停止 API 和 Worker。')


def set_limit(username, calls):
    if not 0 <= calls <= 100_000:
        raise ValueError('每日调用额度须为 0–100000。')
    with lab.transaction() as db:
        member = db.scalar(select(lab.Member).where(lab.Member.username == username).with_for_update())
        if not member:
            raise ValueError('未找到实验室成员。')
        db.merge(lab.MemberLimit(member_id=member.id, daily_calls=calls))
        audit(db, 'set_daily_limit', member.username)


def utc_day(timestamp=None):
    return datetime.fromtimestamp(time() if timestamp is None else timestamp, timezone.utc).date().isoformat()


def daily_limit(db, member_id):
    row = db.get(lab.MemberLimit, member_id)
    return row.daily_calls if row else DEFAULT_DAILY_CALLS


def daily_calls(db, member_id, day):
    return db.scalar(select(func.count()).select_from(lab.ModelCall).where(
        lab.ModelCall.member_id == member_id, lab.ModelCall.day == day))


def received_usage(reply):
    raw = reply.get('raw') if isinstance(reply, dict) else reply
    metadata = getattr(raw, 'response_metadata', None) or {}
    provider = metadata.get('token_usage') or {}
    normalized = getattr(raw, 'usage_metadata', None) or {}
    fields = {}
    for output, alternate in (('input_tokens', 'prompt_tokens'), ('output_tokens', 'completion_tokens'),
                              ('total_tokens', 'total_tokens')):
        # Some libraries populate absent normalized counters with zero. Prefer the provider's original fields.
        supplied = provider.get(output, provider.get(alternate)) if provider else normalized.get(output)
        if type(supplied) is int and 0 <= supplied <= 2**31 - 1:
            fields[output] = supplied
    currency = provider.get('currency')
    amount = provider.get('cost')
    if isinstance(currency, str) and re.fullmatch(r'[A-Z]{3}', currency) and type(amount) in (str, float, int, Decimal):
        try:
            reported = Decimal(str(amount))
            if reported.is_finite() and 0 <= reported < Decimal('1e18') and reported.as_tuple().exponent >= -12:
                fields.update(reported_cost=reported, currency=currency)
        except InvalidOperation:
            pass
    return fields


def finish_call(identifier, outcome, reply=None):
    values = received_usage(reply)
    with lab.transaction() as db:
        row = db.get(lab.ModelCall, identifier, with_for_update=True)
        if row is None or row.outcome != 'pending':
            return
        row.finished_at, row.outcome = time(), outcome
        for key, value in values.items():
            setattr(row, key, value)


def usage_for_day(day):
    calls = lab.ModelCall
    with lab.transaction() as db:
        members = db.scalars(select(lab.Member).order_by(lab.Member.username)).all()
        aggregates = db.execute(select(calls.member_id, calls.provider, calls.model, calls.currency, calls.outcome,
            func.count(), func.sum(calls.input_tokens), func.sum(calls.output_tokens), func.sum(calls.total_tokens),
            func.count(calls.total_tokens), func.sum(calls.reported_cost), func.count(calls.reported_cost))
            .where(calls.day == day).group_by(calls.member_id, calls.provider, calls.model, calls.currency, calls.outcome)
            .order_by(calls.provider, calls.model, calls.currency, calls.outcome))
        reports = {m.id: {'member':m.username, 'reserved_calls':0, 'daily_call_limit':daily_limit(db, m.id),
                          'usage':[]} for m in members}
        for member, provider, model, currency, outcome, count, input_, output, total, known, cost, cost_known in aggregates:
            report = reports[member]
            report['reserved_calls'] += count
            report['usage'].append({'provider':provider, 'model':model, 'outcome':outcome, 'calls':count,
                'input_tokens':input_, 'output_tokens':output, 'total_tokens':total, 'calls_with_total_tokens':known,
                'reported_cost':str(cost) if cost_known else None, 'currency':currency, 'calls_with_reported_cost':cost_known})
        return list(reports.values())

"""Identity and durable dispatch records for the single-laboratory deployment."""
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from decimal import Decimal
import os
from pathlib import Path
from urllib.parse import urlsplit

from sqlalchemy import JSON, ForeignKey, Index, Numeric, String, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.engine import make_url

from storage.database import Base, make_db

ROOT = Path(__file__).resolve().parents[1]
JSON_DATA = JSON().with_variant(JSONB(), 'postgresql')


class Member(Base):
    __tablename__ = 'lab_members'
    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    username: Mapped[str] = mapped_column(String(80), unique=True, nullable=False)
    password: Mapped[str] = mapped_column(String(200), nullable=False)
    role: Mapped[str] = mapped_column(String(20), nullable=False)
    active: Mapped[bool] = mapped_column(nullable=False, default=True)


class LoginSession(Base):
    __tablename__ = 'lab_sessions'
    digest: Mapped[str] = mapped_column(String(64), primary_key=True)
    member_id: Mapped[str] = mapped_column(ForeignKey(Member.id), index=True)
    expires_at: Mapped[float] = mapped_column(nullable=False)


class Invitation(Base):
    __tablename__ = 'lab_invitations'
    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    digest: Mapped[str] = mapped_column(String(64), unique=True)
    created_by: Mapped[str] = mapped_column(ForeignKey(Member.id))
    created_at: Mapped[float]
    expires_at: Mapped[float]
    redeemed_by: Mapped[str | None] = mapped_column(ForeignKey(Member.id))


class LoginLimit(Base):
    __tablename__ = 'lab_login_limits'
    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    count: Mapped[int] = mapped_column(nullable=False)
    resets_at: Mapped[float] = mapped_column(nullable=False)


class Dispatch(Base):
    __tablename__ = 'lab_dispatch'
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    task_id: Mapped[str] = mapped_column(String(40), nullable=False, index=True)
    member_id: Mapped[str] = mapped_column(ForeignKey(Member.id), index=True)
    payload: Mapped[dict] = mapped_column(JSON_DATA, nullable=False)
    state: Mapped[str] = mapped_column(String(20), nullable=False, index=True)
    created_at: Mapped[float] = mapped_column(nullable=False, index=True)
    lease: Mapped[str | None] = mapped_column(String(32))
    lease_until: Mapped[float | None]
    deadline: Mapped[float | None]
    calls: Mapped[int] = mapped_column(nullable=False, default=0)


class Intake(Base):
    __tablename__ = 'lab_intake'
    id: Mapped[int] = mapped_column(primary_key=True)
    paused: Mapped[bool] = mapped_column(nullable=False)


class MemberLimit(Base):
    __tablename__ = 'lab_member_limits'
    member_id: Mapped[str] = mapped_column(ForeignKey(Member.id), primary_key=True)
    daily_calls: Mapped[int] = mapped_column(nullable=False)


class MemoryConsent(Base):
    __tablename__ = 'lab_memory_consent'
    member_id: Mapped[str] = mapped_column(ForeignKey(Member.id), primary_key=True)
    automatic_capture: Mapped[bool]
    compare_explicit: Mapped[bool]
    revision: Mapped[int]


class ModelCall(Base):
    __tablename__ = 'lab_model_calls'
    __table_args__ = (Index('lab_model_calls_member_day', 'member_id', 'day'),)
    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    member_id: Mapped[str] = mapped_column(ForeignKey(Member.id), nullable=False)
    dispatch_id: Mapped[str] = mapped_column(ForeignKey(Dispatch.id), index=True, nullable=False)
    day: Mapped[str] = mapped_column(String(10), index=True)
    provider: Mapped[str] = mapped_column(String(20))
    model: Mapped[str] = mapped_column(String(200))
    started_at: Mapped[float]
    finished_at: Mapped[float | None]
    outcome: Mapped[str] = mapped_column(String(20))
    input_tokens: Mapped[int | None]
    output_tokens: Mapped[int | None]
    total_tokens: Mapped[int | None]
    reported_cost: Mapped[Decimal | None] = mapped_column(Numeric(30, 12))
    currency: Mapped[str | None] = mapped_column(String(3))


class AuditEvent(Base):
    __tablename__ = 'lab_audit_events'
    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    actor: Mapped[str] = mapped_column(String(120))
    action: Mapped[str] = mapped_column(String(40))
    target: Mapped[str] = mapped_column(String(100))
    outcome: Mapped[str] = mapped_column(String(20))
    occurred_at: Mapped[float] = mapped_column(index=True)


class SharedAnalysis(Base):
    __tablename__ = 'lab_shared_analyses'
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    source_id: Mapped[str] = mapped_column(String(64), index=True)
    member_id: Mapped[str] = mapped_column(ForeignKey(Member.id), index=True)
    paper_id: Mapped[int] = mapped_column(index=True)
    payload: Mapped[dict] = mapped_column(JSON_DATA)
    content_sha256: Mapped[str] = mapped_column(String(64))
    shared_at: Mapped[float]
    revoked_at: Mapped[float | None]


class SharedReview(Base):
    __tablename__ = 'lab_shared_reviews'
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    source_id: Mapped[str] = mapped_column(String(64), index=True)
    member_id: Mapped[str] = mapped_column(ForeignKey(Member.id), index=True)
    payload: Mapped[dict] = mapped_column(JSON_DATA)
    content_sha256: Mapped[str] = mapped_column(String(64))
    shared_at: Mapped[float]
    revoked_at: Mapped[float | None]


class MemoryEntry(Base):
    __tablename__ = 'lab_memory_entries'
    id: Mapped[str] = mapped_column(String(48), primary_key=True)
    owner_id: Mapped[str] = mapped_column(ForeignKey(Member.id), index=True)
    status: Mapped[str] = mapped_column(String(12))
    revision: Mapped[int]
    access_epoch: Mapped[int]
    created_at: Mapped[float]
    updated_at: Mapped[float]


class MemoryRevision(Base):
    __tablename__ = 'lab_memory_revisions'
    entry_id: Mapped[str] = mapped_column(ForeignKey(MemoryEntry.id), primary_key=True)
    revision: Mapped[int] = mapped_column(primary_key=True)
    payload: Mapped[dict] = mapped_column(JSON_DATA)
    content_sha256: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[float]


class PublicMemoryEntry(Base):
    __tablename__ = 'lab_public_memory_entries'
    id: Mapped[str] = mapped_column(String(48), primary_key=True)
    owner_id: Mapped[str] = mapped_column(ForeignKey(Member.id), index=True)
    status: Mapped[str] = mapped_column(String(12), index=True)
    revision: Mapped[int]
    access_epoch: Mapped[int]
    created_at: Mapped[float]
    updated_at: Mapped[float]
    review_key: Mapped[str | None] = mapped_column(String(64), unique=True)
    reviewer_id: Mapped[str | None] = mapped_column(ForeignKey(Member.id))
    reviewed_at: Mapped[float | None]
    review_reason: Mapped[str | None] = mapped_column(String(300))


class PublicMemoryRevision(Base):
    __tablename__ = 'lab_public_memory_revisions'
    entry_id: Mapped[str] = mapped_column(ForeignKey(PublicMemoryEntry.id), primary_key=True)
    revision: Mapped[int] = mapped_column(primary_key=True)
    payload: Mapped[dict] = mapped_column(JSON_DATA)
    content_sha256: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[float]


class EvaluationContribution(Base):
    __tablename__ = 'lab_evaluation_contributions'
    id: Mapped[str] = mapped_column(String(48), primary_key=True)
    owner_id: Mapped[str] = mapped_column(ForeignKey(Member.id), index=True)
    task_id: Mapped[str] = mapped_column(String(40), index=True)
    payload: Mapped[dict] = mapped_column(JSON_DATA)
    content_sha256: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[float]
    revoked_at: Mapped[float | None]


class EvaluationPartition(Base):
    __tablename__ = 'lab_evaluation_partitions'
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    split: Mapped[str] = mapped_column(String(16))


class AnswerRelease(Base):
    __tablename__ = 'lab_answer_releases'
    id: Mapped[str] = mapped_column(String(40), primary_key=True)
    payload: Mapped[dict] = mapped_column(JSON_DATA)


class AnswerObservation(Base):
    __tablename__ = 'lab_answer_release_observations'
    task_id: Mapped[str] = mapped_column(String(40), primary_key=True)
    decision_id: Mapped[str] = mapped_column(String(60), index=True)
    variant: Mapped[str] = mapped_column(String(12))
    status: Mapped[str] = mapped_column(String(16))
    error_code: Mapped[str | None] = mapped_column(String(80))
    calls: Mapped[int]
    seconds: Mapped[float | None]


class ResearchSop(Base):
    __tablename__ = 'lab_research_sops'
    id: Mapped[str] = mapped_column(String(48), primary_key=True)
    owner_id: Mapped[str] = mapped_column(ForeignKey(Member.id), index=True)
    scope: Mapped[str] = mapped_column(String(12))
    revision: Mapped[int]
    active_revision: Mapped[int | None]
    updated_at: Mapped[float]


class ResearchSopRevision(Base):
    __tablename__ = 'lab_research_sop_revisions'
    sop_id: Mapped[str] = mapped_column(ForeignKey(ResearchSop.id), primary_key=True)
    revision: Mapped[int] = mapped_column(primary_key=True)
    state: Mapped[str] = mapped_column(String(12))
    payload: Mapped[dict] = mapped_column(JSON_DATA)
    content_sha256: Mapped[str] = mapped_column(String(64))
    approval: Mapped[dict | None] = mapped_column(JSON_DATA, nullable=True)
    created_at: Mapped[float]


MEMORY_TABLE_PAIRS = ((MemoryEntry, MemoryRevision), (PublicMemoryEntry, PublicMemoryRevision))
TABLES = [record.__table__ for record in (Member, LoginSession, Invitation, LoginLimit, Dispatch,
                                         Intake, MemberLimit, MemoryConsent, ModelCall, AuditEvent, SharedAnalysis, SharedReview,
                                         EvaluationContribution, EvaluationPartition, AnswerRelease, AnswerObservation,
                                         ResearchSop, ResearchSopRevision,
                                         *(model for pair in MEMORY_TABLE_PAIRS for model in pair))]


@dataclass(frozen=True)
class Actor:
    id: str
    username: str
    role: str


ACTOR = ContextVar('lab_actor', default=None)


def enabled():
    value = os.getenv('RESEARCHPILOT_LAB_MODE', 'false').strip().lower()
    if value not in {'true', 'false'}:
        raise ValueError('RESEARCHPILOT_LAB_MODE 必须为 true 或 false。')
    return value == 'true'


def origin():
    value = os.environ['RESEARCHPILOT_LAB_ORIGIN'].strip().rstrip('/')
    url = urlsplit(value)
    if (url.scheme not in {'http', 'https'} or not url.hostname or url.username is not None
            or url.password is not None or url.path or url.query or url.fragment):
        raise ValueError('实验室访问地址须为 HTTP 或 HTTPS 来源，不能包含凭据、路径、查询或片段。')
    if url.scheme == 'http' and url.hostname not in {'localhost', '127.0.0.1', '::1'}:
        allow_http = os.getenv('RESEARCHPILOT_LAB_ALLOW_INSECURE_HTTP', 'false').strip().lower()
        if allow_http != 'true':
            raise ValueError('实验室访问地址默认要求 HTTPS。使用公网 HTTP 需要设置 '
                             'RESEARCHPILOT_LAB_ALLOW_INSECURE_HTTP=true。')
    host = f'[{url.hostname}]' if ':' in url.hostname else url.hostname
    default_port = 443 if url.scheme == 'https' else 80
    port = f':{url.port}' if url.port is not None and url.port != default_port else ''
    return f'{url.scheme}://{host}{port}'


def state_dir():
    path = Path(os.getenv('RESEARCHPILOT_LAB_STATE_DIR', str(ROOT / 'outputs' / 'lab'))).expanduser()
    return path.resolve()


def actor():
    value = ACTOR.get()
    if enabled() and value is None:
        raise RuntimeError('实验室任务缺少服务端身份。')
    return value


@contextmanager
def scope(value):
    token = ACTOR.set(value)
    try:
        yield
    finally:
        ACTOR.reset(token)


def private_path(legacy):
    value = actor()
    if value is None:
        return legacy
    return state_dir() / 'members' / value.id / Path(legacy).name


def artifact_prefix():
    value = actor()
    return f'lab_{value.id}_' if value else ''


def artifact_key(identifier):
    from hashlib import sha256
    prefix = artifact_prefix()
    return prefix + sha256(identifier.encode()).hexdigest()[:40] if prefix else identifier


@contextmanager
def transaction():
    engine, Session = make_db(os.environ['DATABASE_URL'])
    try:
        with Session.begin() as session:
            yield session
    finally:
        engine.dispose()


def assert_restored_target(connection, schema):
    if (connection.dialect.name != 'postgresql' or tuple(connection.execute(text(
            'SELECT current_database(), current_schema()')).one()) != ('researchpilot_test', schema)):
        raise ValueError('实际连接的数据库或 schema 与指定恢复环境不符。')
    from storage.lab_backup import RESTORE_COMMENT, read_restore_binding
    receipt = read_restore_binding(state_dir(), schema)
    comment = connection.scalar(text(
        "SELECT pg_catalog.obj_description(oid, 'pg_namespace') FROM pg_catalog.pg_namespace WHERE nspname=:schema"
    ), {'schema':schema})
    if comment != RESTORE_COMMENT + receipt['restore_id']:
        raise ValueError('数据库与恢复状态目录的配对凭证不一致，请核对恢复环境。')


def verify_restore_configuration():
    from storage.lab_backup import RESTORE_RECEIPT, read_restore_binding
    url = make_url(os.environ['DATABASE_URL'])
    state = state_dir()
    configured = ('rp_lab_restore_' in url.query.get('options', '')
                  or (state / 'restored-pdfs').exists() or (state / RESTORE_RECEIPT).exists())
    if not configured and url.database != 'researchpilot_test':
        return
    with transaction() as session:
        connection = session.connection()
        if configured:
            receipt = read_restore_binding(state)
            assert_restored_target(connection, receipt['schema'])
        else:
            schema = connection.scalar(text('SELECT current_schema()'))
            if schema and schema.startswith('rp_lab_restore_'):
                assert_restored_target(connection, schema)


def initialize(*, restore_schema=None):
    url = os.environ['DATABASE_URL']
    if make_url(url).get_backend_name() != 'postgresql':
        raise ValueError('实验室模式需要 PostgreSQL。')
    engine, _ = make_db(url)
    try:
        with engine.begin() as connection:
            if restore_schema is not None:
                assert_restored_target(connection, restore_schema)
            Base.metadata.create_all(connection, tables=TABLES)
    finally:
        engine.dispose()

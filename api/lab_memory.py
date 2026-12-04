"""Personal research notes and reviewed laboratory memory."""
from contextlib import contextmanager
from datetime import datetime
from hashlib import sha256
from json import dumps
from time import time
from typing import Literal
from uuid import uuid4

from fastapi import APIRouter, HTTPException, Query
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, PrivateAttr, field_validator, model_validator
from sqlalchemy import and_, func, select, tuple_
from sqlalchemy.orm import aliased
from sqlalchemy.exc import IntegrityError, SQLAlchemyError

from agent import personal_memory
from agent.runtime_snapshot import RuntimeUnavailable, fingerprint, safe_manifest
from api.documents import evidence_payload
from storage import lab
from storage.db_models import DocumentChunkRecord, PaperDocumentRecord, PaperRecord
from storage.lab_operations import audit

router = APIRouter(prefix='/api/v1/memory', tags=['研究记忆'])
MAX_ENTRIES = 100
MAX_SELECTED = 3
CONTEXT_CHARACTERS = 2800
POLICY = 'user-confirmed-memory-v1'
LEGACY_RECALL_POLICY = 'on-demand-personal-memory-v2'
RECALL_POLICY = 'temporal-personal-memory-v3'
PUBLIC_POLICY = 'reviewed-lab-memory-v1'
PUBLIC_MAX_SELECTED = 2
PUBLIC_CONTEXT_CHARACTERS = 1800
PAGE_SIZE = 30
PERSONAL_MODELS, PUBLIC_MODELS = lab.MEMORY_TABLE_PAIRS


class MemoryUnavailable(RuntimeUnavailable):
    code = 'LAB_MEMORY_UNAVAILABLE'


class ConsentUpdate(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    automatic_capture: bool
    compare_explicit: bool
    expected_revision: int = Field(ge=0)


def consent_values(row):
    return {'automatic_capture':row.automatic_capture if row else False,
            'compare_explicit':row.compare_explicit if row else False, 'revision':row.revision if row else 0}


@router.get('/consent')
def memory_consent():
    actor = owner()
    try:
        with transaction() as db:
            return consent_values(db.get(lab.MemoryConsent, actor.id))
    except SQLAlchemyError as exc:
        if missing_consent_table(exc):
            return consent_values(None)
        raise


def missing_consent_table(exc):
    driver = getattr(exc, 'orig', None)
    return (getattr(driver, 'sqlstate', None) or getattr(driver, 'pgcode', None)) == '42P01'


@router.put('/consent')
def update_memory_consent(body: ConsentUpdate):
    actor = owner()
    try:
        with transaction() as db:
            member = db.get(lab.Member, actor.id, with_for_update=True)
            if not member or not member.active:
                raise HTTPException(403, detail='当前账号无法修改记忆设置。')
            current = db.get(lab.MemoryConsent, actor.id)
            previous = consent_values(current)
            if body.expected_revision != previous['revision']:
                raise HTTPException(409, detail='记忆设置已经更新，请刷新后重试。')
            new = {'automatic_capture':body.automatic_capture, 'compare_explicit':body.compare_explicit}
            if any(previous[key] != value for key, value in new.items()):
                current = db.merge(lab.MemoryConsent(member_id=actor.id, revision=previous['revision']+1, **new))
                for key, value in new.items():
                    if previous[key] != value:
                        audit(db, f'memory_{key}_{"enabled" if value else "disabled"}',
                              actor.id, actor=f'member:{actor.id}')
            return consent_values(current)
    except SQLAlchemyError as exc:
        if missing_consent_table(exc):
            raise HTTPException(503, detail='请运行 python manage_lab.py init 初始化记忆授权表。') from None
        raise


def check_consent(snapshot, db=None):
    if not snapshot or not (snapshot.get('automatic_capture') or snapshot.get('compare_explicit')):
        raise MemoryUnavailable('本轮未授权模型处理个人记忆。')
    current = memory_consent() if db is None else consent_values(db.get(lab.MemoryConsent, owner().id))
    if snapshot['revision'] != current['revision']:
        raise MemoryUnavailable('记忆授权已变化，本轮记忆处理已停止。')


class NoteFields(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)
    kind: str
    title: str = Field(min_length=1, max_length=80)
    content: str = Field(min_length=1, max_length=600)
    topics: list[str] = Field(default_factory=list, max_length=5)
    expires_at: AwareDatetime | None = None

    @field_validator('topics')
    @classmethod
    def normalize_topics(cls, value):
        topics = list(dict.fromkeys(part.strip().casefold() for part in value))
        if any(not 1 <= len(part) <= 40 for part in topics):
            raise ValueError('每个主题词须为 1–40 个字符。')
        return topics

    @model_validator(mode='after')
    def contextual_note(self):
        if self.kind != 'preference' and not self.topics:
            raise ValueError('此类记忆至少需要一个主题词。')
        for value in (self.title, self.content, *self.topics):
            try:
                value.encode('utf-8')
            except UnicodeEncodeError:
                raise ValueError('记忆中含有无效字符。') from None
            if '\x00' in value:
                raise ValueError('记忆中含有无效字符。')
        return self


class Note(NoteFields):
    kind: Literal['preference', 'progress', 'hypothesis']
    _brief: str | None = PrivateAttr(default=None)


class PublicNote(NoteFields):
    kind: Literal['experience', 'evidence_link', 'hypothesis']
    source_ref: str | None = Field(default=None, pattern=r'^P[1-9][0-9]{0,9}:E[1-9][0-9]{0,9}$')

    @model_validator(mode='after')
    def evidence_source(self):
        if self.kind == 'evidence_link' and not self.source_ref:
            raise ValueError('证据索引须关联文献库里的 P编号:E编号。')
        return self


class Submission(BaseModel):
    model_config = ConfigDict(extra='forbid')
    note: PublicNote
    consent: bool = Field(strict=True)


class Review(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)
    expected_revision: int = Field(ge=1)
    decision: Literal['approve', 'reject']
    reason: str = Field(min_length=1, max_length=300)


class EntryUpdate(BaseModel):
    model_config = ConfigDict(extra='forbid')
    expected_revision: int = Field(ge=1)
    status: Literal['active', 'disabled']
    note: Note


class Revoke(BaseModel):
    model_config = ConfigDict(extra='forbid')
    expected_revision: int = Field(ge=1)


@contextmanager
def transaction():
    try:
        with lab.transaction() as db:
            yield db
    except SQLAlchemyError as exc:
        driver = getattr(exc, 'orig', None)
        sqlstate = getattr(driver, 'sqlstate', None) or getattr(driver, 'pgcode', None)
        statement = getattr(exc, 'statement', None) or ''
        if sqlstate == '42P01' and any(model.__tablename__ in statement
                for pair in lab.MEMORY_TABLE_PAIRS for model in pair):
            raise HTTPException(503, detail={'code':'LAB_MEMORY_SCHEMA_MISSING',
                         'message':'当前 schema 缺少记忆表，请先初始化实验室数据表。'}) from None
        raise


def owner():
    if not lab.enabled():
        raise HTTPException(404, detail='记忆仅在实验室工作台中可用。')
    return lab.actor()


def serialized_note(note, *, allow_expired=False):
    if not allow_expired and note.expires_at and note.expires_at.timestamp() <= time():
        raise HTTPException(422, detail='有效期须晚于当前时间。')
    try:
        payload = note.model_dump(mode='json')
        if isinstance(note, Note):
            payload['_brief'] = note._brief or fallback_brief(note.content)
        return safe_manifest(payload)
    except ValueError:
        raise HTTPException(422, detail='记忆包含不能保存的敏感配置。') from None


def projection(entry, revision):
    return {'id':entry.id, 'revision':revision.revision, 'status':entry.status,
            'updated_at':entry.updated_at,
            'note':{key:value for key,value in revision.payload.items() if key not in {'_brief', '_access_epoch'}},
            'sha256':revision.content_sha256}


def current_query(models, member_id=None, status=None):
    entry, revision = models
    stmt = select(entry, revision).join(revision, and_(revision.entry_id == entry.id,
        revision.revision == entry.revision))
    if member_id is not None:
        stmt = stmt.where(entry.owner_id == member_id)
    if status:
        stmt = stmt.where(entry.status == status)
    return stmt.order_by(entry.updated_at.desc(), entry.id)


def expired(note, now):
    return bool(note['expires_at'] and datetime.fromisoformat(note['expires_at']).timestamp() <= now)


def fallback_brief(content):
    limit = personal_memory.BRIEF_CHARACTERS
    if len(content) <= limit:
        return content
    # Legacy and manual notes can be recalled by title when no verified short text is available.
    return ''


def save_revision(db, entry, payload, revision_model=lab.MemoryRevision):
    if revision_model is lab.MemoryRevision:
        payload = {**payload, '_access_epoch':entry.access_epoch if entry.status == 'active' else 0}
    revision = revision_model(entry_id=entry.id, revision=entry.revision, payload=payload,
                              content_sha256=fingerprint(payload), created_at=entry.updated_at)
    db.add(revision)
    return revision


def insert_note(db, actor, payload, identifier, action, *, status='active'):
    now = time()
    row = lab.MemoryEntry(id=identifier, owner_id=actor.id, status=status,
                          revision=1, access_epoch=1, created_at=now, updated_at=now)
    db.add(row)
    db.flush()
    audit(db, action, row.id, actor=f'member:{actor.id}')
    return row, save_revision(db, row, payload)


def capture_safe(text):
    if '\x00' in text or personal_memory.SENSITIVE.search(text):
        return False
    try:
        text.encode('utf-8')
        safe_manifest(text)
    except (ValueError, UnicodeEncodeError):
        return False
    return True


def save_dialogue_notes(task_id, notes, *, explicit, compare=False, expected_active=None, activate=(),
                        progress_updates=None, consent=None):
    """Keep repeated processing idempotent and leave edited or revoked history intact."""
    from api import lab_dispatch
    if not notes and not activate and not progress_updates:
        return []
    actor = owner()
    prefix = personal_memory.EXPLICIT_PREFIX if explicit else personal_memory.AUTOMATIC_PREFIX
    action = 'remember_dialogue_explicit' if explicit else 'remember_dialogue_automatic'
    results = []
    with transaction() as db:
        member = db.get(lab.Member, actor.id, with_for_update=True)
        if not member or not member.active:
            raise MemoryUnavailable('当前账号无法写入个人记忆。')
        if not explicit:
            check_consent(consent, db)
        if execution := lab_dispatch.EXECUTION.get():
            lab_dispatch.leased(db, execution)
        query = current_query(PERSONAL_MODELS, actor.id)
        if expected_active is not None:
            query = query.order_by(None).order_by(lab.MemoryEntry.id).with_for_update(of=lab.MemoryEntry)
        prior = list(db.execute(query))
        active = {(row.id, row.revision, revision.content_sha256) for row, revision in prior
                  if row.status == 'active' and not expired(revision.payload, time())}
        if expected_active is not None and set(active) != set(expected_active):
            raise MemoryUnavailable('个人记忆已变化，此次自动写入已停止。')
        status = 'pending' if explicit and compare and active else 'active'
        known = {revision.payload['content'].strip():row.id for row, revision in reversed(prior)
                 if not explicit or (row.id.startswith(prefix) and row.status == 'active'
                                     and not expired(revision.payload, time()))}
        count = sum(row.status != 'revoked' for row, _ in prior)
        if not explicit:
            for payload in db.scalars(select(lab.MemoryRevision.payload).join(lab.MemoryEntry)
                                      .where(lab.MemoryEntry.owner_id == actor.id)):
                known.setdefault(payload['content'].strip(), True)
        if progress_updates:
            notes = [*notes]
            targets = {row.id:(row, revision) for row, revision in prior if row.id in progress_updates
                       and row.id.startswith(personal_memory.AUTOMATIC_PREFIX)
                       and (row.id, row.revision, revision.content_sha256) in active
                       and revision.payload['kind'] == 'progress'}
            revised = [row.id for row, _ in targets.values() if row.revision > 1]
            manually_edited = set(db.scalars(select(lab.AuditEvent.target).where(
                lab.AuditEvent.action == 'update_memory', lab.AuditEvent.target.in_(revised)))) if revised else set()
            for identifier, (index, note) in progress_updates.items():
                if identifier not in targets or identifier in manually_edited:
                    notes.append((index, note))
                    continue
                if note.content in known:
                    continue
                row, revision = targets[identifier]
                payload = serialized_note(note)
                payload['topics'] = list(dict.fromkeys([*payload['topics'], *revision.payload['topics']]))[:5]
                change(db, actor, row, 'active', payload, 'update_progress_from_dialogue')
                known[payload['content']] = identifier
                results.append(identifier)
        for index, note in notes:
            payload = serialized_note(note)
            identifier = prefix + fingerprint([actor.id, task_id, index, note.model_dump(mode='json')])[:32]
            if saved := db.get(lab.MemoryEntry, identifier):
                if saved.owner_id == actor.id and saved.status in {'active', 'pending'}:
                    results.append(identifier)
                continue
            if already := known.get(payload['content']):
                if explicit:
                    results.append(already)
                continue
            if not explicit and count >= MAX_ENTRIES:
                break
            insert_note(db, actor, payload, identifier, action, status=status)
            known[payload['content']] = identifier
            count += 1
            results.append(identifier)
        for row, revision in prior:
            if row.id in activate and row.status == 'pending':
                change(db, actor, row, 'active', revision.payload, 'remember_dialogue_explicit')
    return list(dict.fromkeys(results))


def dialogue_notes(identifiers):
    actor = owner()
    with transaction() as db:
        return [projection(row, revision) for row, revision in db.execute(current_query(PERSONAL_MODELS, actor.id))
                if (row.status == 'active' and not expired(revision.payload, time()))
                or (row.status == 'pending' and row.id in identifiers)]


def resolve_dialogue_conflict(task_id, proposal, *, update):
    """Apply one owner decision against the exact versions shown in the dialogue."""
    actor = owner()
    note = serialized_note(Note.model_validate(proposal['note']))
    pending_id = proposal.get('pending_id')
    confirmed_id = personal_memory.EXPLICIT_PREFIX + fingerprint([actor.id, task_id, proposal['id']])[:32]
    affected = {ref['id']:ref for ref in proposal['prior']}
    rows = sorted(set(affected) | {pending_id or confirmed_id})
    with transaction() as db:
        entries = {row.id:row for row in db.scalars(select(lab.MemoryEntry).where(
            lab.MemoryEntry.owner_id == actor.id, lab.MemoryEntry.id.in_(rows))
            .order_by(lab.MemoryEntry.id).with_for_update())}
        pending = entries.get(pending_id or confirmed_id)
        if not update:
            if pending_id and pending and pending.status == 'pending':
                change(db, actor, pending, 'revoked', note, 'memory_only_this_dialogue')
            return
        if pending and pending.status == 'active':
            return pending.id
        if pending_id and (pending is None or pending.status != 'pending'):
            raise HTTPException(409, detail='这条候选记忆已变化，请重新确认。')
        for identifier, ref in affected.items():
            entry = entries.get(identifier)
            if not entry or entry.revision != ref['revision'] or entry.status != 'active':
                raise HTTPException(409, detail='先前的长期记忆已变化，可选择仅在本次对话生效。')
            revision = db.get(lab.MemoryRevision, (identifier, ref['revision']))
            if (not revision or revision.content_sha256 != ref['sha256']
                    or fingerprint(revision.payload) != ref['sha256'] or expired(revision.payload, time())):
                raise HTTPException(409, detail='先前的长期记忆已变化，可选择仅在本次对话生效。')
            change(db, actor, entry, 'disabled', revision.payload, 'memory_replaced_in_dialogue')
        if pending:
            change(db, actor, pending, 'active', note, 'memory_confirmed_in_dialogue')
            return pending.id
        return insert_note(db, actor, note, confirmed_id, 'memory_confirmed_in_dialogue')[0].id


def load_owned_entry(db, identifier, expected_revision):
    actor = owner()
    row = db.scalar(select(lab.MemoryEntry).where(lab.MemoryEntry.id == identifier,
                                                 lab.MemoryEntry.owner_id == actor.id).with_for_update())
    if row is None:
        raise HTTPException(404, detail='个人记忆不存在。')
    if row.revision != expected_revision or row.status == 'revoked':
        raise HTTPException(409, detail='记忆版本已变化或已撤回，请刷新。')
    return actor, row


def change(db, actor, entry, status, payload, action, revision_model=lab.MemoryRevision):
    if entry.status != status:
        entry.access_epoch += 1
    entry.status, entry.updated_at = status, time()
    entry.revision += 1
    audit(db, action, entry.id, actor=f'member:{actor.id}')
    return save_revision(db, entry, payload, revision_model)


@router.get('')
def entries():
    actor = owner()
    with transaction() as db:
        return {'items':[projection(entry, revision) for entry, revision in
                         db.execute(current_query(PERSONAL_MODELS, actor.id))]}


@router.post('', status_code=201)
def create(body:Note):
    actor = owner()
    payload = serialized_note(body)
    with transaction() as db:
        if db.get(lab.Member, actor.id, with_for_update=True) is None:
            raise HTTPException(403, detail='成员账号已不可用。')
        count = db.scalar(select(func.count()).select_from(lab.MemoryEntry).where(
            lab.MemoryEntry.owner_id == actor.id, lab.MemoryEntry.status != 'revoked'))
        if count >= MAX_ENTRIES:
            raise HTTPException(409, detail='个人记忆已达 100 条，请撤回不再使用的记录。')
        return projection(*insert_note(db, actor, payload, 'memory_'+uuid4().hex, 'create_memory'))


@router.patch('/{identifier}')
def update(identifier:str, body:EntryUpdate):
    with transaction() as db:
        actor, row = load_owned_entry(db, identifier, body.expected_revision)
        if row.status == 'pending':
            raise HTTPException(409, detail='请先回到科研对话确认这条候选记忆。')
        revision = change(db, actor, row, body.status,
                          serialized_note(body.note, allow_expired=body.status == 'disabled'), 'update_memory')
        return projection(row, revision)


@router.post('/{identifier}/revoke')
def revoke(identifier:str, body:Revoke):
    with transaction() as db:
        actor, row = load_owned_entry(db, identifier, body.expected_revision)
        revision = db.get(lab.MemoryRevision, (row.id, row.revision))
        return projection(row, change(db, actor, row, 'revoked', revision.payload, 'revoke_memory'))


def read_source(db, reference):
    paper_id, chunk_id = (int(part[1:]) for part in reference.split(':'))
    if max(paper_id, chunk_id) > 2147483647:
        return None
    chunk = db.get(DocumentChunkRecord, chunk_id)
    document = db.get(PaperDocumentRecord, chunk.document_id) if chunk else None
    paper = db.get(PaperRecord, paper_id)
    if not paper or not document or document.paper_id != paper_id:
        return None
    evidence = evidence_payload(chunk, document, paper)
    if evidence['verification'] != 'location_verified':
        return None
    snapshot = {**{key:evidence[key] for key in ('paper_id', 'paper_title', 'document_id', 'page_number',
                                                'start_char', 'end_char', 'id')},
               'document_sha256':document.content_sha256,
               'document_text_sha256':sha256(document.content.encode()).hexdigest()}
    return snapshot, evidence


def source_current(db, note):
    if not note['source_ref']:
        return True
    source = read_source(db, note['source_ref'])
    return bool(source and source[0] == note['source'])


def reviewer(db, actor, *, lock=False):
    member = db.get(lab.Member, actor.id, with_for_update=lock)
    if not member or not member.active or member.role != 'admin':
        raise HTTPException(403, detail='只有实验室管理员可以审核公共记忆。')


def public_projection(db, entry, revision, actor, now):
    note = revision.payload
    public = projection(entry, revision)
    public.update(owner_id=entry.owner_id, author=db.get(lab.Member, entry.owner_id).username,
                  reviewed_at=entry.reviewed_at)
    if entry.reviewer_id:
        public['reviewer'] = db.get(lab.Member, entry.reviewer_id).username
    if actor.id == entry.owner_id or actor.role == 'admin':
        public['review_reason'] = entry.review_reason
    if expired(note, now):
        public['unavailable_reason'] = '已过期'
    elif not source_current(db, note):
        public['unavailable_reason'] = '原文版本已变化'
    return public


@router.get('/lab')
def public_entries(view:Literal['published','mine','review']='published', offset:int=Query(default=0, ge=0)):
    actor = owner()
    with transaction() as db:
        if view == 'review':
            reviewer(db, actor)
        status = {'published':'active', 'mine':None, 'review':'candidate'}[view]
        query = current_query(PUBLIC_MODELS, actor.id if view == 'mine' else None, status)
        rows = db.execute(query.offset(offset).limit(PAGE_SIZE+1)).all()
        now = time()
        return {'items':[public_projection(db, entry, revision, actor, now) for entry, revision in rows[:PAGE_SIZE]],
                'has_more':len(rows) > PAGE_SIZE, 'page_size':PAGE_SIZE}


@router.post('/lab', status_code=201)
def submit_public(body:Submission):
    actor = owner()
    if not body.consent:
        raise HTTPException(422, detail='请确认同意向实验室成员共享审核通过的内容。')
    payload = serialized_note(body.note)
    with transaction() as db:
        member = db.get(lab.Member, actor.id, with_for_update=True)
        if not member or not member.active:
            raise HTTPException(403, detail='成员账号已不可用。')
        entry_model = lab.PublicMemoryEntry
        count = db.scalar(select(func.count()).select_from(entry_model).where(
            entry_model.owner_id == actor.id, entry_model.status.in_(('active', 'candidate'))))
        if count >= MAX_ENTRIES:
            raise HTTPException(409, detail='公共记忆在审及已发布记录已达上限。')
        source = read_source(db, body.note.source_ref) if body.note.source_ref else None
        if body.note.source_ref and not source:
            raise HTTPException(422, detail='证据编号、论文归属或原文位置未通过校验。')
        payload.update(source=source[0] if source else None, consent=True)
        now = time()
        entry = entry_model(id='lab_memory_'+uuid4().hex, owner_id=actor.id, status='candidate',
                            revision=1, access_epoch=1, created_at=now, updated_at=now)
        db.add(entry)
        db.flush()
        audit(db, 'submit_public_memory', entry.id, actor=f'member:{actor.id}')
        revision = save_revision(db, entry, payload, lab.PublicMemoryRevision)
        return public_projection(db, entry, revision, actor, now)


def locked_public(db, identifier, expected_revision, *, owner_id=None):
    model = lab.PublicMemoryEntry
    query = select(model).where(model.id == identifier)
    if owner_id:
        query = query.where(model.owner_id == owner_id)
    entry = db.scalar(query.with_for_update())
    if not entry:
        raise HTTPException(404, detail='实验室记忆不存在。')
    if entry.revision != expected_revision or entry.status == 'revoked':
        raise HTTPException(409, detail='记忆版本已变化或已撤回，请刷新。')
    return entry, db.get(lab.PublicMemoryRevision, (entry.id, entry.revision)).payload


@router.get('/lab/{identifier}/source')
def public_source(identifier:str, revision:int=Query(ge=1)):
    actor = owner()
    with transaction() as db:
        entry = db.get(lab.PublicMemoryEntry, identifier)
        if not entry or (entry.status != 'active' and entry.owner_id != actor.id and actor.role != 'admin'):
            raise HTTPException(404, detail='实验室记忆不存在。')
        if entry.status != 'active' and entry.owner_id != actor.id:
            reviewer(db, actor)
        if entry.revision != revision or entry.status not in {'candidate','active'}:
            raise HTTPException(409, detail='公共记忆已变更，请刷新。')
        note = db.get(lab.PublicMemoryRevision, (entry.id, revision)).payload
        source = read_source(db, note['source_ref']) if note['source_ref'] else None
        if not source or source[0] != note['source'] or expired(note, time()):
            raise HTTPException(409, detail='公共记忆的证据不可用或已变化。')
        return source[1]


@router.post('/lab/{identifier}/review')
def review_public(identifier:str, body:Review):
    actor = owner()
    try:
        with transaction() as db:
            reviewer(db, actor, lock=True)
            entry, payload = locked_public(db, identifier, body.expected_revision)
            if entry.owner_id == actor.id:
                raise HTTPException(403, detail='请由另一位管理员审核你提交的记忆。')
            if entry.status != 'candidate':
                raise HTTPException(409, detail='只有待审核记录可以审核。')
            approved = body.decision == 'approve'
            if approved:
                if not payload['consent'] or expired(payload, time()) or not source_current(db, payload):
                    raise HTTPException(409, detail='授权、有效期或证据版本未通过审核前校验。')
                entry.review_key = fingerprint([payload['kind'], payload['title'].casefold()])
            try:
                reason = safe_manifest(body.reason)
                if '\x00' in reason:
                    raise ValueError
                reason.encode('utf-8')
            except ValueError:
                raise HTTPException(422, detail='审核理由包含无效字符或不能保存的敏感配置。') from None
            entry.reviewer_id, entry.reviewed_at, entry.review_reason = actor.id, time(), reason
            status, action = ('active', 'approve') if approved else ('disabled', 'reject')
            revision = change(db, actor, entry, status, payload, action+'_public_memory', lab.PublicMemoryRevision)
            return public_projection(db, entry, revision, actor, time())
    except IntegrityError as exc:
        if 'review_key' in str(exc.orig):
            raise HTTPException(409, detail='相同类型和标题已有发布版本，请先核对并撤回旧版。') from None
        raise


@router.post('/lab/{identifier}/revoke')
def revoke_public(identifier:str, body:Revoke):
    actor = owner()
    with transaction() as db:
        if actor.role == 'admin':
            reviewer(db, actor, lock=True)
        entry, payload = locked_public(db, identifier, body.expected_revision,
                                       owner_id=None if actor.role == 'admin' else actor.id)
        entry.review_key = None
        revision = change(db, actor, entry, 'revoked', payload, 'revoke_public_memory', lab.PublicMemoryRevision)
        return public_projection(db, entry, revision, actor, time())


def capture_personal_catalogue():
    actor = owner()
    entry, revision = PERSONAL_MODELS
    query = current_query(PERSONAL_MODELS, actor.id, 'active').with_only_columns(
        entry.id, entry.revision, entry.access_epoch, revision.content_sha256.label('sha256'),
        revision.payload['expires_at'].as_string().label('expires_at'))
    now = time()
    with transaction() as db:
        return [{key:row[key] for key in ('id', 'revision', 'access_epoch', 'sha256')}
                for row in db.execute(query).mappings() if not expired(row, now)]


def recall_rows(db, refs, actor):
    entry, revision = PERSONAL_MODELS
    current = aliased(revision)
    payload = revision.payload
    query = select(entry.id, entry.status, entry.access_epoch, revision.revision,
        revision.content_sha256.label('sha256'), revision.created_at.label('recorded_at'),
        payload['kind'].as_string().label('kind'),
        payload['title'].as_string().label('title'), payload['topics'].label('topics'),
        payload['expires_at'].as_string().label('expires_at'),
        current.payload['expires_at'].as_string().label('current_expires_at'),
        func.coalesce(payload['_brief'].as_string(), func.substr(payload['content'].as_string(),
            1, personal_memory.BRIEF_CHARACTERS + 1)).label('brief')).select_from(entry).join(
        revision, revision.entry_id == entry.id).join(
        current, and_(current.entry_id == entry.id, current.revision == entry.revision)).where(
        entry.owner_id == actor.id, tuple_(entry.id, revision.revision).in_(
            [(ref['id'], ref['revision']) for ref in refs]))
    return {(row['id'], row['revision']):row for row in db.execute(query).mappings()}


def historical_recall_refs(db, catalogue, actor, window):
    entry, revision = PERSONAL_MODELS
    head = aliased(revision)
    # Use the head captured at submission and only revisions known to be active in the same access epoch.
    # Old records with no revision access marker are provably active only in uninterrupted epoch 1.
    query = select(entry.id, func.max(revision.revision).label('revision')).select_from(entry).join(
        head, head.entry_id == entry.id).join(revision, revision.entry_id == entry.id).where(
        entry.owner_id == actor.id, entry.status == 'active',
        tuple_(entry.id, head.revision, head.content_sha256, entry.access_epoch).in_([
            (ref['id'], ref['revision'], ref['sha256'], ref['access_epoch']) for ref in catalogue
        ]),
        func.coalesce(revision.payload['_access_epoch'].as_integer(), 1) == entry.access_epoch)
    if window['kind'] == 'previous':
        query = query.where(revision.revision < head.revision)
    else:
        query = query.where(revision.revision <= head.revision, revision.created_at < window['before'])
    selected = query.group_by(entry.id).subquery()
    versions = db.execute(select(revision.entry_id, revision.revision, revision.content_sha256).join(
        selected, and_(selected.c.id == revision.entry_id, selected.c.revision == revision.revision)))
    versions_by_id = {identifier:(number, sha) for identifier, number, sha in versions}
    return [{**ref, 'revision':versions_by_id[ref['id']][0], 'sha256':versions_by_id[ref['id']][1]}
            for ref in catalogue if ref['id'] in versions_by_id]


def brief_context(row):
    return {'kind':row['kind'], 'title':row['title'], 'content':fallback_brief(row['brief'])}


def validate_recall_row(row, ref, now):
    if not row or row['status'] != 'active' or row['access_epoch'] != ref['access_epoch']:
        raise MemoryUnavailable('本轮固定的记忆已撤回或停用，请发起新任务。')
    if (row['sha256'] != ref['sha256'] or expired(row, now)
            or expired({'expires_at':row['current_expires_at']}, now)):
        raise MemoryUnavailable('本轮固定的记忆已过期或无法读取，请发起新任务。')


def select_personal_recall(catalogue, mode, message, terms, window):
    snapshot = {'policy':RECALL_POLICY, 'context_characters':CONTEXT_CHARACTERS, 'mode':mode,
                'time':window, 'entries':[]}
    if mode == 'none' or not catalogue:
        return snapshot
    actor = owner()
    query = message.casefold()
    keywords = {term.strip().casefold() for term in terms if term.strip()}
    scored = []
    now = time()
    with transaction() as db:
        historical = window['kind'] != 'current'
        if historical:
            catalogue = historical_recall_refs(db, catalogue, actor, window)
        if not catalogue:
            return snapshot
        rows = recall_rows(db, catalogue, actor)
        needed_kind = {'preference':'preference', 'status':'progress'}.get(mode)
        for ref in catalogue:
            row = rows.get((ref['id'], ref['revision']))
            if not row or (needed_kind and row['kind'] != needed_kind):
                continue
            topics = row['topics']
            hits = sum(len(topic) for topic in topics if topic in query or topic in keywords)
            title = row['title'].casefold()
            hits += sum(len(term) for term in keywords if len(term) >= 2 and term in title)
            if not hits and not (mode == 'preference' and not topics):
                continue
            context = brief_context(row)
            if not all(capture_safe(value) for value in (context['title'], context['content'])):
                continue
            if historical and expired(row, now):
                continue
            scored.append((hits, ref['id'].startswith(personal_memory.EXPLICIT_PREFIX), ref, row, context))
    scored.sort(key=lambda item:item[:2], reverse=True)
    seen, notes = set(), []
    for _, _, ref, row, note in scored:
        key = (note['kind'], note['title'].casefold())
        if key in seen or len(dumps([*notes, note], ensure_ascii=False)) > CONTEXT_CHARACTERS:
            continue
        validate_recall_row(row, ref, now)
        snapshot['entries'].append({**ref, 'kind':row['kind'], 'recorded_at':row['recorded_at'],
                                    'brief_sha256':fingerprint(note)})
        seen.add(key)
        notes.append(note)
        if len(notes) == MAX_SELECTED:
            break
    return snapshot


def personal_recall_context(snapshot, *, original=False, preview=False):
    if not snapshot or not snapshot['entries']:
        return []
    if snapshot['policy'] not in {RECALL_POLICY, LEGACY_RECALL_POLICY}:
        return prompt_context(snapshot)
    if original:
        if snapshot['mode'] not in {'original', 'status'}:
            raise MemoryUnavailable('本轮没有原话查阅请求。')
        return prompt_context({**snapshot, 'policy':POLICY})
    if snapshot['mode'] == 'original':
        return []
    if snapshot['mode'] == 'status' and not preview:
        return []
    actor = owner()
    now = time()
    refs = snapshot['entries']
    with transaction() as db:
        rows = recall_rows(db, refs, actor)
        notes = []
        for ref in refs:
            row = rows.get((ref['id'], ref['revision']))
            validate_recall_row(row, ref, now)
            note = brief_context(row)
            if (fingerprint(note) != ref['brief_sha256']
                    or ('recorded_at' in ref and row['recorded_at'] != ref['recorded_at'])):
                raise MemoryUnavailable('本轮记忆摘要已变化，请发起新任务。')
            if not preview and snapshot.get('time', {}).get('kind') in {'as_of', 'previous'}:
                note.update(recorded_at=ref['recorded_at'], memory_time=snapshot['time'])
            notes.append(note)
    if len(dumps(notes, ensure_ascii=False)) > snapshot['context_characters']:
        raise MemoryUnavailable('本轮记忆超过固定上下文预算，请发起新任务。')
    return notes


def personal_usage(snapshot, notes):
    from langchain_core.messages.utils import count_tokens_approximately
    return {'personal_memory':snapshot['entries'],
            'personal_memory_input_tokens_estimate':count_tokens_approximately([
                ('human', dumps({'personal_memory':notes}, ensure_ascii=False))
            ])}


def freeze(message, *, public=False):
    actor = owner()
    models = PUBLIC_MODELS if public else PERSONAL_MODELS
    policy = PUBLIC_POLICY if public else POLICY
    max_selected = PUBLIC_MAX_SELECTED if public else MAX_SELECTED
    budget = PUBLIC_CONTEXT_CHARACTERS if public else CONTEXT_CHARACTERS
    request = message.casefold()
    now = time()
    candidates = []
    with transaction() as db:
        for entry, revision in db.execute(current_query(models, None if public else actor.id, 'active')):
            note = revision.payload
            hits = [len(topic) for topic in note['topics'] if topic in request]
            if expired(note, now) or (not hits and (note['topics'] or note['kind'] != 'preference')):
                continue
            if public and not source_current(db, note):
                continue
            context = note_context(note)
            reference = {'id':entry.id, 'revision':revision.revision, 'sha256':revision.content_sha256,
                         'access_epoch':entry.access_epoch, 'kind':note['kind']}
            candidates.append((sum(hits), context, reference))
    candidates.sort(key=lambda candidate:(
        not public and candidate[2]['id'].startswith(personal_memory.EXPLICIT_PREFIX), candidate[0]), reverse=True)
    refs = []
    notes = []
    used = set()
    for _, note, reference in candidates:
        # At equal relevance, newer entries take priority for the same title and kind.
        key = (note['kind'], note['title'].casefold())
        if key in used:
            continue
        used.add(key)
        if len(dumps([*notes, note], ensure_ascii=False)) > budget:
            continue
        notes.append(note)
        refs.append(reference)
        if len(refs) == max_selected:
            break
    return {'policy':policy, 'context_characters':budget, 'entries':refs}


def note_context(note):
    return {key:note[key] for key in ('kind', 'title', 'content')}


def prompt_context(snapshot, *, public=False):
    if not snapshot or not snapshot['entries']:
        return []
    models = PUBLIC_MODELS if public else PERSONAL_MODELS
    policy = PUBLIC_POLICY if public else POLICY
    budget = PUBLIC_CONTEXT_CHARACTERS if public else CONTEXT_CHARACTERS
    if snapshot['policy'] != policy or snapshot['context_characters'] != budget:
        raise MemoryUnavailable('记忆的上下文策略已变化，请新建研究任务。')
    actor = owner()
    now = time()
    with transaction() as db:
        notes = []
        for reference in snapshot['entries']:
            entry = db.get(models[0], reference['id'])
            if (not entry or (not public and entry.owner_id != actor.id) or entry.status != 'active'
                    or entry.access_epoch != reference['access_epoch']):
                raise MemoryUnavailable('本轮固定的记忆已撤回或停用，请发起新任务。')
            revision = db.get(models[1], (entry.id, reference['revision']))
            current = db.get(models[1], (entry.id, entry.revision))
            if (not revision or not current
                    or revision.content_sha256 != reference['sha256']
                    or fingerprint(revision.payload) != reference['sha256']
                    or ('recorded_at' in reference and revision.created_at != reference['recorded_at'])
                    or expired(revision.payload, now) or expired(current.payload, now)):
                raise MemoryUnavailable('本轮固定的记忆已过期或无法读取，请发起新任务。')
            if public and not source_current(db, revision.payload):
                raise MemoryUnavailable('本轮公共记忆关联的原文已变化，请发起新任务。')
            notes.append(note_context(revision.payload))
    if len(dumps(notes, ensure_ascii=False)) > snapshot['context_characters']:
        raise MemoryUnavailable('本轮记忆超过固定上下文预算，请发起新任务。')
    return notes

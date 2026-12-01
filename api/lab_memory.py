"""Personal research notes and reviewed laboratory memory."""
from contextlib import contextmanager
from datetime import datetime
from hashlib import sha256
from json import dumps
from time import time
from typing import Literal
from uuid import uuid4

from fastapi import APIRouter, HTTPException, Query
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_validator, model_validator
from sqlalchemy import and_, func, select
from sqlalchemy.exc import IntegrityError, SQLAlchemyError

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
PUBLIC_POLICY = 'reviewed-lab-memory-v1'
PUBLIC_MAX_SELECTED = 2
PUBLIC_CONTEXT_CHARACTERS = 1800
PAGE_SIZE = 30
PERSONAL_MODELS, PUBLIC_MODELS = lab.MEMORY_TABLE_PAIRS


class MemoryUnavailable(RuntimeUnavailable):
    code = 'LAB_MEMORY_UNAVAILABLE'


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
        return safe_manifest(note.model_dump(mode='json'))
    except ValueError:
        raise HTTPException(422, detail='记忆包含不能保存的敏感配置。') from None


def projection(entry, revision):
    return {'id':entry.id, 'revision':revision.revision, 'status':entry.status,
            'updated_at':entry.updated_at, 'note':revision.payload,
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


def save_revision(db, entry, payload, revision_model=lab.MemoryRevision):
    revision = revision_model(entry_id=entry.id, revision=entry.revision, payload=payload,
                              content_sha256=fingerprint(payload), created_at=entry.updated_at)
    db.add(revision)
    return revision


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
        now = time()
        row = lab.MemoryEntry(id='memory_'+uuid4().hex, owner_id=actor.id, status='active',
                              revision=1, access_epoch=1, created_at=now, updated_at=now)
        db.add(row)
        db.flush()
        audit(db, 'create_memory', row.id, actor=f'member:{actor.id}')
        return projection(row, save_revision(db, row, payload))


@router.patch('/{identifier}')
def update(identifier:str, body:EntryUpdate):
    with transaction() as db:
        actor, row = load_owned_entry(db, identifier, body.expected_revision)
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
    candidates.sort(key=lambda candidate:candidate[0], reverse=True)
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
                    or expired(revision.payload, now) or expired(current.payload, now)):
                raise MemoryUnavailable('本轮固定的记忆已过期或无法读取，请发起新任务。')
            if public and not source_current(db, revision.payload):
                raise MemoryUnavailable('本轮公共记忆关联的原文已变化，请发起新任务。')
            notes.append(note_context(revision.payload))
    if len(dumps(notes, ensure_ascii=False)) > snapshot['context_characters']:
        raise MemoryUnavailable('本轮记忆超过固定上下文预算，请发起新任务。')
    return notes

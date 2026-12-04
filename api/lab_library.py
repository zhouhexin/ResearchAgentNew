"""Legacy shared catalog and immutable member-published analysis versions."""
from contextlib import closing, contextmanager
import json
import sqlite3
from time import time
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from agent.runtime_snapshot import fingerprint
from storage import lab
from storage.lab_operations import audit

SHARED_FIELDS = {'id', 'created_at', 'paper', 'document', 'analysis', 'evidence_index',
                 'selected_evidence_ids', 'reading_selection', 'model_name', 'batch_summary',
                 'agent_version_id', 'runtime_snapshot_id'}
SHARE_PREFIX = 'lab_analysis_'


@contextmanager
def sharing_transaction(model=lab.SharedAnalysis):
    try:
        with lab.transaction() as db:
            yield db
    except SQLAlchemyError as exc:
        driver = getattr(exc, 'orig', None)
        sqlstate = getattr(driver, 'sqlstate', None) or getattr(driver, 'pgcode', None)
        table = model.__tablename__
        detail = getattr(driver, 'diag', None)
        if sqlstate == '42P01' and (getattr(detail, 'table_name', None) == table or
                                   table in (getattr(exc, 'statement', None) or '')):
            raise HTTPException(503, detail={'code':'LAB_SHARING_SCHEMA_MISSING',
                'message':'当前实验室库缺少所需共享表，请先在对应 schema 初始化实验室表。'}) from None
        raise


def database():
    return lab.state_dir() / 'library.sqlite3'


def load_shared(*, paper_id=None, analysis_id=None, paper_ids=None):
    if paper_ids is not None:
        paper_ids = tuple(paper_ids)
        if not paper_ids:
            return []
    if not lab.enabled():
        return []
    lab.actor()
    query = select(lab.SharedAnalysis).where(lab.SharedAnalysis.revoked_at.is_(None))
    if analysis_id is not None:
        query = query.where(lab.SharedAnalysis.id == analysis_id)
    if paper_id is not None:
        query = query.where(lab.SharedAnalysis.paper_id == paper_id)
    if paper_ids is not None:
        query = query.where(lab.SharedAnalysis.paper_id.in_(paper_ids))
    shares = []
    if analysis_id is None or analysis_id.startswith(SHARE_PREFIX):
        with sharing_transaction() as db:
            for row in db.scalars(query):
                if fingerprint(row.payload) != row.content_sha256:
                    raise HTTPException(409, detail='共享分析版本校验失败。')
                shares.append(row.payload)
    if analysis_id is not None and analysis_id.startswith(SHARE_PREFIX):
        return shares
    path = database()
    if not path.is_file():
        return shares
    query, params = 'SELECT payload FROM analyses', ()
    if analysis_id is not None:
        query, params = query + ' WHERE id=?', (analysis_id,)
    elif paper_id is not None:
        query, params = query + ' WHERE paper_id=?', (paper_id,)
    elif paper_ids is not None:
        placeholders = ','.join('?' for _ in paper_ids)
        query, params = query + f' WHERE paper_id IN ({placeholders})', paper_ids
    with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as db:
        return shares + [json.loads(row[0]) for row in db.execute(query + ' ORDER BY created_at DESC, id DESC', params)]


def unavailable_shared(identifiers):
    if not lab.enabled():
        return set()
    keys = {key for key in identifiers if isinstance(key, str) and key.startswith(SHARE_PREFIX)}
    if not keys:
        return set()
    lab.actor()
    with sharing_transaction() as db:
        active = db.scalars(select(lab.SharedAnalysis.id).where(
            lab.SharedAnalysis.id.in_(keys), lab.SharedAnalysis.revoked_at.is_(None)))
        return keys - set(active)


def require_shared_access(identifiers):
    if unavailable_shared(identifiers):
        raise HTTPException(404, detail={'code':'LAB_ANALYSIS_SHARE_UNAVAILABLE',
                                         'message':'依赖的实验室分析已撤回或不可访问。'})


def shared_dependencies(value):
    identifiers = list(value.get('shared_analysis_ids') or ())
    identifiers.extend((value.get('id'), value.get('base_analysis_id'), value.get('analysis_id')))
    selection = value.get('selection')
    selected = selection.get('analysis_ids') if isinstance(selection, dict) else ()
    identifiers.extend(value.get('analysis_ids') or selected or ())
    return {item for item in identifiers if isinstance(item, str) and item.startswith(SHARE_PREFIX)}


def public_analysis(value):
    public = {key:value[key] for key in SHARED_FIELDS if key in value}
    safe_metadata = {
        'reading_selection': {'scope','policy_version','budget','total_chunks','selected_chunks',
                              'selected_pages','sections','missing_sections','strategy'},
        'batch_summary': {'scope','batch_size'},
    }
    for field, allowed in safe_metadata.items():
        if isinstance(public.get(field), dict):
            public[field] = {key:item for key,item in public[field].items() if key in allowed}
        else:
            public.pop(field, None)
    return public


def sharing_preview(source):
    from copy import deepcopy
    from api.analyses import safe_source
    from api.research_execution import verify_library_analysis

    value = deepcopy(public_analysis(source))
    value['document']['source_url'] = safe_source(value['document']['source_url'])
    for entry in value['evidence_index'].values():
        entry['source_url'] = safe_source(entry['source_url'])
    verify_library_analysis(value)
    return value


def share_state(source_id, *, approved_hash=None, revoke_id=None):
    from agent.runtime_snapshot import RuntimeUnavailable
    from api.analysis_results import load_owned

    owner = lab.actor() if lab.enabled() else None
    source = load_owned(source_id) if owner else None
    if source is None:
        raise HTTPException(404, detail='可共享的本人分析不存在。')
    if shared_dependencies(source):
        raise HTTPException(422, detail='此分析依赖其他成员的共享版本。请从原文新建独立分析后再共享。')
    with sharing_transaction() as db:
        member = db.get(lab.Member, owner.id, with_for_update=approved_hash is not None or revoke_id is not None)
        if not member or not member.active:
            raise HTTPException(401, detail='成员账号已停用。')
        active = db.scalar(select(lab.SharedAnalysis).where(lab.SharedAnalysis.member_id == owner.id,
            lab.SharedAnalysis.source_id == source_id, lab.SharedAnalysis.revoked_at.is_(None)))
        if revoke_id is not None:
            if active is None or active.id != revoke_id:
                raise HTTPException(409, detail='共享版本已变化，请刷新后再撤回。')
            active.revoked_at = time()
            audit(db, 'revoke_analysis', active.id, actor=f'member:{owner.id}')
            return {'active_share_id':None}
        if active is not None:
            return {'active_share_id':active.id}
        try:
            preview = sharing_preview(source)
        except (ValueError, RuntimeUnavailable) as exc:
            raise HTTPException(422, detail='分析的身份、原文或引用未通过核验。') from exc
        digest = fingerprint(preview)
        if approved_hash is None:
            return {'active_share_id':None,'preview':preview,'preview_sha256':digest}
        if approved_hash != digest:
            raise HTTPException(409, detail='分析内容已变化，请重新预览。')
        identifier = SHARE_PREFIX + uuid4().hex
        payload = dict(preview, id=identifier, lab_share={'author':owner.username,'shared_at':time()})
        db.add(lab.SharedAnalysis(id=identifier, source_id=source_id, member_id=owner.id,
                                  paper_id=source['paper']['id'], payload=payload,
                                  content_sha256=fingerprint(payload), shared_at=payload['lab_share']['shared_at']))
        audit(db, 'share_analysis', identifier, actor=f'member:{owner.id}')
        return {'active_share_id':identifier}


def import_analyses(source, identifiers):
    from contextlib import closing
    from api.analysis_results import initialize
    source = source.resolve()
    target = database()
    if source == target or not source.is_file() or source.is_relative_to(lab.state_dir() / 'members'):
        raise ValueError('请选择专用的历史文献分析数据库。')
    with closing(sqlite3.connect(source.as_uri() + '?mode=ro', uri=True)) as db:
        rows = [(key, json.loads(raw)) for key, raw in db.execute('SELECT id, payload FROM analyses')
                if identifiers is None or key in identifiers]
    if identifiers is not None and {key for key, _ in rows} != set(identifiers):
        raise ValueError('部分分析编号不存在。')
    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with closing(sqlite3.connect(target)) as db, db:
        initialize(db)
        for key, value in rows:
            public = public_analysis(value)
            if public.get('id') != key:
                raise ValueError('历史分析编号与内容不符。')
            encoded = json.dumps(public, ensure_ascii=False, sort_keys=True)
            existing = db.execute('SELECT payload FROM analyses WHERE id=?', (key,)).fetchone()
            if existing and existing[0] != encoded:
                raise ValueError('实验室分析版本已存在且内容不同。')
            db.execute('INSERT OR IGNORE INTO analyses VALUES (?,?,?,?)',
                       (key, public['paper']['id'], public['created_at'], encoded))
    return len(rows)

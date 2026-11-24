"""本地工作台任务记录。任务状态保存在 SQLite，正文仍保存在 PostgreSQL。"""
import json
import sqlite3
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal
from uuid import uuid4

from fastapi import APIRouter, HTTPException, Query

TASK_DB_PATH = Path(__file__).resolve().parents[1] / 'outputs' / 'api_tasks.sqlite3'
router = APIRouter(prefix='/api/v1/tasks', tags=['任务'])
CURRENT_TASK = ContextVar('research_parent_task', default=None)


@contextmanager
def task_scope(task_id):
    token = CURRENT_TASK.set(get_task(task_id))
    try:
        yield
    finally:
        CURRENT_TASK.reset(token)


def now():
    return datetime.now(timezone.utc).isoformat()


@contextmanager
def connection():
    TASK_DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(TASK_DB_PATH, timeout=10)
    try:
        db.execute('CREATE TABLE IF NOT EXISTS tasks (id TEXT PRIMARY KEY, payload TEXT NOT NULL)')
        with db:
            yield db
    finally:
        db.close()


def create_task(paper_id=None, *, task_type='document_parse', stage='PDF 已上传，等待解析', deduplicate=False, dedup_key=None, dedup_finished=False, metadata=None):
    task = {
        'id': uuid4().hex, 'type': task_type, 'paper_id': paper_id,
        'status': 'queued', 'progress': 0, 'stage': stage,
        'result_id': None, 'error': None, 'created_at': now(), 'updated_at': now(),
    }
    if metadata:
        task.update(metadata)
    if dedup_key is not None:
        task['dedup_key'] = dedup_key
    with connection() as db:
        if deduplicate:
            db.execute('BEGIN IMMEDIATE')
            for row in db.execute('SELECT payload FROM tasks'):
                existing = json.loads(row[0])
                if existing.get('paper_id') == paper_id and existing['type'] == task_type and (dedup_finished or existing['status'] in {'queued', 'running'}) and (dedup_key is None or existing.get('dedup_key') == dedup_key):
                    return dict(existing, _reused=True)
        from api.provenance import decorate
        task = decorate(task)
        db.execute('INSERT INTO tasks VALUES (?, ?)', (task['id'], json.dumps(task, ensure_ascii=False)))
    return task


def update_task(task_id, **changes):
    with connection() as db:
        db.execute('BEGIN IMMEDIATE')
        row = db.execute('SELECT payload FROM tasks WHERE id = ?', (task_id,)).fetchone()
        if row is None:
            raise ValueError('任务不存在')
        task = json.loads(row[0])
        if task.get('interaction_id'):
            if changes.get('status') == 'running' and not task.get('started_at'):
                changes['started_at'] = now()
            if changes.get('status') in {'succeeded', 'failed', 'cancelled'}:
                changes['finished_at'] = now()
                changes['failure_stage'] = task.get('stage') if changes.get('status') == 'failed' else None
        task.update(changes, updated_at=now())
        db.execute('UPDATE tasks SET payload = ? WHERE id = ?', (json.dumps(task, ensure_ascii=False), task_id))
    return task


@router.get('/{task_id}/trace')
def task_trace(task_id: str):
    """只展示已记录的业务关联；历史没有采集的字段保持未知。"""
    task = get_task(task_id)
    interaction_id = task.get('interaction_id')
    if not interaction_id:
        return {'provenance_state': 'legacy_unknown', 'interaction': None, 'tasks': [task],
                'artifacts': [], 'edges': [], 'plan_revisions': []}
    from api import provenance
    from api.runtime_bindings import unavailable
    from agent.runtime_snapshot import RuntimeUnavailable
    from storage.research_provenance import InteractionRecord
    try:
        def read_interaction(session):
            record = session.get(InteractionRecord, interaction_id)
            return record.payload if record else None
        interaction = provenance.transaction(read_interaction)
        if interaction is None:
            raise RuntimeUnavailable('交互记录不存在。')
        with connection() as db:
            related = [json.loads(row[0]) for row in db.execute('SELECT payload FROM tasks')]
        related = [value for value in related if value.get('interaction_id') == interaction_id]
        revisions = sorted({value['plan_snapshot_id'] for value in related if value.get('plan_snapshot_id')})
        artifacts = []
        for value in related:
            value['cancel_supported'] = False
            start, end = value.get('started_at'), value.get('finished_at') or value.get('updated_at')
            value['elapsed_seconds'] = (datetime.fromisoformat(end) - datetime.fromisoformat(start)).total_seconds() if start and value['status'] in {'succeeded', 'failed', 'cancelled'} else None
            if value.get('result_id'):
                artifacts.append({'task_id': value['id'], 'kind': value['type'], 'id': value['result_id'], 'relation': 'output'})
            if value.get('draft_id'):
                artifacts.append({'task_id':value['id'],'kind':'review_draft','id':value['draft_id'],'relation':'output'})
            if value.get('question_suggestions'):
                artifacts.append({'task_id': value['id'], 'kind': 'question_suggestions', 'id': value['id'], 'relation': 'output'})
            artifacts.extend(dict(artifact, task_id=value['id']) for artifact in value.get('execution_artifacts', []))
            artifacts.extend({'task_id': value['id'], 'kind': 'analysis', 'id': key, 'relation': 'input'}
                             for key in value.get('analysis_ids', []))
        return {'provenance_state': 'recorded', 'interaction': interaction,
                'tasks': sorted(related, key=lambda item: item['created_at']),
                'artifacts': artifacts,
                'edges': [{'parent_task_id': value.get('parent_task_id'), 'child_task_id': value['id'],
                           'resumed_from_task_id': value.get('resumed_from_task_id')} for value in related],
                'plan_revisions': [provenance.load_plan_revision(key) for key in revisions]}
    except RuntimeUnavailable as exc:
        raise unavailable(exc) from None


def recover_interrupted_tasks():
    # 当前为单进程本地服务；重启后明确报告中断，不伪装成仍在运行。
    with connection() as db:
        db.execute('BEGIN IMMEDIATE')
        for task_id, payload in db.execute('SELECT id, payload FROM tasks').fetchall():
            task = json.loads(payload)
            if task['status'] not in {'queued', 'running'} or task.get('dialogue', {}).get('status') == 'waiting':
                continue
            dialogue = task.get('dialogue')
            message, retryable = '服务在处理期间重启，请重新发起该任务。', True
            if dialogue:
                if dialogue.get('inflight'):
                    dialogue['status'] = 'partial' if (dialogue.get('result') or {}).get('claims') else 'failed'
                    message, retryable = '处理期间服务重启，当前调用状态未知。已保存的阶段结果仍可查看。', False
                else:
                    message = '服务已重启，可以继续已保存的任务。'
            task.update(status='failed', stage='服务重启，任务已中断', updated_at=now(), error={
                'code': 'SERVICE_RESTARTED', 'message': message, 'retryable': retryable,
            })
            db.execute('UPDATE tasks SET payload = ? WHERE id = ?', (json.dumps(task, ensure_ascii=False), task_id))


@router.get('')
def list_tasks(
    status: Literal['queued', 'running', 'succeeded', 'failed', 'cancelled'] | None = None,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
):
    try:
        with connection() as db:
            tasks = [json.loads(row[0]) for row in db.execute('SELECT payload FROM tasks')]
        tasks = sorted((t for t in tasks if status is None or t['status'] == status),
                       key=lambda t: t['created_at'], reverse=True)
        start = (page - 1) * page_size
        return {'items': tasks[start:start + page_size], 'total': len(tasks), 'page': page, 'page_size': page_size}
    except (sqlite3.Error, OSError):
        raise HTTPException(503, detail='暂时无法读取任务记录。') from None


@router.get('/{task_id}')
def get_task(task_id: str):
    try:
        with connection() as db:
            row = db.execute('SELECT payload FROM tasks WHERE id = ?', (task_id,)).fetchone()
        if row is None:
            raise HTTPException(404, detail='任务不存在。')
        return json.loads(row[0])
    except (sqlite3.Error, OSError):
        raise HTTPException(503, detail='暂时无法读取任务记录。') from None

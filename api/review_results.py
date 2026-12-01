"""综述、比较矩阵及下载内容与任务完成状态原子保存。"""
import json
from uuid import uuid4

from api.analysis_results import load_result as load_analysis, with_current_state
from api.tasks import connection, now


def initialize(db):
    db.execute('''CREATE TABLE IF NOT EXISTS reviews (
        id TEXT PRIMARY KEY, created_at TEXT NOT NULL,
        payload TEXT NOT NULL, markdown TEXT NOT NULL, csv TEXT NOT NULL)''')


def link_resumed_publication(db, task_id, payload, result):
    if task_id == payload.get('source_task_id') or not payload.get('research_context'):
        return
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='plan_reports'").fetchone():
        return
    from agent.runtime_snapshot import fingerprint
    for (raw,) in db.execute('SELECT payload FROM plan_reports').fetchall():
        original = json.loads(raw)
        if original.get('review_task_id') != payload.get('source_task_id'):
            continue
        value = dict(original, id='report_publication_'+fingerprint([original['id'],result['id']])[:40],
            task_id=task_id, review_task_id=task_id, review_id=result['id'], status='succeeded',error=None,
            parent_task_id=payload['source_task_id'],
            created_at=now(), resumed_from_report_id=original['id'])
        value['input_key'] = fingerprint([original['input_key'],result['id']])
        db.execute('INSERT OR IGNORE INTO plan_reports VALUES (?,?,?,?,?)',
            (value['id'],value['plan_id'],value['execution_id'],value['input_key'],json.dumps(value,ensure_ascii=False)))
        break


def complete_review(task_id, payload, markdown, csv):
    from api.review_drafts import verify_gate
    verify_gate(payload)
    result = dict(payload, id='review_' + uuid4().hex, created_at=now())
    with connection() as db:
        initialize(db)
        db.execute('BEGIN IMMEDIATE')
        row = db.execute('SELECT payload FROM tasks WHERE id=?', (task_id,)).fetchone()
        if row is None:
            raise ValueError('任务不存在')
        task = json.loads(row[0])
        if task['status'] not in {'queued', 'running'}:
            raise ValueError('任务已结束，不能再发布综述')
        if payload.get('draft_source_id'):
            for (raw,) in db.execute('SELECT payload FROM reviews'):
                previous = json.loads(raw)
                if previous.get('draft_source_id') == payload['draft_source_id']:
                    task.update(status='succeeded', progress=100, result_id=previous['id'], error=None,
                                stage='草稿已完成发布，复用已有正式报告', updated_at=now(), finished_at=now(), failure_stage=None)
                    db.execute('UPDATE tasks SET payload=? WHERE id=?', (json.dumps(task, ensure_ascii=False),task_id))
                    link_resumed_publication(db, task_id, payload, previous)
                    return previous
        db.execute('INSERT INTO reviews VALUES (?,?,?,?,?)', (result['id'], result['created_at'], json.dumps(result, ensure_ascii=False), markdown, csv))
        task.update(status='succeeded', progress=100, stage='比较矩阵和综述已保存，引用核验通过', result_id=result['id'], error=None, updated_at=now(), finished_at=now(), failure_stage=None)
        db.execute('UPDATE tasks SET payload=? WHERE id=?', (json.dumps(task, ensure_ascii=False), task_id))
        link_resumed_publication(db, task_id, payload, result)
    return result


def load_owned(review_id):
    with connection() as db:
        initialize(db)
        row = db.execute('SELECT payload,markdown,csv FROM reviews WHERE id=?', (review_id,)).fetchone()
    return (json.loads(row[0]),row[1],row[2]) if row else None


def load_review(review_id):
    stored = load_owned(review_id)
    if stored is None:
        return None
    from api.lab_library import require_shared_access, shared_dependencies
    require_shared_access(shared_dependencies(stored[0]))
    return stored


def with_review_state(payload, session):
    snapshots = payload.get('input_snapshots') or [load_analysis(key) for key in payload['analysis_ids']]
    current = all(snapshot is not None for snapshot in snapshots)
    if current:
        verified = with_current_state(snapshots, session)
        current = all(snapshot['is_current'] and snapshot['paper']['id'] == paper_id
                      for snapshot, paper_id in zip(verified, payload['paper_ids']))
    return dict(payload, is_current=bool(current))

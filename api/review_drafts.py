"""不可变未发布草稿与强制独立审查；沿用现有产物和检查点，不覆盖失败历史。"""
from copy import deepcopy
import os

from api.lab_dispatch import submit as dispatch_task
from fastapi import APIRouter, BackgroundTasks, HTTPException
from agent.runtime_snapshot import RuntimeUnavailable, fingerprint
from api import coverage, tasks, runtime_bindings

router = APIRouter(prefix='/api/v1/reviews/drafts', tags=['未发布综述'])
POLICY = 'independent-report-review-v1'


class PublicationBlocked(ValueError):
    def __init__(self, code, message):
        self.code = code
        super().__init__(message)


def save(task_id, payload, *, error=None):
    value = deepcopy(payload)
    value.update(id='review_draft_' + task_id, kind='review_draft',
                 generation_status='failed' if error else 'validated', generation_error=error,
                 publication_budget=tasks.get_task(task_id)['publication_budget'])
    coverage.store(value)
    tasks.update_task(task_id, draft_id=value['id'])
    return value


def load(identifier):
    value = coverage.read(identifier)
    if value.get('kind') != 'review_draft' or value.get('id') != identifier:
        raise HTTPException(404, detail='未发布草稿不存在。')
    return value


def eligible(result):
    return bool(result['complete'] and result['items'] and all(
        item['status'] == 'succeeded' and item['result']['review']['verdict'] == 'supported'
        and not item['result']['diagnostics'] for item in result['items']))


def publication_records(payload):
    """Check the sealed draft and review record without restoring a historical runtime."""
    gate = payload.get('publication_gate', {})
    if gate.get('policy') != POLICY or not payload.get('draft_source_id'):
        raise PublicationBlocked('REPORT_REVIEW_REQUIRED', '综述必须完成固定版本的独立审查后才能发布。')
    source = load(payload['draft_source_id'])
    result = coverage.read(gate['result_id'])
    if (result.get('check_kind') != 'independent_review' or result.get('report_id') != source['id']
            or result.get('report_sha256') != fingerprint(source)
            or gate.get('result_sha256') != fingerprint(result) or not eligible(result)):
        raise PublicationBlocked('REPORT_REVIEW_BLOCKED', '独立审查未通过或来源不符，保留未发布草稿。')
    for key in ('paper_ids','analysis_ids','shared_analysis_ids','draft','matrix','evidence_index','synthesis_request',
                'source_task_id','runtime_bindings','topic','research_context'):
        if payload.get(key) != source.get(key):
            raise PublicationBlocked('REPORT_REVIEW_BLOCKED', '发布内容与已审查草稿不一致。')
    return source, result


def verify_gate(payload):
    """最终保存入口也核验门槛，不能直接提交一个伪造的通过标志。"""
    from api import report_checks
    _, result = publication_records(payload)
    record = coverage.read(result['request_id'])
    report, binding = report_checks.verify(record)
    from review.report_review import units
    expected = units(report)
    if len(expected) != len(result['items']) or any(
            report_checks.checked_success(item, record, unit, report, binding) != item
            for item, unit in zip(result['items'], expected)):
        raise PublicationBlocked('REPORT_REVIEW_BLOCKED', '独立审查条目与草稿不符。')


def publish(task_id, draft_id):
    from api import reviews, report_checks
    from review.synthesis import ReviewDraft, validate_review
    from storage.db_models import PaperDocumentRecord
    from sqlalchemy import select
    source = load(draft_id)
    if source['generation_status'] != 'validated':
        raise PublicationBlocked('REVIEW_VALIDATION_FAILED', '生成失败草稿只能回放和交接；不可直接发布。')
    validate_review(ReviewDraft.model_validate(source['draft']), set(source['synthesis_request']['allowed_refs']))
    reviews.verify_linked_review_context(source.get('research_context'))
    selection = reviews.ReviewSelection(paper_ids=source['paper_ids'], analysis_ids=source['analysis_ids'])
    if source.get('input_snapshots'):
        snapshots = deepcopy(source['input_snapshots'])
        engine, Session = reviews.make_db(os.environ['DATABASE_URL'])
        try:
            with Session() as session:
                for snapshot in snapshots:
                    document = session.get(PaperDocumentRecord, snapshot['document']['id'])
                    if document is None:raise RuntimeUnavailable('原文件快照的全文已缺失。')
                    snapshot['document']['source_url'] = document.source_url
                    for evidence in snapshot['evidence_index'].values():evidence['source_url'] = document.source_url
                papers = reviews.parse_analyses(snapshots)
                reviews.verify_inputs(session, snapshots, papers)
        finally:engine.dispose()
    else:
        try:
            snapshots, papers = reviews.prepare_selection(selection)
        except HTTPException as exc:
            if exc.status_code >= 500:raise
            raise reviews.ReviewInputsChanged('固定草稿的分析或原文已失效。') from None
    current = reviews.draft_payload(source['source_task_id'], snapshots, papers, source['topic'],
                                    source['synthesis_request'], source.get('research_context'))
    if any(current[key] != source[key] for key in ('matrix','evidence_index')):
        raise RuntimeUnavailable('草稿的分析或原文已变化，不替换材料后发布。')
    generation = tasks.get_task(source['source_task_id'])
    resume = generation.get('publication_check_request_id')
    jobs = BackgroundTasks()
    submitted = report_checks.start(draft_id, report_checks.StartCheck(kind='independent_review',
        resume_request_id=resume, **source['publication_budget']), jobs)
    tasks.update_task(source['source_task_id'], publication_check_request_id=submitted['request_id'])
    tasks.update_task(task_id, progress=85, stage='草稿已保存，正在进行发布前独立审查',
                      draft_id=draft_id, publication_check_task_id=submitted['task_id'])
    for job in jobs.tasks:
        job.func(*job.args, **job.kwargs)
    check_task = tasks.get_task(submitted['task_id'])
    if not check_task.get('result_id'):
        raise PublicationBlocked('REPORT_REVIEW_INCOMPLETE', '独立审查未完成，草稿和检查点已保留。')
    result = coverage.read(check_task['result_id'])
    tasks.update_task(task_id, publication_check_id=result['id'])
    if not eligible(result):
        raise PublicationBlocked('REPORT_REVIEW_BLOCKED' if result['complete'] else 'REPORT_REVIEW_INCOMPLETE',
            '独立审查有待复核或未完成项，草稿未发布；请查看理由和原文。')
    payload = {k:v for k,v in source.items() if k not in
        {'id','kind','generation_status','generation_error','publication_budget'}}
    payload.update(draft_source_id=draft_id, publication_task_id=task_id,
        publication_gate={'policy':POLICY, 'result_id':result['id'], 'result_sha256':fingerprint(result),
                          'human_review_completed':False})
    engine, Session = reviews.make_db(os.environ['DATABASE_URL'])
    try:
        with Session.begin() as session:
            session.scalars(select(PaperDocumentRecord).where(
                PaperDocumentRecord.id.in_([p.document_id for p in papers])).order_by(PaperDocumentRecord.id).with_for_update()).all()
            reviews.verify_inputs(session, snapshots, papers)
            reviews.verify_linked_review_context(source.get('research_context'))
            return reviews.complete_review(task_id, payload, reviews.render_saved_review(payload), reviews.render_matrix_csv(papers))
    finally:
        engine.dispose()


@router.get('/{draft_id}')
def get_draft(draft_id: str):
    value = load(draft_id)
    return {**value, 'generation_task':tasks.get_task(value['source_task_id'])}


@runtime_bindings.task_worker
def resume_worker(task_id, draft_id):
    try:
        tasks.update_task(task_id, status='running', error=None, stage='继续草稿发布前检查')
        publish(task_id, draft_id)
    except Exception as exc:
        from api.report_checks import error_record
        tasks.update_task(task_id, status='failed', stage='草稿仍未发布', error=error_record(exc))


@router.post('/{draft_id}/publish', status_code=202)
def resume_publication(draft_id: str, background_tasks: BackgroundTasks):
    source = load(draft_id)
    if tasks.get_task(source['source_task_id'])['status'] in {'queued','running'}:
        raise HTTPException(409, detail='原综述任务仍在执行，请等待检查结束。')
    if source['generation_status'] != 'validated':
        raise HTTPException(422, detail='生成失败草稿须先回放或交接，不能直接发布。')
    # 沿用原审查预算、版本和成功缓存，不重新生成综述。
    with tasks.task_scope(source['source_task_id']):
        task = tasks.create_task(task_type='review_publication', deduplicate=True, dedup_key=draft_id,
            stage='等待继续发布前审查', metadata={'draft_id':draft_id,
                **runtime_bindings.metadata(source['runtime_bindings'], 'review')})
    if not task.get('_reused'):
        dispatch_task(background_tasks, resume_worker, task['id'], draft_id)
    return {'task_id':task['id'], 'draft_id':draft_id}

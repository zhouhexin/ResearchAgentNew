"""Prepare manual search terms using the configured model and the existing task queue."""

from datetime import date
import logging
import sqlite3
from typing import Literal

from fastapi import APIRouter, BackgroundTasks, HTTPException
from openai import APIConnectionError, APIStatusError, APITimeoutError
from pydantic import BaseModel, ConfigDict, Field

from agent import search_query
from agent.codex_model import CodexExecutionError
from agent.llm_runtime import analysis_llm
from agent.runtime_snapshot import RuntimeUnavailable, capture_runtime, fingerprint
from api import runtime_bindings, tasks
from api.analyses import model_settings
from api.lab_dispatch import submit as dispatch_task

router = APIRouter(prefix='/api/v1/search-query', tags=['文献检索词'])
logger = logging.getLogger(__name__)
TYPE = 'search_query'


class SearchQueryRequest(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)
    description: str = Field(min_length=1, max_length=300)
    source: Literal['arxiv', 'venues']


def worker(task_id, snapshot, method):
    try:
        task = tasks.update_task(task_id, status='running', stage='正在提取英文检索词', progress=30)
        request = task['search_query_request']
        bundle = task.get('runtime_bindings')
        binding = runtime_bindings.restore(bundle, search_query.OPERATION) if bundle else None
        model = binding.llm() if binding else analysis_llm(runtime_snapshot=snapshot)
        with model as llm:
            result = search_query.prepare_query(llm, request['description'], request['source'], request['current_year'],
                                                method=binding.settings['method'] if binding else method)
        tasks.update_task(task_id, status='succeeded', stage='已生成可编辑的检索词', progress=100,
                          search_query_result=result)
    except Exception as exc:
        if isinstance(exc, (RuntimeUnavailable, CodexExecutionError)):
            code, message = exc.code, str(exc)
        elif isinstance(exc, APITimeoutError):
            code, message = 'MODEL_TIMEOUT', '生成检索词超时，请重试或手动输入英文检索词。'
        elif isinstance(exc, APIConnectionError):
            code, message = 'MODEL_CONNECTION_ERROR', '无法连接模型服务，可手动输入英文检索词。'
        elif isinstance(exc, APIStatusError):
            code, message = 'MODEL_HTTP_ERROR', f'模型服务返回 HTTP {exc.status_code}，可手动输入英文检索词。'
        elif isinstance(exc, search_query.SearchQueryError):
            code, message = 'SEARCH_QUERY_INVALID', str(exc)
        else:
            code, message = 'SEARCH_QUERY_FAILED', '未能生成检索词，请重试或手动输入英文检索词。'
        logger.warning('检索词生成失败 task=%s code=%s error_type=%s', task_id, code, type(exc).__name__)
        tasks.update_task(task_id, status='failed', stage='检索词生成失败', error={'code': code, 'message': message})


@router.post('', status_code=202)
def start(body: SearchQueryRequest, background_tasks: BackgroundTasks):
    try:
        today = date.today()
        search_query.years_from_description(body.description, today.year)
        snapshot, method = None, None
        if runtime_bindings.enabled():
            bundle = runtime_bindings.capture_bundle((search_query.OPERATION,))
            metadata = runtime_bindings.metadata(bundle, search_query.OPERATION)
        else:
            settings = model_settings()
            method = settings['method']
            snapshot = capture_runtime(read_timeout=min(settings['timeout'], search_query.MAX_SECONDS), retries=0,
                                       max_output_tokens=search_query.OUTPUT_TOKENS)
            metadata = {'model_name': snapshot.model, 'http_backend': snapshot.backend,
                        'runtime_snapshot_id': snapshot.id, 'read_timeout': snapshot.read_timeout}
        request = {**body.model_dump(), 'current_year': today.year}
        task = tasks.create_task(task_type=TYPE, stage='等待提取英文检索词', deduplicate=True, dedup_succeeded=True,
                                 dedup_key=fingerprint([request, metadata, method, search_query.PROMPT]), metadata={
                                     **metadata, 'search_query_request': request, 'research_goal': body.description,
                                     'research_scope': {'source': body.source},
                                 })
        if not task.get('_reused'):
            dispatch_task(background_tasks, worker, task['id'], snapshot, method)
        return {'task_id': task['id']}
    except RuntimeUnavailable as exc:
        raise runtime_bindings.unavailable(exc) from None
    except ValueError as exc:
        raise HTTPException(422, detail=str(exc)) from None
    except (sqlite3.Error, OSError):
        raise HTTPException(503, detail='暂时无法创建检索词任务。') from None

from pathlib import Path
from contextlib import asynccontextmanager

from dotenv import load_dotenv
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

import os

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from storage.database import make_db

ROOT = Path(__file__).resolve().parents[1]
load_dotenv(ROOT / ".env")

from storage import lab
from api import lab_auth, lab_memory, lab_evaluation, lab_sops, model_configuration

from api.papers import router as papers_router
from api.documents import router as documents_router
from api.uploads import router as uploads_router
from api.fulltext import router as fulltext_router
from api.analyses import router as analyses_router
from api.reviews import router as reviews_router
from api.tasks import router as tasks_router, recover_interrupted_tasks
from api.model_checks import router as model_checks_router
from api.research_plans import router as research_plans_router
from api.research_search import router as research_search_router
from api.search_queries import router as search_query_router
from api.research_execution import router as research_execution_router
from api.plan_reports import router as plan_reports_router
from api.venues import router as venues_router
from api.abstract_translations import router as abstract_translations_router
from api.claim_reviews import router as claim_reviews_router
from api.coverage import router as coverage_router
from api.rereads import router as rereads_router
from api.supplement_search import router as supplement_search_router
from api.supplement_readings import router as supplement_readings_router
from api.execution_review_links import router as execution_review_links_router
from api.execution_acceptance import router as execution_acceptance_router
from api.evaluation_workspace import router as evaluation_workspace_router
from api.report_checks import router as report_checks_router
from api.review_drafts import router as review_drafts_router
from api.dialogue_runs import router as dialogue_router
from api.analyses import model_settings
from agent.llm_runtime import (
    OLLAMA_THINKING, WEB_MODEL_CONFIG, model_env, model_http_backend, model_name, model_request_options, web_credential_id,
)


@asynccontextmanager
async def lifespan(app):
    if lab.enabled():
        from sqlalchemy.engine import make_url
        lab.origin()
        if make_url(os.environ['DATABASE_URL']).get_backend_name() != 'postgresql':
            raise ValueError('实验室模式需要 PostgreSQL。')
        lab.verify_restore_configuration()
    else:
        recover_interrupted_tasks()
    yield

app = FastAPI(
    title="ResearchPilot API",
    version="0.1.0",
    lifespan=lifespan,
)

@app.middleware("http")
async def model_preference(request, call_next):
    header = request.headers.get('x-rp-ollama-thinking')
    if header not in {None, 'true', 'false'}:
        return JSONResponse({'detail': 'Ollama 思考模式须为 true 或 false。'}, status_code=422)
    path = request.url.path.rstrip('/')
    diagnostic = path in {'/api/v1/system/health', '/api/v1/system/model-check'}
    runs_model = request.method == 'POST' and any(
        path == prefix or path.startswith(prefix + '/') for prefix in
        ('/api/v1/agent', '/api/v1/analyses', '/api/v1/reviews', '/api/v1/translations/abstract', '/api/v1/search-query'))
    config = None
    if diagnostic or runs_model:
        try:
            config = await run_in_threadpool(model_configuration.current_overrides)
        except (OSError, ValueError):
            return JSONResponse({'detail': {'code': 'MODEL_CONFIG_UNAVAILABLE',
                'message': '无法使用已保存的模型配置，请在设置页修正或恢复环境默认值。'}}, status_code=503)
    thinking_token = OLLAMA_THINKING.set(None if header is None else header == 'true')
    config_token = WEB_MODEL_CONFIG.set(config)
    try:
        response = await call_next(request)
    finally:
        WEB_MODEL_CONFIG.reset(config_token)
        OLLAMA_THINKING.reset(thinking_token)
    if diagnostic:
        response.headers.add_vary_header('X-RP-Ollama-Thinking')
        response.headers['Cache-Control'] = 'private, no-store'
    return response


app.middleware("http")(lab_auth.boundary)
app.include_router(lab_auth.router)
app.include_router(model_configuration.router)
app.include_router(lab_memory.router)
app.include_router(lab_evaluation.router)
app.include_router(lab_sops.router)
app.include_router(papers_router)
app.include_router(documents_router)
app.include_router(uploads_router)
app.include_router(fulltext_router)
app.include_router(tasks_router)
app.include_router(model_checks_router)
app.include_router(research_plans_router)
app.include_router(research_search_router)
app.include_router(search_query_router)
app.include_router(research_execution_router)
app.include_router(plan_reports_router)
app.include_router(venues_router)
app.include_router(abstract_translations_router)
app.include_router(analyses_router)
app.include_router(claim_reviews_router)
app.include_router(reviews_router)
app.include_router(coverage_router)
app.include_router(rereads_router)
app.include_router(supplement_search_router)
app.include_router(supplement_readings_router)
app.include_router(execution_review_links_router)
app.include_router(execution_acceptance_router)
app.include_router(evaluation_workspace_router)
app.include_router(report_checks_router)
app.include_router(review_drafts_router)
app.include_router(dialogue_router)

@app.get("/api/v1/ping")
def ping():
    return {
        "message": "ResearchPilot API 已启动",
    }


@app.get("/api/v1/system/health")
def system_health():
    database_ok = False
    engine = None

    database_url = os.getenv("DATABASE_URL")

    if database_url:
        try:
            engine, _ = make_db(database_url)

            with engine.connect() as connection:
                connection.execute(text("SELECT 1"))

            database_ok = True

        except (SQLAlchemyError, ValueError, ImportError):
            database_ok = False

        finally:
            if engine is not None:
                engine.dispose()

    model_error = None
    backend = None
    thinking = None
    thinking_default = None
    try:
        model_settings()
        backend = model_http_backend()
        if backend == 'ollama':
            thinking = model_request_options()['extra_body']['enable_thinking']
            thinking_default = model_env('LLM_ENABLE_THINKING').strip().lower() == 'true'
    except ValueError as exc:
        model_error = str(exc)
    return {
        "api": True,
        "database": database_ok,
        "model_configured": model_error is None,
        "model_name": model_name() if model_error is None else None,
        "model_http_backend": backend,
        "ollama_thinking": thinking,
        "ollama_thinking_default": thinking_default,
        "web_model_credential": bool(web_credential_id()),
        "model_configuration_error": model_error,
    }

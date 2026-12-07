from contextlib import contextmanager
import json

from fastapi.testclient import TestClient
from langchain_core.tools import tool
from openai import APITimeoutError, DefaultHttpxClient
import pytest

from agent.llm_runtime import analysis_llm, validate_model_configuration
from agent.model_check import check_structured_analysis
from agent.ollama_model import HTTP
from agent.paper_analyzer import StructuredAnalysisError
from agent.runtime_snapshot import RuntimeSnapshot, capture_runtime
from agent.workflow import build_research_agent


@pytest.fixture
def ollama(monkeypatch, tmp_path):
    settings = {'LLM_PROVIDER': 'ollama', 'LLM_MODEL': 'qwen3.8:27b-q4_K_M',
                'LLM_BASE_URL': 'http://ollama.example:11434/api/chat', 'LLM_API_KEY': 'ignore-existing-key',
                'LLM_ENABLE_THINKING': 'false', 'LLM_MAX_OUTPUT_TOKENS': '512',
                'OLLAMA_NUM_CTX': '8192', 'OLLAMA_TEMPERATURE': '0.7'}
    for key, value in settings.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr('agent.runtime_snapshot.IDENTITY_KEY', tmp_path / 'identity.key')
    requests, replies = [], []

    def handle(request):
        requests.append(request)
        reply = replies.pop(0)
        if reply is None:
            raise HTTP.ReadTimeout('test timeout', request=request)
        return HTTP.Response(200, json=reply)

    def client(**kwargs):
        return DefaultHttpxClient(transport=HTTP.MockTransport(handle), **kwargs)

    monkeypatch.setattr('agent.llm_runtime.DefaultHttpxClient', client)
    return requests, replies


@pytest.fixture
def web_app(monkeypatch):
    with monkeypatch.context() as isolated:
        isolated.setattr('dotenv.load_dotenv', lambda *args, **kwargs: False)
        from api.main import app
    return app


def reply(content, *, reason='stop', calls=None):
    message = {'role': 'assistant', 'content': content}
    if calls is not None:
        message['tool_calls'] = calls
    return {'message': message, 'done': True, 'done_reason': reason, 'prompt_eval_count': 11, 'eval_count': 4}


def test_native_chat_uses_configured_payload_without_legacy_credentials(ollama):
    requests, replies = ollama
    replies.append(reply('你好！'))
    validate_model_configuration()
    with analysis_llm(read_timeout=30, retries=0, trust_env=False) as model:
        response = model.invoke('你好，请介绍一下自己')
    request, = requests
    assert str(request.url) == 'http://ollama.example:11434/api/chat'
    assert request.method == 'POST'
    assert 'authorization' not in request.headers
    assert json.loads(request.content) == {
        'model': 'qwen3.8:27b-q4_K_M', 'messages': [{'role': 'user', 'content': '你好，请介绍一下自己'}],
        'stream': False, 'think': False, 'options': {'num_ctx': 8192, 'temperature': 0.7, 'num_predict': 512},
    }
    assert response.content == '你好！'
    assert response.response_metadata['token_usage'] == {'input_tokens': 11, 'output_tokens': 4, 'total_tokens': 15}


def test_structured_check_validates_quotes_and_freezes_native_options(ollama, monkeypatch):
    requests, replies = ollama
    content = json.dumps({
        'research_questions': [], 'contributions': [], 'experiments': [], 'limitations': [],
        'methodologies': [{'statement': '每个问题检索两个片段。',
                           'evidence': [{'evidence_id': 'E1', 'quote': 'Our method retrieves two passages for each question'}]}],
    })
    replies.extend([reply(content), reply(content, reason='length')])
    saved = capture_runtime(read_timeout=14, max_output_tokens=6000, trust_env=False).model_dump_json()
    monkeypatch.setenv('LLM_PROVIDER', 'codex')
    monkeypatch.setenv('LLM_BASE_URL', 'https://other.example')
    monkeypatch.setenv('OLLAMA_NUM_CTX', '4096')
    monkeypatch.setenv('OLLAMA_TEMPERATURE', '0')
    monkeypatch.setenv('LLM_MAX_OUTPUT_TOKENS', '9999')
    snapshot = RuntimeSnapshot.model_validate_json(saved)
    with analysis_llm(runtime_snapshot=snapshot) as model:
        assert check_structured_analysis(model, 'function_calling') == {'findings': 1, 'quotes': 1}
        with pytest.raises(StructuredAnalysisError) as truncated:
            check_structured_analysis(model, 'json_schema')
    assert truncated.value.diagnostics['finish_reason'] == 'length'
    for request in requests:
        body = json.loads(request.content)
        assert str(request.url) == 'http://ollama.example:11434/api/chat'
        assert request.extensions['timeout']['read'] == 14
        assert body['model'] == 'qwen3.8:27b-q4_K_M'
        assert body['options'] == {'num_ctx': 8192, 'temperature': 0.7, 'num_predict': 512}
        assert 'methodologies' in body['format']['properties']


def test_native_tool_messages_and_timeout_mapping(ollama):
    requests, replies = ollama

    @tool
    def read_evidence(evidence_id: str) -> str:
        """Read an evidence excerpt."""
        return f'{evidence_id} 原文'

    replies.extend([reply('', calls=[{'function': {'name': 'read_evidence', 'arguments': {'evidence_id': 'E1'}}}]),
                    reply('原文 [E1]'), None])
    with analysis_llm(read_timeout=30, retries=0, trust_env=False) as model:
        graph = build_research_agent(model, [read_evidence])
        result = graph.invoke({'messages': [('human', '请读取 E1')]})
        assert result['messages'][-1].content == '原文 [E1]'
        with pytest.raises(APITimeoutError):
            model.invoke('请只回复 OK。')
    first_body, second_body, _ = [json.loads(request.content) for request in requests]
    assert first_body['tools'][0]['function']['name'] == 'read_evidence'
    assert second_body['messages'][-2]['tool_calls'] == [
        {'type': 'function', 'function': {'index': 0, 'name': 'read_evidence', 'arguments': {'evidence_id': 'E1'}}},
    ]
    assert second_body['messages'][-1] == {'role': 'tool', 'content': 'E1 原文', 'tool_name': 'read_evidence'}


@pytest.mark.parametrize('lab_mode', [False, True])
def test_web_preference_is_applied_to_model_check_without_changing_server_default(ollama, web_app, monkeypatch, tmp_path, lab_mode):
    from api import lab_auth, lab_dispatch, tasks
    from storage import lab
    from storage.database import Base, make_db

    requests, replies = ollama
    replies.extend([reply('OK'), reply('OK')])
    monkeypatch.setattr(tasks, 'TASK_DB_PATH', tmp_path / 'tasks.sqlite3')
    monkeypatch.setenv('DATABASE_URL', 'sqlite://')
    headers, cookies = {}, {}
    if lab_mode:
        engine, Session = make_db(f'sqlite:///{tmp_path / "lab.sqlite3"}')
        Base.metadata.create_all(engine, tables=lab.TABLES)

        @contextmanager
        def transaction():
            with Session.begin() as db:
                yield db

        monkeypatch.setenv('RESEARCHPILOT_LAB_MODE', 'true')
        monkeypatch.setenv('RESEARCHPILOT_LAB_ORIGIN', 'http://localhost')
        monkeypatch.setenv('RESEARCHPILOT_LAB_STATE_DIR', str(tmp_path / 'lab'))
        monkeypatch.setattr(lab, 'transaction', transaction)
        actor = lab.Actor('member-a', 'alpha', 'member')
        with transaction() as db:
            db.add(lab.Member(id=actor.id, username=actor.username, role=actor.role, password='unused', active=True))
        token = 'controlled-session'
        monkeypatch.setattr(lab_auth, 'active_session', lambda value: actor if value == token else None)
        cookies = {lab_auth.COOKIE: token}
        headers = {'Origin': 'http://localhost', 'X-Lab-CSRF': lab_auth.csrf(token)}

    client = TestClient(web_app, base_url='http://localhost', headers=headers, cookies=cookies)
    thinking = {'X-RP-Ollama-Thinking': 'true'}
    system = '/api/v1/system'
    try:
        assert client.get(f'{system}/health').json()['ollama_thinking'] is False
        switched = client.get(f'{system}/health', headers=thinking)
        assert switched.json()['ollama_thinking'] is True
        assert 'X-RP-Ollama-Thinking' in switched.headers['vary']
        assert client.get(f'{system}/health', headers={'X-RP-Ollama-Thinking': 'yes'}).status_code == 422
        enabled = client.post(f'{system}/model-check', json={'mode': 'chat'}, headers=thinking)
        default = client.post(f'{system}/model-check', json={'mode': 'chat'})
        assert enabled.status_code == default.status_code == 202
        assert enabled.json()['task_id'] != default.json()['task_id']
        if lab_mode:
            assert requests == []
            assert lab_dispatch.run_once()
            assert lab_dispatch.run_once()
        assert [json.loads(request.content)['think'] for request in requests] == [True, False]
        for preference, created, expected in ((thinking, enabled, True), ({}, default, False)):
            result = client.get(f'{system}/model-check', params={'mode': 'chat'}, headers=preference).json()
            assert result['status'] == 'succeeded' and result['id'] == created.json()['task_id']
            assert result['ollama_thinking'] is expected
    finally:
        client.close()
        if lab_mode:
            engine.dispose()

from contextlib import contextmanager
import json

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import select

from agent import web_model_credentials
from api import lab_auth, lab_dispatch, model_configuration, tasks
from storage import lab
from storage.database import Base, make_db
from test.test_ollama_model import ollama, reply, web_app


CONFIG = '/api/v1/system/model-config'
CHECK = '/api/v1/system/model-check'
ORIGIN = 'http://localhost'


def save(client, current, *, api_key=None, **changes):
    return client.put(CONFIG, json={'settings': {**current['settings'], **changes},
                                   'expected_revision': current['revision'], 'api_key': api_key})


def compatible_reply():
    return {'id': 'test', 'object': 'chat.completion', 'created': 0, 'model': 'closed-model',
            'choices': [{'index': 0, 'message': {'role': 'assistant', 'content': 'OK'}, 'finish_reason': 'stop'}]}


def test_web_save_affects_new_requests_and_can_reset_to_environment(ollama, web_app, monkeypatch, tmp_path):
    requests, replies = ollama
    replies.extend([reply('OK'), reply('OK')])
    monkeypatch.setattr(model_configuration, 'CONFIG_PATH', tmp_path / 'model_config.json')
    monkeypatch.setattr(tasks, 'TASK_DB_PATH', tmp_path / 'tasks.sqlite3')
    with TestClient(web_app, base_url=ORIGIN, headers={'Origin': ORIGIN}, client=('127.0.0.1', 50000)) as client:
        initial = client.get(CONFIG).json()
        assert initial['source'] == 'env'
        assert initial['settings']['model'] == 'qwen3.8:27b-q4_K_M'
        assert 'ignore-existing-key' not in json.dumps(initial)
        assert save(client, initial, endpoint='http://169.254.169.254/api/chat').status_code == 422
        assert save(client, initial, endpoint='http://user:pass@127.0.0.1:11434/api/chat').status_code == 422
        assert save(client, initial, provider='openai', endpoint='https://untrusted.example/v1').status_code == 422
        accepted = save(client, initial, model='web-model', endpoint='http://127.0.0.1:11434/api/chat',
                        num_ctx=4096, temperature=0.15, output_tokens=256, thinking=True)
        assert accepted.status_code == 200, accepted.text
        saved = accepted.json()
        assert saved['source'] == 'web' and saved['revision']
        assert 'ignore-existing-key' not in model_configuration.CONFIG_PATH.read_text()
        assert model_configuration.CONFIG_PATH.stat().st_mode & 0o777 == 0o600
        assert save(client, initial, model='stale').status_code == 409
        health = client.get('/api/v1/system/health').json()
        assert health['model_name'] == 'web-model' and health['ollama_thinking'] is True
        preference = client.get('/api/v1/system/health', headers={'X-RP-Ollama-Thinking': 'false'}).json()
        assert preference['ollama_thinking'] is False and preference['ollama_thinking_default'] is True
        assert client.post(CHECK, json={'mode': 'chat'}, headers={'X-RP-Ollama-Thinking': 'false'}).status_code == 202
        result = json.loads(requests[0].content)
        assert str(requests[0].url) == 'http://127.0.0.1:11434/api/chat'
        assert result['model'] == 'web-model' and result['think'] is False
        assert result['options'] == {'num_ctx': 4096, 'temperature': 0.15, 'num_predict': 256}
        restored = client.put(CONFIG, json={'settings': None, 'expected_revision': saved['revision']})
        assert restored.status_code == 200 and restored.json() == initial
        assert client.post(CHECK, json={'mode': 'chat'}).status_code == 202
        assert json.loads(requests[1].content)['model'] == initial['settings']['model']
        unauthorized = client.put(CONFIG, json={'settings': initial['settings'], 'expected_revision': None},
                                  headers={'Origin': 'http://untrusted.example'})
        assert unauthorized.status_code == 403


@pytest.mark.parametrize('managed_api', [False, True])
def test_lab_only_admin_saves_and_queued_request_keeps_its_configuration(ollama, web_app, monkeypatch, tmp_path, managed_api):
    requests, replies = ollama
    replies.extend([compatible_reply() if managed_api else reply('OK') for _ in range(2)])
    monkeypatch.setattr(web_model_credentials, 'public_address', lambda host, port: '8.8.8.8')
    engine, Session = make_db(f'sqlite:///{tmp_path / "lab.sqlite3"}')
    Base.metadata.create_all(engine, tables=lab.TABLES)

    @contextmanager
    def transaction():
        with Session.begin() as db:
            yield db

    monkeypatch.setenv('RESEARCHPILOT_LAB_MODE', 'true')
    monkeypatch.setenv('RESEARCHPILOT_LAB_ORIGIN', ORIGIN)
    monkeypatch.setenv('RESEARCHPILOT_LAB_STATE_DIR', str(tmp_path / 'state'))
    monkeypatch.setattr(lab, 'transaction', transaction)
    actors = {role: lab.Actor(role, role, role) for role in ('member', 'admin')}
    with transaction() as db:
        for actor in actors.values():
            db.add(lab.Member(id=actor.id, username=actor.username, role=actor.role, password='unused', active=True))
    monkeypatch.setattr(lab_auth, 'active_session', actors.get)
    admin = TestClient(web_app, base_url=ORIGIN, cookies={lab_auth.COOKIE: 'admin'},
                       headers={'Origin': ORIGIN, 'X-Lab-CSRF': lab_auth.csrf('admin')})
    member = TestClient(web_app, base_url=ORIGIN, cookies={lab_auth.COOKIE: 'member'},
                        headers={'Origin': ORIGIN, 'X-Lab-CSRF': lab_auth.csrf('member')})
    try:
        initial = admin.get(CONFIG).json()
        assert member.get(CONFIG).status_code == 403
        assert save(member, initial, model='unauthorized').status_code == 403
        endpoint = 'https://closed.example:8443/v1' if managed_api else 'http://8.8.8.8:34176/api/chat'
        first_connection = {'provider': 'openai', 'endpoint': endpoint, 'api_key': 'test-web-key-first'} if managed_api else {}
        first = save(admin, initial, model='first-model', output_tokens=384, thinking=None if managed_api else True,
                     **first_connection)
        assert first.status_code == 200, first.text
        queued = member.post(CHECK, json={'mode': 'chat'})
        assert queued.status_code == 202, queued.text
        second = save(admin, first.json(), model='first-model' if managed_api else 'second-model', endpoint=endpoint,
                      output_tokens=384 if managed_api else 192, thinking=None if managed_api else False,
                      api_key='test-web-key-second' if managed_api else None)
        assert second.status_code == 200, second.text
        assert member.post(CHECK, json={'mode': 'chat'}).status_code == 202
        assert requests == []
        assert lab_dispatch.run_once() and lab_dispatch.run_once()
        actual = [json.loads(request.content) for request in requests]
        if managed_api:
            assert [r.headers['authorization'] for r in requests] == ['Bearer test-web-key-first', 'Bearer test-web-key-second']
            assert [str(r.url) for r in requests] == ['https://8.8.8.8:8443/v1/chat/completions'] * 2
            assert all(r.headers['Host'] == 'closed.example:8443' and r.extensions['sni_hostname'] == 'closed.example'
                       for r in requests)
            assert all(body['model'] == 'first-model' and body['max_completion_tokens'] == 384 for body in actual)
            with transaction() as db:
                snapshots = [item.payload['utility_runtime'] for item in db.scalars(select(lab.Dispatch))]
            assert all(snapshot['credential_ref'] == 'web:model-api-key' for snapshot in snapshots)
            assert 'test-web-key' not in json.dumps(snapshots)
        else:
            assert [str(request.url) for request in requests] == [initial['settings']['endpoint'], endpoint]
            assert [(body['model'], body['think'], body['options']['num_predict']) for body in actual] == [
                ('first-model', True, 384), ('second-model', False, 192),
            ]
        with transaction() as db:
            events = db.scalars(select(lab.AuditEvent).where(lab.AuditEvent.action == 'set_model_config')).all()
            assert [event.actor for event in events] == ['member:admin', 'member:admin']
    finally:
        member.close()
        admin.close()
        engine.dispose()


def test_web_api_key_is_write_only_and_bound_to_address(ollama, web_app, monkeypatch, tmp_path):
    from storage.lab_backup import copy_state

    state = tmp_path / 'state'
    monkeypatch.setattr(model_configuration, 'CONFIG_PATH', state / 'model_config.json')
    monkeypatch.setattr(web_model_credentials, 'CREDENTIAL_DIR', state / web_model_credentials.DIRECTORY)
    monkeypatch.setattr(tasks, 'TASK_DB_PATH', tmp_path / 'tasks.sqlite3')
    client = TestClient(web_app, base_url=ORIGIN, headers={'Origin': ORIGIN}, client=('127.0.0.1', 50000))
    try:
        initial = client.get(CONFIG).json()
        key = 'private-test-web-key'
        assert save(client, initial, provider='openai', endpoint='http://closed.example/v1', api_key=key).status_code == 422
        store = save(client, initial, provider='openai', endpoint='https://closed.example:8443/v1', api_key=key)
        assert store.status_code == 200 and key not in store.text
        assert store.json()['web_api_key_configured'] and key not in client.get(CONFIG).text
        assert save(client, store.json(), endpoint='https://other.example/v1').status_code == 422
        assert save(client, store.json(), model='another-model').status_code == 200
        malformed = client.put(CONFIG, json={'settings': {'model': key}, 'api_key': key, 'expected_revision': None})
        assert malformed.status_code == 422 and key not in malformed.text
        assert key not in model_configuration.CONFIG_PATH.read_text()
        secret, = web_model_credentials.CREDENTIAL_DIR.iterdir()
        assert secret.stat().st_mode & 0o777 == 0o600 and secret.read_text() == key
        copy_state(state, tmp_path / 'copied')
        assert (tmp_path / 'copied' / 'model_config.json').is_file()
        assert not (tmp_path / 'copied' / web_model_credentials.DIRECTORY).exists()
    finally:
        client.close()


def test_web_endpoint_rejects_nonpublic_dns_answers(monkeypatch):
    monkeypatch.setattr(web_model_credentials.socket, 'getaddrinfo', lambda *args, **kwargs: [
        (None, None, None, None, ('8.8.8.8', 443)), (None, None, None, None, ('127.0.0.1', 443)),
    ])
    with pytest.raises(ValueError, match='公网'):
        web_model_credentials.public_address('closed.example', 443)

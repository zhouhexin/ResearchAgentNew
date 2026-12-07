"""工作台的共享模型参数和仅写入的 API 凭据配置。"""
from contextlib import contextmanager
import fcntl
from ipaddress import IPv4Address
import os
from pathlib import Path
import re
import tempfile
from typing import Literal
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field, SecretStr

from agent.llm_runtime import WEB_MODEL_CONFIG
from agent.ollama_model import validate_ollama_endpoint
from agent.runtime_snapshot import fingerprint, safe_manifest
from agent.web_model_credentials import resolve_credential, save_credential, validate_public_endpoint
from storage import lab, lab_operations


router = APIRouter(prefix='/api/v1/system/model-config', tags=['模型配置'])
CONFIG_PATH = Path(__file__).resolve().parents[1] / 'outputs' / 'model_config.json'
OPENAI_DEFAULT = 'https://api.openai.com/v1'
OLLAMA_DEFAULT = 'http://127.0.0.1:11434/api/chat'
LOOPBACK = {'localhost', '127.0.0.1', '::1'}


class ModelConfig(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)
    provider: Literal['ollama', 'openai', 'codex']
    model: str = Field(max_length=200, pattern=r'^(?:[A-Za-z0-9][A-Za-z0-9._:/@+\-]*)?$')
    endpoint: str = Field(max_length=2048)
    read_timeout: float = Field(gt=0, allow_inf_nan=False)
    retries: int = Field(ge=0, strict=True)
    method: Literal['json_schema', 'function_calling']
    thinking: bool | None = Field(default=None, strict=True)
    output_tokens: int | None = Field(default=None, gt=0, strict=True)
    http_backend: Literal['sdk', 'requests'] = 'sdk'
    num_ctx: int = Field(default=8192, gt=0, strict=True)
    temperature: float = Field(default=0.7, ge=0, allow_inf_nan=False)

    def overrides(self):
        thinking = '' if self.thinking is None else str(self.thinking).lower()
        return {'LLM_PROVIDER': self.provider, 'LLM_MODEL': self.model, 'CODEX_MODEL': self.model,
                'LLM_BASE_URL': self.endpoint, 'LLM_READ_TIMEOUT': str(self.read_timeout),
                'LLM_MAX_RETRIES': str(self.retries), 'STRUCTURED_OUTPUT_METHOD': self.method,
                'LLM_ENABLE_THINKING': thinking, 'LLM_MAX_OUTPUT_TOKENS': str(self.output_tokens or ''),
                'LLM_HTTP_BACKEND': self.http_backend, 'OLLAMA_NUM_CTX': str(self.num_ctx),
                'OLLAMA_TEMPERATURE': str(self.temperature)}


class StoredModelConfig(ModelConfig):
    credential_id: str | None = Field(default=None, pattern=r'^[0-9a-f]{64}$')

    def overrides(self):
        config = super().overrides()
        if self.credential_id:
            config['web_credential_id'] = self.credential_id
        return config


def path():
    return lab.state_dir() / CONFIG_PATH.name if lab.enabled() else CONFIG_PATH


def saved_config():
    try:
        return StoredModelConfig.model_validate_json(path().read_text(encoding='utf-8'))
    except FileNotFoundError:
        return None


def http_address(value):
    target = urlsplit(value)
    if (target.scheme not in {'http', 'https'} or not target.hostname or target.username is not None
            or target.password is not None or any(c in value for c in '?#\\') or any(c.isspace() for c in value)):
        raise ValueError('模型地址须为完整的 HTTP(S) URL，且不得包含凭据、查询参数或片段。')
    if target.port == 0:
        raise ValueError('模型地址端口无效。')
    return target


def trusted_openai_endpoint():
    configured = os.getenv('LLM_WEB_OPENAI_BASE_URL') or os.getenv('LLM_BASE_URL') or OPENAI_DEFAULT
    try:
        return configured.rstrip('/') if http_address(configured).path.rstrip('/') != '/api/chat' else ''
    except ValueError:
        return ''


def validate_connection(config: StoredModelConfig):
    if not config.model:
        raise ValueError('请填写模型标识。')
    if config.credential_id and config.provider != 'openai':
        raise ValueError('API Key 须与闭源模型 API 配置配对。')
    if config.provider == 'codex':
        if config.endpoint:
            raise ValueError('Codex 通过本机 CLI 连接，模型地址应留空。')
        return
    target = http_address(config.endpoint)
    if config.provider == 'openai':
        if config.credential_id:
            validate_public_endpoint(config.endpoint)
            if config.http_backend != 'sdk':
                raise ValueError('网页填写的 API Key 使用 SDK 直连。')
            return
        if config.endpoint.rstrip('/') != trusted_openai_endpoint():
            raise ValueError('请为此 API 地址填写对应的 API Key。')
        if not os.getenv('LLM_API_KEY'):
            raise ValueError('请先在服务端配置 LLM_API_KEY。')
        return
    validate_ollama_endpoint(config.endpoint)
    if config.endpoint in {OLLAMA_DEFAULT, 'http://localhost:11434/api/chat', os.getenv('LLM_BASE_URL')}:
        return
    try:
        public = IPv4Address(target.hostname)
        if public.is_global and not public.is_multicast:
            return
    except ValueError:
        pass
    raise ValueError('Ollama 地址可使用公网 IPv4、默认的本机接口或服务端环境中配置的地址。')


def current_overrides():
    config = saved_config()
    if config is not None:
        validate_connection(config)
        return config.overrides()
    return None


def environment_config():
    from agent.llm_runtime import OLLAMA_THINKING, model_provider, model_request_options
    token = OLLAMA_THINKING.set(None)
    try:
        provider = model_provider()
        options = model_request_options()
        endpoint = os.getenv('LLM_BASE_URL', '')
        if endpoint:
            try:
                http_address(endpoint)
            except ValueError:
                endpoint = ''
        return ModelConfig(provider=provider, model=os.getenv('CODEX_MODEL' if provider == 'codex' else 'LLM_MODEL', ''),
            endpoint='' if provider == 'codex' else endpoint or (OLLAMA_DEFAULT if provider == 'ollama' else OPENAI_DEFAULT),
            read_timeout=float(os.getenv('LLM_READ_TIMEOUT', '400')), retries=int(os.getenv('LLM_MAX_RETRIES', '0')),
            method=os.getenv('STRUCTURED_OUTPUT_METHOD', 'json_schema'), thinking=options.get('extra_body', {}).get('enable_thinking'),
            output_tokens=options.get('max_tokens'), http_backend=os.getenv('LLM_HTTP_BACKEND', 'sdk') if provider == 'openai' else 'sdk',
            num_ctx=options.get('num_ctx', 8192), temperature=options.get('temperature', 0.7))
    finally:
        OLLAMA_THINKING.reset(token)


def view(config):
    settings, environment_error = config, None
    if settings is None:
        try:
            settings = environment_config()
        except ValueError:
            environment_error = '环境模型参数无效。请在表单中填写有效配置。'
            settings = ModelConfig(provider='ollama', model='', endpoint=OLLAMA_DEFAULT,
                                   read_timeout=400, retries=0, method='json_schema')
    key_endpoint = trusted_openai_endpoint() if os.getenv('LLM_API_KEY') else ''
    if config and config.credential_id:
        key_endpoint = ''
        try:
            resolve_credential(config.endpoint, config.credential_id)
            key_endpoint = config.endpoint
        except ValueError:
            pass
    settings_dump = settings.model_dump(exclude={'credential_id'})
    return {'settings': settings_dump, 'source': 'web' if config else 'env', 'environment_error': environment_error,
            'revision': revision(config), 'openai_endpoint': trusted_openai_endpoint(),
            'api_key_configured': bool(key_endpoint), 'api_key_endpoint': key_endpoint,
            'web_api_key_configured': bool(key_endpoint and config and config.credential_id)}


def revision(config):
    if config is None:
        return None
    fields = config.model_dump(mode='json')
    if fields['credential_id'] is None:
        fields.pop('credential_id')
    return fingerprint(fields)


@contextmanager
def manage(request, *, write=False):
    if not lab.enabled():
        localhost = request.client is not None and request.client.host in LOOPBACK
        try:
            origin = urlsplit(request.headers.get('origin', ''))
            local_origin = origin.scheme in {'http', 'https'} and origin.hostname in LOOPBACK
        except ValueError:
            local_origin = False
        if not localhost or (write and not local_origin):
            raise HTTPException(403, detail='单用户模式下，请在后端所在电脑打开工作台管理模型配置。')
        yield None
        return
    actor = lab.actor()
    if actor.role != 'admin':
        raise HTTPException(403, detail='只有实验室管理员可以修改共享模型配置。')
    if write:
        with lab.transaction() as db:
            member = db.get(lab.Member, actor.id, with_for_update=True)
            if not member or not member.active or member.role != 'admin':
                raise HTTPException(403, detail='管理员权限已变化，请重新登录。')
            yield db
    else:
        yield None


@contextmanager
def write_lock(destination):
    destination.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with destination.with_suffix('.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def save(body):
    destination = path()
    with write_lock(destination):
        previous = saved_config()
        if revision(previous) != body.expected_revision:
            raise HTTPException(409, detail='配置已被修改，请重新读取后保存。')
        if body.settings is None:
            destination.unlink(missing_ok=True)
            return None
        config = prepare(body, previous)
        fd, name = tempfile.mkstemp(dir=destination.parent)
        try:
            with os.fdopen(fd, 'w', encoding='utf-8') as file:
                file.write(config.model_dump_json())
                file.flush()
                os.fsync(file.fileno())
            os.replace(name, destination)
        finally:
            Path(name).unlink(missing_ok=True)
        return config


def prepare(body, previous):
    from api.analyses import model_settings

    fields = body.settings.model_dump(mode='json')
    safe_manifest(fields)
    if not fields['model']:
        raise ValueError('请填写模型标识。')
    if body.api_key is not None:
        key = body.api_key.get_secret_value()
        if fields['provider'] != 'openai' or not re.fullmatch(r'[!-~]{1,4096}', key):
            raise ValueError('请为闭源模型 API 填写有效的 API Key。')
        if len(key) >= 8 and any(key in fields[name] for name in ('model', 'endpoint')):
            raise ValueError('请只在 API Key 栏填写密钥。')
        validate_public_endpoint(fields['endpoint'])
        fields['http_backend'] = 'sdk'
        fields['credential_id'] = save_credential(fields['endpoint'], key)
    elif previous and fields['provider'] == 'openai' and fields['endpoint'] == previous.endpoint:
        fields['credential_id'] = previous.credential_id
    config = StoredModelConfig.model_validate(fields)
    validate_connection(config)
    token = WEB_MODEL_CONFIG.set(config.overrides())
    try:
        model_settings()
    finally:
        WEB_MODEL_CONFIG.reset(token)
    return config


class SaveRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')
    expected_revision: str | None
    settings: ModelConfig | None
    api_key: SecretStr | None = None


async def parse_save_request(request: Request):
    try:
        return SaveRequest.model_validate(await request.json())
    except ValueError:
        raise HTTPException(422, detail='模型配置格式无效，请检查表单。') from None


@router.get('')
def read(request: Request, response: Response):
    with manage(request):
        response.headers['Cache-Control'] = 'private, no-store'
        try:
            return view(saved_config())
        except (OSError, ValueError):
            raise HTTPException(503, detail='无法读取模型配置，请检查服务端模型配置或状态目录。') from None


@router.put('')
def update(request: Request, response: Response, body: SaveRequest = Depends(parse_save_request)):
    with manage(request, write=True) as db:
        try:
            config = save(body)
            result = view(config)
        except ValueError as exc:
            raise HTTPException(422, detail=str(exc)) from None
        except OSError:
            raise HTTPException(503, detail='模型配置保存失败，请检查服务端状态目录。') from None
        if db is not None:
            lab_operations.audit(db, 'set_model_config' if config else 'reset_model_config', 'model_config',
                                 actor=f'member:{lab.actor().id}')
        response.headers['Cache-Control'] = 'private, no-store'
        return result

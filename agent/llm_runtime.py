"""论文分析的网络设置；使用 SDK 自带 HTTP 客户端以兼容 httpx/httpx2。"""

from contextlib import contextmanager
from contextvars import ContextVar
import math
import os

from langchain_openai import ChatOpenAI
from openai import DefaultHttpxClient, APIConnectionError


OLLAMA_THINKING = ContextVar('ollama_thinking', default=None)
WEB_MODEL_CONFIG = ContextVar('web_model_config', default=None)


def model_env(name, default=''):
    config = WEB_MODEL_CONFIG.get()
    if config is not None and name in config:
        return config[name]
    return os.getenv(name, default)


def web_credential_id():
    return (WEB_MODEL_CONFIG.get() or {}).get('web_credential_id')


def model_api_key():
    if identifier := web_credential_id():
        from agent.web_model_credentials import resolve_credential
        return resolve_credential(model_endpoint(), identifier)
    return os.getenv('LLM_API_KEY', '')


def model_provider():
    provider = model_env('LLM_PROVIDER', 'openai').strip()
    if provider not in {'openai', 'codex', 'ollama'}:
        raise ValueError('LLM_PROVIDER 必须为 openai、codex 或 ollama')
    return provider


def model_name():
    if model_provider() == 'codex':
        from agent.codex_model import configured_codex_model
        return configured_codex_model() or 'Codex（CLI 默认模型）'
    return model_env('LLM_MODEL')


def model_endpoint():
    return 'codex://chatgpt' if model_provider() == 'codex' else model_env('LLM_BASE_URL')


def validate_model_configuration():
    provider = model_provider()
    if provider == 'codex':
        from agent.codex_model import codex_executable, use_system_proxy
        codex_executable()
        use_system_proxy()
    elif provider == 'ollama':
        from agent.ollama_model import validate_ollama_endpoint
        if not model_name().strip():
            raise ValueError('请配置 Ollama 的 LLM_MODEL。')
        validate_ollama_endpoint(model_endpoint())
    elif not model_name() or not model_api_key():
        raise ValueError('请先在服务端配置 LLM_MODEL 和 LLM_API_KEY。')
    model_request_options()
    model_http_backend()


def model_http_backend(override=None):
    provider = model_provider()
    if provider == 'codex':
        if override not in {None, 'codex'}:
            raise ValueError('Codex 模式使用本机 CLI，请选择当前连接方式；SDK/requests 仅适用于 API 模式。')
        return 'codex'
    if provider == 'ollama':
        if override not in {None, 'ollama'}:
            raise ValueError('Ollama 使用原生 /api/chat，请选择当前连接方式。')
        return 'ollama'
    backend = override if override is not None else model_env('LLM_HTTP_BACKEND', 'sdk')
    if web_credential_id() and backend != 'sdk':
        raise ValueError('网页填写的 API Key 使用 SDK 直连。')
    if backend not in {'sdk', 'requests'}:
        raise ValueError('LLM_HTTP_BACKEND 必须为 sdk 或 requests')
    return backend


def model_request_options():
    """读取模型参数，兼容 API 只在显式配置时发送供应商扩展。"""
    provider = model_provider()
    if provider == 'codex':
        return {}
    options = {}
    thinking = model_env('LLM_ENABLE_THINKING').strip().lower()
    if thinking:
        if thinking not in {'true', 'false'}:
            raise ValueError('LLM_ENABLE_THINKING 必须为 true 或 false')
        options['extra_body'] = {'enable_thinking': thinking == 'true'}
    limit = model_env('LLM_MAX_OUTPUT_TOKENS').strip()
    if limit:
        try:
            limit = int(limit)
        except ValueError:
            raise ValueError('LLM_MAX_OUTPUT_TOKENS 必须为正整数') from None
        if limit < 1:
            raise ValueError('LLM_MAX_OUTPUT_TOKENS 必须为正整数')
        options['max_tokens'] = limit
    if provider == 'ollama':
        options.setdefault('extra_body', {'enable_thinking': False})
        if (preference := OLLAMA_THINKING.get()) is not None:
            options['extra_body']['enable_thinking'] = preference
        options.setdefault('max_tokens', 512)
        try:
            num_ctx = int(model_env('OLLAMA_NUM_CTX', '8192'))
            temperature = float(model_env('OLLAMA_TEMPERATURE', '0.7'))
        except ValueError:
            raise ValueError('OLLAMA_NUM_CTX 必须为正整数，OLLAMA_TEMPERATURE 必须为非负数。') from None
        if num_ctx < 1 or not math.isfinite(temperature) or temperature < 0:
            raise ValueError('OLLAMA_NUM_CTX 必须为正整数，OLLAMA_TEMPERATURE 必须为有限非负数。')
        options.update(num_ctx=num_ctx, temperature=temperature)
    return options


def model_cache_identity():
    identity = [model_name(), model_endpoint()]
    if (options := model_cache_options()) is not None:
        identity.append(options)
    return identity


def model_cache_options():
    if model_provider() == 'ollama' or WEB_MODEL_CONFIG.get() is not None:
        options = model_request_options()
        if identifier := web_credential_id():
            options['web_credential_id'] = identifier
        return options
    return None


def effective_output_limit(provider, options, requested):
    configured = options.get('max_tokens')
    if requested is None:
        return configured
    if type(requested) is not int or requested < 1:
        raise ValueError('输出 Token 上限必须为正整数')
    if configured is not None and (provider == 'ollama' or WEB_MODEL_CONFIG.get() is not None):
        return min(requested, configured)
    return requested


@contextmanager
def analysis_llm(*, read_timeout=None, retries=None, trust_env=None, http_backend=None, max_output_tokens=None,
                 runtime_snapshot=None):
    """显式快照优先；旧调用保持兼容，快照调用不再读取模型默认配置。"""
    from agent.dialogue_budget import ACTIVE, BudgetedModel
    if (budget := ACTIVE.get()) is not None:
        if runtime_snapshot is None:
            from agent.runtime_snapshot import RuntimeUnavailable
            raise RuntimeUnavailable('对话任务的子调用缺少固定运行快照。')
        yield BudgetedModel(budget, runtime_snapshot)
        return
    from api.lab_dispatch import account_model, fixed_runtime, remaining
    runtime_snapshot = runtime_snapshot or fixed_runtime()
    from agent.web_model_credentials import CREDENTIAL_REF, pin_request
    if runtime_snapshot is not None:
        from agent.runtime_snapshot import resolve_runtime
        snapshot, api_key = resolve_runtime(runtime_snapshot)
        read_timeout, retries, trust_env = snapshot.read_timeout, snapshot.retries, snapshot.trust_env
        provider, backend = snapshot.provider, snapshot.backend
        web_credential = snapshot.credential_ref == CREDENTIAL_REF
        model, endpoint = snapshot.model, snapshot.endpoint
        options = {}
        if snapshot.enable_thinking is not None:
            options['extra_body'] = {'enable_thinking': snapshot.enable_thinking}
        if snapshot.max_output_tokens is not None:
            options['max_tokens'] = snapshot.max_output_tokens
        if provider == 'ollama':
            options.update(num_ctx=snapshot.ollama_num_ctx, temperature=snapshot.ollama_temperature)
    else:
        provider = model_provider()
        backend = model_http_backend(http_backend)
        web_credential = provider == 'openai' and bool(web_credential_id())
        model, endpoint = model_env('LLM_MODEL'), model_env('LLM_BASE_URL') or None
        api_key = model_api_key() if provider == 'openai' else None
        options = model_request_options()
        if max_output_tokens is not None:
            options['max_tokens'] = effective_output_limit(provider, options, max_output_tokens)
    if read_timeout is None or retries is None or trust_env is None:
        raise ValueError('请提供超时、重试和代理设置，或提供运行快照。')
    if not math.isfinite(read_timeout) or read_timeout <= 0 or retries < 0:
        raise ValueError("超时必须为正数，重试次数不能为负数")
    if max_output_tokens is not None and (isinstance(max_output_tokens, bool) or not isinstance(max_output_tokens, int) or max_output_tokens < 1):
        raise ValueError('输出 Token 上限必须为正整数')
    available = remaining()
    if available is not None:
        read_timeout, retries = min(read_timeout, available), 0
    if provider == 'codex':
        from agent.codex_model import CodexModel, configured_codex_model
        if runtime_snapshot is not None:
            llm = CodexModel(timeout=read_timeout, trust_env=trust_env, model=snapshot.model,
                             executable=snapshot.codex_executable, system_proxy=snapshot.codex_system_proxy,
                             runtime_validator=lambda: resolve_runtime(snapshot))
        else:
            llm = CodexModel(timeout=read_timeout, trust_env=trust_env, model=configured_codex_model())
        yield account_model(llm, provider, llm.model)
        return
    if provider == 'ollama':
        from agent.ollama_model import OllamaModel, validate_ollama_endpoint
        if not model or not model.strip():
            raise ValueError('请配置 Ollama 的 LLM_MODEL。')
        endpoint = validate_ollama_endpoint(endpoint)
    elif not model or not api_key:
        raise ValueError('请在 .env 中配置 LLM_MODEL 和 LLM_API_KEY')
    network_trace = {'backend': backend}

    def trace(event, info):
        if event.startswith('connection.') and any(stage in event for stage in ('connect_tcp', 'start_tls')):
            network_trace['stage'] = event
            stream = info.get('return_value')
            if stream is not None:
                peer = stream.get_extra_info('server_addr')
                if isinstance(peer, tuple) and len(peer) >= 2:
                    network_trace.update(peer_ip=peer[0], peer_port=peer[1])

    def request_hook(request):
        if runtime_snapshot is not None:
            resolve_runtime(snapshot)
        network_trace.clear()
        network_trace['backend'] = backend
        request.extensions['trace'] = trace
        if web_credential:
            pin_request(request, endpoint)

    transport_options = {}
    if web_credential:
        trust_env = False
        transport_options['follow_redirects'] = False
    if backend == 'requests':
        from agent.requests_transport import requests_transport
        transport_options['transport'] = requests_transport(trust_env=trust_env, network_trace=network_trace)
    with DefaultHttpxClient(trust_env=trust_env, timeout=read_timeout,
                            event_hooks={'request': [request_hook]}, **transport_options) as client:
        client.timeout.connect = min(10.0, read_timeout)
        client.timeout.write = min(30.0, read_timeout)
        client.timeout.pool = min(10.0, read_timeout)
        if provider == 'ollama':
            llm = OllamaModel(client=client, endpoint=endpoint, model=model, retries=retries,
                              think=options['extra_body']['enable_thinking'],
                              options={'num_ctx': options['num_ctx'], 'temperature': options['temperature'],
                                       'num_predict': options['max_tokens']})
        else:
            if not trust_env:
                options['openai_proxy'] = ''
            llm = ChatOpenAI(
                model=model,
                api_key=api_key,
                base_url=endpoint,
                http_client=client,
                timeout=client.timeout,
                max_retries=retries,
                use_responses_api=False,
                http_socket_options=(),
                **options,
            )
        try:
            yield account_model(llm, provider, model)
        except APIConnectionError as exc:
            exc.model_network_trace = dict(network_trace)
            raise

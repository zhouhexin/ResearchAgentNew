"""Ollama 原生 /api/chat 的非流式模型适配器。"""
from dataclasses import dataclass, replace
from importlib import import_module
from time import sleep
from urllib.parse import urlsplit
from uuid import uuid4

from langchain_core.messages import AIMessage, convert_to_messages
from langchain_core.utils.function_calling import convert_to_openai_tool
from openai import APIConnectionError, APIStatusError, APITimeoutError, DefaultHttpxClient


HTTP = import_module(next(cls.__module__.split('.')[0] for cls in DefaultHttpxClient.__mro__
                          if cls.__module__.split('.')[0] in {'httpx', 'httpx2'}))
ROLES = {'human': 'user', 'ai': 'assistant', 'system': 'system', 'tool': 'tool'}


def validate_ollama_endpoint(endpoint):
    target = urlsplit(endpoint or '')
    if (target.scheme not in {'http', 'https'} or not target.hostname or target.path != '/api/chat'
            or target.username is not None or target.password is not None or target.query or target.fragment):
        raise ValueError('Ollama 的 LLM_BASE_URL 须为完整的 HTTP(S) /api/chat 地址。')
    return endpoint


def ollama_message(message):
    if message.type not in ROLES or not isinstance(message.content, str):
        raise ValueError('Ollama 的当前连接仅支持文本对话和工具结果。')
    result = {'role': ROLES[message.type], 'content': message.content}
    if message.type == 'tool' and message.name:
        result['tool_name'] = message.name
    if message.type == 'ai' and message.tool_calls:
        result['tool_calls'] = [
            {'type': 'function', 'function': {'index': index, 'name': call['name'], 'arguments': call['args']}}
            for index, call in enumerate(message.tool_calls)
        ]
    return result


@dataclass(frozen=True)
class OllamaModel:
    client: object
    endpoint: str
    model: str
    think: bool
    options: dict
    retries: int
    schema: type | None = None
    include_raw: bool = False
    tools: tuple = ()

    def with_structured_output(self, schema, *, method='json_schema', strict=None, include_raw=False):
        if method not in {'json_schema', 'function_calling'}:
            raise ValueError('不支持的结构化输出模式。')
        return replace(self, schema=schema, include_raw=include_raw)

    def bind_tools(self, tools):
        return replace(self, tools=tuple(convert_to_openai_tool(tool) for tool in tools))

    def invoke(self, messages):
        messages = convert_to_messages([('human', messages)] if isinstance(messages, str) else messages)
        payload = {'model': self.model, 'messages': [ollama_message(message) for message in messages],
                   'stream': False, 'think': self.think, 'options': self.options}
        if self.schema is not None:
            payload['format'] = self.schema.model_json_schema()
        if self.tools:
            payload['tools'] = self.tools
        body = self._chat(payload)
        message = body.get('message') if isinstance(body, dict) else None
        if not isinstance(message, dict) or body.get('done') is not True or not isinstance(message.get('content'), str):
            raise ValueError('Ollama 未返回完整的文本响应。')
        content = message['content']
        usage = {name: body[key] for name, key in [('input_tokens', 'prompt_eval_count'), ('output_tokens', 'eval_count')]
                 if type(body.get(key)) is int and body[key] >= 0}
        if len(usage) == 2:
            usage['total_tokens'] = sum(usage.values())
        metadata = {'finish_reason': body.get('done_reason'), 'provider': 'ollama', 'token_usage': usage}
        tool_calls = []
        if self.tools and metadata['finish_reason'] != 'length':
            for call in message.get('tool_calls') or []:
                function = call.get('function') if isinstance(call, dict) else None
                if (not isinstance(function, dict) or not isinstance(function.get('name'), str)
                        or not isinstance(function.get('arguments'), dict)):
                    raise ValueError('Ollama 返回了无效的工具调用。')
                tool_calls.append({'name': function['name'], 'args': function['arguments'], 'id': uuid4().hex})
        raw = AIMessage(content=content, response_metadata=metadata, tool_calls=tool_calls)
        if self.schema is None:
            return raw
        try:
            if metadata['finish_reason'] == 'length':
                raise ValueError('Ollama 输出达到 Token 上限。')
            parsed, error = self.schema.model_validate_json(content), None
        except ValueError as exc:
            parsed, error = None, exc
        if self.include_raw:
            return {'raw': raw, 'parsed': parsed, 'parsing_error': error}
        if error is not None:
            raise error
        return parsed

    def _chat(self, payload):
        for attempt in range(self.retries + 1):
            try:
                response = self.client.post(self.endpoint, json=payload, follow_redirects=False)
            except HTTP.RequestError as exc:
                if attempt == self.retries:
                    if isinstance(exc, HTTP.TimeoutException):
                        raise APITimeoutError(request=exc.request) from exc
                    raise APIConnectionError(request=exc.request) from exc
            else:
                if response.is_success:
                    return response.json()
                if attempt == self.retries or not (response.status_code in {408, 429} or response.status_code >= 500):
                    raise APIStatusError('Ollama 请求失败。', response=response, body=None)
            sleep(2 ** min(attempt, 3))

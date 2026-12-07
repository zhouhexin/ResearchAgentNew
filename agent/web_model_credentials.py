"""Versioned server-side API credentials and direct public HTTPS transport."""
import hmac
from ipaddress import IPv6Network, ip_address
import os
from pathlib import Path
import re
import socket
import tempfile
from urllib.parse import urlsplit


DIRECTORY = 'model_credentials'
CREDENTIAL_DIR = Path(__file__).resolve().parents[1] / 'outputs' / DIRECTORY
CREDENTIAL_REF = 'web:model-api-key'
PUBLIC_IPV6 = IPv6Network('2000::/3')


def directory():
    from storage import lab
    return lab.state_dir() / DIRECTORY if lab.enabled() else CREDENTIAL_DIR


def credential_id(endpoint, key, *, create=False):
    from agent.runtime_snapshot import identity
    return identity([CREDENTIAL_REF, endpoint, key], create=create)


def save_credential(endpoint, key):
    identifier = credential_id(endpoint, key, create=True)
    folder = directory()
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(dir=folder)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as file:
            file.write(key)
            file.flush()
            os.fsync(file.fileno())
        try:
            os.link(temporary, folder / identifier)
        except FileExistsError:
            resolve_credential(endpoint, identifier)
    finally:
        Path(temporary).unlink(missing_ok=True)
    return identifier


def resolve_credential(endpoint, identifier):
    from agent.runtime_snapshot import RuntimeUnavailable
    if not re.fullmatch(r'[0-9a-f]{64}', identifier):
        raise RuntimeUnavailable('网页模型凭据标识无效。')
    try:
        with os.fdopen(os.open(directory() / identifier, os.O_RDONLY | os.O_NOFOLLOW), encoding='utf-8') as file:
            if os.fstat(file.fileno()).st_mode & 0o077:
                raise ValueError()
            key = file.read()
        if key and hmac.compare_digest(identifier, credential_id(endpoint, key)):
            return key
    except (OSError, ValueError):
        pass
    raise RuntimeUnavailable('原网页模型凭据不可用，请在模型配置中重新填写。')


def validate_public_endpoint(endpoint):
    target = urlsplit(endpoint)
    if (target.scheme != 'https' or not target.hostname or target.username is not None
            or target.password is not None or any(c in endpoint for c in '?#\\')
            or any(c.isspace() for c in endpoint) or target.port == 0):
        raise ValueError('网页填写的 API Key 需要公网 HTTPS API 地址。')
    host = target.hostname.rstrip('.')
    try:
        address = ip_address(host)
    except ValueError:
        if not re.fullmatch(r'(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+[a-z][a-z0-9-]*', host, re.I):
            raise ValueError('请填写公网 API 域名或 IP。') from None
    else:
        if not is_public(address):
            raise ValueError('请填写公网 API 域名或 IP。')


def is_public(address):
    return address.is_global and not address.is_multicast and (
        address.version == 4 or (
            address in PUBLIC_IPV6 and address.sixtofour is None and address.teredo is None))


def public_address(host, port):
    resolved = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    addresses = [ip_address(item[4][0]) for item in resolved]
    if not addresses or any(not is_public(address) for address in addresses):
        raise ValueError('API 域名须解析到公网地址。')
    return str(min(addresses, key=lambda address: address.version))


def pin_request(request, endpoint):
    target = urlsplit(endpoint)
    port = target.port or 443
    host = request.url.host
    if (request.url.scheme, host, request.url.port or 443) != ('https', target.hostname, port):
        raise ValueError('模型请求地址与凭据绑定的地址不一致。')
    # 校验后直接连接解析出的地址，保留原域名供 TLS 验证和 HTTP 路由。
    address = public_address(host, port)
    request.headers['Host'] = target.netloc
    request.extensions['sni_hostname'] = host
    request.url = request.url.copy_with(host=address)

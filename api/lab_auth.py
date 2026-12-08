"""Invite-only member sessions and the default-deny laboratory HTTP boundary."""
from hashlib import scrypt, sha256
from hmac import compare_digest
import re
import secrets
from time import time
from uuid import uuid4

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import delete, select, update
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from starlette.concurrency import run_in_threadpool
from starlette.responses import JSONResponse

from storage import lab
from storage.lab_operations import audit

router = APIRouter(prefix='/api/v1/auth', tags=['实验室账号'])
COOKIE = 'researchpilot_session'
SESSION_SECONDS = 12 * 3600
LOGIN_WINDOW = 300
LOGIN_TRIES = 8
INVITATION_SECONDS = 24 * 3600
SESSION_ENTRY = {'/api/v1/auth/login', '/api/v1/auth/register'}
PUBLIC = {'/api/v1/auth/me'} | SESSION_ENTRY
MUTATING = {'POST', 'PUT', 'PATCH', 'DELETE'}


def digest(value):
    return sha256(value.encode()).hexdigest()


def csrf(token):
    return digest('ResearchPilot CSRF:' + token)


def normalized_name(value):
    name = value.strip().lower()
    if not re.fullmatch(r'[a-z0-9][a-z0-9_.@-]{1,79}', name):
        raise ValueError('账号格式无效。')
    return name


def password_key(password, salt):
    return scrypt(password.encode(), salt=salt, n=65536, r=8, p=2, maxmem=96*1024*1024).hex()


def encode_password(password):
    if not 12 <= len(password) <= 256:
        raise ValueError('密码长度须为 12–256 字符。')
    salt = secrets.token_bytes(16)
    return salt.hex() + ':' + password_key(password, salt)


def member_actor(member):
    return lab.Actor(member.id, member.username, member.role)


def active_session(token):
    if not token or not re.fullmatch(r'[A-Za-z0-9_-]{43}', token):
        return None
    with lab.transaction() as db:
        session = db.get(lab.LoginSession, digest(token))
        member = db.get(lab.Member, session.member_id) if session and session.expires_at > time() else None
        return member_actor(member) if member and member.active else None


def reserve_login(name, limit=LOGIN_TRIES):
    key = digest('login:' + name)
    for _ in range(2):
        try:
            with lab.transaction() as db:
                attempt = db.get(lab.LoginLimit, key, with_for_update=True)
                now = time()
                if not attempt:
                    db.add(lab.LoginLimit(key=key, count=1, resets_at=now + LOGIN_WINDOW))
                elif attempt.resets_at <= now:
                    attempt.count, attempt.resets_at = 1, now + LOGIN_WINDOW
                elif attempt.count >= limit:
                    return False
                else:
                    attempt.count += 1
                return True
        except IntegrityError:
            continue
    return False


def new_member(username, password, role='member'):
    return lab.Member(id=uuid4().hex, username=normalized_name(username),
                      password=encode_password(password), role=role, active=True)


def create_member(username, password, role='member'):
    value = new_member(username, password, role)
    with lab.transaction() as db:
        db.add(value)
        audit(db, 'create_member', value.username)
        return value.id


def update_member(username, *, active=None, password=None, role=None, restore_schema=None):
    from sqlalchemy import select
    username = normalized_name(username)
    encoded = encode_password(password) if password is not None else None
    if role is not None and role not in {'admin', 'member'}:
        raise ValueError('成员角色须为 admin 或 member。')
    with lab.transaction() as db:
        if restore_schema is not None:
            lab.assert_restored_target(db.connection(), restore_schema)
        member = db.scalar(select(lab.Member).where(lab.Member.username == username).with_for_update())
        if member is None:
            raise ValueError('未找到实验室成员。')
        if active is not None:
            member.active = active
            audit(db, 'enable_member' if active else 'disable_member', username)
        if encoded is not None:
            member.password = encoded
            audit(db, 'reset_password', username)
        if role is not None:
            member.role = role
            audit(db, f'set_member_role_{role}', username)
        db.execute(delete(lab.LoginSession).where(lab.LoginSession.member_id == member.id))
        from api.lab_dispatch import revoke_member
        if active is False:
            revoke_member(db, member.id)


class Login(BaseModel):
    model_config = ConfigDict(extra='forbid')
    username: str = Field(min_length=2, max_length=80)
    password: str = Field(min_length=1, max_length=256)


class Registration(Login):
    password: str = Field(min_length=12, max_length=256)
    invitation_code: str = Field(pattern=r'^[A-Za-z0-9_-]{43}$')


@router.post('/invitations', status_code=201)
def create_invitation():
    if not lab.enabled():
        raise HTTPException(404)
    issuer = lab.actor()
    if issuer.role != 'admin':
        raise HTTPException(403, detail='只有实验室管理员可以生成邀请码。')
    code = secrets.token_urlsafe(32)
    with lab.transaction() as db:
        member = db.get(lab.Member, issuer.id, with_for_update=True)
        if not member or not member.active or member.role != 'admin':
            raise HTTPException(403, detail='只有实验室管理员可以生成邀请码。')
        now = time()
        invitation = lab.Invitation(id=uuid4().hex, digest=digest(code), created_by=issuer.id,
                                    created_at=now, expires_at=now + INVITATION_SECONDS)
        db.add(invitation)
        audit(db, 'create_invitation', invitation.id, actor=f'member:{issuer.id}')
        return {'invitation_code': code, 'expires_at': invitation.expires_at}


@router.post('/register', status_code=201)
async def register(request: Request):
    if not lab.enabled():
        raise HTTPException(404)
    if getattr(request.state, 'lab_actor', None) is not None:
        raise HTTPException(409, detail='请先退出当前账号再注册。')
    try:
        body = Registration.model_validate(await request.json())
    except ValueError:
        raise HTTPException(422, detail='请检查邀请码和账号格式，密码须为 12–256 个字符。') from None
    caller = request.client.host if request.client else 'unknown'
    return await run_in_threadpool(redeem_invitation, body, caller)


def redeem_invitation(body, caller):
    if not reserve_login('register:' + caller, 20):
        raise HTTPException(429, detail='注册尝试过多，请稍后重试。')
    active = (lab.Invitation.digest == digest(body.invitation_code), lab.Invitation.redeemed_by.is_(None))
    invalid = {'code': 'LAB_INVITE_INVALID', 'message': '邀请码无效、已过期或已使用。'}
    with lab.transaction() as db:
        invitation_id = db.scalar(select(lab.Invitation.id).where(*active, lab.Invitation.expires_at > time()))
        if invitation_id is None:
            raise HTTPException(422, detail=invalid)
        try:
            member = new_member(body.username, body.password)
        except ValueError as exc:
            raise HTTPException(422, detail=str(exc)) from None
        db.add(member)
        try:
            db.flush()
        except IntegrityError:
            raise HTTPException(409, detail={'code': 'LAB_USERNAME_TAKEN', 'message': '账号已存在，请换一个。'}) from None
        claimed = db.scalar(update(lab.Invitation).where(
            lab.Invitation.id == invitation_id, *active, lab.Invitation.expires_at > time()
        ).values(redeemed_by=member.id).returning(lab.Invitation.id))
        if claimed is None:
            raise HTTPException(422, detail=invalid)
        audit(db, 'redeem_invitation', invitation_id, actor=f'member:{member.id}')
        return {'username': member.username}


def response_state(value=None, token=None):
    return {'enabled':lab.enabled(), 'user':{'id':value.id, 'username':value.username, 'role':value.role} if value else None,
            'csrf_token':csrf(token) if value and token else None}


@router.get('/me')
def me(request: Request):
    value = getattr(request.state, 'lab_actor', None)
    return response_state(value, request.cookies.get(COOKIE))


@router.post('/login')
async def login(request: Request, response: Response):
    try:
        body = Login.model_validate(await request.json())
    except ValueError:
        raise HTTPException(422, detail='请提供有效的账号和密码。') from None
    return await run_in_threadpool(authenticate, body, request, response)


def authenticate(body, request, response):
    from sqlalchemy import select
    if not lab.enabled():
        raise HTTPException(404)
    try:
        name = normalized_name(body.username)
    except ValueError:
        raise HTTPException(401, detail='账号或密码无效。') from None
    client_key = request.client.host if request.client else 'unknown'
    if not reserve_login('origin:' + client_key, 40) or not reserve_login('member:' + name):
        raise HTTPException(429, detail='登录尝试过多，请稍后重试。')
    with lab.transaction() as db:
        member = db.scalar(select(lab.Member).where(lab.Member.username == name))
        encoded = member.password if member else '0'*32 + ':' + '0'*128
        member_id = member.id if member else None
    salt, expected = encoded.split(':')
    matches = compare_digest(password_key(body.password, bytes.fromhex(salt)), expected)
    if not matches or member_id is None:
        raise HTTPException(401, detail='账号或密码无效。')
    token = secrets.token_urlsafe(32)
    with lab.transaction() as db:
        current = db.get(lab.Member, member_id, with_for_update=True)
        if not current or not current.active or current.password != encoded:
            raise HTTPException(401, detail='账号或密码无效。')
        now = time()
        presented = request.cookies.get(COOKIE, '')
        db.execute(delete(lab.LoginSession).where((lab.LoginSession.expires_at <= now)
                                                   | (lab.LoginSession.digest == digest(presented))))
        db.add(lab.LoginSession(digest=digest(token), member_id=current.id, expires_at=now + SESSION_SECONDS))
        value = member_actor(current)
    response.set_cookie(COOKIE, token, max_age=SESSION_SECONDS, httponly=True,
                        secure=lab.origin().startswith('https://'), samesite='strict', path='/')
    return response_state(value, token)


@router.post('/logout')
def logout(request: Request, response: Response):
    if not lab.enabled():
        raise HTTPException(404)
    token = request.cookies.get(COOKIE)
    if token:
        with lab.transaction() as db:
            db.execute(delete(lab.LoginSession).where(lab.LoginSession.digest == digest(token)))
    response.delete_cookie(COOKIE, path='/', httponly=True, secure=lab.origin().startswith('https://'), samesite='strict')
    return {'ok': True}


def denied(status, code, message):
    return JSONResponse({'detail':{'code':code, 'message':message}}, status_code=status,
                        headers={'Cache-Control':'private, no-store'})


async def boundary(request, call_next):
    if not lab.enabled():
        return await call_next(request)
    path = request.scope['path'].rstrip('/')
    if path == '/api/v1/evaluation' or path.startswith('/api/v1/evaluation/'):
        return denied(404, 'LAB_OFFLINE_ONLY', '离线评测由实验室运维单独管理。')
    if request.method in MUTATING and request.headers.get('origin') != lab.origin():
        return denied(403, 'LAB_ORIGIN_INVALID', '请求来源与实验室地址不符。')
    token = request.cookies.get(COOKIE)
    try:
        value = await run_in_threadpool(active_session, token)
    except SQLAlchemyError:
        return denied(503, 'LAB_SESSION_UNAVAILABLE', '暂时无法验证实验室会话。')
    if path not in PUBLIC and value is None:
        return denied(401, 'LAB_LOGIN_REQUIRED', '请登录实验室工作台。')
    if request.method in MUTATING and path not in SESSION_ENTRY:
        if not token or not compare_digest(request.headers.get('x-lab-csrf', '').encode(), csrf(token).encode()):
            return denied(403, 'LAB_CSRF_INVALID', '会话校验失败，请刷新后继续。')
    request.state.lab_actor = value
    try:
        with lab.scope(value):
            response = await call_next(request)
    except SQLAlchemyError as exc:
        driver = getattr(exc,'orig',None)
        sqlstate = getattr(driver,'sqlstate',None) or getattr(driver,'pgcode',None)
        if path.startswith('/api/v1/lab-evaluation') and sqlstate=='42P01':
            return denied(503,'LAB_EVALUATION_SCHEMA_MISSING','当前 schema 缺少评测表，请先初始化实验室数据表。')
        if path.startswith('/api/v1/sops') and sqlstate=='42P01':
            return denied(503,'LAB_SOP_SCHEMA_MISSING','当前 schema 缺少 SOP 表，请先初始化实验室数据表。')
        if path in {'/api/v1/auth/invitations', '/api/v1/auth/register'} and sqlstate == '42P01':
            return denied(503, 'LAB_INVITATION_SCHEMA_MISSING', '当前 schema 缺少注册所需的实验室表，请先运行 manage_lab.py init。')
        return denied(503, 'LAB_STORAGE_UNAVAILABLE', '实验室存储暂不可用。')
    response.headers['Cache-Control'] = 'private, no-store'
    return response

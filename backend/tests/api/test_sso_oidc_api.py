"""企业 SSO / OIDC BFF API 测试（批次十九）。

mock IdP：``cryptography`` 生成 RSA/EC key、PyJWT 签 ID token、
``httpx.MockTransport`` 提供 discovery/JWKS/token；Redis 用进程内 FakeRedis
monkeypatch；SQLite 内存库 + ``dependency_overrides``。

覆盖：

- 管理面：secret 写-only/掩码/加密入库/审计不含 secret；issuer HTTPS/SSRF/
  allowlist 拒绝；域名 CRUD；
- start：state/nonce/PKCE S256、cookie 绑定、return_to 白名单、限流；
- callback：state GETDEL 一次性、cookie 绑定、code 交换、ID token 验签
  （alg/iss/aud/azp/nonce/exp）、discovery 重定向拒绝、unknown kid 限速刷新；
- JIT：email_verified + 域名准入、identity 复用、email 冲突不链接、忽略
  IdP 角色/超管 claim；
- exchange：一次性 code、TokenResponse、密码登录路径不回归。
"""

from __future__ import annotations

import base64
import hashlib
import json
import time
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from jwt.algorithms import ECAlgorithm, RSAAlgorithm
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

import app.models  # noqa: F401  # 注册全部表供 create_all
from app.core.config import settings
from app.core.database import Base, get_db
from app.core.security import get_current_user
from app.models.organization import Organization, user_organization
from app.models.rbac import Role, user_organization_role_association
from app.models.sso import OrganizationSsoConfig, UserSsoIdentity
from app.models.user import User
from app.services import sso_service
from app.services.audit_service import audit_service
from app.services.auth_service import auth_service

CLIENT_ID = "docmind-client"
ISSUER = "https://idp.example.com"
PUBLIC_BASE = "http://localhost:8000"
FRONTEND = "http://localhost:5173"
ORG_ID = 1


class FakeRedis:
    """最小 Redis 替身：只实现 SSO 用到的命令。"""

    def __init__(self) -> None:
        self.store: dict[str, str] = {}
        self.ttl: dict[str, int] = {}

    def clear(self) -> None:
        """测试隔离：SSO state/一次性 code/限流键绝不留到下一个用例。"""
        self.store.clear()
        self.ttl.clear()

    async def setex(self, key: str, ttl: int, value: str) -> bool:
        self.store[key] = value
        self.ttl[key] = ttl
        return True

    async def get(self, key: str) -> str | None:
        return self.store.get(key)

    async def getdel(self, key: str) -> str | None:
        self.ttl.pop(key, None)
        return self.store.pop(key, None)

    async def delete(self, key: str) -> int:
        self.ttl.pop(key, None)
        return 1 if self.store.pop(key, None) is not None else 0

    async def incr(self, key: str) -> int:
        value = int(self.store.get(key, "0")) + 1
        self.store[key] = str(value)
        return value

    async def expire(self, key: str, ttl: int) -> bool:
        self.ttl[key] = ttl
        return True

    async def exists(self, key: str) -> int:
        return 1 if key in self.store else 0


class MockIdP:
    """可配置的 OIDC IdP（discovery / JWKS / token 三端点）。"""

    def __init__(self, algorithm: str = "RS256") -> None:
        self.algorithm = algorithm
        self.issuer = ISSUER
        if algorithm == "ES256":
            self.private_key = ec.generate_private_key(ec.SECP256R1())
            self.other_key = ec.generate_private_key(ec.SECP256R1())
            public = self.private_key.public_key()
            self.jwk = json.loads(ECAlgorithm.to_jwk(public))
        else:
            self.private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
            self.other_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
            public = self.private_key.public_key()
            self.jwk = json.loads(RSAAlgorithm.to_jwk(public))
        self.kid = "kid-1"
        self.jwk.update({"kid": self.kid, "use": "sig", "alg": algorithm})
        self.nonce = ""
        self.extra_claims: dict = {}
        self.bad_signature = False
        self.token_status = 200
        self.discovery_redirect = False
        self.jwks_requests = 0
        self.token_requests: list[dict[str, str]] = []
        self.id_token_override: str | None = None

    @property
    def authorization_endpoint(self) -> str:
        return f"{self.issuer}/authorize"

    @property
    def token_endpoint(self) -> str:
        return f"{self.issuer}/token"

    @property
    def jwks_uri(self) -> str:
        return f"{self.issuer}/jwks"

    def discovery(self) -> dict:
        return {
            "issuer": self.issuer,
            "authorization_endpoint": self.authorization_endpoint,
            "token_endpoint": self.token_endpoint,
            "jwks_uri": self.jwks_uri,
            "response_types_supported": ["code"],
            "code_challenge_methods_supported": ["S256"],
        }

    def make_id_token(self) -> str:
        now = int(time.time())
        claims = {
            "iss": self.issuer,
            "aud": CLIENT_ID,
            "azp": CLIENT_ID,
            "sub": "idp-subject-1",
            "email": "alice@example.com",
            "email_verified": True,
            "name": "Alice",
            "iat": now,
            "exp": now + 600,
            "nonce": self.nonce,
        }
        claims.update(self.extra_claims)
        claims = {key: value for key, value in claims.items() if value is not None}
        key = self.other_key if self.bad_signature else self.private_key
        return jwt.encode(claims, key, algorithm=self.algorithm, headers={"kid": self.kid})

    def __call__(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == f"{self.issuer}/.well-known/openid-configuration":
            if self.discovery_redirect:
                return httpx.Response(302, headers={"location": "https://evil.example.com"})
            return httpx.Response(200, json=self.discovery())
        if url == self.jwks_uri:
            self.jwks_requests += 1
            return httpx.Response(200, json={"keys": [self.jwk]})
        if url == self.token_endpoint:
            parsed = {
                key: values[0] for key, values in parse_qs(request.content.decode("utf-8")).items()
            }
            self.token_requests.append(parsed)
            if self.token_status != 200:
                return httpx.Response(self.token_status, json={"error": "invalid_grant"})
            token = self.id_token_override or self.make_id_token()
            return httpx.Response(
                200,
                json={"access_token": "at", "token_type": "Bearer", "id_token": token},
            )
        return httpx.Response(404)


def _base_url(path: str) -> str:
    return f"/api/v1{path}"


@pytest.fixture
def idp() -> MockIdP:
    return MockIdP()


@pytest.fixture(autouse=True)
def _isolate_sso_process_state():
    """每个用例前后清空 SSO 进程级缓存（discovery/JWKS/强刷节流/限流桶）。

    这些缓存是**进程级**单例（生产正确：一个进程一份）。测试进程若不在用例
    边界清理，前一个用例的 MockIdP/JWKS/限流桶会泄漏给下一个用例，表现为
    「单跑绿、合并跑红」的顺序依赖。用例内另用全新 SQLite/FakeRedis/client。
    """
    sso_service.reset_caches()
    yield
    sso_service.reset_caches()


@pytest.fixture
async def api(monkeypatch, idp):
    monkeypatch.setattr(settings, "SSO_ENABLED", True)
    monkeypatch.setattr(settings, "SSO_ENCRYPTION_KEY", sso_service.Fernet.generate_key().decode())
    monkeypatch.setattr(settings, "PUBLIC_BASE_URL", PUBLIC_BASE)
    monkeypatch.setattr(settings, "FRONTEND_URL", FRONTEND)
    monkeypatch.setattr(settings, "SSO_ALLOWED_ISSUERS", "")
    sso_service.reset_caches()

    fake_redis = FakeRedis()

    async def _fake_get_redis():
        return fake_redis

    monkeypatch.setattr("app.core.redis.get_redis", _fake_get_redis)
    monkeypatch.setattr(sso_service, "redis_client", fake_redis)
    idp_servers = [idp]

    def _dispatch(request: httpx.Request) -> httpx.Response:
        for server in idp_servers:
            if str(request.url).startswith(server.issuer):
                return server(request)
        return httpx.Response(404)

    monkeypatch.setattr(sso_service, "HTTP_TRANSPORT", httpx.MockTransport(_dispatch))

    async def _fake_resolve(host: str, port: int = 443) -> list[str]:
        return ["93.184.216.34"]

    monkeypatch.setattr(sso_service, "_resolve_host_ips", _fake_resolve)
    monkeypatch.setattr(sso_service, "RATE_LIMIT_PER_MINUTE", 1000)

    audit_calls: list[dict] = []

    async def _fake_audit(**kwargs):
        audit_calls.append(kwargs)

    monkeypatch.setattr(audit_service, "log_activity", _fake_audit)

    from app.main import app

    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)

    async with factory() as session:
        session.add(
            User(
                id=1,
                username="admin",
                email="admin@example.com",
                hashed_password="x",
                organization_id=None,
                role="user",
                is_superuser=True,
                is_active=True,
            )
        )
        session.add(Organization(id=ORG_ID, name="Acme", owner_id=1))
        await session.commit()

    admin = SimpleNamespace(
        id=1,
        username="admin",
        organization_id=ORG_ID,
        is_superuser=True,
        is_active=True,
        role="user",
    )

    async def _override_db():
        async with factory() as session:
            yield session

    app.dependency_overrides[get_db] = _override_db
    app.dependency_overrides[get_current_user] = lambda: admin
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(
        transport=transport, base_url="http://test", follow_redirects=False
    ) as client:
        yield SimpleNamespace(
            client=client,
            factory=factory,
            app=app,
            idp=idp,
            redis=fake_redis,
            audit_calls=audit_calls,
            add_idp=idp_servers.append,
        )
    app.dependency_overrides.clear()
    await engine.dispose()
    fake_redis.clear()


async def _configure(api, **overrides) -> httpx.Response:
    payload = {
        "issuer": ISSUER,
        "client_id": CLIENT_ID,
        "client_secret": "super-secret-value",
        "enabled": True,
        "domains": ["example.com"],
    }
    payload.update(overrides)
    return await api.client.put(_base_url(f"/organizations/{ORG_ID}/sso"), json=payload)


async def _start(api, *, return_to: str | None = None):
    params = {"org": ORG_ID}
    if return_to is not None:
        params["return_to"] = return_to
    response = await api.client.get(_base_url("/auth/sso/start"), params=params)
    assert response.status_code == 302, response.text
    location = urlsplit(response.headers["location"])
    query = parse_qs(location.query)
    return response, location, query


async def _callback(api, *, state: str, code: str = "auth-code", cookie: str | None = None):
    headers = {}
    # 默认携带与 state 匹配的 cookie（真实浏览器由 HttpOnly cookie 自动携带；
    # httpx 对单标签主机名的 cookiejar 行为与浏览器不同，这里显式构造）。
    header_cookie = state if cookie is None else cookie
    if header_cookie:
        headers["cookie"] = f"{sso_service.STATE_COOKIE_NAME}={header_cookie}"
    return await api.client.get(
        _base_url("/auth/sso/callback"),
        params={"code": code, "state": state},
        headers=headers,
    )


def _redirect_error(response: httpx.Response) -> str:
    assert response.status_code == 302, response.text
    query = parse_qs(urlsplit(response.headers["location"]).query)
    return (query.get("error") or [""])[0]


def _start_error(response: httpx.Response) -> str:
    assert response.status_code == 302, response.text
    query = parse_qs(urlsplit(response.headers["location"]).query)
    return (query.get("sso_error") or [""])[0]


def _redirect_code(response: httpx.Response) -> str | None:
    assert response.status_code == 302, response.text
    query = parse_qs(urlsplit(response.headers["location"]).query)
    return (query.get("code") or [None])[0]


def _cookie_value(response: httpx.Response, name: str) -> str | None:
    for header in response.headers.get_list("set-cookie"):
        if header.startswith(f"{name}="):
            return header.split(";", 1)[0].split("=", 1)[1]
    return None


async def _exchange(api, code: str, binding: str | None):
    headers = {"cookie": f"{sso_service.EXCHANGE_COOKIE_NAME}={binding}"} if binding else {}
    return await api.client.post(
        _base_url("/auth/sso/exchange"), json={"code": code}, headers=headers
    )


async def _login_once(api, *, return_to: str | None = None) -> dict:
    start_response, _location, start_query = await _start(api, return_to=return_to)
    api.idp.nonce = start_query["nonce"][0]
    assert start_query["code_challenge_method"] == ["S256"]
    state = start_query["state"][0]
    callback_response = await _callback(api, state=state)
    code = _redirect_code(callback_response)
    assert code, callback_response.headers.get("location")
    binding = _cookie_value(callback_response, sso_service.EXCHANGE_COOKIE_NAME)
    assert binding
    exchange_response = await _exchange(api, code, binding)
    assert exchange_response.status_code == 200, exchange_response.text
    return exchange_response.json()["data"]


async def _user_rows(api) -> list[User]:
    async with api.factory() as session:
        return list((await session.execute(select(User).order_by(User.id))).scalars())


# ── 管理面：secret / issuer / 域名 ───────────────────────────────────


async def test_management_put_get_masks_secret_and_audits(api, caplog):
    response = await _configure(api)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["configured"] is True
    assert body["client_secret_set"] is True
    assert body["domains"] == ["example.com"]
    assert "super-secret-value" not in response.text
    assert "secret_ciphertext" not in response.text

    get_response = await api.client.get(_base_url(f"/organizations/{ORG_ID}/sso"))
    assert get_response.status_code == 200
    assert "super-secret-value" not in get_response.text
    assert "secret_ciphertext" not in get_response.text
    assert get_response.json()["client_secret_set"] is True

    async with api.factory() as session:
        config = (
            await session.execute(
                select(OrganizationSsoConfig).where(OrganizationSsoConfig.organization_id == ORG_ID)
            )
        ).scalar_one()
        assert config.secret_ciphertext != "super-secret-value"
        assert sso_service.decrypt_secret(config.secret_ciphertext) == "super-secret-value"
        ciphertext = config.secret_ciphertext

    # 任何响应都不得回显密文本身（不只是明文）。
    assert ciphertext not in response.text
    assert ciphertext not in get_response.text
    assert api.audit_calls, "配置写入必须审计"
    assert "super-secret-value" not in json.dumps(api.audit_calls, default=str)
    assert "super-secret-value" not in caplog.text

    # 二次 PUT 不带 secret：保留旧密文（写-only 语义）。
    response = await _configure(api, client_secret=None, enabled=False)
    assert response.status_code == 200
    async with api.factory() as session:
        config = (
            await session.execute(
                select(OrganizationSsoConfig).where(OrganizationSsoConfig.organization_id == ORG_ID)
            )
        ).scalar_one()
        assert sso_service.decrypt_secret(config.secret_ciphertext) == "super-secret-value"
        assert config.enabled is False


async def test_management_rejects_bad_issuer_and_allowlist(api, monkeypatch):
    for bad in [
        "http://idp.example.com",
        "https://127.0.0.1",
        "https://169.254.169.254",
        "https://user:pass@idp.example.com",
        "https://idp.example.com?x=1",
    ]:
        response = await _configure(api, issuer=bad)
        assert response.status_code == 400, (bad, response.text)

    monkeypatch.setattr(settings, "SSO_ALLOWED_ISSUERS", "https://other.example.com")
    response = await _configure(api)
    assert response.status_code == 400
    assert "issuer_not_allowed" in response.text

    monkeypatch.setattr(settings, "SSO_ALLOWED_ISSUERS", ISSUER)
    response = await _configure(api)
    assert response.status_code == 200


async def test_management_rejects_localhost_and_nat64_issuer(api, monkeypatch):
    for bad in [
        "https://localhost",
        "https://127.0.0.1",
        "https://[64:ff9b::8.8.8.8]",
        "https://[64:ff9b::127.0.0.1]",
        "https://[::ffff:127.0.0.1]",
    ]:
        response = await _configure(api, issuer=bad)
        assert response.status_code == 400, (bad, response.text)

    # 显式本地测试开关才允许 localhost（默认关闭，生产必须 HTTPS）。
    monkeypatch.setattr(settings, "SSO_ALLOW_LOCALHOST", True)
    response = await _configure(api, issuer="https://localhost")
    assert response.status_code == 200, response.text


async def test_management_domain_crud_and_cross_config_conflict(api):
    assert (await _configure(api, domains=["example.com"])).status_code == 200

    add = await api.client.post(
        _base_url(f"/organizations/{ORG_ID}/sso/domains"),
        json={"domain": "Sub.Example.com"},
    )
    assert add.status_code == 200
    # 精确等值而非子串包含：避免 CodeQL URL 子串清洗告警。
    assert add.json()["domains"] == ["example.com", "sub.example.com"]

    removed = await api.client.delete(
        _base_url(f"/organizations/{ORG_ID}/sso/domains/sub.example.com")
    )
    assert removed.status_code == 200
    assert removed.json()["domains"] == ["example.com"]

    # 全局唯一：另一组织不能复用同一域名。
    async with api.factory() as session:
        session.add(Organization(id=2, name="Other", owner_id=1))
        await session.commit()
    response = await api.client.put(
        _base_url("/organizations/2/sso"),
        json={
            "issuer": ISSUER,
            "client_id": "other-client",
            "client_secret": "other-secret",
            "enabled": True,
            "domains": ["example.com"],
        },
    )
    assert response.status_code == 400
    assert "domain_conflict" in response.text


async def test_management_requires_admin_and_global_enable(api, monkeypatch):
    monkeypatch.setattr(settings, "SSO_ENABLED", False)
    response = await api.client.get(_base_url(f"/organizations/{ORG_ID}/sso"))
    assert response.status_code == 200
    assert response.json()["available"] is False
    assert response.json()["configured"] is False

    # 写操作关闭时仍 fail-closed 503（绝不接受 secret 写入）。
    put_disabled = await _configure(api)
    assert put_disabled.status_code == 503
    assert put_disabled.json()["error_code"] == "SSO_DISABLED"

    monkeypatch.setattr(settings, "SSO_ENABLED", True)
    api.app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(
        id=2,
        username="member",
        organization_id=ORG_ID,
        is_superuser=False,
        is_active=True,
        role="user",
    )
    response = await api.client.get(_base_url(f"/organizations/{ORG_ID}/sso"))
    assert response.status_code == 403


# ── start / callback / exchange 主路径 ──────────────────────────────


async def test_happy_path_start_callback_exchange_and_jit(api):
    assert (await _configure(api)).status_code == 200

    start_response, location, query = await _start(api, return_to="/dashboard")
    assert location.scheme == "https"
    # hostname 精确比较（不含端口/用户信息），避免 URL 子串判定。
    assert location.hostname == "idp.example.com"
    assert query["response_type"] == ["code"]
    assert query["client_id"] == [CLIENT_ID]
    assert query["code_challenge_method"] == ["S256"]
    assert query["redirect_uri"] == [f"{PUBLIC_BASE}/api/v1/auth/sso/callback"]
    assert "state" in query and "nonce" in query and "code_challenge" in query
    cookie = start_response.headers.get("set-cookie", "")
    assert sso_service.STATE_COOKIE_NAME in cookie
    assert "HttpOnly" in cookie
    assert "SameSite=lax" in cookie

    api.idp.nonce = query["nonce"][0]
    state = query["state"][0]
    callback_response = await _callback(api, state=state, code="the-code")
    frontend_location = urlsplit(callback_response.headers["location"])
    assert frontend_location.hostname == "localhost"
    assert frontend_location.port == 5173
    frontend_query = parse_qs(frontend_location.query)
    code = frontend_query["code"][0]
    assert "access_token" not in callback_response.headers["location"]
    assert frontend_query["return_to"] == ["/dashboard"]
    # code exchange 必须带上 PKCE verifier 与固定 redirect_uri。
    sent = api.idp.token_requests[-1]
    assert sent["grant_type"] == "authorization_code"
    assert sent["code"] == "the-code"
    assert sent["code_verifier"]
    assert sent["redirect_uri"] == f"{PUBLIC_BASE}/api/v1/auth/sso/callback"
    assert sent["client_secret"] == "super-secret-value"
    # PKCE：authorization 请求里的 challenge 必须等于 S256(verifier)。
    expected_challenge = (
        base64.urlsafe_b64encode(hashlib.sha256(sent["code_verifier"].encode("ascii")).digest())
        .rstrip(b"=")
        .decode("ascii")
    )
    assert query["code_challenge"] == [expected_challenge]

    exchange_binding = _cookie_value(callback_response, sso_service.EXCHANGE_COOKIE_NAME)
    assert exchange_binding, "callback must bind the one-time code to this browser"
    assert "HttpOnly" in callback_response.headers.get("set-cookie", "")

    exchange_response = await _exchange(api, code, exchange_binding)
    assert exchange_response.status_code == 200, exchange_response.text
    data = exchange_response.json()["data"]
    assert data["access_token"] and data["refresh_token"]
    assert data["user_info"]["email"] == "alice@example.com"
    assert data["user_info"]["role"] == "user"
    assert data["user_info"]["is_superuser"] is False

    users = await _user_rows(api)
    jit_users = [user for user in users if user.email == "alice@example.com"]
    assert len(jit_users) == 1
    created = jit_users[0]
    assert created.organization_id == ORG_ID
    assert created.role == "user"
    assert created.is_superuser is False
    assert created.hashed_password.startswith("$2")
    assert created.hashed_password != "super-secret-value"
    assert created.last_login_at is not None

    async with api.factory() as session:
        identity = (
            await session.execute(
                select(UserSsoIdentity).where(UserSsoIdentity.user_id == created.id)
            )
        ).scalar_one()
        assert identity.subject == "idp-subject-1"
        assert identity.issuer == ISSUER
        membership = (
            await session.execute(
                select(user_organization.c.user_id).where(
                    user_organization.c.user_id == created.id,
                    user_organization.c.organization_id == ORG_ID,
                )
            )
        ).first()
        assert membership is not None
        role_rows = (
            await session.execute(
                select(user_organization_role_association.c.role_id).where(
                    user_organization_role_association.c.user_id == created.id
                )
            )
        ).first()
        assert role_rows is None, "JIT 用户不得获得任何组织角色"

    # 一次性 code：第二次 exchange 必须 401。
    replay = await _exchange(api, code, exchange_binding)
    assert replay.status_code == 401
    assert [call["action"] for call in api.audit_calls] == [
        "update_organization_sso",
        "sso_login",
    ] or "sso_login" in [call["action"] for call in api.audit_calls]


async def test_second_login_reuses_identity_and_user(api):
    assert (await _configure(api)).status_code == 200
    first = await _login_once(api)
    second = await _login_once(api)
    assert first["user_info"]["id"] == second["user_info"]["id"]
    users = await _user_rows(api)
    assert len([user for user in users if user.email == "alice@example.com"]) == 1


async def test_identity_reuse_ignores_changed_email_claim(api):
    assert (await _configure(api)).status_code == 200
    first = await _login_once(api)
    api.idp.extra_claims = {"email": "renamed@example.com"}
    second = await _login_once(api)
    assert first["user_info"]["id"] == second["user_info"]["id"]


async def test_issuer_rotation_cannot_reuse_old_identity(api):
    """原地轮换 issuer 后，新 IdP 声称旧 sub 不能命中旧用户（B1）。"""
    assert (await _configure(api)).status_code == 200
    first = await _login_once(api)
    old_user_id = first["user_info"]["id"]

    idp2 = MockIdP()
    idp2.issuer = "https://idp2.example.com"
    api.add_idp(idp2)

    rotated = await _configure(api, issuer=idp2.issuer)
    assert rotated.status_code == 200, rotated.text

    _start_response, _location, query = await _start(api)
    idp2.nonce = query["nonce"][0]
    response = await _callback(api, state=query["state"][0])
    # 新 issuer 的旧 sub 走 email 冲突保护，而不是冒用旧用户。
    assert _redirect_error(response) == "email_conflict"

    async with api.factory() as session:
        identities = list((await session.execute(select(UserSsoIdentity))).scalars())
        assert len(identities) == 1
        assert identities[0].issuer == ISSUER
        assert identities[0].user_id == old_user_id
        users = list(
            (await session.execute(select(User).where(User.email == "alice@example.com"))).scalars()
        )
        assert len(users) == 1 and users[0].id == old_user_id


async def test_identity_reuse_requires_domain_still_allowed(api):
    assert (await _configure(api)).status_code == 200
    await _login_once(api)

    revoked = await _configure(api, domains=[])
    assert revoked.status_code == 200

    _start_response, _location, query = await _start(api)
    api.idp.nonce = query["nonce"][0]
    response = await _callback(api, state=query["state"][0])
    assert _redirect_error(response) == "email_domain_not_allowed"


async def test_identity_reuse_requires_org_membership(api):
    assert (await _configure(api)).status_code == 200
    first = await _login_once(api)
    user_id = first["user_info"]["id"]

    async with api.factory() as session:
        await session.execute(
            delete(user_organization).where(user_organization.c.user_id == user_id)
        )
        await session.commit()

    _start_response, _location, query = await _start(api)
    api.idp.nonce = query["nonce"][0]
    response = await _callback(api, state=query["state"][0])
    assert _redirect_error(response) == "membership_revoked"


async def test_real_org_admin_rbac_allows_management(api):
    """非超管、仅持 OrgAdmin 组织角色的用户可管理 SSO（真实 RBAC 判定）。"""
    async with api.factory() as session:
        session.add(
            User(
                id=2,
                username="orgadmin",
                email="orgadmin@example.com",
                hashed_password="x",
                organization_id=ORG_ID,
                role="user",
                is_superuser=False,
                is_active=True,
            )
        )
        session.add(Role(id=1, name="OrgAdmin", is_system_role=True))
        await session.commit()
        await session.execute(
            user_organization_role_association.insert().values(
                user_id=2, organization_id=ORG_ID, role_id=1
            )
        )
        await session.commit()

    api.app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(
        id=2,
        username="orgadmin",
        organization_id=ORG_ID,
        is_superuser=False,
        is_active=True,
        role="user",
    )
    response = await api.client.get(_base_url(f"/organizations/{ORG_ID}/sso"))
    assert response.status_code == 200, response.text
    assert (await _configure(api)).status_code == 200


# ── 负测：state / nonce / 签名 / aud / azp / exp / alg / 域名 ─────────


async def test_state_cookie_binding_and_replay(api):
    assert (await _configure(api)).status_code == 200
    _start_response, _location, query = await _start(api)
    api.idp.nonce = query["nonce"][0]
    state = query["state"][0]

    wrong_cookie = await _callback(api, state=state, cookie="not-the-state")
    assert _redirect_error(wrong_cookie) == "sso_state_invalid"

    # 错误 cookie 不消费 state：正确 cookie 仍可完成。
    good = await _callback(api, state=state)
    code = _redirect_code(good)
    assert code

    replay = await _callback(api, state=state, cookie=state)
    assert _redirect_error(replay) == "state_invalid"

    # 一次性前端 code 已在上一步被 successful callback 签发，这里只确认 state 被消费。
    binding = _cookie_value(good, sso_service.EXCHANGE_COOKIE_NAME)
    exchange = await _exchange(api, code, binding)
    assert exchange.status_code == 200


@pytest.mark.parametrize(
    ("change", "expected"),
    [
        ({"nonce": "wrong-nonce"}, "nonce_invalid"),
        ({"aud": "other-client"}, "audience_invalid"),
        ({"azp": "other-client"}, "azp_invalid"),
        ({"aud": [CLIENT_ID, "other-client"], "azp": None}, "azp_required"),
        ({"iss": "https://evil.example.com"}, "issuer_invalid"),
        ({"exp": int(time.time()) - 60}, "token_expired"),
    ],
    ids=["nonce", "aud", "azp", "azp-required", "iss", "exp"],
)
async def test_id_token_claim_negatives(api, change, expected):
    assert (await _configure(api)).status_code == 200
    _start_response, _location, query = await _start(api)
    api.idp.nonce = query["nonce"][0]
    api.idp.extra_claims = change
    response = await _callback(api, state=query["state"][0])
    assert _redirect_error(response) == expected
    assert (await _user_rows(api)) == [] or all(
        user.email != "alice@example.com" for user in await _user_rows(api)
    )


async def test_bad_signature_and_algorithm_rejected(api):
    assert (await _configure(api)).status_code == 200
    _start_response, _location, query = await _start(api)
    api.idp.nonce = query["nonce"][0]
    api.idp.bad_signature = True
    assert _redirect_error(await _callback(api, state=query["state"][0])) == "signature_invalid"

    # HS256（共享密钥）必须在 JWKS 之前被显式拒绝；none 同理。
    _start_response, _location, query = await _start(api)
    api.idp.nonce = query["nonce"][0]
    api.idp.bad_signature = False
    api.idp.id_token_override = jwt.encode(
        {"sub": "s", "nonce": api.idp.nonce}, "shared-secret", algorithm="HS256"
    )
    assert _redirect_error(await _callback(api, state=query["state"][0])) == "algorithm_not_allowed"


async def test_email_verification_and_domain_gate(api):
    assert (await _configure(api)).status_code == 200

    _start_response, _location, query = await _start(api)
    api.idp.nonce = query["nonce"][0]
    api.idp.extra_claims = {"email_verified": False}
    assert _redirect_error(await _callback(api, state=query["state"][0])) == "email_unverified"

    _start_response, _location, query = await _start(api)
    api.idp.nonce = query["nonce"][0]
    api.idp.extra_claims = {"email": "alice@other-domain.com"}
    assert (
        _redirect_error(await _callback(api, state=query["state"][0])) == "email_domain_not_allowed"
    )
    assert all(user.email != "alice@other-domain.com" for user in await _user_rows(api))


async def test_email_conflict_does_not_auto_link(api):
    async with api.factory() as session:
        existing = User(
            id=50,
            username="alice-local",
            email="alice@example.com",
            hashed_password=auth_service.hash_password("ExistingPass1!"),
            organization_id=ORG_ID,
            role="user",
            is_active=True,
        )
        session.add(existing)
        await session.commit()

    assert (await _configure(api)).status_code == 200
    _start_response, _location, query = await _start(api)
    api.idp.nonce = query["nonce"][0]
    response = await _callback(api, state=query["state"][0])
    assert _redirect_error(response) == "email_conflict"

    async with api.factory() as session:
        users = list((await session.execute(select(User))).scalars())
        assert len(users) == 2  # admin + existing user，没有新建
        existing = await session.get(User, 50)
        assert existing.hashed_password.startswith("$2")
        assert auth_service.verify_password("ExistingPass1!", existing.hashed_password)
        identities = list((await session.execute(select(UserSsoIdentity))).scalars())
        assert identities == []


async def test_jit_ignores_idp_privilege_claims(api):
    assert (await _configure(api)).status_code == 200
    _start_response, _location, query = await _start(api)
    api.idp.nonce = query["nonce"][0]
    api.idp.extra_claims = {
        "role": "admin",
        "is_superuser": True,
        "groups": ["OrgAdmin", "admins"],
        "realm_access": {"roles": ["admin"]},
    }
    response = await _callback(api, state=query["state"][0])
    code = _redirect_code(response)
    binding = _cookie_value(response, sso_service.EXCHANGE_COOKIE_NAME)
    exchange = await _exchange(api, code, binding)
    assert exchange.status_code == 200
    info = exchange.json()["data"]["user_info"]
    assert info["role"] == "user"
    assert info["is_superuser"] is False

    async with api.factory() as session:
        user = (
            await session.execute(select(User).where(User.email == "alice@example.com"))
        ).scalar_one()
        assert user.role == "user"
        assert user.is_superuser is False


async def test_allowlist_tightened_after_save_blocks_start(api, monkeypatch):
    assert (await _configure(api)).status_code == 200
    monkeypatch.setattr(settings, "SSO_ALLOWED_ISSUERS", "https://other.example.com")
    response = await api.client.get(_base_url("/auth/sso/start"), params={"org": ORG_ID})
    assert response.status_code == 302
    assert _start_error(response) == "issuer_not_allowed"


async def test_discovery_redirect_rejected(api):
    assert (await _configure(api)).status_code == 200
    api.idp.discovery_redirect = True
    response = await api.client.get(_base_url("/auth/sso/start"), params={"org": ORG_ID})
    assert response.status_code == 302, response.text
    assert _start_error(response) == "sso_unavailable"
    assert "idp_redirect_rejected" not in response.headers["location"]


async def test_unknown_kid_forces_limited_refresh(api):
    assert (await _configure(api)).status_code == 200
    async with api.factory() as session:
        config = (
            await session.execute(
                select(OrganizationSsoConfig).where(OrganizationSsoConfig.organization_id == ORG_ID)
            )
        ).scalar_one()
        # 先让 JWKS 进缓存。
        await sso_service.discover(config.issuer)
        await sso_service.verify_id_token(
            jwt.encode(
                {
                    "iss": ISSUER,
                    "aud": CLIENT_ID,
                    "azp": CLIENT_ID,
                    "sub": "s",
                    "nonce": "n",
                    "iat": int(time.time()),
                    "exp": int(time.time()) + 60,
                },
                api.idp.private_key,
                algorithm="RS256",
                headers={"kid": api.idp.kid},
            ),
            config=config,
            nonce="n",
            jwks_uri=api.idp.jwks_uri,
        )
        baseline = api.idp.jwks_requests
        unknown = jwt.encode(
            {
                "iss": ISSUER,
                "aud": CLIENT_ID,
                "sub": "s",
                "nonce": "n",
                "iat": int(time.time()),
                "exp": int(time.time()) + 60,
            },
            api.idp.private_key,
            algorithm="RS256",
            headers={"kid": "unknown-kid"},
        )
        with pytest.raises(sso_service.SsoAuthError) as first:
            await sso_service.verify_id_token(
                unknown, config=config, nonce="n", jwks_uri=api.idp.jwks_uri
            )
        assert first.value.code == "unknown_kid"
        after_first = api.idp.jwks_requests
        assert after_first == baseline + 1, "unknown kid 必须强制刷新一次 JWKS"

        with pytest.raises(sso_service.SsoAuthError):
            await sso_service.verify_id_token(
                unknown, config=config, nonce="n", jwks_uri=api.idp.jwks_uri
            )
        assert api.idp.jwks_requests == after_first, "30 秒内不得再次强制刷新"


# ── SSRF 出站边界（m32/m30/m35）─────────────────────────────────────


async def test_outbound_client_does_not_follow_redirects(monkeypatch):
    """m32：客户端必须 follow_redirects=False；302 到元数据目标不得跟随。"""
    monkeypatch.setattr(sso_service, "HTTP_TRANSPORT", None)
    client = sso_service._new_client()
    assert client.follow_redirects is False
    await client.aclose()

    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        return httpx.Response(302, headers={"location": "http://169.254.169.254/latest/meta-data"})

    async def _fake_resolve(host: str, port: int = 443) -> list[str]:
        return ["93.184.216.34"]

    monkeypatch.setattr(sso_service, "HTTP_TRANSPORT", httpx.MockTransport(handler))
    monkeypatch.setattr(sso_service, "_resolve_host_ips", _fake_resolve)

    with pytest.raises(sso_service.SsoUnavailableError) as exc:
        await sso_service._get_json(
            "https://idp.example.com/.well-known/openid-configuration",
            max_bytes=1024,
        )
    assert exc.value.code == "idp_redirect_rejected"
    assert calls == ["https://idp.example.com/.well-known/openid-configuration"]


@pytest.mark.parametrize("address", ["10.0.0.5", "169.254.169.254", "127.0.0.1"])
async def test_dns_private_resolution_rejected(monkeypatch, address):
    """m30：DNS 解析到私网/元数据地址时，discovery 必须在发出请求前拒绝。"""
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        return httpx.Response(200, json={})

    async def _fake_resolve(host: str, port: int = 443) -> list[str]:
        return [address]

    monkeypatch.setattr(sso_service, "HTTP_TRANSPORT", httpx.MockTransport(handler))
    monkeypatch.setattr(sso_service, "_resolve_host_ips", _fake_resolve)

    with pytest.raises(sso_service.SsoValidationError) as exc:
        await sso_service.discover("https://idp.example.com")
    assert exc.value.code == "issuer_private_address"
    assert calls == [], "私网解析必须在任何外呼之前拒绝"


async def test_discovery_issuer_mismatch_rejected(monkeypatch):
    """m35：discovery 文档的 issuer 与配置不一致必须拒绝。"""
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        return httpx.Response(
            200,
            json={
                "issuer": "https://evil.example.com",
                "authorization_endpoint": "https://idp.example.com/authorize",
                "token_endpoint": "https://idp.example.com/token",
                "jwks_uri": "https://idp.example.com/jwks",
            },
        )

    async def _fake_resolve(host: str, port: int = 443) -> list[str]:
        return ["93.184.216.34"]

    monkeypatch.setattr(sso_service, "HTTP_TRANSPORT", httpx.MockTransport(handler))
    monkeypatch.setattr(sso_service, "_resolve_host_ips", _fake_resolve)

    with pytest.raises(sso_service.SsoConfigError) as exc:
        await sso_service.discover("https://idp.example.com")
    assert exc.value.code == "issuer_mismatch"
    assert len(calls) == 1


# ── return_to / 限流 / disabled ─────────────────────────────────────


async def test_return_to_whitelist(api):
    assert (await _configure(api)).status_code == 200

    for bad in ["https://evil.example.com/x", "//evil.example.com", "/%2f%2fevil.example.com"]:
        response = await api.client.get(
            _base_url("/auth/sso/start"), params={"org": ORG_ID, "return_to": bad}
        )
        assert response.status_code == 302, (bad, response.text)
        assert _start_error(response) == "sso_invalid_request", bad

    _start_response, _location, query = await _start(api, return_to=f"{FRONTEND}/dashboard?tab=1")
    api.idp.nonce = query["nonce"][0]
    response = await _callback(api, state=query["state"][0])
    assert response.status_code == 302
    return_to = parse_qs(urlsplit(response.headers["location"]).query)["return_to"][0]
    assert return_to == "/dashboard?tab=1"


async def test_rate_limit_enforced(api, monkeypatch):
    monkeypatch.setattr(sso_service, "RATE_LIMIT_PER_MINUTE", 1)
    first = await api.client.get(_base_url("/auth/sso/start"), params={"org": ORG_ID})
    # 未配置也会消耗配额（限流先于配置查询），但仍是浏览器可读的 302 错误页。
    assert first.status_code == 302
    assert _start_error(first) == "sso_not_configured"
    second = await api.client.get(_base_url("/auth/sso/start"), params={"org": ORG_ID})
    assert second.status_code == 302
    assert _start_error(second) == "sso_rate_limited"


async def test_exchange_requires_browser_binding(api):
    """只拿到回调 URL/code 的第三方（无绑定 cookie）不能兑换 token。"""
    assert (await _configure(api)).status_code == 200
    _start_response, _location, query = await _start(api)
    api.idp.nonce = query["nonce"][0]
    callback_response = await _callback(api, state=query["state"][0])
    code = _redirect_code(callback_response)
    binding = _cookie_value(callback_response, sso_service.EXCHANGE_COOKIE_NAME)
    assert code and binding

    # httpx 测试客户端会携带 callback 写入的 cookie；用全新客户端模拟只拿到 URL 的攻击者。
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=api.app, raise_app_exceptions=False),
        base_url="http://test",
    ) as attacker:
        stolen = await attacker.post(_base_url("/auth/sso/exchange"), json={"code": code})
    assert stolen.status_code == 401, "无绑定 cookie 必须拒绝"
    wrong = await _exchange(api, code, "not-the-binding")
    assert wrong.status_code == 401, "错误绑定 cookie 必须拒绝"
    assert "access_token" not in stolen.text
    assert "access_token" not in wrong.text


async def test_callback_rate_limit_and_non_ascii_state_are_not_500(api, monkeypatch):
    # 非 ASCII state：按字节比较，必须 302 错误页而不是 compare_digest TypeError→500。
    response = await api.client.get(
        _base_url("/auth/sso/callback"),
        params={"code": "x", "state": "状态"},
        headers={"cookie": f"{sso_service.STATE_COOKIE_NAME}=ascii"},
    )
    assert response.status_code == 302
    assert _redirect_error(response) == "sso_state_invalid"

    monkeypatch.setattr(sso_service, "RATE_LIMIT_PER_MINUTE", 1)
    first = await api.client.get(_base_url("/auth/sso/callback"))
    assert first.status_code == 302
    second = await api.client.get(_base_url("/auth/sso/callback"))
    assert second.status_code == 302
    assert _redirect_error(second) == "sso_rate_limited"


async def test_management_disabled_still_requires_rbac(api, monkeypatch):
    monkeypatch.setattr(settings, "SSO_ENABLED", False)
    api.app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(
        id=2,
        username="member",
        organization_id=ORG_ID,
        is_superuser=False,
        is_active=True,
        role="user",
    )
    response = await api.client.get(_base_url(f"/organizations/{ORG_ID}/sso"))
    assert response.status_code == 403


async def test_public_endpoints_disabled_are_browser_readable(api, monkeypatch):
    monkeypatch.setattr(settings, "SSO_ENABLED", False)
    start = await api.client.get(_base_url("/auth/sso/start"), params={"org": ORG_ID})
    assert start.status_code == 302
    assert _start_error(start) == "sso_disabled"
    callback = await api.client.get(
        _base_url("/auth/sso/callback"), params={"code": "x", "state": "y"}
    )
    assert callback.status_code == 302
    assert _redirect_error(callback) == "sso_disabled"
    # exchange 是 XHR：保持 JSON 404。
    response = await api.client.post(_base_url("/auth/sso/exchange"), json={"code": "x"})
    assert response.status_code == 404


# ── 密码登录不回归 ──────────────────────────────────────────────────


async def test_password_login_still_works(api):
    async with api.factory() as session:
        session.add(
            User(
                id=60,
                username="password-user",
                email="password@example.com",
                hashed_password=auth_service.hash_password("Password123!"),
                organization_id=ORG_ID,
                role="user",
                is_active=True,
            )
        )
        await session.commit()

    response = await api.client.post(
        _base_url("/auth/login/json"),
        json={"username": "password-user", "password": "Password123!"},
    )
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["access_token"] and data["refresh_token"]
    assert data["user_info"]["username"] == "password-user"

    bad = await api.client.post(
        _base_url("/auth/login/json"),
        json={"username": "password-user", "password": "wrong"},
    )
    assert bad.status_code == 401


# ── 用例隔离自证：删掉 autouse 清理后这两条会红 ─────────────────────


def test_a_process_caches_can_be_polluted():
    """模拟上一用例遗留的进程级缓存（故意写入哨兵）。"""
    _CACHE_SENTINEL = "https://polluted.example"
    sso_service._DISCOVERY_CACHE[_CACHE_SENTINEL] = (float("inf"), {})
    sso_service._JWKS_CACHE[_CACHE_SENTINEL] = (float("inf"), {})
    sso_service._JWKS_FORCED_AT[_CACHE_SENTINEL] = 1.0
    sso_service._RATE_BUCKETS["sso:rl:start:polluted:1"] = (1, 1)
    sso_service._fernet_cache["polluted-key"] = object()  # type: ignore[assignment]


def test_b_process_caches_are_cleared_between_tests():
    """autouse 隔离 fixture 必须在下一个用例前清空全部哨兵。"""
    assert "https://polluted.example" not in sso_service._DISCOVERY_CACHE
    assert "https://polluted.example" not in sso_service._JWKS_CACHE
    assert "https://polluted.example" not in sso_service._JWKS_FORCED_AT
    assert "sso:rl:start:polluted:1" not in sso_service._RATE_BUCKETS
    assert "polluted-key" not in sso_service._fernet_cache

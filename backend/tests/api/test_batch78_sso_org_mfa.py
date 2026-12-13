"""批次七十八：SSO 兑换 + 组织 require_mfa 的受限会话组合。

三个独立断言面：
1. 兑换本身为未绑定成员签发带 ``mfa_enrollment_required`` 的受限 claim；
2. 受限 token 访问业务 API 403 MFA_ENROLLMENT_REQUIRED；
3. 通过 MFA 绑定端点完成 enroll 后，同一受限 token 立即放行业务 API。

变异点：SSO exchange 不把 ``enrollment_required`` 传给 ``_issue_login_tokens``
（或跳过组织强制判定）→ 测试 1/2/3 的红。
"""

from __future__ import annotations

import time

import httpx
import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

import app.models  # noqa: F401
from app.core.config import settings
from app.core.database import Base, get_db
from app.core.totp import code_at
from app.main import app
from app.models.organization import Organization, user_organization
from app.models.organization_settings import OrganizationSettings
from app.models.user import User
from app.services import identity_rate_limit, sso_service
from app.services.audit_service import audit_service
from app.services.auth_service import auth_service

BINDING = "batch78-browser-binding"


class _FakeRedis:
    """最小异步 Redis 替身：令牌黑名单 exists 查询。"""

    def __init__(self) -> None:
        self.values: dict[str, int] = {}

    async def exists(self, key: str) -> int:
        return 1 if key in self.values else 0

    async def get(self, key: str):
        return self.values.get(key)

    async def incr(self, key: str) -> int:
        self.values[key] = self.values.get(key, 0) + 1
        return self.values[key]

    async def expire(self, key: str, seconds: int) -> bool:
        return True

    async def delete(self, key: str) -> int:
        return 1 if self.values.pop(key, None) is not None else 0


@pytest.fixture()
async def sso_org_mfa_api(monkeypatch):
    from unittest.mock import AsyncMock

    from cryptography.fernet import Fernet

    monkeypatch.setattr(settings, "MFA_ENABLED", True)
    monkeypatch.setattr(settings, "MFA_ENCRYPTION_KEY", Fernet.generate_key().decode())
    monkeypatch.setattr(sso_service, "is_enabled", lambda: True)

    async def _noop(*_args, **_kwargs):
        return None

    monkeypatch.setattr(identity_rate_limit, "enforce", _noop)
    monkeypatch.setattr(sso_service, "enforce_rate_limit", _noop)
    monkeypatch.setattr(audit_service, "log_activity", AsyncMock())

    from app.core import redis as redis_module

    redis_module._holder._client = _FakeRedis()

    codes: dict[str, tuple[int, str | None, str]] = {}

    async def _peek(code: str):
        if code not in codes:
            raise sso_service.SsoAuthError("code_invalid")
        return codes[code]

    async def _consume(code: str):
        if code not in codes:
            raise sso_service.SsoAuthError("code_invalid")
        return codes.pop(code)

    monkeypatch.setattr(sso_service, "peek_frontend_code", _peek)
    monkeypatch.setattr(sso_service, "consume_frontend_code", _consume)

    engine = create_async_engine(
        "sqlite+aiosqlite://",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as session:
        session.add_all(
            [
                Organization(id=1, name="Org A", owner_id=10),
                User(
                    id=10,
                    username="alice",
                    email="alice@example.com",
                    hashed_password="x",
                    organization_id=1,
                    is_active=True,
                ),
            ]
        )
        await session.flush()
        await session.execute(
            user_organization.insert(),
            [{"user_id": 10, "organization_id": 1}],
        )
        session.add(OrganizationSettings(organization_id=1, require_mfa=True))
        await session.commit()

    async def _override_db():
        async with factory() as session:
            yield session

    app.dependency_overrides[get_db] = _override_db
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            client.cookies.set(sso_service.EXCHANGE_COOKIE_NAME, BINDING, path="/")
            yield {"client": client, "factory": factory, "codes": codes}
    finally:
        app.dependency_overrides.clear()
        redis_module._holder._client = None
        await engine.dispose()


async def _exchange(client, code: str) -> httpx.Response:
    return await client.post("/api/v1/auth/sso/exchange", json={"code": code})


async def _restricted_token(api) -> tuple[str, dict]:
    api["codes"]["code-alice"] = (10, None, BINDING)
    response = await _exchange(api["client"], "code-alice")
    assert response.status_code == 200, response.text
    payload = response.json()["data"]
    return payload["access_token"], payload


def _headers(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


async def test_sso_exchange_issues_restricted_claim_for_unenrolled_org_member(sso_org_mfa_api):
    api = sso_org_mfa_api
    token, payload = await _restricted_token(api)

    # user_info 与 JWT claim 都必须标记受限会话；一次性 code 已被消费。
    assert payload["user_info"]["mfa_enrollment_required"] is True
    claims = auth_service.verify_token(token)
    assert claims is not None
    assert claims.get("mfa_enrollment_required") is True
    assert "code-alice" not in api["codes"]


async def test_sso_restricted_session_blocks_business_api_but_allows_mfa_endpoints(
    sso_org_mfa_api,
):
    api = sso_org_mfa_api
    token, _payload = await _restricted_token(api)
    headers = _headers(token)

    business = await api["client"].get("/api/v1/notifications/", headers=headers)
    assert business.status_code == 403, business.text
    assert business.json()["error_code"] == "MFA_ENROLLMENT_REQUIRED"

    status = await api["client"].get("/api/v1/auth/mfa/status", headers=headers)
    assert status.status_code == 200, status.text


async def test_sso_restricted_session_lifts_after_enrollment(sso_org_mfa_api):
    api = sso_org_mfa_api
    token, _payload = await _restricted_token(api)
    headers = _headers(token)

    before = await api["client"].get("/api/v1/notifications/", headers=headers)
    assert before.status_code == 403

    enroll = await api["client"].post("/api/v1/auth/mfa/enroll", headers=headers)
    assert enroll.status_code == 200, enroll.text
    secret = enroll.json()["data"]["secret"]
    verify = await api["client"].post(
        "/api/v1/auth/mfa/verify",
        headers=headers,
        json={"code": code_at(secret, time.time())},
    )
    assert verify.status_code == 200, verify.text

    after = await api["client"].get("/api/v1/notifications/", headers=headers)
    assert after.status_code == 200, after.text
    me = await api["client"].get("/api/v1/auth/me", headers=headers)
    assert me.status_code == 200
    assert me.json()["data"]["mfa_enrollment_required"] is False

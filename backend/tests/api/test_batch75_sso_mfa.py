"""批次七十五 H-01：SSO 一次性 code 兑换必须执行 TOTP MFA。

变异点：删掉 ``sso_exchange`` 中的 ``_enforce_mfa_challenge`` 调用 →
``test_sso_exchange_requires_mfa`` 直接拿到 token（红）。
"""

from __future__ import annotations

import time

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

import app.models  # noqa: F401
from app.core.config import settings
from app.core.database import Base, get_db
from app.core.time_utils import utcnow
from app.core.totp import code_at
from app.main import app
from app.models.organization import Organization, user_organization
from app.models.user import User
from app.services import identity_rate_limit, sso_service
from app.services.audit_service import audit_service
from app.services.mfa_service import mfa_service

BINDING = "browser-binding-value"


@pytest.fixture()
async def sso_api(monkeypatch):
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

    # 一次性 code 库的进程内替身：peek 不消费，consume 原子取走。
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
                User(
                    id=11,
                    username="bob",
                    email="bob@example.com",
                    hashed_password="x",
                    organization_id=1,
                    is_active=True,
                ),
            ]
        )
        await session.flush()
        await session.execute(
            user_organization.insert(),
            [{"user_id": 10, "organization_id": 1}, {"user_id": 11, "organization_id": 1}],
        )
        await session.commit()

    async def _override_db():
        async with factory() as session:
            yield session

    app.dependency_overrides[get_db] = _override_db
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        client.cookies.set(sso_service.EXCHANGE_COOKIE_NAME, BINDING, path="/")
        yield {
            "client": client,
            "factory": factory,
            "codes": codes,
            "engine": engine,
        }
    app.dependency_overrides.clear()
    await engine.dispose()


async def _enable_mfa(factory, user_id: int) -> str:
    async with factory() as db:
        user = (await db.execute(select(User).where(User.id == user_id))).scalar_one()
        secret, _uri = await mfa_service.enroll(db, user)
        await mfa_service.activate(db, user, code_at(secret, time.time()))
        user.last_login_at = utcnow()
        await db.commit()
    return secret


async def _has_login_session(factory, user_id: int) -> bool:
    from app.models.user_audit import UserLoginSession

    async with factory() as db:
        row = (
            await db.execute(select(UserLoginSession).where(UserLoginSession.user_id == user_id))
        ).scalar_one_or_none()
    return row is not None


@pytest.mark.asyncio
async def test_sso_exchange_requires_mfa_then_accepts_totp(sso_api):
    """无验证码 → MFA_REQUIRED 且 code 未消费；带 TOTP → 成功并消费 code。"""
    client, factory, codes = sso_api["client"], sso_api["factory"], sso_api["codes"]
    secret = await _enable_mfa(factory, 10)

    codes["code-alice"] = (10, None, BINDING)

    response = await client.post("/api/v1/auth/sso/exchange", json={"code": "code-alice"})
    assert response.status_code == 401, response.text
    assert response.json()["error_code"] == "MFA_REQUIRED"
    assert "access_token" not in response.text
    # 关键：挑战阶段不得消费一次性 code，否则客户端无法带验证码重试。
    assert "code-alice" in codes

    response = await client.post(
        "/api/v1/auth/sso/exchange",
        json={"code": "code-alice", "totp_code": code_at(secret, time.time() + 30)},
    )
    assert response.status_code == 200, response.text
    assert response.json()["data"]["access_token"]
    assert "code-alice" not in codes
    assert await _has_login_session(factory, 10)


@pytest.mark.asyncio
async def test_sso_exchange_wrong_totp_keeps_code_but_no_token(sso_api):
    client, factory, codes = sso_api["client"], sso_api["factory"], sso_api["codes"]
    secret = await _enable_mfa(factory, 10)
    codes["code-wrong"] = (10, None, BINDING)

    valid = {code_at(secret, time.time() + offset) for offset in (-30, 0, 30)}
    wrong = next(code for code in ("000000", "111111", "222222") if code not in valid)
    response = await client.post(
        "/api/v1/auth/sso/exchange",
        json={"code": "code-wrong", "totp_code": wrong},
    )
    assert response.status_code == 401
    assert "access_token" not in response.text
    # MFA 失败也不消费 code（TTL 60s 内仍可重试正确验证码）。
    assert "code-wrong" in codes


@pytest.mark.asyncio
async def test_sso_exchange_without_mfa_still_issues_tokens(sso_api):
    client, codes = sso_api["client"], sso_api["codes"]
    codes["code-bob"] = (11, None, BINDING)

    response = await client.post("/api/v1/auth/sso/exchange", json={"code": "code-bob"})
    assert response.status_code == 200, response.text
    assert response.json()["data"]["access_token"]
    assert "code-bob" not in codes

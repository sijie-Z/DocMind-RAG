"""批次七十五 H-02：改密后旧 access/refresh 立即失效。

变异点：
- ``get_current_user`` 删除 ``token_predates_password_change`` 检查 →
  ``test_profile_password_change_revokes_old_tokens`` 旧 access 仍 200（红）；
- ``PUT /users/password`` 改回直接写 hash（不写 password_changed_at / 不撤销
  会话）→ 旧 access/refresh 仍可用（红）；
- access token 删除 session_id 绑定 → ``test_revoked_session_invalidates_access``
  旧 access 仍 200（红）。
"""

from __future__ import annotations

import asyncio
import hashlib
from datetime import timedelta

import bcrypt
import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

import app.models  # noqa: F401
from app.core.database import Base, get_db
from app.core.time_utils import utcnow
from app.main import app
from app.models.organization import Organization, user_organization
from app.models.password_reset import PasswordResetToken
from app.models.user import User
from app.services.audit_service import audit_service


def _hash(password: str) -> str:
    return bcrypt.hashpw(password.encode(), bcrypt.gensalt(rounds=4)).decode()


@pytest.fixture()
async def token_api(monkeypatch):
    from unittest.mock import AsyncMock

    monkeypatch.setattr(audit_service, "log_activity", AsyncMock())

    # 令牌吊销链要求 Redis fail-closed；测试用进程内替身避免依赖真实 Redis。
    from app.core import redis as redis_module

    class _FakeRedis:
        def __init__(self) -> None:
            self.store: dict[str, str] = {}

        async def setex(self, key: str, _ttl: int, value: str) -> None:
            self.store[key] = value

        async def get(self, key: str):
            return self.store.get(key)

        async def exists(self, key: str) -> int:
            return 1 if key in self.store else 0

        async def delete(self, key: str) -> int:
            return 1 if self.store.pop(key, None) is not None else 0

    fake_redis = _FakeRedis()

    async def _get_redis():
        return fake_redis

    monkeypatch.setattr(redis_module, "get_redis", _get_redis)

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
                    hashed_password=_hash("Password123"),
                    organization_id=1,
                    is_active=True,
                ),
            ]
        )
        await session.flush()
        await session.execute(user_organization.insert(), [{"user_id": 10, "organization_id": 1}])
        await session.commit()

    async def _override_db():
        async with factory() as session:
            yield session

    app.dependency_overrides[get_db] = _override_db
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        yield {"client": client, "factory": factory, "engine": engine}
    app.dependency_overrides.clear()
    await engine.dispose()


async def _login(client, password: str = "Password123") -> dict:
    response = await client.post(
        "/api/v1/auth/login/json",
        json={"username": "alice", "password": password},
    )
    assert response.status_code == 200, response.text
    return response.json()["data"]


def _bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


@pytest.mark.asyncio
async def test_profile_password_change_revokes_old_tokens(token_api):
    client, factory = token_api["client"], token_api["factory"]
    tokens = await _login(client)

    response = await client.get("/api/v1/users/me", headers=_bearer(tokens["access_token"]))
    assert response.status_code == 200, response.text

    # 模拟升级前签发的无 session_id 历史 token（注册/旧版本登录）：只能靠
    # password_changed_at 判定失效。iat 为秒级精度，先等待跨过 1s 容差窗口。
    from app.services.auth_service import auth_service

    legacy_access = auth_service.create_access_token(
        data={"sub": "alice", "user_id": 10, "role": "user", "organization_id": 1}
    )
    legacy_refresh = auth_service.create_refresh_token(data={"sub": "alice", "user_id": 10})
    await asyncio.sleep(1.1)

    response = await client.put(
        "/api/v1/users/password",
        headers=_bearer(tokens["access_token"]),
        json={"old_password": "Password123", "new_password": "NewPassword456"},
    )
    assert response.status_code == 200, response.text
    assert response.json()["revoked_sessions"] >= 1

    # 旧 access token 必须立即失效（不等 24h）。
    response = await client.get("/api/v1/users/me", headers=_bearer(tokens["access_token"]))
    assert response.status_code == 401, response.text

    # 旧 refresh token 同样不得续期。
    response = await client.post(
        "/api/v1/auth/refresh", json={"refresh_token": tokens["refresh_token"]}
    )
    assert response.status_code == 401, response.text

    # 无 session_id 的历史 access/refresh token 由 password_changed_at 拦截。
    response = await client.get("/api/v1/users/me", headers=_bearer(legacy_access))
    assert response.status_code == 401, response.text
    response = await client.post("/api/v1/auth/refresh", json={"refresh_token": legacy_refresh})
    assert response.status_code == 401, response.text

    # 新密码可正常登录；Password 字段已更新。
    new_tokens = await _login(client, "NewPassword456")
    response = await client.get("/api/v1/users/me", headers=_bearer(new_tokens["access_token"]))
    assert response.status_code == 200, response.text

    async with factory() as db:
        user = (await db.execute(select(User).where(User.id == 10))).scalar_one()
        assert user.password_changed_at is not None


@pytest.mark.asyncio
async def test_revoked_session_invalidates_access_token(token_api):
    client = token_api["client"]
    tokens = await _login(client)
    headers = _bearer(tokens["access_token"])

    response = await client.get("/api/v1/users/me/sessions", headers=headers)
    assert response.status_code == 200, response.text
    sessions = response.json()
    assert sessions
    session_id = sessions[0]["id"]

    response = await client.delete(f"/api/v1/users/me/sessions/{session_id}", headers=headers)
    assert response.status_code == 200, response.text

    # 被撤销会话的 access token 立即失效（session_id claim 校验）。
    response = await client.get("/api/v1/users/me", headers=headers)
    assert response.status_code == 401, response.text


@pytest.mark.asyncio
async def test_reset_password_revokes_sessions_and_unused_tokens(token_api):
    """M-07：邮件重置后旧 access/refresh 立即失效，未使用重置令牌一并作废。"""
    client, factory = token_api["client"], token_api["factory"]
    tokens = await _login(client)

    from app.services.password_reset_service import password_reset_service

    async with factory() as db:
        user = (await db.execute(select(User).where(User.id == 10))).scalar_one()
        raw_token = await password_reset_service.create_token(db, user)
        # 模拟历史/并发遗留的第二枚未使用令牌。
        db.add(
            PasswordResetToken(
                user_id=10,
                token_hash=hashlib.sha256(b"stale-reset-token").hexdigest(),
                expires_at=utcnow() + timedelta(minutes=30),
            )
        )
        await db.commit()

    response = await client.post(
        "/api/v1/auth/reset-password",
        json={"token": raw_token, "new_password": "ResetPassword789"},
    )
    assert response.status_code == 200, response.text
    assert response.json()["data"]["invalidated_reset_tokens"] >= 1

    # 旧 access token（绑定被撤销会话）与旧 refresh token 都立即失效。
    response = await client.get("/api/v1/users/me", headers=_bearer(tokens["access_token"]))
    assert response.status_code == 401, response.text
    response = await client.post(
        "/api/v1/auth/refresh", json={"refresh_token": tokens["refresh_token"]}
    )
    assert response.status_code == 401, response.text

    # 未使用的遗留令牌已被作废。
    response = await client.post(
        "/api/v1/auth/reset-password",
        json={"token": "stale-reset-token", "new_password": "AnotherPassword000"},
    )
    assert response.status_code == 400, response.text

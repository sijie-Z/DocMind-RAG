"""批次八十 P1：组织 MFA 的 HTTP 门禁不得依赖 token claim。

策略开启前签发的 access token 没有 ``mfa_enrollment_required`` claim；修复前
``get_current_user`` 只在 claim 为真时才查实时策略，导致旧 token 绕过 HTTP
门禁直到过期。本用例只给 claim-less token，要求业务端点 403。

变异点：
- 门禁恢复 ``if payload.get("mfa_enrollment_required")`` 前提 → 业务端点用例 RED；
- 关闭组织策略后不同步解除 → 解除用例 RED。
"""

from __future__ import annotations

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

import app.models  # noqa: F401
from app.core.config import settings
from app.core.database import Base, get_db
from app.main import app
from app.models.organization import Organization, user_organization
from app.models.organization_settings import OrganizationSettings
from app.models.user import User
from app.services import identity_rate_limit
from app.services.auth_service import auth_service


class _FakeRedis:
    async def exists(self, key: str) -> int:
        return 0

    async def get(self, key: str):
        return None

    async def incr(self, key: str) -> int:
        return 1

    async def expire(self, key: str, seconds: int) -> bool:
        return True

    async def delete(self, key: str) -> int:
        return 0

    async def setex(self, key: str, seconds: int, value) -> bool:
        return True


@pytest.fixture()
async def gate_env(monkeypatch):
    monkeypatch.setattr(settings, "MFA_ENABLED", True)
    identity_rate_limit.reset_caches()
    from app.core import redis as redis_module

    redis_module._holder._client = _FakeRedis()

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
    try:
        yield {"factory": factory, "engine": engine}
    finally:
        app.dependency_overrides.clear()
        redis_module._holder._client = None
        await engine.dispose()


def _claimless_token() -> str:
    """策略上线前签发的旧 token 形态：没有 mfa_enrollment_required claim。"""
    return auth_service.create_access_token(
        {
            "sub": "alice",
            "user_id": 10,
            "role": "user",
            "organization_id": 1,
        }
    )


async def _set_require_mfa(factory, required: bool) -> None:
    async with factory() as session:
        row = (
            await session.execute(
                select(OrganizationSettings).where(OrganizationSettings.organization_id == 1)
            )
        ).scalar_one()
        row.require_mfa = required
        await session.commit()


async def _get(path: str) -> httpx.Response:
    token = _claimless_token()
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        return await client.get(path, headers={"Authorization": f"Bearer {token}"})


async def test_claimless_token_cannot_bypass_http_mfa_gate(gate_env):
    response = await _get("/api/v1/knowledge-bases/")
    assert response.status_code == 403, response.text
    assert response.json()["error_code"] == "MFA_ENROLLMENT_REQUIRED"

    # MFA 绑定/读身份端点仍放行（受限会话的合法出口）。
    me = await _get("/api/v1/auth/me")
    assert me.status_code == 200, me.text


async def test_disabling_org_policy_releases_claimless_token_immediately(gate_env):
    blocked = await _get("/api/v1/knowledge-bases/")
    assert blocked.status_code == 403

    await _set_require_mfa(gate_env["factory"], False)

    released = await _get("/api/v1/knowledge-bases/")
    assert released.status_code != 403 or released.json().get("error_code") != (
        "MFA_ENROLLMENT_REQUIRED"
    )


async def test_refresh_reevaluates_live_org_mfa_policy(gate_env):
    """策略上线前签发的 refresh token（无 claim）刷新时必须补上受限标记。"""
    token = auth_service.create_refresh_token({"sub": "alice", "user_id": 10, "organization_id": 1})
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post("/api/v1/auth/refresh", json={"refresh_token": token})
    assert response.status_code == 200, response.text
    payload = response.json()["data"]
    assert payload["user_info"]["mfa_enrollment_required"] is True
    # 新 access token 也带 claim（客户端据此跳转绑定页）。
    import jwt

    decoded = jwt.decode(payload["access_token"], options={"verify_signature": False})
    assert decoded.get("mfa_enrollment_required") is True

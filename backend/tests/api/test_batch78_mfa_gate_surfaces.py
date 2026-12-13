"""批次七十八 F2/F3：受限 MFA 会话不得经 WS 或可选鉴权端点绕过。

- F2：``authenticate_ws`` 与 HTTP 同口径拒绝未绑定的强制 MFA 用户；
- F3：``optional_current_user``（/files 代理）必须透传 Request 并执行同一门禁。
"""

from __future__ import annotations

import httpx
import pytest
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


class _FakeWS:
    def __init__(self, token: str):
        self.headers = {"sec-websocket-protocol": f"auth.{token}"}
        self.query_params: dict[str, str] = {}
        self.closed: tuple[int, str] | None = None

    async def close(self, code: int = 1000, reason: str = ""):
        self.closed = (code, reason)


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


def _restricted_token() -> str:
    return auth_service.create_access_token(
        {
            "sub": "alice",
            "user_id": 10,
            "role": "user",
            "organization_id": 1,
            "mfa_enrollment_required": True,
        }
    )


async def _set_require_mfa(factory, required: bool) -> None:
    from sqlalchemy import select

    async with factory() as session:
        row = (
            await session.execute(
                select(OrganizationSettings).where(OrganizationSettings.organization_id == 1)
            )
        ).scalar_one()
        row.require_mfa = required
        await session.commit()


async def test_ws_handshake_rejects_restricted_mfa_session(gate_env):
    import app.core.ws_auth as ws_auth

    token = _restricted_token()
    ws = _FakeWS(token)
    async with gate_env["factory"]() as session:
        state = await ws_auth.authenticate_ws(ws, session)
    assert state is None
    assert ws.closed == (4001, ws_auth.WS_REASON_MFA_ENROLLMENT_REQUIRED)

    # 组织关闭强制后，WS 握手按实时策略放行同一 token。
    await _set_require_mfa(gate_env["factory"], False)
    ws_after = _FakeWS(token)
    async with gate_env["factory"]() as session:
        state = await ws_auth.authenticate_ws(ws_after, session)
    assert state is not None and state.id == 10


async def test_files_optional_auth_rejects_restricted_mfa_session(gate_env):
    token = _restricted_token()
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.get(
            "/files/documents/1/report.pdf",
            headers={"Authorization": f"Bearer {token}"},
        )
    assert response.status_code == 403, response.text
    assert response.json()["error_code"] == "MFA_ENROLLMENT_REQUIRED"

    # 公开头像路径本身无需登录；受限会话不得因此绕过门禁（仍按 403 处理）。
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        avatar = await client.get(
            "/files/avatars/1.png",
            headers={"Authorization": f"Bearer {token}"},
        )
    assert avatar.status_code == 403, avatar.text

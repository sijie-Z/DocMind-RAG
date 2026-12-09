"""MCP 服务器列表端点测试（批次五十五语义：认证用户只读可用面）。

覆盖：普通成员 200（只读可用工具面，不含管理字段）/ users.role='admin' 不是
平台管理员（写操作 403）/ 超管全量 / 未初始化诚实空态 / 已配置 server 的
状态（disabled、not_connected、connected+工具名+last_error 脱敏）。
"""

from __future__ import annotations

from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

import app.models  # noqa: F401
from app.core.database import Base, get_db
from app.core.security import get_current_user
from app.main import app
from app.models.mcp import MCPServerConfig as Row
from app.models.organization import Organization

BASE = "/api/v1/mcp/servers"


def _make_user(uid=1, superuser=False, role="user", org=1):
    return SimpleNamespace(
        id=uid,
        username=f"user{uid}",
        organization_id=org,
        is_superuser=superuser,
        is_active=True,
        role=role,
    )


@pytest.fixture
async def api(monkeypatch):
    from app.agent.mcp.manager import MCPManager

    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as session:
        session.add(Organization(id=1, name="org1", color="#18a058", owner_id=1))
        await session.commit()

    state = SimpleNamespace(user=_make_user())
    manager = MCPManager(configs=[])

    def _override_user():
        return state.user

    async def _override_db():
        async with factory() as session:
            yield session

    monkeypatch.setattr("app.api.v1.endpoints.mcp.mcp_manager", manager)
    app.dependency_overrides[get_current_user] = _override_user
    app.dependency_overrides[get_db] = _override_db
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        yield SimpleNamespace(
            client=client,
            state=state,
            factory=factory,
            manager=manager,
            monkeypatch=monkeypatch,
        )
    app.dependency_overrides.clear()
    await engine.dispose()


async def _get(api):
    return await api.client.get(BASE)


@pytest.mark.asyncio
async def test_member_read_only_list_is_200(api):
    api.state.user = _make_user()
    r = await _get(api)
    assert r.status_code == 200
    body = r.json()["data"]
    assert body["scope"] == "org"
    assert body["servers"] == []


@pytest.mark.asyncio
async def test_role_admin_label_is_not_platform_admin(api):
    """W0-1：users.role='admin' 不再映射为平台管理员；写操作仍 403。"""
    api.state.user = _make_user(role="admin")
    assert (await _get(api)).status_code == 200
    blocked = await api.client.post(
        BASE,
        json={
            "name": "x",
            "transport": "http",
            "url": "https://example.com/mcp",
            "enabled": False,
        },
    )
    assert blocked.status_code == 403


@pytest.mark.asyncio
async def test_superuser_allowed(api):
    api.state.user = _make_user(superuser=True)
    r = await _get(api)
    assert r.status_code == 200
    assert r.json()["data"]["scope"] == "platform"


@pytest.mark.asyncio
async def test_uninitialized_manager_honest_empty(api):
    api.state.user = _make_user(superuser=True)
    r = await _get(api)
    body = r.json()["data"]
    assert body["started"] is False
    assert body["servers"] == []
    assert body["registered_tools"] == 0


@pytest.mark.asyncio
async def test_configured_servers_states_are_honest(api):
    api.state.user = _make_user(superuser=True)
    async with api.factory() as session:
        session.add_all(
            [
                Row(
                    id=1,
                    organization_id=None,
                    name="live",
                    transport="http",
                    url="https://example.com/mcp",
                    enabled=True,
                ),
                Row(
                    id=2,
                    organization_id=None,
                    name="pending",
                    transport="http",
                    url="https://example.com/mcp",
                    enabled=True,
                ),
                Row(
                    id=3,
                    organization_id=None,
                    name="off",
                    transport="http",
                    url="https://example.com/mcp",
                    enabled=False,
                ),
            ]
        )
        await session.commit()
    api.manager._started = True
    api.manager._connections["live"] = SimpleNamespace(state="connected")
    api.manager._registered["live"] = {"mcp__live__read_file": "read_file"}
    api.manager._last_errors["pending"] = "MCPConnectError: 初始化失败: FileNotFoundError"

    r = await _get(api)
    assert r.status_code == 200
    data = r.json()["data"]
    by_name = {row["name"]: row for row in data["servers"]}
    assert by_name["off"]["state"] == "disabled"
    assert by_name["pending"]["state"] == "not_connected"
    assert "FileNotFoundError" in by_name["pending"]["last_error"]
    assert by_name["live"]["state"] == "connected"
    assert by_name["live"]["tools"] == 1
    assert by_name["live"]["tool_names"] == ["read_file"]
    assert by_name["live"]["last_error"] is None

    # 普通成员：disabled server 不出现在可用面，管理字段不返回。
    api.state.user = _make_user()
    member = await _get(api)
    names = {row["name"] for row in member.json()["data"]["servers"]}
    assert names == {"live", "pending"}
    assert "url" not in member.json()["data"]["servers"][0]

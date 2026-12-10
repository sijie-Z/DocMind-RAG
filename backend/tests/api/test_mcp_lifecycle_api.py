"""MCP 生命周期 API 测试（批次五十五）。

SQLite + dependency_overrides + FakeConn（不触网）。覆盖：
- 普通成员只读可用工具面；组织管理员本组织 CRUD；跨组织 404；
- headers/env 加密落库、响应只给掩码、明文不出现在响应/DB；
- 平台禁用不可被组织覆盖；组织 allowlist 收窄工具可见面；
- 审计按组织隔离、跨组织 404、响应不含参数/结果；
- test/reload（冲突 409 且旧注册保留）、stdio 平台管理员 + allowlist；
- 缺少加密密钥时的稳定 503。
"""

from __future__ import annotations

from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy import insert
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

import app.models  # noqa: F401
from app.agent.mcp import manager as manager_mod
from app.agent.mcp.client import MCPCallResult, MCPToolDescriptor
from app.agent.mcp.manager import MCPManager
from app.agent.registry import tool_registry
from app.api.v1.endpoints import mcp as mcp_endpoint
from app.core.config import settings
from app.core.database import Base, get_db
from app.core.security import get_current_user
from app.main import app
from app.models.mcp import MCPOutboundAudit
from app.models.mcp import MCPServerConfig as MCPServerRow
from app.models.organization import Organization
from app.models.rbac import ORG_ADMIN_ROLE_NAME, Role, user_organization_role_association
from app.models.user import User

BASE = "/api/v1/mcp/servers"


class FakeConn:
    tools: list[MCPToolDescriptor] = []
    instances: list[FakeConn] = []
    fail_connect = False

    def __init__(self, config, http_client_factory=None):
        self.config = config
        self.state = "init"
        self.on_tools_changed = None
        FakeConn.instances.append(self)

    @property
    def is_connected(self):
        return self.state == "connected"

    async def connect(self, timeout=10.0):
        if FakeConn.fail_connect:
            self.state = "dead"
            raise RuntimeError("fake connect failure")
        self.state = "connected"

    async def list_tools(self, timeout=None):
        return list(FakeConn.tools)

    async def call_tool(self, name, arguments=None, timeout=None):
        return MCPCallResult(is_error=False, content=[{"type": "text", "text": "ok"}])

    async def close(self, grace=5.0):
        self.state = "closed"


def _tool(name: str, read_only: bool = False) -> MCPToolDescriptor:
    return MCPToolDescriptor(
        name=name,
        description=f"{name} tool",
        input_schema={"type": "object", "properties": {}},
        read_only=read_only,
    )


def _user(uid, org, superuser=False, username=None) -> SimpleNamespace:
    return SimpleNamespace(
        id=uid,
        username=username or f"user{uid}",
        organization_id=org,
        is_superuser=superuser,
        is_active=True,
        role="user",
    )


@pytest.fixture
async def mcp_api(monkeypatch):
    from cryptography.fernet import Fernet

    monkeypatch.setattr(settings, "WEBHOOK_ENCRYPTION_KEY", Fernet.generate_key().decode())
    monkeypatch.setattr(settings, "MCP_RETRY_BACKOFF_SECONDS", 0.0)
    monkeypatch.setattr(settings, "MCP_CONNECT_RETRIES", 0)
    monkeypatch.setattr(settings, "MCP_STDIO_COMMAND_ALLOWLIST", [])
    monkeypatch.setattr(manager_mod, "MCPServerConnection", FakeConn)
    FakeConn.tools = [_tool("echo"), _tool("write")]
    FakeConn.instances = []
    FakeConn.fail_connect = False

    manager = MCPManager()
    monkeypatch.setattr(mcp_endpoint, "mcp_manager", manager)

    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    users = {
        1: _user(1, 1, superuser=True, username="super"),
        2: _user(2, 1, username="admin1"),
        3: _user(3, 1, username="member1"),
        4: _user(4, 2, username="admin2"),
        5: _user(5, 2, username="member2"),
    }
    async with factory() as session:
        for org_id, name in ((1, "org1"), (2, "org2")):
            session.add(Organization(id=org_id, name=name, color="#18a058", owner_id=1))
        session.add(Role(id=1, name=ORG_ADMIN_ROLE_NAME, description="org admin"))
        session.add_all(
            [
                User(
                    id=uid,
                    username=users[uid].username,
                    email=f"{users[uid].username}@example.com",
                    hashed_password="h",
                    organization_id=org,
                    is_superuser=(uid == 1),
                )
                for uid, org in ((1, 1), (2, 1), (3, 1), (4, 2), (5, 2))
            ]
        )
        await session.flush()
        await session.execute(
            insert(user_organization_role_association),
            [
                {"user_id": 2, "organization_id": 1, "role_id": 1},
                {"user_id": 4, "organization_id": 2, "role_id": 1},
            ],
        )
        await session.commit()

    state = SimpleNamespace(user=users[1])

    def _override_user():
        return state.user

    async def _override_db():
        async with factory() as session:
            yield session

    app.dependency_overrides[get_current_user] = _override_user
    app.dependency_overrides[get_db] = _override_db
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        yield SimpleNamespace(
            client=client,
            state=state,
            users=users,
            factory=factory,
            manager=manager,
            monkeypatch=monkeypatch,
        )

    for own in list(manager._registered.values()):
        for final in list(own):
            tool_registry.unregister(final)
    app.dependency_overrides.clear()
    await engine.dispose()


async def _create(api, *, user=None, **payload):
    if user is not None:
        api.state.user = user
    body = {
        "name": "example",
        "transport": "http",
        "url": "https://example.com/mcp",
        "enabled": True,
    }
    body.update(payload)
    return await api.client.post(BASE, json=body)


@pytest.mark.asyncio
async def test_member_list_read_only_and_no_secret_fields(mcp_api):
    created = await _create(
        mcp_api,
        headers={"Authorization": "Bearer super-secret-token"},
        description="global",
    )
    assert created.status_code == 201, created.text
    server_id = created.json()["data"]["id"]

    mcp_api.state.user = mcp_api.users[3]  # org1 member
    listed = await mcp_api.client.get(BASE)
    assert listed.status_code == 200
    data = listed.json()["data"]
    assert data["scope"] == "org"
    item = next(row for row in data["servers"] if row["id"] == server_id)
    assert item["can_manage"] is False
    assert item["tool_names"] == ["echo", "write"]
    for forbidden in ("url", "headers_masked", "env_masked", "last_error", "command"):
        assert forbidden not in item
    assert "super-secret-token" not in listed.text


@pytest.mark.asyncio
async def test_org_admin_scoped_crud_and_cross_org_404(mcp_api):
    org_admin1 = mcp_api.users[2]
    created = await _create(mcp_api, user=org_admin1, name="org1-srv", organization_id=1)
    assert created.status_code == 201, created.text
    server_id = created.json()["data"]["id"]
    assert created.json()["data"]["organization_id"] == 1

    mcp_api.state.user = mcp_api.users[4]  # org2 admin
    assert (await mcp_api.client.get(f"{BASE}/{server_id}")).status_code == 404
    assert (await mcp_api.client.delete(f"{BASE}/{server_id}")).status_code == 404
    assert (await mcp_api.client.post(f"{BASE}/{server_id}/test")).status_code == 404

    mcp_api.state.user = mcp_api.users[3]  # org1 member
    assert (await _create(mcp_api, name="member-srv", organization_id=1)).status_code == 403

    mcp_api.state.user = org_admin1
    assert (await mcp_api.client.get(f"{BASE}/{server_id}")).status_code == 200
    assert (await mcp_api.client.delete(f"{BASE}/{server_id}")).status_code == 200


@pytest.mark.asyncio
async def test_secret_encrypted_masked_and_never_returned(mcp_api):
    created = await _create(
        mcp_api,
        headers={"Authorization": "Bearer super-secret-token"},
        env={"GITHUB_TOKEN": "ghp_plaintext"},
    )
    assert created.status_code == 201, created.text
    data = created.json()["data"]
    assert data["headers_masked"] == {"Authorization": "••••"}
    assert data["env_masked"] == {"GITHUB_TOKEN": "••••"}
    assert "super-secret-token" not in created.text
    assert "ghp_plaintext" not in created.text

    async with mcp_api.factory() as session:
        from app.models.mcp import MCPServerConfig as Row

        row = await session.get(Row, data["id"])
        assert row.headers_encrypted and "super-secret-token" not in row.headers_encrypted
        assert row.env_encrypted and "ghp_plaintext" not in row.env_encrypted


@pytest.mark.asyncio
async def test_org_cannot_override_platform_disabled(mcp_api):
    created = await _create(mcp_api, name="off", enabled=False)
    assert created.status_code == 201
    server_id = created.json()["data"]["id"]

    mcp_api.state.user = mcp_api.users[2]
    blocked = await mcp_api.client.put(
        f"{BASE}/{server_id}/enablement",
        json={"enabled": True, "tool_allowlist": ["echo"]},
    )
    assert blocked.status_code == 409
    assert blocked.json()["detail"] == "platform_disabled"

    allowed = await mcp_api.client.put(
        f"{BASE}/{server_id}/enablement",
        json={"enabled": False, "tool_allowlist": ["echo"]},
    )
    assert allowed.status_code == 200

    mcp_api.state.user = mcp_api.users[3]
    listed = await mcp_api.client.get(BASE)
    assert all(row["id"] != server_id for row in listed.json()["data"]["servers"])


@pytest.mark.asyncio
async def test_org_allowlist_narrows_global_tools(mcp_api):
    created = await _create(mcp_api, name="shared")
    server_id = created.json()["data"]["id"]

    mcp_api.state.user = mcp_api.users[2]  # org1 admin
    narrowed = await mcp_api.client.put(
        f"{BASE}/{server_id}/enablement",
        json={"enabled": True, "tool_allowlist": ["echo"]},
    )
    assert narrowed.status_code == 200, narrowed.text

    listed = await mcp_api.client.get(BASE)
    item = next(row for row in listed.json()["data"]["servers"] if row["id"] == server_id)
    assert item["tool_names"] == ["echo"] and item["tools"] == 1

    mcp_api.state.user = mcp_api.users[4]  # org2 admin：未被收窄
    listed2 = await mcp_api.client.get(BASE)
    item2 = next(row for row in listed2.json()["data"]["servers"] if row["id"] == server_id)
    assert item2["tool_names"] == ["echo", "write"]


@pytest.mark.asyncio
async def test_audit_org_isolation_and_no_args(mcp_api):
    created = await _create(mcp_api, name="audited", organization_id=None)
    server_id = created.json()["data"]["id"]
    async with mcp_api.factory() as session:
        session.add_all(
            [
                MCPOutboundAudit(
                    organization_id=1,
                    server_id=server_id,
                    server_name="audited",
                    tool_name="echo",
                    status="success",
                    latency_ms=5,
                ),
                MCPOutboundAudit(
                    organization_id=2,
                    server_id=server_id,
                    server_name="audited",
                    tool_name="write",
                    status="error",
                    latency_ms=9,
                    error_code="api_error",
                ),
            ]
        )
        await session.commit()

    mcp_api.state.user = mcp_api.users[2]  # org1 admin
    res = await mcp_api.client.get(f"{BASE}/{server_id}/audit")
    assert res.status_code == 200
    items = res.json()["data"]["items"]
    assert len(items) == 1 and items[0]["organization_id"] == 1
    assert "args" not in items[0] and "result" not in items[0]

    mcp_api.state.user = mcp_api.users[1]  # platform
    all_items = (await mcp_api.client.get(f"{BASE}/{server_id}/audit")).json()["data"]["items"]
    assert len(all_items) == 2

    # 跨组织 server 的审计：org2 管理员 404。
    org1_owned = await _create(
        mcp_api, user=mcp_api.users[2], name="private-audit", organization_id=1
    )
    private_id = org1_owned.json()["data"]["id"]
    mcp_api.state.user = mcp_api.users[4]
    assert (await mcp_api.client.get(f"{BASE}/{private_id}/audit")).status_code == 404


@pytest.mark.asyncio
async def test_missing_encryption_key_is_stable_503(mcp_api):
    mcp_api.monkeypatch.setattr(settings, "WEBHOOK_ENCRYPTION_KEY", "")
    res = await _create(mcp_api, name="nosecret", headers={"Authorization": "Bearer x"})
    assert res.status_code == 503
    assert res.json()["error_code"] == "MCP_KEY_MISSING"


@pytest.mark.asyncio
async def test_test_connection_reload_and_collision(mcp_api):
    created = await _create(mcp_api, name="lifecycle")
    server_id = created.json()["data"]["id"]

    tested = await mcp_api.client.post(f"{BASE}/{server_id}/test")
    assert tested.status_code == 200, tested.text
    assert tested.json()["data"]["ok"] is True
    assert {tool["name"] for tool in tested.json()["data"]["tools"]} == {"echo", "write"}

    reloaded = await mcp_api.client.post(f"{BASE}/{server_id}/reload")
    assert reloaded.status_code == 200
    assert reloaded.json()["data"]["ok"] is True

    # 静态工具占用新工具命名空间 → reload 409，旧注册保留。
    FakeConn.tools = [_tool("echo"), _tool("write"), _tool("newtool")]
    static_name = "mcp__lifecycle__newtool"
    tool_registry.register(
        name=static_name,
        description="static",
        parameters={"type": "object", "properties": {}},
        handler=lambda **_: None,
    )
    try:
        conflict = await mcp_api.client.post(f"{BASE}/{server_id}/reload")
        assert conflict.status_code == 409
        assert static_name in str(conflict.json()["detail"])
        assert tool_registry.get(static_name) is not None
    finally:
        tool_registry.unregister(static_name)


@pytest.mark.asyncio
async def test_stdio_platform_admin_and_allowlist(mcp_api):
    stdio_body = {
        "name": "stdio-srv",
        "transport": "stdio",
        "command": "npx",
        "args": ["-y", "pkg"],
        "enabled": True,
    }
    mcp_api.state.user = mcp_api.users[2]  # org admin：stdio 一律 422
    res = await _create(mcp_api, **stdio_body)
    assert res.status_code == 422

    mcp_api.state.user = mcp_api.users[1]  # platform，但 allowlist 默认空
    res = await _create(mcp_api, **stdio_body)
    assert res.status_code == 422
    assert "stdio" in res.text.lower()

    mcp_api.monkeypatch.setattr(settings, "MCP_STDIO_COMMAND_ALLOWLIST", ["npx"])
    res = await _create(mcp_api, **stdio_body)
    assert res.status_code == 201, res.text
    assert res.json()["data"]["transport"] == "stdio"


def _bound_user(user: SimpleNamespace, org_id: int) -> SimpleNamespace:
    clone = SimpleNamespace(**user.__dict__)
    clone.api_key_id = "key-probe"
    clone.token_organization_id = org_id
    return clone


@pytest.mark.asyncio
async def test_org_rows_reject_platform_exemptions(mcp_api):
    """F1：私网豁免/关闭 TLS 只能出现在平台全局行，组织行强制收敛。"""
    mcp_api.state.user = mcp_api.users[1]
    res = await _create(mcp_api, name="bad-exempt", organization_id=1, allow_private_network=True)
    assert res.status_code == 403

    mcp_api.monkeypatch.setattr(settings, "MCP_ALLOW_INSECURE_TLS", True)
    res = await _create(mcp_api, name="bad-tls", organization_id=1, verify_tls=False)
    assert res.status_code == 422
    assert res.json()["detail"] == "org_insecure_tls"

    # 历史脏数据（直接写 DB）在读取/运行时也必须被收敛。
    created = await _create(mcp_api, name="org-clean", organization_id=1)
    server_id = created.json()["data"]["id"]
    async with mcp_api.factory() as session:
        row = await session.get(MCPServerRow, server_id)
        row.allow_private_network = True
        row.verify_tls = False
        await session.commit()
    got = await mcp_api.client.get(f"{BASE}/{server_id}")
    data = got.json()["data"]
    assert data["allow_private_network"] is False
    assert data["verify_tls"] is True

    # 平台全局行仍允许显式豁免（仅限平台管理员）。
    global_ok = await _create(mcp_api, name="global-exempt", allow_private_network=True)
    assert global_ok.status_code == 201, global_ok.text
    assert global_ok.json()["data"]["allow_private_network"] is True


@pytest.mark.asyncio
async def test_bound_api_key_org_scope(mcp_api):
    """F3：组织绑定 API Key 在 MCP 端点不得跨组织（含平台管理员账号）。"""
    org1_admin = mcp_api.users[2]
    org2_admin = mcp_api.users[4]
    server1 = (await _create(mcp_api, user=org1_admin, name="bound-a", organization_id=1)).json()[
        "data"
    ]["id"]
    server2 = (await _create(mcp_api, user=org2_admin, name="bound-b", organization_id=2)).json()[
        "data"
    ]["id"]

    mcp_api.state.user = _bound_user(org1_admin, 1)
    listed = await mcp_api.client.get(BASE)
    body = listed.json()["data"]
    ids = {item["id"] for item in body["servers"]}
    assert body["scope"] == "org" and body["organization_id"] == 1
    assert server1 in ids and server2 not in ids
    assert (await mcp_api.client.get(f"{BASE}/{server2}")).status_code == 404
    cross = await _create(mcp_api, name="cross", organization_id=2)
    assert cross.status_code == 404
    own = await _create(mcp_api, name="own", organization_id=1)
    assert own.status_code == 201, own.text

    # 平台管理员账号 + 绑定 key 同样只得到绑定组织视图。
    mcp_api.state.user = _bound_user(mcp_api.users[1], 1)
    assert (await mcp_api.client.get(f"{BASE}/{server2}")).status_code == 404
    platform_bound = await mcp_api.client.get(BASE)
    assert platform_bound.json()["data"]["scope"] == "org"
    assert server2 not in {item["id"] for item in platform_bound.json()["data"]["servers"]}


@pytest.mark.asyncio
async def test_disabled_rows_visible_to_admins_for_reenable(mcp_api):
    """F4：停用后的行对管理员仍可见，可重新启用/删除；普通成员不可见。"""
    org1_admin = mcp_api.users[2]
    disabled = await _create(
        mcp_api, user=org1_admin, name="disabled-org", organization_id=1, enabled=False
    )
    assert disabled.status_code == 201
    disabled_id = disabled.json()["data"]["id"]

    listed = await mcp_api.client.get(BASE)
    item = next(row for row in listed.json()["data"]["servers"] if row["id"] == disabled_id)
    assert item["enabled"] is False and item["can_manage"] is True

    mcp_api.state.user = mcp_api.users[3]  # member
    member = await mcp_api.client.get(BASE)
    assert disabled_id not in {row["id"] for row in member.json()["data"]["servers"]}

    mcp_api.state.user = org1_admin
    reenabled = await mcp_api.client.patch(f"{BASE}/{disabled_id}", json={"enabled": True})
    assert reenabled.status_code == 200
    assert reenabled.json()["data"]["enabled"] is True

    # 全局 server 被本组织策略禁用：组织管理员仍看到该行并可恢复策略。
    global_created = await _create(
        mcp_api, user=mcp_api.users[1], name="global-org-off", organization_id=None
    )
    global_id = global_created.json()["data"]["id"]
    mcp_api.state.user = org1_admin
    off = await mcp_api.client.put(
        f"{BASE}/{global_id}/enablement",
        json={"enabled": False, "tool_allowlist": None},
    )
    assert off.status_code == 200
    admin_list = await mcp_api.client.get(BASE)
    row = next(r for r in admin_list.json()["data"]["servers"] if r["id"] == global_id)
    assert row["enabled"] is False
    assert row["can_manage"] is False
    assert row["platform_enabled"] is True
    assert row["org_enabled"] is False
    on = await mcp_api.client.put(
        f"{BASE}/{global_id}/enablement",
        json={"enabled": True, "tool_allowlist": None},
    )
    assert on.status_code == 200

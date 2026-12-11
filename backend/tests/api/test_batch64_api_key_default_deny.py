"""批次六十四 / 安全审计 H-01：API Key scope 默认拒绝。

背景：``require_scope`` 是按端点显式声明的可选依赖。未声明的管理端点
（建用户/改角色、API key、SCIM、SSO、IM、Webhook secret、公开 KB 发布）
此前会沿用 key 所属用户的 RBAC —— 一把 ``chat:read`` key 就能铸造管理员。

本文件的两类回归：

1. **默认拒绝**：``dm_`` key 访问任何未声明 scope 的端点 → 403。变异
   （撤掉全局 ``enforce_api_key_route_scope`` 依赖）→ 未声明端点用例红。
2. **凭证端点显式收口**：``chat:read`` key 对清单内端点全部 403；持有
   ``credentials:manage`` 的 key / JWT 可通过 scope 门禁。变异（删掉任一
   端点的 ``require_scope("credentials:manage")``）→ 对应正向用例与静态
   路由矩阵用例红。

真实路由 + 真实 ``auth_service.get_current_user`` + sqlite 全链；只对 Redis
黑名单检查用替身（与 ``test_api_key_scopes.py`` 同口径）。
"""

from types import SimpleNamespace

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

import app.models  # noqa: F401 — 注册全部表，供 create_all
from app.core.config import settings
from app.core.database import Base, get_db
from app.models.organization import Organization, user_organization
from app.models.rbac import (
    ORG_ADMIN_ROLE_NAME,
    Permission,
    PermissionType,
    Role,
    user_organization_role_association,
)
from app.models.user import User
from app.services.api_key_service import api_key_service, valid_scopes
from app.services.auth_service import auth_service

ORG_ID = 64
USER_ID = 6401
OTHER_USER_ID = 6402

CREDENTIAL_SCOPE = "credentials:manage"


@pytest.fixture
async def env(monkeypatch):
    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)

    permissions = [Permission(name=p.value) for p in PermissionType]
    async with factory() as session:
        session.add(Organization(id=ORG_ID, name="Batch64 Org", owner_id=USER_ID))
        session.add_all(
            [
                User(
                    id=USER_ID,
                    username="batch64owner",
                    email="batch64owner@example.com",
                    hashed_password="x",
                    is_active=True,
                    organization_id=ORG_ID,
                ),
                User(
                    id=OTHER_USER_ID,
                    username="batch64target",
                    email="batch64target@example.com",
                    hashed_password="x",
                    is_active=True,
                    organization_id=ORG_ID,
                ),
            ]
        )
        # 系统 User 角色持有全部权限：任何 403 都只能来自 API-key scope，
        # 而不是 RBAC 缺失（与 test_api_key_scopes 同口径）。
        session.add(Role(name="User", is_system_role=True, permissions=permissions))
        session.add_all(permissions)
        await session.flush()
        admin_role = Role(name=ORG_ADMIN_ROLE_NAME, description="组织管理员", is_system_role=False)
        session.add(admin_role)
        await session.flush()
        for uid in (USER_ID, OTHER_USER_ID):
            await session.execute(
                user_organization.insert().values(user_id=uid, organization_id=ORG_ID)
            )
            await session.execute(
                user_organization_role_association.insert().values(
                    user_id=uid, organization_id=ORG_ID, role_id=admin_role.id
                )
            )
        await session.commit()

    async def _override_db():
        async with factory() as session:
            yield session

    async def _no_blacklist(token):  # noqa: ANN001
        return False

    monkeypatch.setattr(auth_service, "is_token_blacklisted", _no_blacklist)
    # 让 SCIM / 出站 Webhook 的中间件门控在本文件中按“已启用”运行；
    # 默认拒绝/scope 403 必须发生在任何 handler 业务逻辑之前。
    monkeypatch.setattr(settings, "SCIM_ENABLED", True)
    monkeypatch.setattr(settings, "OUTBOUND_WEBHOOKS_ENABLED", True)

    from app.main import app

    app.dependency_overrides[get_db] = _override_db
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://batch64") as client:
        yield SimpleNamespace(client=client, factory=factory)
    app.dependency_overrides.pop(get_db, None)
    await engine.dispose()


def _jwt() -> str:
    return auth_service.create_access_token({"user_id": USER_ID, "role": "user"})


def _auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


async def _make_key(env, scopes: list[str]) -> str:
    async with env.factory() as session:
        user = await session.get(User, USER_ID)
        _, raw = await api_key_service.create_key(
            session, user=user, name="batch64-key", scopes=list(scopes)
        )
        return raw


def _assert_scope_denied(response) -> None:
    assert response.status_code == 403, response.text
    assert response.json()["error_code"] == "AUTHORIZATION_ERROR", response.text


# ── 1. 默认拒绝：未声明 scope 的端点对 dm_ key 一律 403 ─────────────────────


@pytest.mark.asyncio
async def test_unscoped_endpoint_is_default_denied_for_api_key(env):
    """``/users/me`` 没有声明任何 scope：chat:read key 必须 403。

    变异：撤掉 ``bootstrap.build_app`` 的全局 ``enforce_api_key_route_scope``
    依赖 → 本用例会返回 200（RED）。JWT 对照仍 200，证明默认拒绝只针对 key。
    """
    raw = await _make_key(env, ["chat:read"])

    _assert_scope_denied(await env.client.get("/api/v1/users/me", headers=_auth(raw)))

    jwt_response = await env.client.get("/api/v1/users/me", headers=_auth(_jwt()))
    assert jwt_response.status_code == 200, jwt_response.text


@pytest.mark.asyncio
async def test_credentials_manage_key_still_denied_on_unscoped_endpoint(env):
    """即使 key 带有 credentials:manage，未声明 scope 的端点仍默认拒绝。"""
    raw = await _make_key(env, [CREDENTIAL_SCOPE])

    _assert_scope_denied(await env.client.get("/api/v1/users/me", headers=_auth(raw)))


# ── 2. 凭证铸造/管理端点：chat:read key 全部 403 ─────────────────────────

CREDENTIAL_CALLS = (
    (
        "create_user",
        "post",
        "/api/v1/users/",
        {
            "json": {
                "username": "batch64created",
                "email": "batch64created@example.com",
                "password": "S3cure-pass!",
                "role": "user",
            }
        },
    ),
    ("update_role", "put", f"/api/v1/users/{OTHER_USER_ID}/role", {"params": {"role": "user"}}),
    ("create_api_key", "post", "/api/v1/api-keys", {"json": {"name": "nope"}}),
    ("revoke_api_key", "delete", "/api/v1/api-keys/missing-key", {}),
    (
        "create_scim_token",
        "post",
        f"/api/v1/organizations/{ORG_ID}/scim/tokens",
        {"json": {"name": "nope"}},
    ),
    ("revoke_scim_token", "delete", f"/api/v1/organizations/{ORG_ID}/scim/tokens/1", {}),
    (
        "update_sso",
        "put",
        f"/api/v1/organizations/{ORG_ID}/sso",
        {
            "json": {
                "issuer": "https://idp.example.com",
                "client_id": "client",
            }
        },
    ),
    ("delete_sso", "delete", f"/api/v1/organizations/{ORG_ID}/sso", {}),
    (
        "create_im_channel",
        "post",
        "/api/v1/im/channels",
        {
            "json": {
                "provider": "feishu",
                "name": "nope",
                "app_secret": "secret",
            }
        },
    ),
    (
        "rotate_im_secret",
        "post",
        "/api/v1/im/channels/ch-64/rotate-secret",
        {
            "json": {
                "app_secret": "new-secret",
            }
        },
    ),
    (
        "create_outbound_webhook",
        "post",
        f"/api/v1/organizations/{ORG_ID}/outbound-webhooks",
        {"json": {"name": "nope", "url": "https://example.com/hook"}},
    ),
    (
        "create_publication",
        "post",
        "/api/v1/kb-publications",
        {
            "json": {
                "knowledge_base_id": "kb-64",
                "title": "nope",
            }
        },
    ),
)


@pytest.mark.asyncio
@pytest.mark.parametrize("name,method,path,kwargs", CREDENTIAL_CALLS)
async def test_chat_read_key_denied_on_credential_endpoints(env, name, method, path, kwargs):
    """``chat:read`` key 对每个凭证铸造/管理端点都必须 403。"""
    raw = await _make_key(env, ["chat:read"])
    response = await getattr(env.client, method)(path, headers=_auth(raw), **kwargs)
    _assert_scope_denied(response)


# ── 3. 显式 credentials:manage / JWT 可通过门禁（正向对照）─────────────────


@pytest.mark.asyncio
async def test_credentials_manage_key_can_create_user(env):
    """正向：credentials:manage key 通过建用户端点的 scope 门禁。

    变异：删掉 ``create_user_admin`` 的 require_scope → 路由变成默认拒绝，
    本用例 403（RED）。
    """
    raw = await _make_key(env, [CREDENTIAL_SCOPE])
    response = await env.client.post(
        "/api/v1/users/",
        headers=_auth(raw),
        json={
            "username": "batch64alloweduser",
            "email": "batch64alloweduser@example.com",
            "password": "S3cure-pass!",
            "role": "user",
        },
    )
    assert response.status_code == 200, response.text
    assert response.json().get("user_id")

    async with env.factory() as session:
        created = (
            await session.execute(select(User).where(User.username == "batch64alloweduser"))
        ).scalar_one_or_none()
    assert created is not None


@pytest.mark.asyncio
async def test_credentials_manage_scope_is_issuable_via_http(env):
    """端到端：JWT 显式签发 credentials:manage key → 该 key 可建用户。

    同时钉住默认签发集合不变（隐式创建不带 credentials:manage）。
    """
    from app.services.api_key_service import DEFAULT_SCOPES

    r = await env.client.post(
        "/api/v1/api-keys",
        json={"name": "cred-key", "scopes": [CREDENTIAL_SCOPE]},
        headers=_auth(_jwt()),
    )
    assert r.status_code == 200, r.text
    assert r.json()["data"]["scopes"] == [CREDENTIAL_SCOPE]
    raw = r.json()["data"]["api_key"]

    r = await env.client.post(
        "/api/v1/users/",
        headers=_auth(raw),
        json={
            "username": "batch64viahttp",
            "email": "batch64viahttp@example.com",
            "password": "S3cure-pass!",
            "role": "user",
        },
    )
    assert r.status_code == 200, r.text

    default_r = await env.client.post(
        "/api/v1/api-keys", json={"name": "default-key"}, headers=_auth(_jwt())
    )
    assert default_r.status_code == 200, default_r.text
    assert default_r.json()["data"]["scopes"] == list(DEFAULT_SCOPES)
    assert CREDENTIAL_SCOPE not in DEFAULT_SCOPES


@pytest.mark.asyncio
async def test_credentials_manage_key_can_list_guarded_router(env):
    """正向：出站 Webhook router 级门禁接受 credentials:manage key。

    变异：删掉 router 的 require_scope → 整组路由变默认拒绝 → 本用例 403。
    """
    raw = await _make_key(env, [CREDENTIAL_SCOPE])
    response = await env.client.get(
        f"/api/v1/organizations/{ORG_ID}/outbound-webhooks", headers=_auth(raw)
    )
    assert response.status_code == 200, response.text
    assert response.json()["items"] == []


@pytest.mark.asyncio
async def test_jwt_user_can_manage_api_keys_and_credentials(env):
    """JWT 行为不变：API key 管理 + 凭证管理端点均不因 scope 被拒。"""
    headers = _auth(_jwt())
    assert (await env.client.get("/api/v1/api-keys", headers=headers)).status_code == 200
    assert (
        await env.client.get(f"/api/v1/organizations/{ORG_ID}/outbound-webhooks", headers=headers)
    ).status_code == 200


@pytest.mark.asyncio
async def test_api_key_management_remains_jwt_only(env):
    """API key 管理刻意比任务书更严：即使 key 有 credentials:manage 也 403。

    这是 issue #496 的既有纵深防御（key 不能管理/铸造 key），本批不放宽。
    """
    raw = await _make_key(env, list(valid_scopes()))
    headers = _auth(raw)
    _assert_scope_denied(await env.client.get("/api/v1/api-keys", headers=headers))
    _assert_scope_denied(
        await env.client.post("/api/v1/api-keys", json={"name": "x"}, headers=headers)
    )
    _assert_scope_denied(await env.client.delete("/api/v1/api-keys/x", headers=headers))


# ── 4. 既有合法 API-key 流程不回归 ─────────────────────────────────────────


@pytest.mark.asyncio
async def test_chat_and_knowledge_api_key_flows_still_work(env):
    """既有显式 scope 的 chat/knowledge 端点继续可用（默认拒绝不误伤）。"""
    chat_key = await _make_key(env, ["chat:read"])
    response = await env.client.get("/api/v1/chat/conversations", headers=_auth(chat_key))
    assert response.status_code == 200, response.text

    knowledge_key = await _make_key(env, ["knowledge:read"])
    response = await env.client.get("/api/v1/knowledge/", headers=_auth(knowledge_key))
    assert response.status_code == 200, response.text


# ── 5. 文档化 API-key 路由（SDK / MCP）：显式 scope 放行，缺失仍 403 ────────


@pytest.mark.asyncio
async def test_agent_tools_accepts_chat_read_scope(env):
    """SDK `client.tools.list()`：chat:read key 必须可用（不是默认拒绝）。"""
    raw = await _make_key(env, ["chat:read"])
    response = await env.client.get("/api/v1/agent/tools", headers=_auth(raw))
    assert response.status_code == 200, response.text
    assert response.json()["success"] is True


@pytest.mark.asyncio
async def test_agent_session_create_accepts_chat_write_scope(env, monkeypatch):
    """SDK quick start 第一步 `sessions.create()`：chat:write key 必须可用。"""
    import app.core.database as db_module

    monkeypatch.setattr(db_module, "AsyncSessionLocal", env.factory)
    raw = await _make_key(env, ["chat:write"])
    response = await env.client.post(
        "/api/v1/agent/sessions",
        json={"title": "sdk-demo"},
        headers=_auth(raw),
    )
    assert response.status_code == 200, response.text
    assert response.json()["success"] is True


@pytest.mark.asyncio
async def test_session_fork_accepts_chat_write_scope(env):
    """SDK `sessions.fork()`：chat:write key 越过 scope 门禁（源会话不存在 → 404）。"""
    raw = await _make_key(env, ["chat:write"])
    response = await env.client.post(
        "/api/v1/sessions/missing-session/fork",
        json={},
        headers=_auth(raw),
    )
    assert response.status_code == 404, response.text


@pytest.mark.asyncio
async def test_knowledge_search_accepts_knowledge_read_scope(env, monkeypatch):
    """SDK `knowledge.search()`：knowledge:read key 越过门禁并完成 handler。"""
    from app.api.v1.endpoints import knowledge as knowledge_endpoint

    async def _fake_search(**kwargs):  # noqa: ANN003
        return (
            [
                {
                    "id": "chunk-1",
                    "text": "hello",
                    "score": 0.9,
                    "source": {"filename": "doc.txt"},
                }
            ],
            {},
        )

    async def _no_quota(*args, **kwargs):  # noqa: ANN002, ANN003
        return None

    monkeypatch.setattr(
        knowledge_endpoint.knowledge_service, "search_knowledge_with_meta", _fake_search
    )
    monkeypatch.setattr(
        knowledge_endpoint.organization_settings_service, "ensure_monthly_quota", _no_quota
    )

    raw = await _make_key(env, ["knowledge:read"])
    response = await env.client.post(
        "/api/v1/knowledge/search",
        json={"query": "hello", "organization_id": ORG_ID, "top_k": 3},
        headers=_auth(raw),
    )
    assert response.status_code == 200, response.text
    assert response.json()["results"][0]["id"] == "chunk-1"


@pytest.mark.asyncio
async def test_mcp_management_accepts_chat_read_scope(env):
    """`/mcp/servers` 读面：chat:read key 必须可用。"""
    raw = await _make_key(env, ["chat:read"])
    response = await env.client.get("/api/v1/mcp/servers", headers=_auth(raw))
    assert response.status_code == 200, response.text
    assert response.json()["success"] is True


@pytest.mark.asyncio
async def test_inbound_mcp_accepts_knowledge_read_scope(env, monkeypatch):
    """入站 MCP（dm_ key-only）：knowledge:read key 放行并由 MCP 中间件认证。

    路由层用 ``api_key_scope_declaration`` 只做策略声明；真实认证由
    ``MCPAuthMiddleware`` 完成。这里把它接到 fake 下游 app 上，验证：
    knowledge:read key → 200；chat:read key → 中间件 403 insufficient_scope。
    """
    from starlette.responses import JSONResponse

    import app.mcp_server.server as inbound_server
    from app.mcp_server.auth import MCPAuthMiddleware

    monkeypatch.setattr(settings, "MCP_SERVER_ENABLED", True)

    class _FakeInbound:
        asgi_app = MCPAuthMiddleware(
            JSONResponse({"ok": True}),
            session_factory=env.factory,
            is_running=lambda: True,
        )

    monkeypatch.setattr(inbound_server, "get_inbound_mcp_server", lambda: _FakeInbound())

    good = await _make_key(env, ["knowledge:read"])
    response = await env.client.post("/api/v1/mcp/server", json={}, headers=_auth(good))
    assert response.status_code == 200, response.text
    assert response.json() == {"ok": True}

    weak = await _make_key(env, ["chat:read"])
    denied = await env.client.post("/api/v1/mcp/server", json={}, headers=_auth(weak))
    assert denied.status_code == 403, denied.text
    assert denied.json()["error"] == "insufficient_scope"


# scope 缺失的 key 在这些文档化路由上仍必须被拒绝（默认拒绝/逐项 scope）。
DOCUMENTED_ROUTE_DENIALS = (
    ("agent_tools", "get", "/api/v1/agent/tools", ["knowledge:read"], {}),
    (
        "agent_session_create",
        "post",
        "/api/v1/agent/sessions",
        ["chat:read"],
        {"json": {"title": "nope"}},
    ),
    (
        "session_fork",
        "post",
        "/api/v1/sessions/missing-session/fork",
        ["chat:read"],
        {"json": {}},
    ),
    (
        "knowledge_search",
        "post",
        "/api/v1/knowledge/search",
        ["chat:write"],
        {"json": {"query": "x", "organization_id": ORG_ID}},
    ),
    ("mcp_servers", "get", "/api/v1/mcp/servers", ["knowledge:read"], {}),
    ("agent_tasks", "get", "/api/v1/agent/tasks", ["knowledge:read"], {}),
)


@pytest.mark.asyncio
@pytest.mark.parametrize("name,method,path,scopes,kwargs", DOCUMENTED_ROUTE_DENIALS)
async def test_documented_routes_still_deny_unscoped_keys(env, name, method, path, scopes, kwargs):
    raw = await _make_key(env, scopes)
    response = await getattr(env.client, method)(path, headers=_auth(raw), **kwargs)
    _assert_scope_denied(response)

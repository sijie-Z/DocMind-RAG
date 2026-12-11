"""批次六十四 / H-01：路由级 API-key 策略默认拒绝（机制单测 + 全量路由矩阵）。

``enforce_api_key_route_scope`` 是挂在 FastAPI 全局依赖上的闸门：请求带
``Bearer dm_...`` 时，只有路由依赖树里存在 ``require_scope`` / ``require_jwt_user``
标记才放行。本文件钉住：

- 无声明 → dm_ key 403；JWT / 无凭证 → 放行；
- ``require_scope`` / ``require_jwt_user`` 标记可被收集；
- 凭证铸造/管理端点在真实 app 路由表里全部声明了 ``credentials:manage``
  （或 API key 管理端点的 JWT-only）。删除任一端点 guard → 对应矩阵行红。
"""

from types import SimpleNamespace

import pytest

from app.core.api_key_policy import (
    enforce_api_key_route_scope,
    route_api_key_policy,
    route_declares_api_key_policy,
)
from app.core.security import require_jwt_user, require_scope
from app.exceptions import AuthorizationError


def _route(*calls) -> SimpleNamespace:
    """构造最小 FastAPI Dependant 替身：route.dependant.dependencies[].call。"""
    deps = [SimpleNamespace(call=call, dependencies=[]) for call in calls]
    return SimpleNamespace(dependant=SimpleNamespace(call=None, dependencies=deps))


def _request(route, authorization: str | None = None) -> SimpleNamespace:
    headers = {}
    if authorization is not None:
        headers["authorization"] = authorization
    return SimpleNamespace(headers=headers, scope={"route": route})


# ── 机制：默认拒绝 ──────────────────────────────────────────────────────────


async def test_dm_key_on_unscoped_route_is_403():
    """没有任何策略声明 → dm_ key 403。变异：删掉全局依赖 → 本用例不抛。"""
    route = _route(lambda: None)  # 一个无标记的普通依赖
    with pytest.raises(AuthorizationError) as exc:
        await enforce_api_key_route_scope(_request(route, "Bearer dm_leaked_key"))
    assert exc.value.status_code == 403
    assert exc.value.error_code == "AUTHORIZATION_ERROR"


async def test_jwt_and_anonymous_pass_even_on_unscoped_route():
    route = _route()
    assert await enforce_api_key_route_scope(_request(route, "Bearer header.payload.sig")) is None
    assert await enforce_api_key_route_scope(_request(route, None)) is None


async def test_scim_bearer_is_not_treated_as_api_key():
    """``dm_scim_`` 与 API Key 同属 ``dm_`` 命名空间但有独立认证链路，不得误拦。"""
    route = _route()
    assert (
        await enforce_api_key_route_scope(_request(route, "Bearer dm_scim_unknown_token")) is None
    )


async def test_dm_key_passes_gate_when_route_declares_scope():
    """声明了 require_scope 的路由由下游 checker 逐项校验，全局闸门放行。"""
    route = _route(require_scope("chat:read"))
    assert await enforce_api_key_route_scope(_request(route, "Bearer dm_key")) is None
    scopes, jwt_only = route_api_key_policy(route)
    assert scopes == frozenset({"chat:read"})
    assert jwt_only is False


async def test_dm_key_passes_gate_for_jwt_only_route():
    """JWT-only 是显式策略：全局闸门放行，由 require_jwt_user 抛更具体的 403。"""
    route = _route(require_jwt_user)
    assert route_declares_api_key_policy(route) is True
    assert await enforce_api_key_route_scope(_request(route, "Bearer dm_key")) is None


# ── 真实 app 路由矩阵：凭证端点必须显式声明 ────────────────────────────────

CREDENTIAL_SCOPE = "credentials:manage"

CREDENTIAL_ROUTES = (
    ("POST", "/api/v1/users/"),
    ("PUT", "/api/v1/users/{user_id:int}"),
    ("PUT", "/api/v1/users/{user_id:int}/password"),
    ("PUT", "/api/v1/users/{user_id}/role"),
    ("DELETE", "/api/v1/users/{user_id}"),
    ("POST", "/api/v1/users/api-key"),
    ("DELETE", "/api/v1/users/api-key"),
    ("POST", "/api/v1/organizations/{organization_id}/scim/tokens"),
    ("DELETE", "/api/v1/organizations/{organization_id}/scim/tokens/{token_id}"),
    ("PUT", "/api/v1/organizations/{organization_id}/sso"),
    ("DELETE", "/api/v1/organizations/{organization_id}/sso"),
    ("POST", "/api/v1/organizations/{organization_id}/sso/domains"),
    ("DELETE", "/api/v1/organizations/{organization_id}/sso/domains/{domain}"),
    ("POST", "/api/v1/im/channels"),
    ("PATCH", "/api/v1/im/channels/{channel_id}"),
    ("DELETE", "/api/v1/im/channels/{channel_id}"),
    ("POST", "/api/v1/im/channels/{channel_id}/rotate-secret"),
    ("POST", "/api/v1/organizations/{organization_id}/outbound-webhooks"),
    ("PATCH", "/api/v1/organizations/{organization_id}/outbound-webhooks/{endpoint_id}"),
    ("DELETE", "/api/v1/organizations/{organization_id}/outbound-webhooks/{endpoint_id}"),
    (
        "POST",
        "/api/v1/organizations/{organization_id}/outbound-webhooks/{endpoint_id}/rotate-secret",
    ),
    ("POST", "/api/v1/kb-publications"),
    ("POST", "/api/v1/kb-publications/{publication_id}/rotate"),
    ("POST", "/api/v1/kb-publications/{publication_id}/revoke"),
)

JWT_ONLY_ROUTES = (
    ("GET", "/api/v1/api-keys"),
    ("POST", "/api/v1/api-keys"),
    ("DELETE", "/api/v1/api-keys/{key_id}"),
)


def _iter_effective_routes(routes):
    """展开 FastAPI 路由树，产出 ``(route, full_path, methods)``。

    FastAPI ≥ 0.142 把 ``include_router`` 表示为惰性 ``_IncludedRouter`` 节点；
    ``app.routes``/``router.routes`` 里没有具体 APIRoute，必须经
    ``effective_route_contexts()`` 才能拿到挂载后的完整 path 与原始 route
    （policy 标记挂在原始 route 的 ``dependant`` 上）。旧版本（如 0.135）
    include 会立即展开，走下面的 eager 分支。两条路径都不跳过任何路由。
    """
    for route in routes:
        expand = getattr(route, "effective_route_contexts", None)
        if callable(expand):
            for context in expand():
                original = getattr(context, "original_route", None)
                path = getattr(context, "path", None)
                methods = getattr(context, "methods", None) or set()
                if original is not None and path is not None:
                    yield original, path, methods
            continue
        path = getattr(route, "path", None)
        methods = getattr(route, "methods", None) or set()
        if path is not None:
            yield route, path, methods


def _route_index():
    """基于**全量 bundle** 的 API router 建索引（与测试进程 profile 解耦）。

    CI 全量套件里其它测试可能已加载非 web profile；直接读 ``app.main.app``
    会因 bundle 组合不同而缺路由（此前误报“路由不存在”）。这里显式构建
    ``ALL_BUNDLES`` router 并挂到 ``/api/v1``，再展开惰性 include，确保
    文档化路由逐条可断言。
    """
    from fastapi import APIRouter

    from app.api.v1.router import ALL_BUNDLES, build_router

    mounted = APIRouter()
    mounted.include_router(build_router(list(ALL_BUNDLES)), prefix="/api/v1")
    index = {}
    for route, path, methods in _iter_effective_routes(mounted.routes):
        for method in methods:
            if method in ("HEAD", "OPTIONS"):
                continue
            index[(method, path)] = route
    assert index, "路由矩阵为空：FastAPI include 展开失败（拒绝静默跳过）"
    return index


@pytest.mark.parametrize("method,path", CREDENTIAL_ROUTES)
def test_credential_route_declares_credentials_manage(method, path):
    """每个凭证铸造/管理端点都必须显式声明 credentials:manage。

    变异：删掉任一端点的 ``Depends(require_scope("credentials:manage"))`` →
    对应参数化行红（路由退化为默认拒绝，credentials key 也无法访问）。
    """
    route = _route_index().get((method, path))
    assert route is not None, f"路由不存在: {method} {path}"
    scopes, jwt_only = route_api_key_policy(route)
    assert CREDENTIAL_SCOPE in scopes, f"{method} {path} 缺少 credentials:manage: {scopes}"
    assert jwt_only is False


@pytest.mark.parametrize("method,path", JWT_ONLY_ROUTES)
def test_api_key_management_routes_remain_jwt_only(method, path):
    """API key 管理保持 JWT-only（比 credentials:manage 更严，issue #496）。"""
    route = _route_index().get((method, path))
    assert route is not None, f"路由不存在: {method} {path}"
    scopes, jwt_only = route_api_key_policy(route)
    assert jwt_only is True
    assert CREDENTIAL_SCOPE not in scopes


#: SDK README / MCP 文档中承诺可用的 API-key 路由 → 必须显式声明的 scope。
DOCUMENTED_API_KEY_ROUTES = (
    ("GET", "/api/v1/agent/tools", "chat:read"),
    ("POST", "/api/v1/agent/sessions", "chat:write"),
    ("DELETE", "/api/v1/agent/sessions/{session_id}", "chat:write"),
    ("GET", "/api/v1/agent/tasks", "chat:read"),
    ("GET", "/api/v1/agent/tasks/{task_id}", "chat:read"),
    ("GET", "/api/v1/agent/tasks/{task_id}/stream", "chat:read"),
    ("GET", "/api/v1/agent/tasks/{task_id}/replay", "chat:read"),
    ("POST", "/api/v1/agent/feedback", "chat:write"),
    ("POST", "/api/v1/sessions/{session_id}/fork", "chat:write"),
    ("GET", "/api/v1/sessions/{session_id}/lineage", "chat:read"),
    ("POST", "/api/v1/agent/sessions/{session_id}/fork", "chat:write"),
    ("GET", "/api/v1/agent/sessions/{session_id}/lineage", "chat:read"),
    ("POST", "/api/v1/knowledge/search", "knowledge:read"),
    ("GET", "/api/v1/mcp/servers", "chat:read"),
    ("POST", "/api/v1/mcp/servers", "chat:write"),
    ("PATCH", "/api/v1/mcp/servers/{server_id}", "chat:write"),
    ("DELETE", "/api/v1/mcp/servers/{server_id}", "chat:write"),
    ("POST", "/api/v1/mcp/servers/{server_id}/test", "chat:write"),
    ("POST", "/api/v1/mcp/servers/{server_id}/reload", "chat:write"),
    ("PUT", "/api/v1/mcp/servers/{server_id}/enablement", "chat:write"),
    ("GET", "/api/v1/mcp/servers/{server_id}/audit", "chat:read"),
    ("POST", "/api/v1/mcp/server", "knowledge:read"),
    ("POST", "/api/v1/mcp/server/", "knowledge:read"),
)


@pytest.mark.parametrize("method,path,expected", DOCUMENTED_API_KEY_ROUTES)
def test_documented_api_key_routes_declare_scopes(method, path, expected):
    """SDK/MCP 文档化的 API-key 路由必须显式声明 scope，否则 default-deny 误杀。

    变异：删掉任一 `Depends(require_scope(...))` → 对应参数化行红，且
    真实 app 请求会退化为 403（见 tests/api/test_batch64_api_key_default_deny.py）。
    """
    route = _route_index().get((method, path))
    assert route is not None, f"路由不存在: {method} {path}"
    scopes, _ = route_api_key_policy(route)
    assert expected in scopes, f"{method} {path} 缺少 {expected}: {scopes}"


def test_unscoped_user_profile_route_has_no_policy():
    """``/users/me`` 未声明策略 → 由默认拒绝拦截 dm_ key。"""
    route = _route_index()[("GET", "/api/v1/users/me")]
    assert route_declares_api_key_policy(route) is False


def test_existing_scoped_routes_still_declare_scopes():
    """既有 API-key 合法流程（chat/knowledge/agent/rpc）仍显式声明 scope。"""
    index = _route_index()
    for method, path, expected in (
        ("GET", "/api/v1/chat/conversations", "chat:read"),
        ("GET", "/api/v1/knowledge/", "knowledge:read"),
        ("GET", "/api/v1/agent/sessions", "chat:read"),
        ("POST", "/api/v1/rpc", "rpc"),
    ):
        route = index.get((method, path))
        assert route is not None, f"路由不存在: {method} {path}"
        scopes, _ = route_api_key_policy(route)
        assert expected in scopes, f"{method} {path} 缺少 {expected}: {scopes}"

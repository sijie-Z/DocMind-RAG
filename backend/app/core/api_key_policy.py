"""API Key 路由级策略（批次六十四 / 安全审计 H-01）。

问题：``require_scope`` 是**按端点显式声明**的可选依赖。只有写了
``Depends(require_scope(...))`` 的端点才会检查 ``dm_`` key 的 scope；没写的
管理端点（建用户、建 key、SCIM/SSO/IM/Webhook secret、公开 KB 发布）会直接
沿用 key 所属用户的 RBAC —— 一把 ``chat:read`` key 因此可以铸造成组织管理员。

修复口径：**默认拒绝**。本模块提供两个部件：

1. ``require_scope`` 生成的 checker 上打 ``_docmind_api_key_scope`` 标记，
   ``require_jwt_user`` 上打 ``_docmind_api_key_jwt_only`` 标记；
2. 全局依赖 :func:`enforce_api_key_route_scope`：请求携带 ``Bearer dm_...``
   时，沿 ``request.scope["route"].dependant`` 依赖树收集显式策略；**一个
   声明都没有 ⇒ 403**。JWT 请求、无 Authorization 请求零影响（直接放行，
   行为与修复前完全一致）。

这样未来新增端点天然是 default-deny：忘记声明 scope 的端点只对 JWT / 匿名
开放，不会把受限 API key 静默提升为全量权限。
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

from fastapi import Request

from app.exceptions import AuthorizationError

#: 挂在 ``require_scope`` 返回的 checker 上（值是 scope 字符串的 tuple）。
SCOPE_MARKER = "_docmind_api_key_scope"
#: 挂在 ``require_jwt_user`` 上：该端点只允许 JWT，API key 一律 403。
JWT_ONLY_MARKER = "_docmind_api_key_jwt_only"

#: 凭证铸造 / 认证配置管理专用 scope。**不在** ``DEFAULT_SCOPES`` 里，
#: 只有显式请求才签发（JWT 会话创建 API key 时可用）。
CREDENTIALS_MANAGE_SCOPE = "credentials:manage"

#: ``dm_`` 命名空间下**不是** API Key 的凭据前缀。SCIM Bearer
#: （``scim_service.TOKEN_PLAINTEXT_PREFIX``）也以 ``dm_`` 开头，但它有独立
#: 认证/组织绑定链路，绝不能套用 API-key 路由策略（否则 SCIM 协议面全 403）。
_NON_API_KEY_DM_PREFIXES = ("dm_scim_",)


def is_api_key_token(token: str) -> bool:
    """Bearer 明文是否为 DocMind API Key（排除 SCIM 等 ``dm_`` 子命名空间）。"""
    if not token.startswith("dm_"):
        return False
    return not any(token.startswith(prefix) for prefix in _NON_API_KEY_DM_PREFIXES)


def api_key_scope_declaration(scope: str):
    """**仅声明**路由允许哪个 scope 的 API key，不做认证（无 DB 依赖）。

    专供已有独立认证链路的原样 ASGI 端点（入站 MCP Server）：其
    ``MCPAuthMiddleware`` 自己完成 key 认证、``knowledge:read`` scope 与绑定
    组织校验，路由层只需要让全局 default-deny 知道「这不是未声明端点」。
    否则路由依赖会再跑一遍 ``auth_service``（双 bcrypt、额外 DB 会话，并改变
    错误信封）。

    安全约束：使用本声明的前提是端点**必须**另有真实认证/授权实现；它绝不
    等价于 ``require_scope``，不要用于普通 FastAPI 端点。
    """

    async def _declaration() -> None:
        return None

    setattr(_declaration, SCOPE_MARKER, (scope,))
    return _declaration


def iter_dependant_calls(dependant: Any) -> Iterator[Any]:
    """深度遍历 FastAPI ``Dependant`` 树，逐项产出依赖 callable。

    ``Dependant`` 是 FastAPI 内部结构（``route.dependant``），字段名多年来
    稳定为 ``call`` / ``dependencies``；这里只读不写，并用 getattr 兜底，
    将来结构变化时最多退化为「没有声明 → 默认拒绝」（fail closed）。
    """
    stack = [dependant]
    seen: set[int] = set()
    while stack:
        node = stack.pop()
        if node is None or id(node) in seen:
            continue
        seen.add(id(node))
        call = getattr(node, "call", None)
        if call is not None:
            yield call
        stack.extend(getattr(node, "dependencies", ()) or ())


def route_api_key_policy(route: Any) -> tuple[frozenset[str], bool]:
    """返回 ``(声明的 API-key scopes, 是否 JWT-only)``。未知路由 → 空声明。"""
    scopes: set[str] = set()
    jwt_only = False
    dependant = getattr(route, "dependant", None)
    if dependant is not None:
        for call in iter_dependant_calls(dependant):
            declared = getattr(call, SCOPE_MARKER, None)
            if declared:
                scopes.update(str(scope) for scope in declared)
            if getattr(call, JWT_ONLY_MARKER, False):
                jwt_only = True
    return frozenset(scopes), jwt_only


def route_declares_api_key_policy(route: Any) -> bool:
    """端点是否显式声明了 API-key 策略（scope 或 JWT-only）。"""
    scopes, jwt_only = route_api_key_policy(route)
    return bool(scopes) or jwt_only


def _bearer_token(request: Request) -> str | None:
    value = request.headers.get("authorization")
    if not value:
        return None
    scheme, _, token = value.partition(" ")
    if scheme.strip().lower() != "bearer":
        return None
    token = token.strip()
    return token or None


async def enforce_api_key_route_scope(request: Request = None) -> None:  # type: ignore[assignment]
    """全局依赖：``dm_`` key 只能进入显式声明了策略的端点。

    - 非 ``dm_`` 凭证（JWT / 无凭证 / 其它 scheme）直接放行，由端点自身的
      认证依赖处理（行为不变）；
    - ``dm_`` key 且路由没有任何 scope/JWT-only 声明 → 403；
    - 声明了 scope 的端点继续由 ``require_scope`` 逐项校验（本函数不重复）；
    - 声明为 JWT-only 的端点由 ``require_jwt_user`` 给出更具体的 403。

    ``request`` 带默认值是为了 WebSocket 路由：FastAPI 的全局依赖同样会挂到
    WS 路由，但只对 HTTP ``Request`` 注入该参数；WS 下保持 ``None`` 直接放行
    （WS 只接受 JWT access token，见 ``core/ws_auth.py``，不存在 API-key 面）。
    """
    if request is None:
        return
    token = _bearer_token(request)
    if token is None or not is_api_key_token(token):
        return
    route = request.scope.get("route")
    if route is None or not route_declares_api_key_policy(route):
        raise AuthorizationError("API Key 不能访问未声明 scope 的端点")


__all__ = [
    "CREDENTIALS_MANAGE_SCOPE",
    "JWT_ONLY_MARKER",
    "SCOPE_MARKER",
    "api_key_scope_declaration",
    "enforce_api_key_route_scope",
    "is_api_key_token",
    "iter_dependant_calls",
    "route_api_key_policy",
    "route_declares_api_key_policy",
]

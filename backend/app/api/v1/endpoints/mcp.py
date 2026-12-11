"""MCP 端点（出站生命周期管理 + 入站 Server 兼容）。

批次五十五起，``/api/v1/mcp/servers`` 从“只读状态（平台管理员）”升级为：

- **读**：所有已认证用户可见 *可用* 的全局/本组织 server（工具名/状态），
  管理字段只对有管理权的管理员返回；
- **写**：平台管理员管理全局 server 与任意组织；组织管理员只能管理本组织
  server 与全局 server 的本组织 enablement（enabled / tool_allowlist）；
  组织永远不能扩大平台禁用面（平台 disabled 时组织 enable 409）；
- **测试/重载**：有界连接 + 脱敏错误；重载原子交换注册（冲突 409、失败回滚）；
- **审计**：每次出站 ``tools/call`` 由 manager 写 ``mcp_outbound_audit``；
  ``GET /{id}/audit`` 平台管理员可查任意组织，组织管理员只查本组织，
  跨组织 server 一律 404。

响应保持仓库惯例 ``{"success": True, "data": ...}``；错误走全局 AppError
handler。headers/env 只返回字段名 + 固定掩码，密文/明文/密钥绝不外显。

批次十六的 ``/server``（入站 MCP Server，Streamable HTTP，只读知识库）保持
原样：``register_mcp_server_routes`` 仍挂在同一 router 下，不新增 ROUTER_SPECS 键。
"""

from __future__ import annotations

import json
from typing import Any

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.mcp import store as mcp_store
from app.agent.mcp.config import config_from_row, validate_transport
from app.agent.mcp.manager import MCPToolCollisionError, mcp_manager
from app.agent.mcp.security import (
    MCPSecretError,
    MCPSecurityError,
    decrypt_mapping,
    mask_mapping,
    parse_server_url,
    sanitize_text,
    validate_server_name,
    validate_stdio_config,
)
from app.agent.mcp.store import MCPStoreConflictError, MCPStoreError
from app.core.config import settings
from app.core.database import get_db
from app.core.security import (
    coerce_org_id,
    get_bound_api_key_org_id,
    get_current_user,
    get_user_org_id,
    is_org_admin,
    is_platform_admin,
    require_org_admin,
    require_scope,
)
from app.exceptions import (
    AuthorizationError,
    ConflictError,
    NotFoundError,
    ServiceUnavailableError,
    UnprocessableEntityError,
)
from app.mcp_server.server import register_mcp_server_routes
from app.models.mcp import MCPServerConfig as MCPServerRow
from app.models.organization import Organization, user_organization
from app.models.user import User

router = APIRouter()


# ── 请求模型 ─────────────────────────────────────────────────────────


class MCPServerCreate(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    transport: str = "http"
    url: str | None = None
    command: str | None = None
    args: list[str] | None = None
    cwd: str | None = None
    headers: dict[str, str] | None = None
    env: dict[str, str] | None = None
    description: str = Field(default="", max_length=500)
    enabled: bool = False
    timeout: int = Field(default=30, ge=1, le=600)
    rate_limit: int = Field(default=10, ge=1, le=1000)
    verify_tls: bool = True
    allow_private_network: bool = False
    organization_id: int | None = None
    # 组织私有 server 的工具收窄名单（全局 server 用 enablement 接口按组织设置）。
    tool_allowlist: list[str] | None = None
    # 明确不支持自定义 CA：出现即 422（绝不静默忽略安全相关字段）。
    ca_cert: str | None = None


class MCPServerUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=100)
    transport: str | None = None
    url: str | None = None
    command: str | None = None
    args: list[str] | None = None
    cwd: str | None = None
    headers: dict[str, str] | None = None
    env: dict[str, str] | None = None
    description: str | None = Field(default=None, max_length=500)
    enabled: bool | None = None
    timeout: int | None = Field(default=None, ge=1, le=600)
    rate_limit: int | None = Field(default=None, ge=1, le=1000)
    verify_tls: bool | None = None
    allow_private_network: bool | None = None
    tool_allowlist: list[str] | None = None
    ca_cert: str | None = None


class EnablementUpdate(BaseModel):
    organization_id: int | None = None
    enabled: bool = True
    tool_allowlist: list[str] | None = None


# ── 权限 / 组织辅助 ──────────────────────────────────────────────────


async def _caller_org_ids(db: AsyncSession, user: User) -> set[int]:
    # F3：组织绑定的 API Key 只允许其绑定组织（与 outbound_webhooks 同口径）；
    # 即使账号本身是平台管理员/多组织管理员，也不能借绑定 key 越界。
    bound = get_bound_api_key_org_id(user)
    if bound is not None:
        return {int(bound)}
    orgs: set[int] = set()
    primary = coerce_org_id(get_user_org_id(user))
    if primary:
        orgs.add(primary)
    rows = await db.execute(
        select(user_organization.c.organization_id).where(user_organization.c.user_id == user.id)
    )
    orgs.update(int(value) for value in rows.scalars().all() if value is not None)
    return orgs


def _bound_org_id(user: User) -> int | None:
    return get_bound_api_key_org_id(user)


def _platform_scope(user: User) -> bool:
    """平台全局视图：必须是平台管理员且未使用组织绑定 API Key。"""
    return is_platform_admin(user) and _bound_org_id(user) is None


def _effective_org_id(user: User) -> int | None:
    return _bound_org_id(user) or coerce_org_id(get_user_org_id(user))


async def _resolve_target_org(
    db: AsyncSession, current_user: User, requested: int | None
) -> int | None:
    """解析写入作用域：None = 平台全局；否则必须是有权限的组织。"""
    bound = _bound_org_id(current_user)
    if bound is not None:
        target = coerce_org_id(requested) if requested is not None else bound
        if target != bound:
            raise NotFoundError("组织不存在")
        await require_org_admin(db, current_user, bound)
        return bound

    if is_platform_admin(current_user):
        if requested is None:
            return None
        org = await db.get(Organization, int(requested))
        if org is None:
            raise NotFoundError("组织不存在")
        return int(requested)

    caller_orgs = await _caller_org_ids(db, current_user)
    target = (
        coerce_org_id(requested)
        if requested is not None
        else coerce_org_id(get_user_org_id(current_user))
    )
    if target is None or target not in caller_orgs:
        # 跨组织不得泄露存在性：统一 404。
        raise NotFoundError("组织不存在")
    await require_org_admin(db, current_user, target)
    return target


async def _load_row(db: AsyncSession, server_id: int) -> MCPServerRow:
    row = await mcp_store.get_row(db, server_id)
    if row is None:
        raise NotFoundError("MCP server 不存在")
    return row


async def _manage_flag(db: AsyncSession, user: User, row: MCPServerRow) -> bool:
    bound = _bound_org_id(user)
    if bound is not None:
        # 绑定 key：全局行与其它组织行一律不可管理（跨组织按不存在处理）。
        if row.organization_id is None or int(row.organization_id) != bound:
            return False
        return await is_org_admin(db, user, bound)
    if is_platform_admin(user):
        return True
    if row.organization_id is None:
        return False
    caller_orgs = await _caller_org_ids(db, user)
    if int(row.organization_id) not in caller_orgs:
        return False
    return await is_org_admin(db, user, int(row.organization_id))


async def _require_manage(db: AsyncSession, user: User, row: MCPServerRow) -> None:
    bound = _bound_org_id(user)
    if bound is not None:
        if row.organization_id is None or int(row.organization_id) != bound:
            raise NotFoundError("MCP server 不存在")
        await require_org_admin(db, user, bound)
        return
    if is_platform_admin(user):
        return
    if row.organization_id is None:
        raise AuthorizationError("全局 MCP server 仅平台管理员可管理")
    caller_orgs = await _caller_org_ids(db, user)
    if int(row.organization_id) not in caller_orgs:
        raise NotFoundError("MCP server 不存在")
    await require_org_admin(db, user, int(row.organization_id))


async def _require_visible(db: AsyncSession, user: User, row: MCPServerRow) -> None:
    bound = _bound_org_id(user)
    if bound is not None:
        if row.organization_id is not None and int(row.organization_id) != bound:
            raise NotFoundError("MCP server 不存在")
        return
    if is_platform_admin(user):
        return
    if row.organization_id is None:
        return
    caller_orgs = await _caller_org_ids(db, user)
    if int(row.organization_id) not in caller_orgs:
        raise NotFoundError("MCP server 不存在")


async def _enablement_for(db: AsyncSession, row: MCPServerRow, current_user: User) -> Any:
    """调用者组织对 row 的 enablement（全局 server）或组织自身策略（组织 server）。"""
    bound = _bound_org_id(current_user)
    if bound is None and is_platform_admin(current_user):
        return None
    if row.organization_id is not None:
        org_id = int(row.organization_id)
        caller_orgs = await _caller_org_ids(db, current_user)
        if org_id not in caller_orgs:
            return None
    else:
        org_id = bound or _effective_org_id(current_user)
        if org_id is None:
            return None
    return await mcp_store.get_enablement(db, org_id, int(row.id))


async def _enablement_for_row_owner(db: AsyncSession, row: MCPServerRow) -> Any:
    """生命周期操作（test/reload/编辑）用：组织行取所属组织的 allowlist 策略。"""
    if row.organization_id is None:
        return None
    return await mcp_store.get_enablement(db, int(row.organization_id), int(row.id))


def _effective_enabled(row: MCPServerRow, enablement: Any) -> bool:
    if not bool(row.enabled):
        return False
    if row.organization_id is not None:
        return True  # 组织私有 server 的启停只认 config row
    if enablement is None:
        return True
    return bool(enablement.enabled)


def _cfg_for_row(row: MCPServerRow, enablement: Any):
    """状态视图用：不解密 headers/env（列表/详情只展示状态与掩码字段）。"""
    cfg = config_from_row(row)
    if enablement is not None:
        if row.organization_id is None:
            cfg.enabled = bool(row.enabled) and bool(enablement.enabled)
        cfg.tool_allowlist = mcp_store.parse_tool_allowlist(enablement.tool_allowlist)
    return cfg


def _runtime_cfg_for_row(row: MCPServerRow, enablement: Any):
    """生命周期用（test/reload/sync）：解密 headers/env，失败抛 MCPSecretError。"""
    return mcp_store.row_to_runtime_config(row, enablement=enablement)


def _raise_mapped(exc: Exception) -> None:
    if isinstance(exc, MCPStoreConflictError):
        raise ConflictError(str(exc), detail=exc.code) from exc
    if isinstance(exc, MCPSecretError):
        raise ServiceUnavailableError(
            "MCP 密钥不可用（WEBHOOK_ENCRYPTION_KEY 未配置或与密文不匹配）",
            error_code="MCP_KEY_MISSING",
        ) from None
    if isinstance(exc, MCPSecurityError):
        raise UnprocessableEntityError(str(exc), detail=exc.code) from exc
    if isinstance(exc, MCPStoreError):
        raise UnprocessableEntityError(str(exc), detail=exc.code) from exc
    raise exc


def _parse_args(raw: str | None) -> list[str]:
    try:
        data = json.loads(raw) if raw else []
    except (TypeError, ValueError):
        return []
    return [str(item) for item in data] if isinstance(data, list) else []


def _server_item(
    row: MCPServerRow,
    *,
    current_user: User,
    enablement: Any,
    manage: bool,
    detail: bool = False,
) -> dict[str, Any]:
    """行 → 响应项。普通用户只得到可用面；管理员额外得到编辑/掩码字段。"""
    cfg = _cfg_for_row(row, enablement)
    status = mcp_manager.get_server_status(cfg)
    effective = _effective_enabled(row, enablement)
    tool_names = list(status.get("tool_names") or [])
    allow = cfg.tool_allowlist
    if allow is not None:
        tool_names = [name for name in tool_names if name in allow]

    item: dict[str, Any] = {
        "id": row.id,
        "name": row.name,
        "organization_id": row.organization_id,
        "scope": "org" if row.organization_id else "global",
        "transport": row.transport,
        "description": row.description,
        "enabled": effective,
        "platform_enabled": bool(row.enabled),
        "org_enabled": bool(enablement.enabled) if enablement is not None else None,
        "org_tool_allowlist": (
            mcp_store.parse_tool_allowlist(enablement.tool_allowlist)
            if enablement is not None
            else None
        ),
        "state": "disabled" if not effective else status.get("state"),
        "tools": len(tool_names),
        "tool_names": sorted(tool_names),
        "can_manage": bool(manage),
        "last_error": (
            (sanitize_text(status.get("last_error")) if status.get("last_error") else None)
            if manage
            else None
        ),
    }
    if not manage and not detail:
        return item

    item.update(
        {
            "url": row.url,
            "command": row.command,
            "args": _parse_args(row.args),
            "cwd": row.cwd,
            "timeout": row.timeout,
            "rate_limit": row.rate_limit,
            "verify_tls": bool(cfg.verify_tls),
            "allow_private_network": bool(cfg.allow_private_network),
            "created_by": row.created_by,
            "created_at": row.created_at,
            "updated_at": row.updated_at,
        }
    )
    try:
        item["headers_masked"] = mask_mapping(decrypt_mapping(row.headers_encrypted))
        item["env_masked"] = mask_mapping(decrypt_mapping(row.env_encrypted))
    except MCPSecretError:
        # 密钥轮换/损坏：只报告“不可读”，绝不 500、绝不回显密文。
        item["headers_masked"] = {}
        item["env_masked"] = {}
        item["secret_state"] = "unreadable"
    return item


# ── 读：列表 / 详情 ──────────────────────────────────────────────────


@router.get("/servers", dependencies=[Depends(require_scope("chat:read"))])
async def list_mcp_servers(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """可见 server 列表：平台管理员全量；其余用户 = 全局 + 本组织。

    F4：管理员（本组织/平台/组织策略持有者）也能看到 disabled 行，否则停用
    后无法再启用/删除；普通成员仍只看有效启用的可用工具面。
    """
    platform = _platform_scope(current_user)
    caller_orgs = await _caller_org_ids(db, current_user)
    primary_org = _effective_org_id(current_user)
    caller_is_org_admin = False
    for org_id in sorted(caller_orgs):
        if await is_org_admin(db, current_user, org_id):
            caller_is_org_admin = True
            break
    rows = await mcp_store.list_rows(
        db,
        organization_ids=caller_orgs if not platform else None,
        organization_id=primary_org,
        include_all=platform,
    )
    items: list[dict[str, Any]] = []
    for row in rows:
        if not platform and row.organization_id is not None:
            if int(row.organization_id) not in caller_orgs:
                continue
        enablement = await _enablement_for(db, row, current_user)
        manage = await _manage_flag(db, current_user, row)
        effective = _effective_enabled(row, enablement)
        can_org_policy = not platform and row.organization_id is None and caller_is_org_admin
        if not platform and not effective and not manage and not can_org_policy:
            continue
        items.append(
            _server_item(
                row,
                current_user=current_user,
                enablement=enablement,
                manage=manage,
                detail=manage,
            )
        )
        if not manage:
            # 普通成员的“read-only 可用工具”面：不含管理/错误细节；
            # 组织策略持有者仍需要 platform/org 策略字段来重新启用。
            keys = [
                "id",
                "name",
                "organization_id",
                "scope",
                "transport",
                "description",
                "enabled",
                "state",
                "tools",
                "tool_names",
                "can_manage",
            ]
            if can_org_policy:
                keys.extend(["platform_enabled", "org_enabled", "org_tool_allowlist"])
            items[-1] = {key: items[-1][key] for key in keys}
    status = mcp_manager.get_status()
    can_create = platform or caller_is_org_admin
    return {
        "success": True,
        "data": {
            "started": status["started"],
            "servers": items,
            # 调用者可见面内的工具总数（不泄露其它组织的注册量）。
            "registered_tools": sum(int(item["tools"]) for item in items),
            "scope": "platform" if platform else "org",
            "organization_id": primary_org,
            "can_create": can_create,
        },
    }


@router.get("/servers/{server_id}", dependencies=[Depends(require_scope("chat:read"))])
async def get_mcp_server(
    server_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    row = await _load_row(db, server_id)
    await _require_visible(db, current_user, row)
    manage = await _manage_flag(db, current_user, row)
    enablement = await _enablement_for(db, row, current_user)
    if not manage and not _effective_enabled(row, enablement):
        raise NotFoundError("MCP server 不存在")
    return {
        "success": True,
        "data": _server_item(
            row,
            current_user=current_user,
            enablement=enablement,
            manage=manage,
            detail=manage,
        ),
    }


# ── 写：CRUD ─────────────────────────────────────────────────────────


async def _validate_payload(
    payload: MCPServerCreate | MCPServerUpdate,
    *,
    platform_admin: bool,
    scope_is_global: bool,
    existing: MCPServerRow | None = None,
) -> dict[str, Any]:
    """字段级安全校验（不触网、不写库）；返回规范化 updates。"""
    try:
        return _validate_payload_inner(
            payload,
            platform_admin=platform_admin,
            scope_is_global=scope_is_global,
            existing=existing,
        )
    except (MCPSecurityError, MCPStoreError) as exc:
        _raise_mapped(exc)
        raise


def _validate_payload_inner(
    payload: MCPServerCreate | MCPServerUpdate,
    *,
    platform_admin: bool,
    scope_is_global: bool,
    existing: MCPServerRow | None = None,
) -> dict[str, Any]:
    if getattr(payload, "ca_cert", None):
        raise UnprocessableEntityError(
            "不支持自定义 CA 证书（ca_cert）；TLS 仅支持系统信任库", detail="unsupported_ca"
        )
    updates: dict[str, Any] = {}
    fields = payload.model_fields_set

    transport_raw = payload.transport if "transport" in fields else None
    if transport_raw is not None:
        transport = validate_transport(transport_raw)
        if transport is None:
            raise UnprocessableEntityError(
                "transport 仅支持 stdio/http/sse", detail="invalid_transport"
            )
        updates["transport"] = transport

    if "name" in fields and payload.name is not None:
        updates["name"] = validate_server_name(payload.name)
    if "url" in fields:
        updates["url"] = (payload.url or "").strip() or None
    if "command" in fields:
        updates["command"] = (payload.command or "").strip() or None
    if "args" in fields:
        updates["args"] = [str(a) for a in (payload.args or [])]
    if "cwd" in fields:
        updates["cwd"] = (payload.cwd or "").strip() or None
    for key in ("description", "enabled", "timeout", "rate_limit"):
        if key in fields and getattr(payload, key) is not None:
            updates[key] = getattr(payload, key)
    if "headers" in fields:
        updates["headers"] = payload.headers or {}
    if "env" in fields:
        updates["env"] = payload.env or {}
    if "tool_allowlist" in fields:
        updates["tool_allowlist"] = payload.tool_allowlist

    existing_allow_private = (
        bool(getattr(existing, "allow_private_network", False)) if existing is not None else False
    )
    allow_private = updates.get("allow_private_network", existing_allow_private)
    if not scope_is_global:
        # F1：SSRF 私网豁免与关闭 TLS 校验只允许出现在平台全局 server 上。
        # 组织私有行即使由平台管理员创建，也不得携带（组织管理员会继承该行）。
        if "allow_private_network" in fields and payload.allow_private_network:
            raise AuthorizationError("SSRF 私网豁免仅平台全局服务器可设置")
        if "verify_tls" in fields and payload.verify_tls is False:
            raise UnprocessableEntityError(
                "组织私有 server 必须校验 TLS", detail="org_insecure_tls"
            )
        allow_private = False
        updates["allow_private_network"] = False
        updates["verify_tls"] = True
    else:
        if "allow_private_network" in fields and payload.allow_private_network is not None:
            allow_private = bool(payload.allow_private_network)
            if allow_private and not platform_admin:
                raise AuthorizationError("SSRF 私网豁免仅平台管理员可设置")
            updates["allow_private_network"] = allow_private

        if "verify_tls" in fields and payload.verify_tls is not None:
            updates["verify_tls"] = bool(payload.verify_tls)
            if not payload.verify_tls and (
                not platform_admin or not bool(getattr(settings, "MCP_ALLOW_INSECURE_TLS", False))
            ):
                raise UnprocessableEntityError(
                    "关闭 TLS 校验需要平台管理员且 MCP_ALLOW_INSECURE_TLS=true",
                    detail="insecure_tls",
                )

    transport = updates.get("transport", getattr(existing, "transport", None) or "http")
    url = updates.get("url", getattr(existing, "url", None))
    command = updates.get("command", getattr(existing, "command", None))
    if transport in ("http", "sse"):
        if not url:
            raise UnprocessableEntityError("http/sse server 缺少 url", detail="invalid_url")
        parse_server_url(url, allow_private=bool(allow_private))
    elif transport == "stdio":
        validate_stdio_config(
            command=command or "",
            args=updates.get("args", _parse_args(getattr(existing, "args", None))),
            env=updates.get("env") or {},
            cwd=updates.get("cwd", getattr(existing, "cwd", None)),
            platform_admin=platform_admin,
        )
    return updates


@router.post(
    "/servers",
    status_code=201,
    dependencies=[Depends(require_scope("chat:write"))],
)
async def create_mcp_server(
    payload: MCPServerCreate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    platform = _platform_scope(current_user)
    org_id = await _resolve_target_org(db, current_user, payload.organization_id)
    updates = await _validate_payload(
        payload, platform_admin=platform, scope_is_global=org_id is None
    )
    allowlist = updates.get("tool_allowlist")
    if org_id is None and allowlist is not None:
        raise UnprocessableEntityError(
            "全局 server 的 allowlist 按组织设置，请使用 enablement 接口",
            detail="global_allowlist",
        )
    if allowlist is not None and len(allowlist) > mcp_store.MAX_TOOL_ALLOWLIST:
        raise UnprocessableEntityError("tool_allowlist 条目过多", detail="allowlist_too_large")

    scope_condition = (
        MCPServerRow.organization_id.is_(None)
        if org_id is None
        else MCPServerRow.organization_id == org_id
    )
    scope_count = (
        await db.execute(select(func.count()).select_from(MCPServerRow).where(scope_condition))
    ).scalar_one()
    max_servers = max(1, int(getattr(settings, "MCP_MAX_SERVERS", 50)))
    if int(scope_count or 0) >= max_servers:
        raise ConflictError(f"server 数量已达上限 {max_servers}", detail="server_limit")

    try:
        row = await mcp_store.create_server(
            db,
            organization_id=org_id,
            name=updates["name"],
            transport=updates.get("transport", "http"),
            url=updates.get("url"),
            command=updates.get("command"),
            args=updates.get("args"),
            cwd=updates.get("cwd"),
            headers=updates.get("headers"),
            env=updates.get("env"),
            description=updates.get("description", ""),
            enabled=bool(updates.get("enabled", False)),
            allow_private_network=bool(updates.get("allow_private_network", False)),
            verify_tls=bool(updates.get("verify_tls", True)),
            timeout=int(updates.get("timeout", 30)),
            rate_limit=int(
                updates.get("rate_limit", getattr(settings, "MCP_DEFAULT_RATE_LIMIT", 10))
            ),
            created_by=current_user.id,
            platform_admin=platform,
        )
    except (MCPStoreError, MCPSecurityError) as exc:
        _raise_mapped(exc)
        raise

    if org_id is not None and allowlist is not None:
        await mcp_store.upsert_enablement(
            db,
            organization_id=org_id,
            server_id=int(row.id),
            enabled=bool(row.enabled),
            tool_allowlist=[str(v).strip()[:200] for v in allowlist if str(v).strip()],
            updated_by=current_user.id,
        )
    enablement = await _enablement_for_row_owner(db, row) if org_id is not None else None
    try:
        cfg = _runtime_cfg_for_row(row, enablement)
    except MCPSecretError as exc:
        _raise_mapped(exc)
        raise
    result = await mcp_manager.sync_server(cfg)
    return {
        "success": True,
        "data": _server_item(
            row,
            current_user=current_user,
            enablement=enablement,
            manage=True,
            detail=True,
        ),
        "sync": result,
    }


@router.patch("/servers/{server_id}", dependencies=[Depends(require_scope("chat:write"))])
async def update_mcp_server(
    server_id: int,
    payload: MCPServerUpdate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    row = await _load_row(db, server_id)
    await _require_manage(db, current_user, row)
    platform = _platform_scope(current_user)
    updates = await _validate_payload(
        payload,
        platform_admin=platform,
        scope_is_global=row.organization_id is None,
        existing=row,
    )
    if row.organization_id is None and "tool_allowlist" in payload.model_fields_set:
        raise UnprocessableEntityError(
            "全局 server 的 allowlist 按组织设置，请使用 enablement 接口",
            detail="global_allowlist",
        )
    if "name" in updates and updates["name"] != row.name:
        duplicate = await mcp_store.find_by_scope_name(db, row.organization_id, updates["name"])
        if duplicate is not None and duplicate.id != row.id:
            raise ConflictError("同 scope 下 server 名已存在", detail="mcp_server_exists")
    allowlist_update = (
        updates.pop("tool_allowlist", None)
        if "tool_allowlist" in payload.model_fields_set
        else None
    )
    previous_key = f"o{int(row.organization_id)}:{row.name}" if row.organization_id else row.name
    try:
        row = await mcp_store.update_server(db, row, updates=updates, platform_admin=platform)
    except (MCPStoreError, MCPSecurityError) as exc:
        _raise_mapped(exc)
        raise
    if row.organization_id is not None and "tool_allowlist" in payload.model_fields_set:
        await mcp_store.upsert_enablement(
            db,
            organization_id=int(row.organization_id),
            server_id=int(row.id),
            enabled=bool(row.enabled),
            tool_allowlist=(
                [str(v).strip()[:200] for v in (allowlist_update or []) if str(v).strip()]
                if allowlist_update is not None
                else None
            ),
            updated_by=current_user.id,
        )
    enablement = await _enablement_for_row_owner(db, row)
    try:
        # 仅停用（不回连）时无需解密存量密钥：密钥轮换/丢失也不阻塞紧急停用。
        cfg = (
            _runtime_cfg_for_row(row, enablement)
            if bool(row.enabled)
            else _cfg_for_row(row, enablement)
        )
    except MCPSecretError as exc:
        _raise_mapped(exc)
        raise
    result = await mcp_manager.sync_server(cfg, previous_key=previous_key)
    return {
        "success": True,
        "data": _server_item(
            row,
            current_user=current_user,
            enablement=enablement,
            manage=True,
            detail=True,
        ),
        "sync": result,
    }


@router.delete("/servers/{server_id}", dependencies=[Depends(require_scope("chat:write"))])
async def delete_mcp_server(
    server_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    row = await _load_row(db, server_id)
    await _require_manage(db, current_user, row)
    key = f"o{int(row.organization_id)}:{row.name}" if row.organization_id else row.name
    await mcp_store.delete_server(db, row)
    await mcp_manager.remove_server(key)
    mcp_manager.remove_server_policies(server_id)
    return {"success": True, "message": "MCP server 已删除"}


# ── 生命周期：test / reload ──────────────────────────────────────────


@router.post(
    "/servers/{server_id}/test",
    dependencies=[Depends(require_scope("chat:write"))],
)
async def test_mcp_server(
    server_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    row = await _load_row(db, server_id)
    await _require_manage(db, current_user, row)
    try:
        enablement = await _enablement_for_row_owner(db, row)
        cfg = _runtime_cfg_for_row(row, enablement)
        # 测试发现不受组织 allowlist 收窄：管理员看到 server 全量工具。
        cfg.tool_allowlist = None
    except MCPSecretError as exc:
        _raise_mapped(exc)
        raise
    result = await mcp_manager.test_config(cfg)
    return {"success": True, "data": result}


@router.post(
    "/servers/{server_id}/reload",
    dependencies=[Depends(require_scope("chat:write"))],
)
async def reload_mcp_server(
    server_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    row = await _load_row(db, server_id)
    await _require_manage(db, current_user, row)
    try:
        enablement = await _enablement_for_row_owner(db, row)
        cfg = _runtime_cfg_for_row(row, enablement)
    except MCPSecretError as exc:
        _raise_mapped(exc)
        raise
    try:
        result = await mcp_manager.sync_server(cfg)
    except MCPToolCollisionError as exc:
        raise ConflictError(
            "MCP 工具命名冲突，旧注册已保留", detail={"names": exc.names[:10]}
        ) from exc
    return {"success": True, "data": result}


# ── 组织收窄：enablement ─────────────────────────────────────────────


@router.put(
    "/servers/{server_id}/enablement",
    dependencies=[Depends(require_scope("chat:write"))],
)
async def update_mcp_enablement(
    server_id: int,
    payload: EnablementUpdate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    row = await _load_row(db, server_id)
    platform = _platform_scope(current_user)

    if row.organization_id is not None:
        # 组织私有 server：只维护 allowlist；启停走 PATCH /servers/{id}。
        org_id = int(row.organization_id)
        if not platform:
            caller_orgs = await _caller_org_ids(db, current_user)
            if org_id not in caller_orgs:
                raise NotFoundError("MCP server 不存在")
            await require_org_admin(db, current_user, org_id)
        allowlist = payload.tool_allowlist
        if allowlist is not None:
            if len(allowlist) > mcp_store.MAX_TOOL_ALLOWLIST:
                raise UnprocessableEntityError(
                    "tool_allowlist 条目过多", detail="allowlist_too_large"
                )
            allowlist = [str(item).strip()[:200] for item in allowlist if str(item).strip()]
        enablement = await mcp_store.upsert_enablement(
            db,
            organization_id=org_id,
            server_id=server_id,
            enabled=bool(row.enabled),
            tool_allowlist=allowlist,
            updated_by=current_user.id,
        )
        cfg = _cfg_for_row(row, enablement)
        await mcp_manager.sync_server(cfg)
        return {
            "success": True,
            "data": {
                "server_id": server_id,
                "organization_id": org_id,
                "enabled": bool(row.enabled),
                "tool_allowlist": mcp_store.parse_tool_allowlist(enablement.tool_allowlist),
            },
        }

    if platform:
        org_id = coerce_org_id(payload.organization_id)
        if org_id is None:
            raise UnprocessableEntityError(
                "平台管理员设置组织策略时必须提供 organization_id",
                detail="organization_id",
            )
        if await db.get(Organization, org_id) is None:
            raise NotFoundError("组织不存在")
    else:
        caller_orgs = await _caller_org_ids(db, current_user)
        org_id = _effective_org_id(current_user)
        if org_id is None or org_id not in caller_orgs:
            raise NotFoundError("组织不存在")
        if payload.organization_id is not None and coerce_org_id(payload.organization_id) != org_id:
            raise NotFoundError("组织不存在")
        await require_org_admin(db, current_user, org_id)

    if bool(payload.enabled) and not bool(row.enabled):
        raise ConflictError("平台已禁用该 server，组织不能覆盖平台禁用", detail="platform_disabled")
    allowlist = payload.tool_allowlist
    if allowlist is not None:
        if len(allowlist) > mcp_store.MAX_TOOL_ALLOWLIST:
            raise UnprocessableEntityError("tool_allowlist 条目过多", detail="allowlist_too_large")
        allowlist = [str(item).strip()[:200] for item in allowlist if str(item).strip()]

    enablement = await mcp_store.upsert_enablement(
        db,
        organization_id=org_id,
        server_id=server_id,
        enabled=bool(payload.enabled),
        tool_allowlist=allowlist,
        updated_by=current_user.id,
    )
    mcp_manager.set_org_policy(
        org_id,
        server_id,
        enabled=bool(enablement.enabled),
        tool_allowlist=mcp_store.parse_tool_allowlist(enablement.tool_allowlist),
    )
    return {
        "success": True,
        "data": {
            "server_id": server_id,
            "organization_id": org_id,
            "enabled": bool(enablement.enabled),
            "tool_allowlist": mcp_store.parse_tool_allowlist(enablement.tool_allowlist),
        },
    }


# ── 审计查询 ─────────────────────────────────────────────────────────


@router.get(
    "/servers/{server_id}/audit",
    dependencies=[Depends(require_scope("chat:read"))],
)
async def list_mcp_audit(
    server_id: int,
    limit: int = Query(default=mcp_store.DEFAULT_AUDIT_LIMIT, ge=1, le=mcp_store.MAX_AUDIT_LIMIT),
    offset: int = Query(default=0, ge=0),
    organization_id: int | None = None,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    row = await _load_row(db, server_id)
    await _require_visible(db, current_user, row)
    platform = _platform_scope(current_user)
    if platform:
        org_filter = coerce_org_id(organization_id) if organization_id is not None else None
    else:
        caller_orgs = await _caller_org_ids(db, current_user)
        org_filter = _effective_org_id(current_user)
        if org_filter is None or org_filter not in caller_orgs:
            raise NotFoundError("组织不存在")
        if organization_id is not None and coerce_org_id(organization_id) != org_filter:
            raise NotFoundError("组织不存在")
        # 组织管理员可查全局 server 的本组织审计；组织私有 server 需先可见。
        await require_org_admin(db, current_user, org_filter)

    rows, total = await mcp_store.list_audit(
        db,
        server_id=server_id,
        organization_id=org_filter,
        limit=limit,
        offset=offset,
    )
    return {
        "success": True,
        "data": {
            "total": total,
            "items": [
                {
                    "id": item.id,
                    "organization_id": item.organization_id,
                    "server_id": item.server_id,
                    "server_name": item.server_name,
                    "tool_name": item.tool_name,
                    "status": item.status,
                    "latency_ms": item.latency_ms,
                    "error_code": item.error_code,
                    "created_at": item.created_at,
                }
                for item in rows
            ],
        },
    }


# 入站 MCP Server：最终 URL /api/v1/mcp/server（无尾斜杠、无 307 重定向）。
register_mcp_server_routes(router)

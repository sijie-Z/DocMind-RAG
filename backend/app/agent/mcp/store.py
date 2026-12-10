"""MCP 配置真源（迁移 070）读写：DB 行 ↔ 运行时配置、组织策略、审计。

边界：
- 本模块只做 DB/映射，不做网络连接；SSRF/TLS/stdio 校验在 ``security``，
  连接生命周期在 ``manager``，HTTP 权限在 ``api/v1/endpoints/mcp``。
- headers/env 解密只在这里发生（``row_to_runtime_config``），调用方拿到的是
  运行时 dict；任何日志/响应都不得打印这些值。
- 审计写入 best-effort：失败只 warning（不含参数/结果/密钥），绝不影响工具
  调用结果。``audit_session_factory`` 可注入（测试用）。
"""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime
from typing import Any, Callable

from sqlalchemy import delete, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.mcp.config import MCPServerConfig, config_from_row, load_servers_config
from app.agent.mcp.security import (
    MCPSecretError,
    decrypt_mapping,
    encrypt_mapping,
    sanitize_text,
    validate_env,
    validate_headers,
    validate_stdio_config,
)
from app.core.database import AsyncSessionLocal
from app.models.mcp import MCPConfigMeta, MCPOrgEnablement, MCPOutboundAudit
from app.models.mcp import MCPServerConfig as MCPServerRow

logger = logging.getLogger(__name__)

MAX_AUDIT_LIMIT = 100
DEFAULT_AUDIT_LIMIT = 20
MAX_TOOL_ALLOWLIST = 200
LEGACY_IMPORT_MARKER = "legacy_json_import_v1"

AuditSessionFactory = Callable[[], AsyncSession]


class MCPStoreError(Exception):
    def __init__(self, code: str, message: str = "") -> None:
        self.code = code
        super().__init__(message or code)


class MCPStoreNotFoundError(MCPStoreError):
    pass


class MCPStoreConflictError(MCPStoreError):
    pass


# ── 读取 / 映射 ───────────────────────────────────────────────────────


def parse_tool_allowlist(raw: str | None) -> list[str] | None:
    """allowlist JSON → list；NULL/损坏按 None（不限制）——但损坏时 warning。"""
    if raw is None:
        return None
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        logger.warning("MCP 组织 allowlist JSON 损坏，按不限制处理")
        return None
    if not isinstance(data, list):
        return None
    return [str(item)[:200] for item in data if str(item).strip()][:MAX_TOOL_ALLOWLIST]


def dump_tool_allowlist(values: list[str] | None) -> str | None:
    if values is None:
        return None
    return json.dumps([str(v) for v in values], ensure_ascii=False)


def row_to_runtime_config(
    row: MCPServerRow,
    *,
    enablement: MCPOrgEnablement | None = None,
) -> MCPServerConfig:
    """DB 行 → 运行时配置（解密 headers/env；应用组织收窄策略）。"""
    cfg = config_from_row(row)
    cfg.headers = decrypt_mapping(row.headers_encrypted)
    cfg.env = decrypt_mapping(row.env_encrypted)
    if enablement is not None:
        # 全局 server：组织策略可禁用 + allowlist 收窄；组织私有 server：
        # 启停只认 config row（组织策略只承载 allowlist）。
        if row.organization_id is None:
            cfg.enabled = bool(row.enabled) and bool(enablement.enabled)
        cfg.tool_allowlist = parse_tool_allowlist(enablement.tool_allowlist)
    return cfg


async def list_rows(
    db: AsyncSession,
    *,
    organization_id: int | None = None,
    organization_ids: set[int] | None = None,
    include_all: bool = False,
) -> list[MCPServerRow]:
    stmt = select(MCPServerRow).order_by(MCPServerRow.organization_id, MCPServerRow.name)
    if not include_all:
        org_ids = {int(v) for v in (organization_ids or set())}
        if organization_id is not None:
            org_ids.add(int(organization_id))
        if org_ids:
            stmt = stmt.where(
                (MCPServerRow.organization_id.is_(None))
                | (MCPServerRow.organization_id.in_(sorted(org_ids)))
            )
        else:
            stmt = stmt.where(MCPServerRow.organization_id.is_(None))
    return list((await db.execute(stmt)).scalars().all())


async def get_row(db: AsyncSession, server_id: int) -> MCPServerRow | None:
    return await db.get(MCPServerRow, int(server_id))


async def find_by_scope_name(
    db: AsyncSession, organization_id: int | None, name: str
) -> MCPServerRow | None:
    stmt = select(MCPServerRow).where(MCPServerRow.name == name)
    if organization_id is None:
        stmt = stmt.where(MCPServerRow.organization_id.is_(None))
    else:
        stmt = stmt.where(MCPServerRow.organization_id == organization_id)
    return (await db.execute(stmt)).scalars().first()


async def get_enablement(
    db: AsyncSession, organization_id: int, server_id: int
) -> MCPOrgEnablement | None:
    stmt = select(MCPOrgEnablement).where(
        MCPOrgEnablement.organization_id == int(organization_id),
        MCPOrgEnablement.server_id == int(server_id),
    )
    return (await db.execute(stmt)).scalars().first()


async def list_enablements(db: AsyncSession) -> list[MCPOrgEnablement]:
    return list((await db.execute(select(MCPOrgEnablement))).scalars().all())


async def load_runtime_configs(
    db: AsyncSession,
) -> tuple[list[MCPServerConfig], dict[tuple[int, int], tuple[bool, list[str] | None]]]:
    """启动加载：所有 enabled server 的运行时配置 + 全局 server 组织策略缓存。

    单条密钥损坏只跳过该 server（logger 脱敏），绝不让整个启动失败。
    """
    rows = list((await db.execute(select(MCPServerRow))).scalars().all())
    enablements = await list_enablements(db)
    by_key = {(int(e.organization_id), int(e.server_id)): e for e in enablements}
    policies: dict[tuple[int, int], tuple[bool, list[str] | None]] = {}
    for e in enablements:
        policies[(int(e.organization_id), int(e.server_id))] = (
            bool(e.enabled),
            parse_tool_allowlist(e.tool_allowlist),
        )

    configs: list[MCPServerConfig] = []
    for row in rows:
        if not row.enabled:
            continue
        enablement = (
            by_key.get((int(row.organization_id), int(row.id))) if row.organization_id else None
        )
        try:
            cfg = row_to_runtime_config(row, enablement=enablement)
        except MCPSecretError as exc:
            logger.warning(
                "MCP server '%s' 密钥不可用，跳过接入（%s）", row.name, sanitize_text(exc)
            )
            continue
        configs.append(cfg)
    return configs, policies


# ── 写入 ──────────────────────────────────────────────────────────────


def _serialize_args(args: list[str] | None) -> str | None:
    if args is None:
        return None
    return json.dumps([str(a) for a in args], ensure_ascii=False)


def encrypt_headers(headers: dict[str, str] | None) -> str | None:
    return encrypt_mapping(validate_headers(headers))


def encrypt_env(env: dict[str, str] | None) -> str | None:
    return encrypt_mapping(validate_env(env))


async def create_server(
    db: AsyncSession,
    *,
    organization_id: int | None,
    name: str,
    transport: str,
    url: str | None,
    command: str | None,
    args: list[str] | None,
    cwd: str | None,
    headers: dict[str, str] | None,
    env: dict[str, str] | None,
    description: str,
    enabled: bool,
    allow_private_network: bool,
    verify_tls: bool,
    timeout: int,
    rate_limit: int,
    created_by: int | None,
    platform_admin: bool,
) -> MCPServerRow:
    _validate_transport_fields(
        transport=transport,
        url=url,
        command=command,
        args=args,
        env=env,
        cwd=cwd,
        platform_admin=platform_admin,
    )
    row = MCPServerRow(
        organization_id=organization_id,
        name=name,
        transport=transport,
        url=url,
        command=command,
        args=_serialize_args(args),
        cwd=cwd,
        headers_encrypted=encrypt_headers(headers),
        env_encrypted=encrypt_env(env),
        description=description or "",
        enabled=bool(enabled),
        # F1：组织私有行强制关闭私网豁免与关闭 TLS（不信任调用方字段）。
        allow_private_network=bool(allow_private_network) and organization_id is None,
        verify_tls=True if organization_id is not None else bool(verify_tls),
        timeout=int(timeout),
        rate_limit=int(rate_limit),
        created_by=created_by,
    )
    db.add(row)
    try:
        await db.flush()
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise MCPStoreConflictError("mcp_server_exists", "同 scope 下 server 名已存在") from exc
    await db.refresh(row)
    return row


async def update_server(
    db: AsyncSession,
    row: MCPServerRow,
    *,
    updates: dict[str, Any],
    platform_admin: bool,
) -> MCPServerRow:
    """部分更新；headers/env 仅当显式提供时替换（None = 保留）。"""
    if "headers" in updates:
        row.headers_encrypted = encrypt_headers(updates.get("headers"))
    if "env" in updates:
        row.env_encrypted = encrypt_env(updates.get("env"))
    if "args" in updates:
        row.args = _serialize_args(updates.get("args"))
    for field in (
        "name",
        "transport",
        "url",
        "command",
        "cwd",
        "description",
        "enabled",
        "allow_private_network",
        "verify_tls",
        "timeout",
        "rate_limit",
    ):
        if field in updates and updates[field] is not None:
            setattr(row, field, updates[field])
    if row.organization_id is not None:
        # F1：组织私有行在任何写入路径上都不允许携带平台级豁免。
        row.allow_private_network = False
        row.verify_tls = True
    _validate_transport_fields(
        transport=row.transport,
        url=row.url,
        command=row.command,
        args=json.loads(row.args) if row.args else [],
        env=None,
        cwd=row.cwd,
        platform_admin=platform_admin,
    )
    try:
        await db.flush()
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise MCPStoreConflictError("mcp_server_exists", "同 scope 下 server 名已存在") from exc
    await db.refresh(row)
    return row


def _validate_transport_fields(
    *,
    transport: str,
    url: str | None,
    command: str | None,
    args: list[str] | None,
    env: dict[str, str] | None,
    cwd: str | None,
    platform_admin: bool,
) -> None:
    if transport in ("http", "sse"):
        if not url:
            raise MCPStoreError("invalid_url", "http/sse server 缺少 url")
    elif transport == "stdio":
        validate_stdio_config(
            command=command or "",
            args=args,
            env=env,
            cwd=cwd,
            platform_admin=platform_admin,
        )
    else:
        raise MCPStoreError("invalid_transport", "transport 仅支持 stdio/http/sse")


async def delete_server(db: AsyncSession, row: MCPServerRow) -> None:
    await db.delete(row)
    await db.commit()


async def upsert_enablement(
    db: AsyncSession,
    *,
    organization_id: int,
    server_id: int,
    enabled: bool,
    tool_allowlist: list[str] | None,
    updated_by: int | None,
) -> MCPOrgEnablement:
    row = await get_enablement(db, organization_id, server_id)
    if row is None:
        row = MCPOrgEnablement(
            organization_id=int(organization_id),
            server_id=int(server_id),
            enabled=bool(enabled),
            tool_allowlist=dump_tool_allowlist(tool_allowlist),
            updated_by=updated_by,
        )
        db.add(row)
    else:
        row.enabled = bool(enabled)
        row.tool_allowlist = dump_tool_allowlist(tool_allowlist)
        row.updated_by = updated_by
    try:
        await db.flush()
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise MCPStoreConflictError("mcp_enablement_conflict", "组织策略写入冲突") from exc
    await db.refresh(row)
    return row


# ── 审计 ──────────────────────────────────────────────────────────────

_audit_session_factory: AuditSessionFactory | None = None


def set_audit_session_factory(factory: AuditSessionFactory | None) -> None:
    """测试注入；None 恢复默认 ``AsyncSessionLocal``。"""
    global _audit_session_factory
    _audit_session_factory = factory


def _default_audit_factory() -> AsyncSession:
    return AsyncSessionLocal()


async def record_audit(
    *,
    organization_id: int | None,
    server_id: int | None,
    server_name: str | None,
    tool_name: str,
    status: str,
    latency_ms: int,
    error_code: str | None,
) -> None:
    """写一行出站审计（best-effort；绝不含参数/结果/密钥/错误正文）。"""
    factory = _audit_session_factory or _default_audit_factory
    try:
        session = factory()
        try:
            session.add(
                MCPOutboundAudit(
                    organization_id=organization_id,
                    server_id=server_id,
                    server_name=(server_name or "")[:100] or None,
                    tool_name=(tool_name or "")[:200],
                    status=str(status)[:20],
                    latency_ms=max(0, int(latency_ms)),
                    error_code=(str(error_code)[:64] if error_code else None),
                )
            )
            await session.commit()
        finally:
            await session.close()
    except Exception as exc:  # noqa: BLE001 — 审计失败绝不影响工具结果
        logger.warning("MCP 出站审计写入失败：%s", sanitize_text(exc))


async def list_audit(
    db: AsyncSession,
    *,
    server_id: int,
    organization_id: int | None,
    limit: int = DEFAULT_AUDIT_LIMIT,
    offset: int = 0,
) -> tuple[list[MCPOutboundAudit], int]:
    limit = max(1, min(int(limit), MAX_AUDIT_LIMIT))
    offset = max(0, int(offset))
    conditions = [MCPOutboundAudit.server_id == int(server_id)]
    if organization_id is not None:
        conditions.append(MCPOutboundAudit.organization_id == int(organization_id))
    total = (
        await db.execute(select(func.count()).select_from(MCPOutboundAudit).where(*conditions))
    ).scalar_one()
    rows = list(
        (
            await db.execute(
                select(MCPOutboundAudit)
                .where(*conditions)
                .order_by(MCPOutboundAudit.id.desc())
                .limit(limit)
                .offset(offset)
            )
        )
        .scalars()
        .all()
    )
    return rows, int(total)


# ── 旧 JSON 一次性导入 ───────────────────────────────────────────────


async def _legacy_import_done(db: AsyncSession) -> bool:
    return await db.get(MCPConfigMeta, LEGACY_IMPORT_MARKER) is not None


async def _mark_legacy_import_done(db: AsyncSession, value: str) -> None:
    row = await db.get(MCPConfigMeta, LEGACY_IMPORT_MARKER)
    if row is None:
        db.add(MCPConfigMeta(key=LEGACY_IMPORT_MARKER, value=value[:500]))
    else:
        row.value = value[:500]
    await db.commit()


async def import_legacy_json(db: AsyncSession, *, path: str | None = None) -> int:
    """仅当 DB 没有任何 server 行时，把 ``mcp_servers.json`` 导入为全局配置。

    一次性标记（``mcp_config_meta.legacy_json_import_v1``）：尝试过一次后，
    即使管理员后来删光所有 server 行，也不会在下次启动重新导入旧 JSON。

    旧文件不删除；DB 一旦有记录，它就不是真源（双读优先级 = DB 唯一）。
    缺少加密密钥时，带 headers/env 的条目跳过密钥字段并 warning（绝不落明文）。
    """
    if await _legacy_import_done(db):
        return 0

    existing = (await db.execute(select(func.count()).select_from(MCPServerRow))).scalar_one()
    if int(existing or 0) > 0:
        await _mark_legacy_import_done(db, f"skipped-existing={int(existing)}")
        return 0

    configs = load_servers_config(path)
    imported = 0
    for cfg in configs:
        headers_encrypted = None
        env_encrypted = None
        try:
            headers_encrypted = encrypt_mapping(cfg.headers) if cfg.headers else None
            env_encrypted = encrypt_mapping(cfg.env) if cfg.env else None
        except MCPSecretError:
            logger.warning(
                "MCP 旧 JSON 导入：server '%s' 的 headers/env 因加密密钥不可用被跳过（不落明文）",
                cfg.name,
            )
        row = MCPServerRow(
            organization_id=None,
            name=cfg.name,
            transport=cfg.transport,
            url=cfg.url or None,
            command=cfg.command or None,
            args=_serialize_args(cfg.args) if cfg.args else None,
            cwd=cfg.cwd,
            headers_encrypted=headers_encrypted,
            env_encrypted=env_encrypted,
            description=cfg.description or "",
            enabled=bool(cfg.enabled),
            allow_private_network=False,
            verify_tls=True,
            timeout=int(cfg.timeout),
            rate_limit=10,
        )
        db.add(row)
        imported += 1
    db.add(MCPConfigMeta(key=LEGACY_IMPORT_MARKER, value=f"imported={imported}"[:500]))
    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        logger.warning("MCP 旧 JSON 导入发生唯一冲突，已整体回滚（DB 真源不变）")
        # 仍写入一次性标记，避免每次启动重复尝试同一份历史文件。
        await _mark_legacy_import_done(db, "conflict")
        return 0
    if imported:
        logger.info("MCP 旧 mcp_servers.json 已一次性导入 %d 条平台全局配置", imported)
    return imported


async def any_audit_for_server(db: AsyncSession, server_id: int) -> bool:
    value = (
        await db.execute(
            select(func.count())
            .select_from(MCPOutboundAudit)
            .where(MCPOutboundAudit.server_id == int(server_id))
        )
    ).scalar_one()
    return int(value or 0) > 0


async def delete_audit_older_than(db: AsyncSession, cutoff: datetime) -> int:
    """有界保留：删除 cutoff 之前的审计行（显式运维调用才执行）。"""
    result = await db.execute(delete(MCPOutboundAudit).where(MCPOutboundAudit.created_at < cutoff))
    await db.commit()
    return int(result.rowcount or 0)


async def wait_for_pending_tasks(tasks: set[asyncio.Task]) -> None:
    """测试辅助：等待 fire-and-forget 审计任务收敛。"""
    if tasks:
        await asyncio.gather(*list(tasks), return_exceptions=True)

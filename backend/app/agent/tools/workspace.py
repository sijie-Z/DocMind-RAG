"""Agent 会话工作区工具（批次五十八）。

单入口 ``workspace``（action=list/read/write/delete/rename）：五个动作共享一个
schema，避免 5 份工具定义挤占 issue #509 的工具面预算（任务书允许
``workspace_list/read/write/delete`` 或统一 file 工具）。作用域**只**来自服务端
``RunContext``（organization/user/原始聊天 session id），模型无法指定租户或
会话；策略 ``workspace_access`` 由运行配置下传：

- ``rw``   — 列表/读取/写入/删除/重命名；
- ``ro``   — 仅列表/读取（子代理继承父策略，只读父代理不会被提权）；
- ``none`` — 全部拒绝。

工具是扩展面（``enabled_predicate``）：默认常驻 schema 不挤占 10–12 个槽位，
显式 ``tool_tags`` 选择 workspace 时注入。失败一律结构化 ``ToolResult.fail``；
成功回执只含路径/大小/sha256，不回贴整篇正文。
"""

from __future__ import annotations

import json
import logging
from typing import Any

from app.agent.registry import (
    ToolMeta,
    ToolResult,
    extended_surface_enabled,
    register_tool,
)
from app.core.config import settings

logger = logging.getLogger(__name__)

_VALID_POLICIES = ("rw", "ro", "none")


def _policy(run_context: Any) -> str:
    extra = getattr(run_context, "extra", None) or {}
    policy = extra.get("workspace_access", "rw") if isinstance(extra, dict) else "rw"
    return policy if policy in _VALID_POLICIES else "none"


def _session_id(run_context: Any) -> str | None:
    session_id = getattr(run_context, "session_id", None) if run_context else None
    if not isinstance(session_id, str) or not session_id:
        return None
    # 只接受原始会话 id（不再是 `session:<id>` 形态）。若执行器回归到把
    # agent_id 塞进来，这里 fail-closed，而不是猜测/剥离前缀掩盖 bug。
    if session_id.startswith("session:"):
        return None
    return session_id


def _scope(
    *, organization_id: int | None, user_id: int | None, run_context: Any
) -> tuple[int, int, str, str] | ToolResult:
    if organization_id is None or user_id is None:
        return ToolResult.fail(
            code="auth_required", message="缺少组织/用户上下文，拒绝访问会话工作区"
        )
    policy = _policy(run_context)
    if policy == "none":
        return ToolResult.fail(code="workspace_forbidden", message="本次运行被禁止访问会话工作区")
    session_id = _session_id(run_context)
    if not session_id:
        return ToolResult.fail(
            code="workspace_unavailable",
            message="当前运行没有可用的原始会话 id（工作区工具仅限聊天会话内使用）",
        )
    return int(organization_id), int(user_id), session_id, policy


def _receipt(row) -> str:
    return json.dumps(
        {
            "path": row.path,
            "size": int(row.size),
            "sha256": row.sha256,
            "mime_type": row.mime_type,
            "updated_at": row.updated_at.isoformat() if row.updated_at else None,
        },
        ensure_ascii=False,
    )


def _safe_error(exc: Exception) -> str:
    """对外错误文案：领域错误用其安全 message；未知异常只给类型名。"""
    from app.exceptions import AppError

    if isinstance(exc, AppError):
        return exc.message
    return f"工作区操作失败（{type(exc).__name__}）"


@register_tool(
    name="workspace",
    description=(
        "Work in the current chat session's private workspace (virtual relative "
        "paths). Actions: list (prefix/limit), read (path), write (path, content), "
        "delete (path), rename (path, new_path). Scope, path confinement and quotas "
        "are enforced server-side."
    ),
    parameters={
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": ["list", "read", "write", "delete", "rename"],
                "description": "Workspace operation.",
            },
            "path": {
                "type": "string",
                "description": "Virtual relative path (required except list).",
            },
            "new_path": {
                "type": "string",
                "description": "Rename destination.",
            },
            "content": {
                "type": "string",
                "description": "UTF-8 text for write.",
            },
            "prefix": {
                "type": "string",
                "description": "List prefix filter.",
                "default": "",
            },
            "limit": {
                "type": "integer",
                "description": "List entry limit (1-500).",
                "default": 200,
            },
        },
        "required": ["action"],
    },
    tags=["workspace", "file"],
    # 批次五十九：同一工具含 write/delete/rename 副作用；不能因 list/read 是
    # 只读就继承默认 read_only/idempotent——失败一律不得自动重试/模型恢复重放。
    semantic={"type": "mutating", "idempotent": False, "retry_safe": False},
    enabled_predicate=extended_surface_enabled,
    risk_level="medium",
    timeout=60.0,
)
async def workspace(
    action: str,
    path: str = "",
    new_path: str = "",
    content: str = "",
    prefix: str = "",
    limit: int = 200,
    organization_id: int | None = None,
    user_id: int | None = None,
    run_context: Any = None,
    **_: Any,
) -> str | ToolResult:
    scope = _scope(organization_id=organization_id, user_id=user_id, run_context=run_context)
    if isinstance(scope, ToolResult):
        return scope
    org_id, uid, session_id, policy = scope
    operation = (action or "").strip().lower()
    if operation not in ("list", "read", "write", "delete", "rename"):
        return ToolResult.fail(
            code="validation_error", message="action 必须是 list/read/write/delete/rename"
        )
    if operation != "list" and not path:
        return ToolResult.fail(code="validation_error", message="该操作需要 path")
    if operation in ("write", "delete", "rename") and policy != "rw":
        return ToolResult.fail(code="workspace_read_only", message="本次运行对会话工作区只读")
    try:
        if operation == "list":
            return await _op_list(org_id, uid, session_id, prefix, limit)
        if operation == "read":
            return await _op_read(org_id, uid, session_id, path)
        if operation == "write":
            return await _op_write(org_id, uid, session_id, path, content)
        if operation == "delete":
            return await _op_delete(org_id, uid, session_id, path)
        return await _op_rename(org_id, uid, session_id, path, new_path)
    except Exception as exc:  # noqa: BLE001 — 工具失败结构化
        logger.warning("workspace tool failed (%s): %s: %s", operation, type(exc).__name__, exc)
        return ToolResult.fail(code="workspace_error", message=_safe_error(exc))


async def _op_list(org_id: int, uid: int, session_id: str, prefix: str, limit: int) -> ToolResult:
    from app.core.database import AsyncSessionLocal
    from app.services import workspace_service

    async with AsyncSessionLocal() as db:
        await workspace_service.get_owned_session(
            db, session_id=session_id, organization_id=org_id, user_id=uid
        )
        rows, usage = await workspace_service.list_files(
            db,
            organization_id=org_id,
            user_id=uid,
            session_id=session_id,
            prefix=prefix,
            limit=min(max(int(limit or 200), 1), 500),
        )
    return ToolResult.ok(
        data=json.dumps(
            {
                "files": [workspace_service.file_to_dict(row) for row in rows],
                "usage": usage,
            },
            ensure_ascii=False,
        ),
        meta=ToolMeta(extra={"count": len(rows)}),
    )


async def _op_read(org_id: int, uid: int, session_id: str, path: str) -> ToolResult:
    from app.core.database import AsyncSessionLocal
    from app.services import workspace_service

    async with AsyncSessionLocal() as db:
        await workspace_service.get_owned_session(
            db, session_id=session_id, organization_id=org_id, user_id=uid
        )
        row, payload = await workspace_service.read_file(
            db,
            organization_id=org_id,
            user_id=uid,
            session_id=session_id,
            path=path,
        )
    max_read = int(getattr(settings, "WORKSPACE_MAX_READ_BYTES", 512 * 1024))
    if len(payload) > max_read:
        return ToolResult.fail(
            code="workspace_too_large",
            message=f"文件超过单次读取上限（{max_read} 字节），请下载或分段处理",
            meta=ToolMeta(extra={"path": row.path, "size": len(payload)}),
        )
    if not workspace_service.mime_is_text(row.mime_type):
        return ToolResult.fail(
            code="workspace_binary",
            message=f"文件类型 {row.mime_type} 不是文本，无法内联读取",
            meta=ToolMeta(extra={"path": row.path, "size": len(payload)}),
        )
    try:
        text = payload.decode("utf-8")
    except UnicodeDecodeError:
        return ToolResult.fail(
            code="workspace_binary",
            message="文件不是合法 UTF-8 文本，无法内联读取",
            meta=ToolMeta(extra={"path": row.path}),
        )
    return ToolResult.ok(
        data=text,
        meta=ToolMeta(extra={"path": row.path, "size": int(row.size), "sha256": row.sha256}),
    )


async def _op_write(org_id: int, uid: int, session_id: str, path: str, content: str) -> ToolResult:
    from app.core.database import AsyncSessionLocal
    from app.services import workspace_service

    payload = (content or "").encode("utf-8")
    async with AsyncSessionLocal() as db:
        row = await workspace_service.write_file(
            db,
            organization_id=org_id,
            user_id=uid,
            session_id=session_id,
            path=path,
            content=payload,
            created_by=uid,
        )
        await db.commit()
        await db.refresh(row)
        try:
            await workspace_service.cleanup_replaced_object(db, row)
            await db.commit()
        except Exception:  # noqa: BLE001 — 旧对象留给孤儿 GC
            await db.rollback()
        await workspace_service.audit_file_action(
            user_id=uid,
            action="file_write",
            organization_id=org_id,
            session_id=session_id,
            path=row.path,
            file_id=row.id,
            size=int(row.size),
            sha256=row.sha256,
        )
    return ToolResult.ok(data=_receipt(row), meta=ToolMeta(extra={"file_id": row.id}))


async def _op_delete(org_id: int, uid: int, session_id: str, path: str) -> ToolResult:
    from app.core.database import AsyncSessionLocal
    from app.services import workspace_service

    async with AsyncSessionLocal() as db:
        row = await workspace_service.delete_file(
            db,
            organization_id=org_id,
            user_id=uid,
            session_id=session_id,
            path=path,
        )
        file_id = row.id
        size = int(row.size)
        await db.commit()
        try:
            await workspace_service.purge_tombstone(db, file_id=file_id)
            await db.commit()
        except Exception:  # noqa: BLE001 — 保留 tombstone 给 reaper
            await db.rollback()
        await workspace_service.audit_file_action(
            user_id=uid,
            action="file_delete",
            organization_id=org_id,
            session_id=session_id,
            path=path,
            file_id=file_id,
            size=size,
        )
    return ToolResult.ok(data=json.dumps({"path": path, "deleted": True}))


async def _op_rename(
    org_id: int, uid: int, session_id: str, path: str, new_path: str
) -> ToolResult:
    from app.core.database import AsyncSessionLocal
    from app.services import workspace_service

    if not new_path:
        return ToolResult.fail(code="validation_error", message="rename 需要 new_path")
    async with AsyncSessionLocal() as db:
        row, old_key = await workspace_service.rename_file(
            db,
            organization_id=org_id,
            user_id=uid,
            session_id=session_id,
            path=path,
            new_path=new_path,
        )
        await db.commit()
        await db.refresh(row)
        if old_key:
            try:
                await workspace_service.purge_object_if_unreferenced(db, old_key)
                await db.commit()
            except Exception:  # noqa: BLE001
                await db.rollback()
        await workspace_service.audit_file_action(
            user_id=uid,
            action="file_rename",
            organization_id=org_id,
            session_id=session_id,
            path=row.path,
            file_id=row.id,
            size=int(row.size),
            sha256=row.sha256,
        )
    return ToolResult.ok(data=_receipt(row), meta=ToolMeta(extra={"file_id": row.id}))

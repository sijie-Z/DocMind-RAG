"""会话工作区服务（批次五十八）。

职责边界（与 artifact_service 明确分开，绝不互相改写生命周期）：

- **虚拟相对路径 + 虚拟根**：客户端只提交会话内相对路径，服务层统一
  canonicalize（拒绝空段、``.``/``..``、绝对路径、盘符、反斜杠、控制字符、
  编码二次绕过），并按组织/会话固定前缀生成对象 key；客户端永远拿不到
  MinIO 对象名或凭据。
- **写入原子**：临时对象 → 内容寻址的最终对象 → manifest 行/用量计数同事务
  → 清理临时对象；任一步失败都回收本次新对象（不触碰旧行仍引用的对象）。
- **配额**：``workspace_usage`` 组织行（``session_id=""``）+ 会话行，写入前在
  同一事务里 ``SELECT ... FOR UPDATE`` 后做字节/文件数校验；不做全表 SUM。
- **生命周期**：用户删除/TTL/会话删除都把行置 ``deleted`` 并立即释放额度；
  对象仅在无其它行引用时移除，行随后硬删。失败保留 tombstone，由 reaper
  重试——幂等，不会出现「行指向已删对象」的可读状态。
- **租户隔离**：所有文件查询带 organization_id（超管读取仍按会话归属校验）；
  跨组织/用户/会话一律 404，不泄露存在性。

沙箱挂载采用 copy-in/copy-out：把会话 active 文件物化到宿主临时目录（只
物化 manifest 中登记的文件，路径再次做宿主根 confine），容器只挂这一个目录；
运行后只同步常规文件（符号链接/设备文件一律忽略），并按同一配额/白名单
写回。Docker 不可用时绝不退化为宿主路径直通。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import mimetypes
import os
import re
import shutil
import tempfile
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from io import BytesIO
from pathlib import Path
from typing import Any
from urllib.parse import unquote

from sqlalchemy import delete, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.minio_client import minio_client
from app.exceptions import (
    ConflictError,
    NotFoundError,
    PayloadTooLargeError,
    ServiceUnavailableError,
    UnprocessableEntityError,
    ValidationError,
)
from app.models.chat import ChatSession
from app.models.workspace import WorkspaceFile, WorkspaceUsage

logger = logging.getLogger(__name__)

MAX_PATH_CHARS = 512
MAX_PATH_BYTES = 700
MAX_SEGMENT_BYTES = 255
MAX_PATH_DEPTH = 32
MAX_LIST_LIMIT = 1000
DEFAULT_LIST_LIMIT = 200

_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")
_DRIVE_RE = re.compile(r"^[A-Za-z]:")
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")

# MIME 白名单：文本/预览类型 + 常见图片/文档 + 通用二进制兜底。
# HTML/SVG 允许存储与预览，但前端必须在 sandbox iframe 中渲染（后端只如实
# 标注类型，响应头带 CSP sandbox）。
ALLOWED_MIME_TYPES: frozenset[str] = frozenset(
    {
        "text/plain",
        "text/markdown",
        "text/csv",
        "text/tab-separated-values",
        "text/css",
        "text/html",
        "text/xml",
        "text/x-diff",
        "application/json",
        "application/xml",
        "application/yaml",
        "application/x-yaml",
        "application/pdf",
        "application/zip",
        "application/gzip",
        "application/octet-stream",
        "image/png",
        "image/jpeg",
        "image/gif",
        "image/webp",
        "image/bmp",
        "image/svg+xml",
    }
)

_TEXT_MIME_PREFIXES = ("text/", "application/json", "application/xml", "application/yaml")


# ── 结构化错误 ──────────────────────────────────────────────────────────────


class WorkspaceUnavailable(ServiceUnavailableError):
    error_code = "WORKSPACE_UNAVAILABLE"
    message = "会话工作区未启用"


class WorkspacePathError(ValidationError):
    error_code = "WORKSPACE_INVALID_PATH"
    message = "工作区路径不合法"


class WorkspaceUnsupportedType(ValidationError):
    error_code = "WORKSPACE_UNSUPPORTED_TYPE"
    message = "不支持的文件类型"


class WorkspaceQuotaExceeded(UnprocessableEntityError):
    error_code = "WORKSPACE_QUOTA_EXCEEDED"
    message = "工作区配额已用尽"


class WorkspaceStorageError(ServiceUnavailableError):
    error_code = "WORKSPACE_STORAGE_UNAVAILABLE"
    message = "工作区存储不可用"


class WorkspaceForbidden(NotFoundError):
    """会话不属于当前用户/组织：与不存在同形（404，防枚举）。"""


# ── 路径与类型 ──────────────────────────────────────────────────────────────


def _decode_once(raw: str) -> str:
    """单次 URL 解码；二次编码直接拒绝（编码绕过是拒绝项，不是规范化项）。"""
    decoded = unquote(raw)
    if decoded != raw:
        if unquote(decoded) != decoded:
            raise WorkspacePathError("路径包含二次编码，已拒绝")
        return decoded
    return raw


def canonicalize_path(raw: str) -> str:
    """把客户端路径归一为会话内相对路径；任何可疑形态一律拒绝。"""
    if not isinstance(raw, str) or not raw:
        raise WorkspacePathError("路径不能为空")
    if raw != raw.strip():
        raise WorkspacePathError("路径首尾不得含空白")
    if _CONTROL_RE.search(raw):
        raise WorkspacePathError("路径不得包含控制字符")
    text = _decode_once(raw)
    if _CONTROL_RE.search(text):
        raise WorkspacePathError("路径不得包含控制字符")
    if "\\" in text:
        raise WorkspacePathError("路径分隔符必须是 /")
    if text.startswith("/") or text.startswith("//"):
        raise WorkspacePathError("路径必须是相对路径")
    if _DRIVE_RE.match(text):
        raise WorkspacePathError("路径不得包含盘符")
    if len(text) > MAX_PATH_CHARS or len(text.encode("utf-8")) > MAX_PATH_BYTES:
        raise WorkspacePathError(f"路径超长（≤{MAX_PATH_CHARS} 字符 / ≤{MAX_PATH_BYTES} 字节）")
    segments = text.split("/")
    if len(segments) > MAX_PATH_DEPTH:
        raise WorkspacePathError(f"路径层级超过上限（{MAX_PATH_DEPTH}）")
    clean: list[str] = []
    for segment in segments:
        if not segment:
            raise WorkspacePathError("路径不得包含空段")
        if segment in (".", ".."):
            raise WorkspacePathError("路径不得包含 . 或 .. 段")
        if ":" in segment:
            raise WorkspacePathError("路径段不得包含冒号")
        if segment.endswith(" ") or segment.endswith("."):
            raise WorkspacePathError("路径段不得以空格或点结尾")
        if len(segment.encode("utf-8")) > MAX_SEGMENT_BYTES:
            raise WorkspacePathError(f"单个路径段超长（≤{MAX_SEGMENT_BYTES} 字节）")
        clean.append(segment)
    return "/".join(clean)


def canonicalize_prefix(raw: str | None) -> str:
    """列表前缀：空 = 全量；否则必须是已规范化的路径前缀（不带尾部 /）。"""
    if raw is None or raw == "":
        return ""
    return canonicalize_path(raw)


def _guess_mime(path: str) -> str:
    guessed, _ = mimetypes.guess_type(path)
    if not guessed:
        return "application/octet-stream"
    return guessed.lower()


def normalize_mime(mime: str | None, path: str) -> str:
    """白名单校验；未提供/通用值时按扩展名推断。"""
    base = (mime or "").split(";")[0].strip().lower()
    if not base or base == "application/octet-stream":
        base = _guess_mime(path)
    if base not in ALLOWED_MIME_TYPES:
        raise WorkspaceUnsupportedType(
            "不支持的文件类型", detail={"mime_type": base, "allowed": sorted(ALLOWED_MIME_TYPES)}
        )
    if base.startswith("text/") or base in ("application/json", "application/xml"):
        return f"{base}; charset=utf-8"
    return base


def mime_is_text(mime: str | None) -> bool:
    return bool(mime) and (mime.startswith(_TEXT_MIME_PREFIXES))


def content_sha256(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()


def _now() -> datetime:
    return datetime.now(UTC)


def _expires_at(now: datetime | None = None) -> datetime | None:
    days = int(getattr(settings, "WORKSPACE_TTL_DAYS", 30) or 0)
    if days <= 0:
        return None
    return (now or _now()) + timedelta(days=days)


def object_key_for(organization_id: int, session_id: str, path: str, sha256: str) -> str:
    """``workspaces/{org}/{session}/{path}/{sha16}``：路径前缀 + 内容版本后缀。

    同一路径的覆盖写得到不同 key（内容变化时），旧行永不指向被新写覆盖的
    字节；同路径同内容重复写是幂等覆盖。
    """
    if not _HEX64_RE.match(sha256):  # pragma: no cover — 内部调用恒为 sha256
        raise ValueError("sha256 必须是 64 位小写十六进制")
    org = re.sub(r"[^0-9]", "_", str(int(organization_id)))
    session = re.sub(r"[^A-Za-z0-9_-]", "_", str(session_id))[:64] or "unknown"
    key = f"workspaces/{org}/{session}/{path}/{sha256[:16]}"
    if len(key.encode("utf-8")) > 1024:  # pragma: no cover — canonicalize 已限长
        raise WorkspacePathError("对象 key 超长")
    return key


# ── 租户/会话归属 ───────────────────────────────────────────────────────────


async def get_owned_session(
    db: AsyncSession,
    *,
    session_id: str,
    organization_id: int,
    user_id: int | None,
) -> ChatSession:
    """按组织（+可选用户）读取会话；跨组织/用户/不存在一律 404。"""
    if not session_id or len(str(session_id)) > 36:
        raise WorkspaceForbidden("会话不存在")
    stmt = select(ChatSession).where(
        ChatSession.id == session_id,
        ChatSession.organization_id == organization_id,
    )
    if user_id is not None:
        stmt = stmt.where(ChatSession.user_id == user_id)
    row = (await db.execute(stmt)).scalars().first()
    if row is None:
        raise WorkspaceForbidden("会话不存在")
    return row


# ── 用量计数器 ──────────────────────────────────────────────────────────────


def _dialect_name(db: AsyncSession) -> str:
    bind = db.get_bind()
    return getattr(getattr(bind, "dialect", None), "name", "") or ""


async def _ensure_usage_row(db: AsyncSession, *, organization_id: int, session_id: str) -> None:
    """懒建用量行（并发安全；已存在则 no-op）。

    MySQL/SQLite 用方言 upsert 避免在事务里捕获 IntegrityError 后整事务失效；
    其它方言回退为「先查后插 + savepoint」。
    """
    values = {
        "organization_id": organization_id,
        "session_id": session_id,
        "total_bytes": 0,
        "total_files": 0,
    }
    dialect = _dialect_name(db)
    try:
        if dialect == "mysql":
            from sqlalchemy.dialects.mysql import insert as mysql_insert

            stmt = mysql_insert(WorkspaceUsage).values(**values)
            stmt = stmt.on_duplicate_key_update(total_bytes=WorkspaceUsage.total_bytes)
            await db.execute(stmt)
            return
        if dialect == "sqlite":
            from sqlalchemy.dialects.sqlite import insert as sqlite_insert

            stmt = sqlite_insert(WorkspaceUsage).values(**values)
            stmt = stmt.on_conflict_do_nothing(index_elements=["organization_id", "session_id"])
            await db.execute(stmt)
            return
    except Exception:  # noqa: BLE001 — upsert 失败退回通用路径
        logger.debug("workspace usage upsert fallback", exc_info=True)
    exists = await db.execute(
        select(WorkspaceUsage.id).where(
            WorkspaceUsage.organization_id == organization_id,
            WorkspaceUsage.session_id == session_id,
        )
    )
    if exists.scalar_one_or_none() is None:
        db.add(WorkspaceUsage(**values))
        try:
            await db.flush()
        except IntegrityError:
            # 并发对手已插入：忽略；事务在 MySQL/SQLite 下仍可继续。
            pass


def _limits() -> dict[str, int]:
    return {
        "max_file_bytes": int(getattr(settings, "WORKSPACE_MAX_FILE_BYTES", 10 * 1024 * 1024)),
        "max_files_session": int(getattr(settings, "WORKSPACE_MAX_FILES_PER_SESSION", 500)),
        "max_bytes_session": int(
            getattr(settings, "WORKSPACE_MAX_BYTES_PER_SESSION", 100 * 1024 * 1024)
        ),
        "max_files_org": int(getattr(settings, "WORKSPACE_MAX_FILES_PER_ORG", 20000)),
        "max_bytes_org": int(
            getattr(settings, "WORKSPACE_MAX_BYTES_PER_ORG", 2 * 1024 * 1024 * 1024)
        ),
    }


async def _lock_usage_rows(
    db: AsyncSession, *, organization_id: int, session_id: str
) -> tuple[WorkspaceUsage, WorkspaceUsage]:
    await _ensure_usage_row(db, organization_id=organization_id, session_id="")
    await _ensure_usage_row(db, organization_id=organization_id, session_id=session_id)
    stmt = (
        select(WorkspaceUsage)
        .where(
            WorkspaceUsage.organization_id == organization_id,
            WorkspaceUsage.session_id.in_(["", session_id]),
        )
        .order_by(WorkspaceUsage.session_id.asc())
        .with_for_update()
    )
    rows = list((await db.execute(stmt)).scalars().all())
    by_session = {row.session_id: row for row in rows}
    org_row = by_session.get("")
    session_row = by_session.get(session_id)
    if org_row is None or session_row is None:  # pragma: no cover — ensure 已建行
        raise WorkspaceStorageError("工作区用量计数不可用")
    return org_row, session_row


def _quota_error(scope: str, **detail: Any) -> WorkspaceQuotaExceeded:
    payload = {"scope": scope, **detail}
    return WorkspaceQuotaExceeded("工作区配额已用尽", detail=payload)


async def apply_usage_delta(
    db: AsyncSession,
    *,
    organization_id: int,
    session_id: str,
    delta_bytes: int,
    delta_files: int,
    enforce_limits: bool = True,
) -> dict[str, int]:
    """在同一事务内原子调整组织/会话计数；超限抛配额错误（事务由调用方回滚）。"""
    org_row, session_row = await _lock_usage_rows(
        db, organization_id=organization_id, session_id=session_id
    )
    limits = _limits()
    new_session_bytes = int(session_row.total_bytes) + int(delta_bytes)
    new_session_files = int(session_row.total_files) + int(delta_files)
    new_org_bytes = int(org_row.total_bytes) + int(delta_bytes)
    new_org_files = int(org_row.total_files) + int(delta_files)

    if enforce_limits:
        if delta_files > 0 and new_session_files > limits["max_files_session"]:
            raise _quota_error(
                "session_files",
                used=session_row.total_files,
                limit=limits["max_files_session"],
                requested=delta_files,
            )
        if delta_bytes > 0 and new_session_bytes > limits["max_bytes_session"]:
            raise _quota_error(
                "session_bytes",
                used=session_row.total_bytes,
                limit=limits["max_bytes_session"],
                requested=delta_bytes,
            )
        if delta_files > 0 and new_org_files > limits["max_files_org"]:
            raise _quota_error(
                "org_files",
                used=org_row.total_files,
                limit=limits["max_files_org"],
                requested=delta_files,
            )
        if delta_bytes > 0 and new_org_bytes > limits["max_bytes_org"]:
            raise _quota_error(
                "org_bytes",
                used=org_row.total_bytes,
                limit=limits["max_bytes_org"],
                requested=delta_bytes,
            )

    session_row.total_bytes = max(0, new_session_bytes)
    session_row.total_files = max(0, new_session_files)
    org_row.total_bytes = max(0, new_org_bytes)
    org_row.total_files = max(0, new_org_files)
    await db.flush()
    return {
        "session_bytes": int(session_row.total_bytes),
        "session_files": int(session_row.total_files),
        "org_bytes": int(org_row.total_bytes),
        "org_files": int(org_row.total_files),
    }


async def get_usage(
    db: AsyncSession, *, organization_id: int, session_id: str | None = None
) -> dict[str, Any]:
    """读取用量快照（不建行、不加锁）：会话 + 组织 + 平台上限。"""
    session_id = session_id or ""
    wanted = ["", session_id] if session_id else [""]
    rows = list(
        (
            await db.execute(
                select(WorkspaceUsage).where(
                    WorkspaceUsage.organization_id == organization_id,
                    WorkspaceUsage.session_id.in_(wanted),
                )
            )
        )
        .scalars()
        .all()
    )
    by_session = {row.session_id: row for row in rows}
    org_row = by_session.get("")
    session_row = by_session.get(session_id) if session_id else None
    limits = _limits()
    return {
        "organization": {
            "bytes": int(org_row.total_bytes) if org_row else 0,
            "files": int(org_row.total_files) if org_row else 0,
            "max_bytes": limits["max_bytes_org"],
            "max_files": limits["max_files_org"],
        },
        "session": (
            {
                "bytes": int(session_row.total_bytes) if session_row else 0,
                "files": int(session_row.total_files) if session_row else 0,
                "max_bytes": limits["max_bytes_session"],
                "max_files": limits["max_files_session"],
            }
            if session_id
            else None
        ),
        "max_file_bytes": limits["max_file_bytes"],
    }


# ── 对象存储（薄封装，便于测试替换）────────────────────────────────────────


def _put_object(key: str, payload: bytes, mime: str) -> None:
    minio_client.put_object(
        object_name=key,
        data=BytesIO(payload),
        length=len(payload),
        content_type=mime,
    )


def _copy_object(source: str, target: str) -> None:
    minio_client.copy_object(source_object_name=source, target_object_name=target)


def _remove_object_quietly(key: str | None) -> None:
    if not key:
        return
    try:
        minio_client.remove_object(key)
    except Exception:  # noqa: BLE001 — 清理失败留给 reaper（tombstone/孤儿对象）
        logger.debug("workspace object cleanup failed", exc_info=True)


def _read_object(key: str) -> bytes:
    response = minio_client.get_object(key)
    try:
        return response.read()
    finally:
        close = getattr(response, "close", None)
        release = getattr(response, "release_conn", None)
        if close is not None:
            try:
                close()
            except Exception:  # noqa: BLE001
                pass
        if release is not None:
            try:
                release()
            except Exception:  # noqa: BLE001
                pass


def _remove_object(key: str) -> None:
    """删除对象；失败向上抛（供 purge 决定是否保留 tombstone）。"""
    minio_client.remove_object(key)


# ── CRUD ────────────────────────────────────────────────────────────────────


def _scope_conditions(*, organization_id: int, user_id: int | None, session_id: str) -> list[Any]:
    conditions: list[Any] = [
        WorkspaceFile.organization_id == organization_id,
        WorkspaceFile.session_id == session_id,
    ]
    if user_id is not None:
        conditions.append(WorkspaceFile.user_id == user_id)
    return conditions


async def _find_row(
    db: AsyncSession,
    *,
    organization_id: int,
    user_id: int | None,
    session_id: str,
    path: str,
    for_update: bool = False,
    include_deleted: bool = False,
) -> WorkspaceFile | None:
    conditions = _scope_conditions(
        organization_id=organization_id, user_id=user_id, session_id=session_id
    )
    conditions.append(WorkspaceFile.path == path)
    if not include_deleted:
        conditions.append(WorkspaceFile.status == "active")
    stmt = select(WorkspaceFile).where(*conditions)
    if for_update:
        stmt = stmt.with_for_update()
    return (await db.execute(stmt)).scalars().first()


def file_to_dict(row: WorkspaceFile, *, include_content_url: bool = True) -> dict[str, Any]:
    data = {
        "id": row.id,
        "path": row.path,
        "size": int(row.size),
        "sha256": row.sha256,
        "mime_type": row.mime_type,
        "status": row.status,
        "created_at": row.created_at.isoformat() if row.created_at else None,
        "updated_at": row.updated_at.isoformat() if row.updated_at else None,
        "expires_at": row.expires_at.isoformat() if row.expires_at else None,
    }
    if include_content_url:
        data["content_url"] = f"/api/v1/workspaces/{row.session_id}/files/content"
    return data


async def list_files(
    db: AsyncSession,
    *,
    organization_id: int,
    user_id: int | None,
    session_id: str,
    prefix: str | None = None,
    limit: int = DEFAULT_LIST_LIMIT,
    offset: int = 0,
) -> tuple[list[WorkspaceFile], dict[str, Any]]:
    """按路径字典序列出 active 文件；返回 ``(rows, usage)``。"""
    canonical_prefix = canonicalize_prefix(prefix)
    bounded = max(1, min(int(limit or DEFAULT_LIST_LIMIT), MAX_LIST_LIMIT))
    bounded_offset = max(0, int(offset or 0))
    conditions = _scope_conditions(
        organization_id=organization_id, user_id=user_id, session_id=session_id
    )
    conditions.append(WorkspaceFile.status == "active")
    if canonical_prefix:
        conditions.append(
            (WorkspaceFile.path == canonical_prefix)
            | WorkspaceFile.path.startswith(canonical_prefix + "/", autoescape=True)
        )
    stmt = (
        select(WorkspaceFile)
        .where(*conditions)
        .order_by(WorkspaceFile.path.asc())
        .limit(bounded)
        .offset(bounded_offset)
    )
    rows = list((await db.execute(stmt)).scalars().all())
    usage = await get_usage(db, organization_id=organization_id, session_id=session_id)
    return rows, usage


async def write_file(
    db: AsyncSession,
    *,
    organization_id: int,
    user_id: int,
    session_id: str,
    path: str,
    content: bytes,
    mime: str | None = None,
    created_by: int | None = None,
    verify_session: bool = True,
) -> WorkspaceFile:
    """写入（或覆盖）一个文件；调用方负责 commit（失败时回滚）。

    原子性：用量计数与 manifest 行在同一事务；对象先写临时 key，再复制到
    内容版本 key。任何异常都会回收本次新对象（临时对象总是回收；最终对象
    仅当旧行不引用它时回收）。
    """
    if not getattr(settings, "WORKSPACE_ENABLED", True):
        raise WorkspaceUnavailable()
    if verify_session:
        await get_owned_session(
            db,
            session_id=session_id,
            organization_id=organization_id,
            user_id=user_id,
        )
    canonical = canonicalize_path(path)
    if not isinstance(content, (bytes, bytearray)):
        raise WorkspacePathError("content 必须是 bytes")
    payload = bytes(content)
    max_file = _limits()["max_file_bytes"]
    if len(payload) > max_file:
        raise PayloadTooLargeError(
            "文件超过单文件上限",
            detail={"max_file_bytes": max_file, "size": len(payload)},
        )
    normalized_mime = normalize_mime(mime, canonical)
    sha = content_sha256(payload)

    row = await _find_row(
        db,
        organization_id=organization_id,
        user_id=user_id,
        session_id=session_id,
        path=canonical,
        for_update=True,
        include_deleted=True,
    )
    previous_object = (
        row.storage_object_name if row is not None and row.status == "active" else None
    )
    # 被删除 tombstone 上遗留的旧对象：本行重新激活后它不再被任何可读行引用，
    # 写入成功后 best-effort 回收（失败也无害：不可读，reaper 会继续清 tombstone）。
    stale_object = (
        row.storage_object_name if row is not None and row.status != "active" else None
    )
    old_size = int(row.size) if previous_object is not None else 0
    delta_files = 0 if previous_object is not None else 1

    # 配额与计数先落（同事务）；对象写失败时调用方回滚即还原计数。
    await apply_usage_delta(
        db,
        organization_id=organization_id,
        session_id=session_id,
        delta_bytes=len(payload) - old_size,
        delta_files=delta_files,
        enforce_limits=True,
    )

    final_key = object_key_for(organization_id, session_id, canonical, sha)
    temp_key = f"workspaces/{int(organization_id)}/{session_id}/.tmp/{uuid.uuid4().hex}"
    copied = False
    try:
        await asyncio.to_thread(_put_object, temp_key, payload, normalized_mime.split(";")[0])
        if final_key != previous_object:
            await asyncio.to_thread(_copy_object, temp_key, final_key)
            copied = True
        if row is None:
            row = WorkspaceFile(
                id=str(uuid.uuid4()),
                organization_id=organization_id,
                user_id=user_id,
                session_id=session_id,
                path=canonical,
                created_by=created_by if created_by is not None else user_id,
            )
            db.add(row)
        row.size = len(payload)
        row.sha256 = sha
        row.mime_type = normalized_mime
        row.storage_object_name = final_key
        row.status = "active"
        row.deleted_at = None
        row.expires_at = _expires_at()
        await db.flush()
        if stale_object and stale_object != final_key:
            await asyncio.to_thread(_remove_object_quietly, stale_object)
        return row
    except Exception:
        await asyncio.to_thread(_remove_object_quietly, temp_key)
        if copied and final_key != previous_object:
            await asyncio.to_thread(_remove_object_quietly, final_key)
        raise
    finally:
        await asyncio.to_thread(_remove_object_quietly, temp_key)


async def read_file(
    db: AsyncSession,
    *,
    organization_id: int,
    user_id: int | None,
    session_id: str,
    path: str,
) -> tuple[WorkspaceFile, bytes]:
    canonical = canonicalize_path(path)
    row = await _find_row(
        db,
        organization_id=organization_id,
        user_id=user_id,
        session_id=session_id,
        path=canonical,
    )
    if row is None:
        raise NotFoundError("文件不存在")
    try:
        payload = await asyncio.to_thread(_read_object, row.storage_object_name)
    except Exception as exc:  # noqa: BLE001 — 存储故障必须可判定
        raise WorkspaceStorageError("文件内容读取失败，请稍后重试") from exc
    return row, payload


async def delete_file(
    db: AsyncSession,
    *,
    organization_id: int,
    user_id: int,
    session_id: str,
    path: str,
) -> WorkspaceFile:
    """标记删除并释放额度；调用方 commit 后调用 ``purge_tombstone`` 移除对象。"""
    canonical = canonicalize_path(path)
    row = await _find_row(
        db,
        organization_id=organization_id,
        user_id=user_id,
        session_id=session_id,
        path=canonical,
        for_update=True,
    )
    if row is None:
        raise NotFoundError("文件不存在")
    await apply_usage_delta(
        db,
        organization_id=organization_id,
        session_id=session_id,
        delta_bytes=-int(row.size),
        delta_files=-1,
        enforce_limits=False,
    )
    row.status = "deleted"
    row.deleted_at = _now()
    await db.flush()
    return row


async def rename_file(
    db: AsyncSession,
    *,
    organization_id: int,
    user_id: int,
    session_id: str,
    path: str,
    new_path: str,
) -> tuple[WorkspaceFile, str]:
    """重命名（对象复制 + 行更新）；返回 ``(row, old_object_key)``。"""
    source = canonicalize_path(path)
    target = canonicalize_path(new_path)
    if source == target:
        row = await _find_row(
            db,
            organization_id=organization_id,
            user_id=user_id,
            session_id=session_id,
            path=source,
        )
        if row is None:
            raise NotFoundError("文件不存在")
        return row, ""
    row = await _find_row(
        db,
        organization_id=organization_id,
        user_id=user_id,
        session_id=session_id,
        path=source,
        for_update=True,
    )
    if row is None:
        raise NotFoundError("文件不存在")
    conflict = await _find_row(
        db,
        organization_id=organization_id,
        user_id=user_id,
        session_id=session_id,
        path=target,
        include_deleted=True,
    )
    if conflict is not None:
        raise ConflictError("目标路径已存在")

    old_key = row.storage_object_name
    new_key = object_key_for(organization_id, session_id, target, row.sha256)
    try:
        await asyncio.to_thread(_copy_object, old_key, new_key)
    except Exception as exc:  # noqa: BLE001
        raise WorkspaceStorageError("文件重命名失败，请稍后重试") from exc
    try:
        row.path = target
        row.storage_object_name = new_key
        row.expires_at = _expires_at()
        await db.flush()
    except Exception:
        await asyncio.to_thread(_remove_object_quietly, new_key)
        raise
    return row, old_key


async def purge_tombstone(db: AsyncSession, *, file_id: str) -> bool:
    """移除已删除行的对象并硬删行；对象仍被其它行引用时只删行。

    返回 True = 行已清理（或本就不存在），False = 对象删除失败、保留 tombstone
    等下一轮 reaper。调用方负责 commit。
    """
    row = (
        (await db.execute(select(WorkspaceFile).where(WorkspaceFile.id == file_id)))
        .scalars()
        .first()
    )
    if row is None:
        return True
    if row.status != "deleted":
        return False
    others = (
        await db.execute(
            select(func.count(WorkspaceFile.id)).where(
                WorkspaceFile.storage_object_name == row.storage_object_name,
                WorkspaceFile.id != row.id,
            )
        )
    ).scalar_one()
    if others:
        await db.execute(delete(WorkspaceFile).where(WorkspaceFile.id == row.id))
        return True
    try:
        await asyncio.to_thread(_remove_object, row.storage_object_name)
    except Exception:  # noqa: BLE001 — 删除失败保留 tombstone 供重试
        logger.debug("workspace object purge failed", exc_info=True)
        return False
    await db.execute(delete(WorkspaceFile).where(WorkspaceFile.id == row.id))
    return True


async def purge_object_if_unreferenced(db: AsyncSession, object_name: str | None) -> bool:
    """删除对象（仅当 manifest 中已无任何行引用它）；返回是否发起删除。"""
    if not object_name:
        return False
    count = (
        await db.execute(
            select(func.count(WorkspaceFile.id)).where(
                WorkspaceFile.storage_object_name == object_name
            )
        )
    ).scalar_one()
    if count:
        return False
    try:
        await asyncio.to_thread(_remove_object, object_name)
        return True
    except Exception:  # noqa: BLE001 — 失败留给 reaper（旧对象成为孤儿）
        logger.debug("workspace old object purge failed", exc_info=True)
        return False


async def purge_tombstones(db: AsyncSession, *, file_ids: list[str]) -> int:
    """批量清理指定 tombstone（会话删除钩子提交后调用）；返回清理行数。"""
    purged = 0
    for file_id in file_ids:
        try:
            if await purge_tombstone(db, file_id=file_id):
                purged += 1
        except Exception:  # noqa: BLE001 — 单行失败留给 reaper
            logger.debug("workspace tombstone purge failed: %s", file_id, exc_info=True)
    return purged


async def purge_deleted_batch(db: AsyncSession, *, limit: int | None = None) -> dict[str, int]:
    """清理 tombstone（对象仅无引用时移除）；返回计数。"""
    bounded = max(1, min(int(limit or getattr(settings, "WORKSPACE_REAPER_BATCH_SIZE", 100)), 1000))
    rows = list(
        (
            await db.execute(
                select(WorkspaceFile)
                .where(WorkspaceFile.status == "deleted")
                .order_by(WorkspaceFile.deleted_at.asc())
                .limit(bounded)
            )
        )
        .scalars()
        .all()
    )
    purged = 0
    for row in rows:
        if await purge_tombstone(db, file_id=row.id):
            purged += 1
    return {"purged": purged, "scanned": len(rows)}


async def delete_session_workspace(
    db: AsyncSession, *, organization_id: int, session_id: str
) -> dict[str, Any]:
    """会话删除钩子：标记全部 active 行为 deleted 并释放用量（不 commit）。"""
    rows = list(
        (
            await db.execute(
                select(WorkspaceFile)
                .where(
                    WorkspaceFile.organization_id == organization_id,
                    WorkspaceFile.session_id == session_id,
                    WorkspaceFile.status == "active",
                )
                .with_for_update()
            )
        )
        .scalars()
        .all()
    )
    if not rows:
        return {"files": 0, "bytes": 0, "file_ids": []}
    total_bytes = sum(int(row.size) for row in rows)
    now = _now()
    for row in rows:
        row.status = "deleted"
        row.deleted_at = now
    await apply_usage_delta(
        db,
        organization_id=organization_id,
        session_id=session_id,
        delta_bytes=-total_bytes,
        delta_files=-len(rows),
        enforce_limits=False,
    )
    return {
        "files": len(rows),
        "bytes": total_bytes,
        "file_ids": [row.id for row in rows],
    }


async def expire_due_files(
    db: AsyncSession, *, now: datetime | None = None, limit: int | None = None
) -> dict[str, Any]:
    """TTL：把到期 active 行置 deleted 并释放用量（不 commit）。"""
    cutoff = now or _now()
    bounded = max(1, min(int(limit or getattr(settings, "WORKSPACE_REAPER_BATCH_SIZE", 100)), 1000))
    rows = list(
        (
            await db.execute(
                select(WorkspaceFile)
                .where(
                    WorkspaceFile.status == "active",
                    WorkspaceFile.expires_at.is_not(None),
                    WorkspaceFile.expires_at <= cutoff,
                )
                .order_by(WorkspaceFile.expires_at.asc())
                .limit(bounded)
                .with_for_update(skip_locked=True)
            )
        )
        .scalars()
        .all()
    )
    expired: list[str] = []
    by_scope: dict[tuple[int, str], list[WorkspaceFile]] = {}
    for row in rows:
        by_scope.setdefault((int(row.organization_id), row.session_id), []).append(row)
    for (org_id, session_id), scoped in by_scope.items():
        total_bytes = sum(int(row.size) for row in scoped)
        await apply_usage_delta(
            db,
            organization_id=org_id,
            session_id=session_id,
            delta_bytes=-total_bytes,
            delta_files=-len(scoped),
            enforce_limits=False,
        )
        for row in scoped:
            row.status = "deleted"
            row.deleted_at = cutoff
            expired.append(row.id)
    return {"expired": len(expired), "file_ids": expired}


async def run_reaper_once(db: AsyncSession, *, now: datetime | None = None) -> dict[str, Any]:
    """单轮 reaper：过期标记 + tombstone 清理（调用方 commit）。"""
    expired = await expire_due_files(db, now=now)
    purged = await purge_deleted_batch(db)
    return {"expired": expired["expired"], "purged": purged["purged"]}


async def reaper_loop() -> None:
    """周期 reaper（web 入口后台任务；取消即退出）。"""
    interval = max(5, int(getattr(settings, "WORKSPACE_REAPER_INTERVAL_SECONDS", 3600)))
    while True:
        try:
            from app.core.database import AsyncSessionLocal

            async with AsyncSessionLocal() as db:
                result = await run_reaper_once(db)
                await db.commit()
            if result["expired"] or result["purged"]:
                logger.info(
                    "workspace reaper: expired=%s purged=%s",
                    result["expired"],
                    result["purged"],
                )
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 — 回收失败不得打死进程
            logger.warning("workspace reaper 单轮失败（下轮重试）", exc_info=True)
        await asyncio.sleep(interval)


# ── 沙箱物化（copy-in / copy-out）──────────────────────────────────────────


def _safe_host_path(root: Path, virtual_path: str) -> Path:
    candidate = root.joinpath(*virtual_path.split("/"))
    resolved_root = root.resolve()
    resolved = candidate.resolve()
    if resolved != resolved_root and not resolved.is_relative_to(resolved_root):
        raise WorkspacePathError("路径越出工作区根目录")
    return candidate


@dataclass
class ExecutionWorkspace:
    """一次 Docker 执行使用的工作区快照（宿主临时目录）。"""

    host_dir: str
    organization_id: int
    user_id: int
    session_id: str
    policy: str
    snapshot: dict[str, str] = field(default_factory=dict)

    @property
    def writable(self) -> bool:
        return self.policy == "rw"

    async def sync_back(self) -> dict[str, Any]:
        """把容器内改动写回 manifest（仅常规文件；符号链接/特殊文件忽略）。"""
        if not self.writable:
            return {"written": 0, "deleted": 0, "errors": [], "skipped": "read_only"}
        from app.core.database import AsyncSessionLocal

        root = Path(self.host_dir)
        seen: set[str] = set()
        written = 0
        errors: list[str] = []
        for current_root, dirnames, filenames in os.walk(root, followlinks=False):
            # 目录符号链接：从遍历中移除（绝不跟随到宿主其它位置）。
            for name in list(dirnames):
                full = Path(current_root) / name
                if full.is_symlink():
                    dirnames.remove(name)
                    errors.append(f"symlink_skipped:{name}")
            for name in filenames:
                full = Path(current_root) / name
                if full.is_symlink() or not full.is_file():
                    errors.append(f"special_skipped:{name}")
                    continue
                rel = full.relative_to(root).as_posix()
                try:
                    canonical = canonicalize_path(rel)
                except ValidationError:
                    errors.append(f"invalid_path:{rel}")
                    continue
                payload = await asyncio.to_thread(full.read_bytes)
                sha = content_sha256(payload)
                # 文件仍在：无论同步成功与否都不得进入「删除」集合（写失败
                # 只记错误，原 manifest 行保持不变）。
                seen.add(canonical)
                if self.snapshot.get(canonical) == sha:
                    continue
                try:
                    async with AsyncSessionLocal() as db:
                        row = await write_file(
                            db,
                            organization_id=self.organization_id,
                            user_id=self.user_id,
                            session_id=self.session_id,
                            path=canonical,
                            content=payload,
                            created_by=self.user_id,
                            verify_session=False,
                        )
                        await db.commit()
                        await audit_file_action(
                            user_id=self.user_id,
                            action="file_write",
                            organization_id=self.organization_id,
                            session_id=self.session_id,
                            path=canonical,
                            size=int(row.size),
                            sha256=row.sha256,
                        )
                    written += 1
                except WorkspaceQuotaExceeded as exc:
                    errors.append(f"quota_exceeded:{canonical}")
                    logger.info("workspace sync-back quota: %s", exc.detail)
                except Exception as exc:  # noqa: BLE001 — 单文件失败不拖垮其它文件同步
                    errors.append(f"write_failed:{canonical}:{type(exc).__name__}")
        deleted = 0
        for path in sorted(set(self.snapshot) - seen):
            try:
                async with AsyncSessionLocal() as db:
                    row = await delete_file(
                        db,
                        organization_id=self.organization_id,
                        user_id=self.user_id,
                        session_id=self.session_id,
                        path=path,
                    )
                    await db.commit()
                    await purge_tombstone(db, file_id=row.id)
                    await db.commit()
                    await audit_file_action(
                        user_id=self.user_id,
                        action="file_delete",
                        organization_id=self.organization_id,
                        session_id=self.session_id,
                        path=path,
                    )
                deleted += 1
            except NotFoundError:
                continue
            except Exception as exc:  # noqa: BLE001
                errors.append(f"delete_failed:{path}:{type(exc).__name__}")
        return {"written": written, "deleted": deleted, "errors": errors}

    def cleanup(self) -> None:
        shutil.rmtree(self.host_dir, ignore_errors=True)


async def materialize_execution_workspace(
    db: AsyncSession,
    *,
    organization_id: int,
    user_id: int,
    session_id: str,
    policy: str = "rw",
) -> ExecutionWorkspace | None:
    """把会话 active 文件复制到宿主临时目录供 Docker 挂载。

    AST 沙箱不调用本函数（无宿主路径直通）；policy=ro 时容器挂载 :ro 且不回写。
    """
    if policy not in ("rw", "ro"):
        return None
    if not getattr(settings, "WORKSPACE_ENABLED", True):
        raise WorkspaceUnavailable()
    await get_owned_session(
        db,
        session_id=session_id,
        organization_id=organization_id,
        user_id=user_id,
    )
    rows = list(
        (
            await db.execute(
                select(WorkspaceFile)
                .where(
                    WorkspaceFile.organization_id == organization_id,
                    WorkspaceFile.user_id == user_id,
                    WorkspaceFile.session_id == session_id,
                    WorkspaceFile.status == "active",
                )
                .order_by(WorkspaceFile.path.asc())
            )
        )
        .scalars()
        .all()
    )
    total = sum(int(row.size) for row in rows)
    cap = int(getattr(settings, "WORKSPACE_SANDBOX_MAX_BYTES", 64 * 1024 * 1024))
    if total > cap:
        raise _quota_error("sandbox_bytes", used=total, limit=cap)
    root = Path(tempfile.mkdtemp(prefix="docmind-workspace-"))
    snapshot: dict[str, str] = {}
    try:
        os.chmod(root, 0o777)
        for row in rows:
            destination = _safe_host_path(root, row.path)
            destination.parent.mkdir(parents=True, exist_ok=True)
            try:
                payload = await asyncio.to_thread(_read_object, row.storage_object_name)
            except Exception as exc:  # noqa: BLE001
                raise WorkspaceStorageError("工作区文件读取失败，无法挂载沙箱") from exc
            await asyncio.to_thread(destination.write_bytes, payload)
            try:
                os.chmod(destination, 0o666 if policy == "rw" else 0o444)
            except OSError:  # pragma: no cover — Windows 权限模型差异
                pass
            snapshot[row.path] = row.sha256
        # 目录权限：非 root 容器用户（65534）需要可写/可遍历。
        for current_root, dirnames, _ in os.walk(root):
            for name in dirnames:
                with_path = Path(current_root) / name
                try:
                    os.chmod(with_path, 0o777 if policy == "rw" else 0o555)
                except OSError:  # pragma: no cover
                    pass
    except Exception:
        shutil.rmtree(root, ignore_errors=True)
        raise
    return ExecutionWorkspace(
        host_dir=str(root),
        organization_id=organization_id,
        user_id=user_id,
        session_id=session_id,
        policy=policy,
        snapshot=snapshot,
    )


# ── 审计（不含内容；best-effort）────────────────────────────────────────────


async def audit_file_action(
    *,
    user_id: int | None,
    action: str,
    organization_id: int,
    session_id: str,
    path: str,
    file_id: str | None = None,
    size: int | None = None,
    sha256: str | None = None,
    request: Any = None,
) -> None:
    """审计 file_write/delete/rename：只记定位与摘要，绝不记正文。"""
    if not user_id:
        return
    try:
        from app.services.audit_service import audit_service

        detail = json.dumps(
            {
                "organization_id": organization_id,
                "session_id": session_id,
                "path": path,
                "size": size,
                "sha256": sha256,
            },
            ensure_ascii=False,
            sort_keys=True,
        )
        await audit_service.log_activity(
            user_id=int(user_id),
            action=action,
            target_type="workspace_file",
            target_id=file_id,
            detail=detail,
            request=request,
        )
    except Exception:  # noqa: BLE001 — 审计是旁路
        logger.warning("workspace audit failed: %s", action)

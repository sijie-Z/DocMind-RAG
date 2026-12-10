"""会话工作区 HTTP API（批次五十八）。

路径：``/api/v1/workspaces/{session_id}/files[/content]`` + ``/usage``。

安全口径：
- 所有端点先校验会话归属（org + 当前用户；超管按平台口径但会话仍须在目标
  组织内），跨组织/用户/会话一律 404；
- 下载/预览走**认证代理**（服务端从 manifest 取对象名后读 MinIO），响应绝不
  包含对象名/凭据；HTML/SVG 附 CSP sandbox，前端仍须在 sandbox iframe 渲染；
- 路径只接受虚拟相对路径，服务层 canonicalize 拒绝 ``..``/绝对路径/盘符/
  反斜杠/控制字符/二次编码；上传文件名只取 basename 后走同一校验；
- 写入/删除/重命名审计只记定位、大小与 sha256，不记正文。
"""

from __future__ import annotations

import logging
from urllib.parse import quote

from fastapi import APIRouter, Depends, File, Form, Query, Response, UploadFile
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.security import (
    get_current_user,
    permission_required,
    require_organization,
    require_scope,
)
from app.exceptions import AppError, AuthorizationError, NotFoundError, ValidationError
from app.models.rbac import PermissionType
from app.models.user import User
from app.services import workspace_service
from app.services.workspace_service import WorkspaceQuotaExceeded, WorkspaceStorageError

router = APIRouter()
logger = logging.getLogger(__name__)

_READ_DEPS = [
    Depends(require_scope("chat:read")),
    Depends(permission_required([PermissionType.DOCUMENT_READ])),
]
_WRITE_DEPS = [
    Depends(require_scope("chat:write")),
    Depends(permission_required([PermissionType.DOCUMENT_READ])),
]

_UPLOAD_CHUNK = 256 * 1024


class WorkspaceFileWrite(BaseModel):
    path: str = Field(..., max_length=512, description="会话内相对路径")
    content: str = Field(..., description="UTF-8 文本内容（≤ 单文件上限）")
    mime_type: str | None = Field(None, max_length=128)


class WorkspaceFileRename(BaseModel):
    path: str = Field(..., max_length=512)
    new_path: str = Field(..., max_length=512)


async def _org_id(current_user: User, db: AsyncSession) -> int:
    return await require_organization(current_user, db)


async def _owned_session(
    db: AsyncSession, *, current_user: User, session_id: str, organization_id: int
):
    return await workspace_service.get_owned_session(
        db,
        session_id=session_id,
        organization_id=organization_id,
        user_id=None if current_user.is_superuser else current_user.id,
    )


def _scope_user(current_user: User) -> int | None:
    return None if current_user.is_superuser else current_user.id


def _file_dict(row) -> dict:
    return workspace_service.file_to_dict(row)


def _content_disposition(path: str) -> str:
    filename = path.rsplit("/", 1)[-1] or "file"
    filename = filename.replace('"', "_")
    ascii_name = filename.encode("ascii", "replace").decode("ascii").replace("?", "_")
    quoted = quote(filename, safe="")
    return f"inline; filename=\"{ascii_name}\"; filename*=UTF-8''{quoted}"


def _content_response(row, payload: bytes) -> Response:
    headers = {
        "Content-Disposition": _content_disposition(row.path),
        "X-Content-Type-Options": "nosniff",
        "Cache-Control": "private, max-age=0, must-revalidate",
    }
    if row.mime_type.split(";")[0].strip() in ("text/html", "image/svg+xml"):
        headers["Content-Security-Policy"] = (
            "sandbox; default-src 'none'; img-src data:; style-src 'unsafe-inline'"
        )
        headers["X-Frame-Options"] = "DENY"
    return Response(content=payload, media_type=row.mime_type, headers=headers)


@router.get("/{session_id}/files", response_model=dict, dependencies=_READ_DEPS)
async def list_workspace_files(
    session_id: str,
    prefix: str | None = Query(None, max_length=512),
    limit: int = Query(200, ge=1, le=workspace_service.MAX_LIST_LIMIT),
    offset: int = Query(0, ge=0),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """列出当前会话工作区的 active 文件（路径字典序）+ 用量。"""
    try:
        org_id = await _org_id(current_user, db)
        await _owned_session(
            db, current_user=current_user, session_id=session_id, organization_id=org_id
        )
        rows, usage = await workspace_service.list_files(
            db,
            organization_id=org_id,
            user_id=_scope_user(current_user),
            session_id=session_id,
            prefix=prefix,
            limit=limit,
            offset=offset,
        )
        return {
            "success": True,
            "data": {
                "items": [_file_dict(row) for row in rows],
                "total": len(rows),
                "usage": usage,
            },
        }
    except (NotFoundError, AuthorizationError, ValidationError):
        raise
    except AppError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise AppError("获取工作区文件列表失败") from exc


@router.get("/{session_id}/usage", response_model=dict, dependencies=_READ_DEPS)
async def get_workspace_usage(
    session_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """会话 + 组织工作区用量/上限（不暴露对象存储信息）。"""
    try:
        org_id = await _org_id(current_user, db)
        await _owned_session(
            db, current_user=current_user, session_id=session_id, organization_id=org_id
        )
        usage = await workspace_service.get_usage(db, organization_id=org_id, session_id=session_id)
        return {"success": True, "data": usage}
    except (NotFoundError, AuthorizationError):
        raise
    except AppError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise AppError("获取工作区用量失败") from exc


@router.post("/{session_id}/files", response_model=dict, dependencies=_WRITE_DEPS)
async def write_workspace_file(
    session_id: str,
    body: WorkspaceFileWrite,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """写入 UTF-8 文本文件（覆盖写；配额/类型/路径同一服务校验）。"""
    try:
        org_id = await _org_id(current_user, db)
        await _owned_session(
            db, current_user=current_user, session_id=session_id, organization_id=org_id
        )
        payload = body.content.encode("utf-8")
        row = await workspace_service.write_file(
            db,
            organization_id=org_id,
            user_id=current_user.id,
            session_id=session_id,
            path=body.path,
            content=payload,
            mime=body.mime_type,
            created_by=current_user.id,
            verify_session=False,
        )
        await db.commit()
        await db.refresh(row)
        try:
            await workspace_service.cleanup_replaced_object(db, row)
            await db.commit()
        except Exception:  # noqa: BLE001 — 旧对象留给孤儿 GC
            await db.rollback()
        await workspace_service.audit_file_action(
            user_id=current_user.id,
            action="file_write",
            organization_id=org_id,
            session_id=session_id,
            path=row.path,
            file_id=row.id,
            size=int(row.size),
            sha256=row.sha256,
        )
        return {"success": True, "data": _file_dict(row)}
    except (NotFoundError, AuthorizationError, ValidationError):
        await db.rollback()
        raise
    except AppError:
        await db.rollback()
        raise
    except Exception as exc:  # noqa: BLE001
        await db.rollback()
        raise AppError("写入工作区文件失败") from exc


@router.post("/{session_id}/files/upload", response_model=dict, dependencies=_WRITE_DEPS)
async def upload_workspace_file(
    session_id: str,
    file: UploadFile = File(...),
    path: str | None = Form(None, max_length=512),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """上传二进制/文本文件（认证代理；单文件上限服务端强制）。"""
    try:
        org_id = await _org_id(current_user, db)
        await _owned_session(
            db, current_user=current_user, session_id=session_id, organization_id=org_id
        )
        target = path
        if not target:
            raw_name = (file.filename or "upload.bin").replace("\\", "/")
            target = raw_name.rsplit("/", 1)[-1] or "upload.bin"
        max_file = workspace_service._limits()["max_file_bytes"]
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = await file.read(_UPLOAD_CHUNK)
            if not chunk:
                break
            total += len(chunk)
            if total > max_file:
                raise WorkspaceQuotaExceeded(
                    "文件超过单文件上限",
                    detail={"scope": "file_bytes", "limit": max_file, "used": total},
                )
            chunks.append(chunk)
        payload = b"".join(chunks)
        row = await workspace_service.write_file(
            db,
            organization_id=org_id,
            user_id=current_user.id,
            session_id=session_id,
            path=target,
            content=payload,
            mime=file.content_type,
            created_by=current_user.id,
            verify_session=False,
        )
        await db.commit()
        await db.refresh(row)
        try:
            await workspace_service.cleanup_replaced_object(db, row)
            await db.commit()
        except Exception:  # noqa: BLE001 — 旧对象留给孤儿 GC
            await db.rollback()
        await workspace_service.audit_file_action(
            user_id=current_user.id,
            action="file_write",
            organization_id=org_id,
            session_id=session_id,
            path=row.path,
            file_id=row.id,
            size=int(row.size),
            sha256=row.sha256,
        )
        return {"success": True, "data": _file_dict(row)}
    except (NotFoundError, AuthorizationError, ValidationError):
        await db.rollback()
        raise
    except AppError:
        await db.rollback()
        raise
    except Exception as exc:  # noqa: BLE001
        await db.rollback()
        raise AppError("上传工作区文件失败") from exc
    finally:
        await file.close()


@router.get("/{session_id}/files/content", dependencies=_READ_DEPS)
async def get_workspace_file_content(
    session_id: str,
    path: str = Query(..., max_length=512),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """认证下载/预览代理：对象名由服务端掌握，客户端只能给虚拟路径。"""
    try:
        org_id = await _org_id(current_user, db)
        await _owned_session(
            db, current_user=current_user, session_id=session_id, organization_id=org_id
        )
        row, payload = await workspace_service.read_file(
            db,
            organization_id=org_id,
            user_id=_scope_user(current_user),
            session_id=session_id,
            path=path,
        )
        return _content_response(row, payload)
    except (NotFoundError, AuthorizationError, ValidationError):
        raise
    except WorkspaceStorageError:
        raise
    except AppError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise AppError("读取工作区文件失败") from exc


@router.patch("/{session_id}/files", response_model=dict, dependencies=_WRITE_DEPS)
async def rename_workspace_file(
    session_id: str,
    body: WorkspaceFileRename,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """重命名虚拟路径（对象服务端复制，客户端不接触对象名）。"""
    try:
        org_id = await _org_id(current_user, db)
        await _owned_session(
            db, current_user=current_user, session_id=session_id, organization_id=org_id
        )
        row, old_key = await workspace_service.rename_file(
            db,
            organization_id=org_id,
            user_id=current_user.id,
            session_id=session_id,
            path=body.path,
            new_path=body.new_path,
        )
        await db.commit()
        await db.refresh(row)
        if old_key:
            # 旧对象在提交后清理（仅当无其它行引用）；失败不影响重命名结果。
            try:
                await workspace_service.purge_object_if_unreferenced(db, old_key)
                await db.commit()
            except Exception:  # noqa: BLE001 — 孤儿对象不阻塞请求
                await db.rollback()
        await workspace_service.audit_file_action(
            user_id=current_user.id,
            action="file_rename",
            organization_id=org_id,
            session_id=session_id,
            path=row.path,
            file_id=row.id,
            size=int(row.size),
            sha256=row.sha256,
        )
        return {"success": True, "data": _file_dict(row)}
    except (NotFoundError, AuthorizationError, ValidationError):
        await db.rollback()
        raise
    except AppError:
        await db.rollback()
        raise
    except Exception as exc:  # noqa: BLE001
        await db.rollback()
        logger.exception("Rename workspace file failed")
        raise AppError("重命名工作区文件失败") from exc


@router.delete("/{session_id}/files", response_model=dict, dependencies=_WRITE_DEPS)
async def delete_workspace_file(
    session_id: str,
    path: str = Query(..., max_length=512),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """删除文件（先释放配额，提交后清理无引用对象；失败由 reaper 重试）。"""
    try:
        org_id = await _org_id(current_user, db)
        await _owned_session(
            db, current_user=current_user, session_id=session_id, organization_id=org_id
        )
        row = await workspace_service.delete_file(
            db,
            organization_id=org_id,
            user_id=current_user.id,
            session_id=session_id,
            path=path,
        )
        file_id = row.id
        size = int(row.size)
        await db.commit()
        try:
            await workspace_service.purge_tombstone(db, file_id=file_id)
            await db.commit()
        except Exception:  # noqa: BLE001 — tombstone 留给 reaper
            await db.rollback()
        await workspace_service.audit_file_action(
            user_id=current_user.id,
            action="file_delete",
            organization_id=org_id,
            session_id=session_id,
            path=path,
            file_id=file_id,
            size=size,
        )
        return {"success": True, "data": {"path": path, "deleted": True}}
    except (NotFoundError, AuthorizationError, ValidationError):
        await db.rollback()
        raise
    except AppError:
        await db.rollback()
        raise
    except Exception as exc:  # noqa: BLE001
        await db.rollback()
        raise AppError("删除工作区文件失败") from exc

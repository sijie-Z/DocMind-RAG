"""组织技能库 API（批次十）：提议 / 审核 / 启用 / 禁用 / 回滚 / 归档。

权限口径：

- 读（列表/详情/版本/diff）：API Key scope ``chat:read`` + 组织成员边界
  （``require_organization``，跨组织一律 404）。
- 提议：API Key scope ``chat:write`` + 组织成员；提议只写 pending 版本，
  不会立即进入运行时。
- 审核/启用/禁用/回滚/归档：``require_org_admin`` + ``require_jwt_user``
  —— API Key 一律 403（治理动作必须回到人的会话）；普通成员 403。

审计只记 org/user/技能 id/版本号/状态等元数据，**绝不记 payload 或触发短语
文本**。所有状态变更均走 ``org_skill_service``，端点层不复制状态机。
"""

from __future__ import annotations

import base64
import binascii
import json
import logging
from typing import Any, Literal

from fastapi import APIRouter, Depends, Query, Request, Response
from pydantic import ValidationError as PydanticValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.security import (
    get_current_user,
    require_jwt_user,
    require_org_admin,
    require_organization,
    require_scope,
)
from app.exceptions import AppError, PayloadTooLargeError, ValidationError
from app.models.organization import Organization
from app.models.user import User
from app.schemas.org_skill import (
    SkillBundleImportRequest,
    SkillCloneRequest,
    SkillEnableRequest,
    SkillProposalCreate,
    SkillReviewRequest,
    SkillRollbackRequest,
    SkillScriptRunRequest,
    SkillStatus,
)
from app.services import org_skill_service as skill_service
from app.services import skill_bundle_service, skill_precedence, skill_script_service
from app.services import user_skill_draft_service as draft_service
from app.services.audit_service import audit_service

router = APIRouter()
logger = logging.getLogger(__name__)

_READ_DEPS = [Depends(require_scope("chat:read"))]
_WRITE_DEPS = [Depends(require_scope("chat:write"))]


def _audit_detail(organization_id: int, user_id: int, **extra: Any) -> str:
    """审计 detail：只记元数据（org/user/技能 id/版本号/状态）。"""
    return json.dumps(
        {"organization_id": organization_id, "user_id": user_id, **extra},
        ensure_ascii=False,
        sort_keys=True,
    )


async def _admin_gate(db: AsyncSession, current_user: User, organization_id: int) -> None:
    await require_org_admin(db, current_user, organization_id)


# ── 列表 / 详情 / 版本 / diff ───────────────────────────────────────────────


@router.get("", response_model=dict, dependencies=_READ_DEPS)
@router.get("/", response_model=dict, dependencies=_READ_DEPS, include_in_schema=False)
async def list_org_skills(
    status: SkillStatus = Query("active", description="active/archived/all"),
    q: str | None = Query(None, max_length=100, description="按名称模糊过滤"),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """列出本组织技能（默认活跃）；带待审数。"""
    try:
        org_id = await require_organization(current_user, db)
        data = await skill_service.list_skills(
            db, organization_id=org_id, status=status, q=q, page=page, page_size=page_size
        )
        return {"success": True, "data": data}
    except AppError:
        raise
    except Exception as e:
        logger.error("List org skills failed: %s", type(e).__name__)
        raise AppError("获取技能列表失败") from e


@router.get("/effective", response_model=dict, dependencies=_READ_DEPS)
async def get_effective_skill_catalog(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """有效技能目录：组织已批准+启用技能 > curated 全局技能 > 个人草稿（不生效）。

    个人草稿只统计当前用户数量，证明其永不进入 effective；同名冲突时组织
    技能胜出，curated 条目进入 shadowed_curated。
    """
    try:
        org_id = await require_organization(current_user, db)
        drafts = await draft_service.list_drafts(
            db, organization_id=org_id, user_id=current_user.id, status="draft"
        )
        data = await skill_precedence.get_effective_catalog(
            db,
            organization_id=org_id,
            personal_drafts=[{"name": draft.name} for draft in drafts],
        )
        return {"success": True, "data": data}
    except AppError:
        raise
    except Exception as e:
        logger.error("Get effective skill catalog failed: %s", type(e).__name__)
        raise AppError("获取有效技能目录失败") from e


@router.get("/{skill_id}", response_model=dict, dependencies=_READ_DEPS)
async def get_org_skill(
    skill_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """技能详情（含全部版本；跨组织 404）。"""
    try:
        org_id = await require_organization(current_user, db)
        data = await skill_service.get_skill_detail(db, organization_id=org_id, skill_id=skill_id)
        return {"success": True, "data": data}
    except AppError:
        raise
    except Exception as e:
        logger.error("Get org skill failed: %s", type(e).__name__)
        raise AppError("获取技能详情失败") from e


@router.get(
    "/{skill_id}/versions/{version_no}",
    response_model=dict,
    dependencies=_READ_DEPS,
)
async def get_org_skill_version(
    skill_id: str,
    version_no: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """单个不可变版本（含结构化 payload；哈希完整性在启用/运行时匹配时校验）。"""
    try:
        org_id = await require_organization(current_user, db)
        data = await skill_service.get_version_detail(
            db, organization_id=org_id, skill_id=skill_id, version_no=version_no
        )
        return {"success": True, "data": data}
    except AppError:
        raise
    except Exception as e:
        logger.error("Get org skill version failed: %s", type(e).__name__)
        raise AppError("获取技能版本失败") from e


@router.get("/{skill_id}/diff", response_model=dict, dependencies=_READ_DEPS)
async def diff_org_skill_versions(
    skill_id: str,
    base_version_no: int = Query(..., ge=1),
    target_version_no: int = Query(..., ge=1),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """两个不可变版本的结构化 diff（触发短语/工具序列增删）。"""
    try:
        org_id = await require_organization(current_user, db)
        data = await skill_service.diff_skill_versions(
            db,
            organization_id=org_id,
            skill_id=skill_id,
            base_version_no=base_version_no,
            target_version_no=target_version_no,
        )
        return {"success": True, "data": data}
    except AppError:
        raise
    except Exception as e:
        logger.error("Diff org skill versions failed: %s", type(e).__name__)
        raise AppError("获取技能版本差异失败") from e


# ── 提议 ────────────────────────────────────────────────────────────────────


@router.post("/proposals", response_model=dict, dependencies=_WRITE_DEPS)
async def create_org_skill_proposal(
    body: SkillProposalCreate,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """提议 pending 版本（手工结构化 payload 或从本人完成的任务派生）。"""
    try:
        org_id = await require_organization(current_user, db)
        skill, version = await skill_service.create_proposal(
            db,
            organization_id=org_id,
            user_id=current_user.id,
            payload=body.payload,
            source_task_id=body.source_task_id,
            skill_id=body.skill_id,
            name=body.name,
            description=body.description,
            script=body.script,
        )
        await audit_service.log_activity(
            user_id=current_user.id,
            action="propose_org_skill_version",
            target_type="org_skill",
            target_id=skill.id,
            detail=_audit_detail(
                org_id,
                current_user.id,
                skill_id=skill.id,
                version_no=version.version_no,
                source=version.source,
                review_status=version.review_status,
            ),
            request=request,
            db=db,
        )
        return {
            "success": True,
            "data": {
                "skill": skill_service.skill_to_dict(skill),
                "version": skill_service.version_to_dict(version),
            },
        }
    except AppError:
        raise
    except Exception as e:
        await db.rollback()
        logger.error("Create org skill proposal failed: %s", type(e).__name__)
        raise AppError("创建技能提议失败") from e


@router.post(
    "/{skill_id}/versions/{version_no}/clone",
    response_model=dict,
    dependencies=_WRITE_DEPS,
)
async def clone_org_skill_version(
    skill_id: str,
    version_no: int,
    body: SkillCloneRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """把已有不可变版本克隆为新的 pending 版本（仍需他人审核）。"""
    try:
        org_id = await require_organization(current_user, db)
        skill, version = await skill_service.clone_version(
            db,
            organization_id=org_id,
            user_id=current_user.id,
            source_skill_id=skill_id,
            source_version_no=version_no,
            skill_id=body.skill_id,
            name=body.name,
            description=body.description,
        )
        await audit_service.log_activity(
            user_id=current_user.id,
            action="clone_org_skill_version",
            target_type="org_skill_version",
            target_id=f"{skill.id}:{version.version_no}",
            detail=_audit_detail(
                org_id,
                current_user.id,
                skill_id=skill.id,
                version_no=version.version_no,
                source_skill_id=skill_id,
                source_version_no=version_no,
                script=version.script_entry is not None,
                review_status=version.review_status,
            ),
            request=request,
            db=db,
        )
        return {
            "success": True,
            "data": {
                "skill": skill_service.skill_to_dict(skill),
                "version": skill_service.version_to_dict(version),
            },
        }
    except AppError:
        raise
    except Exception as e:
        await db.rollback()
        logger.error("Clone org skill version failed: %s", type(e).__name__)
        raise AppError("克隆技能版本失败") from e


# ── 审核 ────────────────────────────────────────────────────────────────────


async def _review(
    *,
    skill_id: str,
    version_no: int,
    body: SkillReviewRequest,
    decision: str,
    request: Request,
    db: AsyncSession,
    current_user: User,
) -> dict[str, Any]:
    org_id = await require_organization(current_user, db)
    await _admin_gate(db, current_user, org_id)
    version = await skill_service.review_version(
        db,
        organization_id=org_id,
        skill_id=skill_id,
        version_no=version_no,
        reviewer_id=current_user.id,
        decision=decision,
        note=body.note,
    )
    await audit_service.log_activity(
        user_id=current_user.id,
        action=f"{decision}_org_skill_version",
        target_type="org_skill_version",
        target_id=f"{skill_id}:{version_no}",
        detail=_audit_detail(
            org_id,
            current_user.id,
            skill_id=skill_id,
            version_no=version_no,
            review_status=version.review_status,
        ),
        request=request,
        db=db,
    )
    return {"success": True, "data": skill_service.version_to_dict(version)}


@router.post(
    "/{skill_id}/versions/{version_no}/approve",
    response_model=dict,
    dependencies=_WRITE_DEPS,
)
async def approve_org_skill_version(
    skill_id: str,
    version_no: int,
    body: SkillReviewRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_jwt_user),
):
    """批准 pending 版本（仅组织管理员 + JWT；作者不可自审）。"""
    try:
        return await _review(
            skill_id=skill_id,
            version_no=version_no,
            body=body,
            decision="approved",
            request=request,
            db=db,
            current_user=current_user,
        )
    except AppError:
        raise
    except Exception as e:
        await db.rollback()
        logger.error("Approve org skill version failed: %s", type(e).__name__)
        raise AppError("批准技能版本失败") from e


@router.post(
    "/{skill_id}/versions/{version_no}/reject",
    response_model=dict,
    dependencies=_WRITE_DEPS,
)
async def reject_org_skill_version(
    skill_id: str,
    version_no: int,
    body: SkillReviewRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_jwt_user),
):
    """拒绝 pending 版本（仅组织管理员 + JWT；作者不可自审）。"""
    try:
        return await _review(
            skill_id=skill_id,
            version_no=version_no,
            body=body,
            decision="rejected",
            request=request,
            db=db,
            current_user=current_user,
        )
    except AppError:
        raise
    except Exception as e:
        await db.rollback()
        logger.error("Reject org skill version failed: %s", type(e).__name__)
        raise AppError("拒绝技能版本失败") from e


# ── 启用 / 禁用 / 回滚 / 归档 ─────────────────────────────────────────────


@router.post("/{skill_id}/enable", response_model=dict, dependencies=_WRITE_DEPS)
async def enable_org_skill(
    skill_id: str,
    body: SkillEnableRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_jwt_user),
):
    """启用 approved 版本（仅组织管理员 + JWT）。"""
    try:
        org_id = await require_organization(current_user, db)
        await _admin_gate(db, current_user, org_id)
        skill = await skill_service.enable_version(
            db,
            organization_id=org_id,
            skill_id=skill_id,
            version_no=body.version_no,
            user_id=current_user.id,
        )
        await audit_service.log_activity(
            user_id=current_user.id,
            action="enable_org_skill",
            target_type="org_skill",
            target_id=skill.id,
            detail=_audit_detail(
                org_id,
                current_user.id,
                skill_id=skill.id,
                version_no=body.version_no,
                enabled_version_no=skill.enabled_version_no,
            ),
            request=request,
            db=db,
        )
        return {"success": True, "data": skill_service.skill_to_dict(skill)}
    except AppError:
        raise
    except Exception as e:
        await db.rollback()
        logger.error("Enable org skill failed: %s", type(e).__name__)
        raise AppError("启用技能失败") from e


@router.post("/{skill_id}/disable", response_model=dict, dependencies=_WRITE_DEPS)
async def disable_org_skill(
    skill_id: str,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_jwt_user),
):
    """关闭运行时注入（仅组织管理员 + JWT；技能与版本行保留）。"""
    try:
        org_id = await require_organization(current_user, db)
        await _admin_gate(db, current_user, org_id)
        skill = await skill_service.disable_skill(
            db, organization_id=org_id, skill_id=skill_id, user_id=current_user.id
        )
        await audit_service.log_activity(
            user_id=current_user.id,
            action="disable_org_skill",
            target_type="org_skill",
            target_id=skill.id,
            detail=_audit_detail(org_id, current_user.id, skill_id=skill.id),
            request=request,
            db=db,
        )
        return {"success": True, "data": skill_service.skill_to_dict(skill)}
    except AppError:
        raise
    except Exception as e:
        await db.rollback()
        logger.error("Disable org skill failed: %s", type(e).__name__)
        raise AppError("禁用技能失败") from e


@router.post("/{skill_id}/rollback", response_model=dict, dependencies=_WRITE_DEPS)
async def rollback_org_skill(
    skill_id: str,
    body: SkillRollbackRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_jwt_user),
):
    """回滚到更早的 approved 版本（仅组织管理员 + JWT）。"""
    try:
        org_id = await require_organization(current_user, db)
        await _admin_gate(db, current_user, org_id)
        skill = await skill_service.rollback_skill(
            db,
            organization_id=org_id,
            skill_id=skill_id,
            user_id=current_user.id,
            target_version_no=body.version_no,
        )
        await audit_service.log_activity(
            user_id=current_user.id,
            action="rollback_org_skill",
            target_type="org_skill",
            target_id=skill.id,
            detail=_audit_detail(
                org_id,
                current_user.id,
                skill_id=skill.id,
                enabled_version_no=skill.enabled_version_no,
            ),
            request=request,
            db=db,
        )
        return {"success": True, "data": skill_service.skill_to_dict(skill)}
    except AppError:
        raise
    except Exception as e:
        await db.rollback()
        logger.error("Rollback org skill failed: %s", type(e).__name__)
        raise AppError("回滚技能失败") from e


@router.post("/{skill_id}/archive", response_model=dict, dependencies=_WRITE_DEPS)
async def archive_org_skill(
    skill_id: str,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_jwt_user),
):
    """归档技能（仅组织管理员 + JWT；只读终态，不删除任何行）。"""
    try:
        org_id = await require_organization(current_user, db)
        await _admin_gate(db, current_user, org_id)
        skill = await skill_service.archive_skill(
            db, organization_id=org_id, skill_id=skill_id, user_id=current_user.id
        )
        await audit_service.log_activity(
            user_id=current_user.id,
            action="archive_org_skill",
            target_type="org_skill",
            target_id=skill.id,
            detail=_audit_detail(org_id, current_user.id, skill_id=skill.id, status=skill.status),
            request=request,
            db=db,
        )
        return {"success": True, "data": skill_service.skill_to_dict(skill)}
    except AppError:
        raise
    except Exception as e:
        await db.rollback()
        logger.error("Archive org skill failed: %s", type(e).__name__)
        raise AppError("归档技能失败") from e


# ── 导出 / 导入（批次六十 C）──────────────────────────────────────────────


@router.get("/{skill_id}/export", response_model=None, dependencies=_WRITE_DEPS)
async def export_org_skill_bundle(
    skill_id: str,
    request: Request,
    version_no: int | None = Query(None, ge=1),
    format: Literal["json", "zip"] = Query("json"),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_jwt_user),
):
    """导出技能包（管理员 + JWT；metadata-only 审计，不记录包正文）。"""
    org_id = await require_organization(current_user, db)
    await _admin_gate(db, current_user, org_id)
    bundle = await skill_bundle_service.export_skill_bundle(
        db, organization_id=org_id, skill_id=skill_id, version_no=version_no
    )
    manifest = bundle["manifest"]
    await audit_service.log_activity(
        user_id=current_user.id,
        action="export_org_skill_bundle",
        target_type="org_skill",
        target_id=skill_id,
        detail=_audit_detail(
            org_id,
            current_user.id,
            skill_id=skill_id,
            version_no=manifest.get("version"),
            payload_sha256=manifest.get("payload_sha256"),
            script=manifest.get("script") is not None,
            format=format,
        ),
        request=request,
        db=db,
    )
    if format == "zip":
        payload = skill_bundle_service.bundle_to_zip(bundle)
        return Response(
            content=payload,
            media_type="application/zip",
            headers={"Content-Disposition": 'attachment; filename="skill-bundle.zip"'},
        )
    return {"success": True, "data": bundle}


async def _read_body_with_limit(request: Request, max_bytes: int) -> bytes:
    """按上限流式读取请求体：分块累计，超限立即 413，绝不先全量缓冲。

    ``Content-Length`` 只作快速失败（可被伪造/缺失）；权威判定是**实际读取
    字节数**。chunked / 无 Content-Length 的请求同样在跨越上限时立即拒绝。
    """
    declared = request.headers.get("content-length")
    if declared:
        try:
            if int(declared) > max_bytes:
                raise PayloadTooLargeError(
                    "技能包请求体超过 8MB 上限", detail={"max_body_bytes": max_bytes}
                )
        except ValueError:
            # 非法 Content-Length 不信任；继续按实际读取字节判长。
            pass
    chunks: list[bytes] = []
    total = 0
    async for chunk in request.stream():
        if not chunk:
            continue
        total += len(chunk)
        if total > max_bytes:
            raise PayloadTooLargeError(
                "技能包请求体超过 8MB 上限", detail={"max_body_bytes": max_bytes}
            )
        chunks.append(chunk)
    return b"".join(chunks)


async def _resolve_import_target_org(
    db: AsyncSession, current_user: User, target_organization_id: int | None
) -> int:
    current_org = await require_organization(current_user, db)
    target = target_organization_id or current_org
    if target != current_org:
        # 跨组织导入：目标必须显式给出（调用方传入），且需要目标组织管理员。
        await require_org_admin(db, current_user, target)
    if await db.get(Organization, target) is None:
        from app.exceptions import NotFoundError

        raise NotFoundError("目标组织不存在")
    return target


@router.post("/import", response_model=dict, dependencies=_WRITE_DEPS)
async def import_org_skill_bundle(
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_jwt_user),
):
    """导入技能包 → 只落 pending 版本（绝不自动启用；跨组织需显式目标+管理员）。

    请求体按**原始字节**先判长（≤8MB）再解析 JSON：避免超大/恶意 JSON 在
    Pydantic 解析阶段吃满内存；损坏 zip 由 ``parse_bundle_archive`` 收敛为 400。
    """
    max_bytes = skill_bundle_service.MAX_IMPORT_REQUEST_BYTES
    raw = await _read_body_with_limit(request, max_bytes)
    try:
        body = SkillBundleImportRequest.model_validate_json(raw)
    except PydanticValidationError as exc:
        raise ValidationError(
            "技能包请求不合法（需要 bundle 或 archive_base64 二选一）",
            error_code="SKILL_BUNDLE_INVALID",
        ) from exc
    try:
        target_org = await _resolve_import_target_org(db, current_user, body.target_organization_id)
        if body.archive_base64 is not None:
            try:
                archive = base64.b64decode(body.archive_base64, validate=True)
            except (binascii.Error, ValueError) as e:
                raise ValidationError(
                    "zip 包不是合法 base64", error_code="SKILL_BUNDLE_INVALID"
                ) from e
            if len(archive) > skill_bundle_service.MAX_BUNDLE_BYTES:
                raise ValidationError("技能包超过 5MB 上限", error_code="SKILL_BUNDLE_INVALID")
            bundle = skill_bundle_service.parse_bundle_archive(archive)
        else:
            bundle = body.bundle
        skill, version, created_new = await skill_bundle_service.import_bundle(
            db,
            organization_id=target_org,
            user_id=current_user.id,
            bundle=bundle,
        )
        await audit_service.log_activity(
            user_id=current_user.id,
            action="import_org_skill_bundle",
            target_type="org_skill",
            target_id=skill.id,
            detail=_audit_detail(
                target_org,
                current_user.id,
                target_organization_id=target_org,
                skill_id=skill.id,
                version_no=version.version_no,
                created_new=created_new,
                payload_sha256=version.payload_sha256,
                script=version.script_entry is not None,
                review_status=version.review_status,
            ),
            request=request,
            db=db,
        )
        return {
            "success": True,
            "data": {
                "skill": skill_service.skill_to_dict(skill),
                "version": skill_service.version_to_dict(version),
                "created_new": created_new,
                "review_status": version.review_status,
                "enabled": False,
            },
        }
    except AppError:
        raise
    except Exception as e:
        await db.rollback()
        logger.error("Import org skill bundle failed: %s", type(e).__name__)
        raise AppError("导入技能包失败") from e


# ── 脚本试运行（批次六十 D）─────────────────────────────────────────────────


@router.post(
    "/{skill_id}/versions/{version_no}/script/run",
    response_model=dict,
    dependencies=_WRITE_DEPS,
)
async def run_org_skill_script(
    skill_id: str,
    version_no: int,
    body: SkillScriptRunRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_jwt_user),
):
    """在 Docker 沙箱试运行已批准版本脚本（管理员 + JWT；失败关闭）。"""
    org_id = await require_organization(current_user, db)
    await _admin_gate(db, current_user, org_id)
    try:
        result = await skill_script_service.execute_skill_script(
            db,
            organization_id=org_id,
            skill_id=skill_id,
            version_no=version_no,
            timeout_seconds=body.timeout_seconds,
        )
    except AppError as exc:
        await audit_service.log_activity(
            user_id=current_user.id,
            action="script_execute",
            target_type="org_skill_version",
            target_id=f"{skill_id}:{version_no}",
            detail=_audit_detail(
                org_id,
                current_user.id,
                skill_id=skill_id,
                version_no=version_no,
                outcome="error",
                error_code=exc.error_code,
            ),
            request=request,
            db=db,
        )
        raise
    except Exception as e:
        await db.rollback()
        logger.error("Run org skill script failed: %s", type(e).__name__)
        raise AppError("脚本执行失败") from e
    await audit_service.log_activity(
        user_id=current_user.id,
        action="script_execute",
        target_type="org_skill_version",
        target_id=f"{skill_id}:{version_no}",
        detail=_audit_detail(
            org_id,
            current_user.id,
            skill_id=skill_id,
            version_no=version_no,
            outcome="ok",
            script_entry=result.get("script_entry"),
            script_sha256=result.get("script_sha256"),
            duration_ms=result.get("duration_ms"),
            exit_code=result.get("exit_code"),
            truncated=result.get("truncated"),
        ),
        request=request,
        db=db,
    )
    return {"success": True, "data": result}

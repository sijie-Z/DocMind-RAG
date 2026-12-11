"""个人技能草稿 API（批次六十 B）：仅 JWT 作者本人；提交进入组织评审。

权限口径：

- 全部端点要求 JWT（``require_jwt_user``）——个人草稿是人的工作区，API Key
  一律 403；
- 所有查询都带 ``organization_id + user_id``；跨用户/跨组织一律 404；
- 提交只写组织 **pending** 版本，绝不启用；仍需他人审核；
- 审计只记草稿/技能/版本等元数据，绝不记录 payload/脚本正文。
"""

from __future__ import annotations

import json
import logging
from typing import Any

from fastapi import APIRouter, Depends, Query, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.security import require_jwt_user, require_organization
from app.exceptions import AppError
from app.models.user import User
from app.schemas.user_skill_draft import SkillDraftCreate, SkillDraftUpdate
from app.services import org_skill_service as skill_service
from app.services import user_skill_draft_service as draft_service
from app.services.audit_service import audit_service

router = APIRouter()
logger = logging.getLogger(__name__)


def _audit_detail(organization_id: int, user_id: int, **extra: Any) -> str:
    return json.dumps(
        {"organization_id": organization_id, "user_id": user_id, **extra},
        ensure_ascii=False,
        sort_keys=True,
    )


@router.get("", response_model=dict)
@router.get("/", response_model=dict, include_in_schema=False)
async def list_skill_drafts(
    status: str | None = Query(None, description="draft/submitted"),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_jwt_user),
):
    """列出当前用户自己的草稿。"""
    try:
        org_id = await require_organization(current_user, db)
        drafts = await draft_service.list_drafts(
            db, organization_id=org_id, user_id=current_user.id, status=status
        )
        return {
            "success": True,
            "data": {
                "items": [draft_service.draft_to_dict(draft) for draft in drafts],
                "total": len(drafts),
            },
        }
    except AppError:
        raise
    except Exception as e:
        logger.error("List skill drafts failed: %s", type(e).__name__)
        raise AppError("获取草稿列表失败") from e


@router.post("", response_model=dict)
@router.post("/", response_model=dict, include_in_schema=False)
async def create_skill_draft(
    body: SkillDraftCreate,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_jwt_user),
):
    """创建草稿（直接 payload 或从组织技能版本克隆）。"""
    try:
        org_id = await require_organization(current_user, db)
        if body.source_skill_id is not None:
            draft = await draft_service.create_draft_from_version(
                db,
                organization_id=org_id,
                user_id=current_user.id,
                source_skill_id=body.source_skill_id,
                source_version_no=body.source_version_no or 0,
                name=body.name,
                description=body.description,
            )
        else:
            draft = await draft_service.create_draft(
                db,
                organization_id=org_id,
                user_id=current_user.id,
                name=body.name or "",
                description=body.description,
                payload=body.payload,
                script=body.script,
            )
        await audit_service.log_activity(
            user_id=current_user.id,
            action="create_user_skill_draft",
            target_type="user_skill_draft",
            target_id=draft.id,
            detail=_audit_detail(
                org_id,
                current_user.id,
                draft_id=draft.id,
                status=draft.status,
                source_skill_id=draft.source_skill_id,
                script=draft.script_entry is not None,
            ),
            request=request,
            db=db,
        )
        return {
            "success": True,
            "data": draft_service.draft_to_dict(draft, include_script_source=True),
        }
    except AppError:
        raise
    except Exception as e:
        await db.rollback()
        logger.error("Create skill draft failed: %s", type(e).__name__)
        raise AppError("创建草稿失败") from e


@router.get("/{draft_id}", response_model=dict)
async def get_skill_draft(
    draft_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_jwt_user),
):
    """草稿详情（仅本人；跨用户/跨组织 404）。"""
    try:
        org_id = await require_organization(current_user, db)
        data = await draft_service.get_draft(
            db, organization_id=org_id, user_id=current_user.id, draft_id=draft_id
        )
        return {"success": True, "data": data}
    except AppError:
        raise
    except Exception as e:
        logger.error("Get skill draft failed: %s", type(e).__name__)
        raise AppError("获取草稿失败") from e


@router.put("/{draft_id}", response_model=dict)
async def update_skill_draft(
    draft_id: str,
    body: SkillDraftUpdate,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_jwt_user),
):
    """编辑自己的草稿（仅 draft 状态；提交后只读）。"""
    try:
        org_id = await require_organization(current_user, db)
        provided = body.model_dump(exclude_unset=True)
        kwargs: dict[str, Any] = {}
        for key in ("name", "description", "payload", "script"):
            if key in provided:
                kwargs[key] = provided[key]
        draft = await draft_service.update_draft(
            db,
            organization_id=org_id,
            user_id=current_user.id,
            draft_id=draft_id,
            **kwargs,
        )
        await audit_service.log_activity(
            user_id=current_user.id,
            action="update_user_skill_draft",
            target_type="user_skill_draft",
            target_id=draft.id,
            detail=_audit_detail(
                org_id,
                current_user.id,
                draft_id=draft.id,
                fields=sorted(provided),
                status=draft.status,
            ),
            request=request,
            db=db,
        )
        return {
            "success": True,
            "data": draft_service.draft_to_dict(draft, include_script_source=True),
        }
    except AppError:
        raise
    except Exception as e:
        await db.rollback()
        logger.error("Update skill draft failed: %s", type(e).__name__)
        raise AppError("更新草稿失败") from e


@router.post("/{draft_id}/discard", response_model=dict)
async def discard_skill_draft(
    draft_id: str,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_jwt_user),
):
    """丢弃自己的草稿（终态留档不删除；释放每用户配额）。"""
    try:
        org_id = await require_organization(current_user, db)
        draft = await draft_service.discard_draft(
            db,
            organization_id=org_id,
            user_id=current_user.id,
            draft_id=draft_id,
        )
        await audit_service.log_activity(
            user_id=current_user.id,
            action="discard_user_skill_draft",
            target_type="user_skill_draft",
            target_id=draft.id,
            detail=_audit_detail(
                org_id,
                current_user.id,
                draft_id=draft.id,
                status=draft.status,
            ),
            request=request,
            db=db,
        )
        return {
            "success": True,
            "data": draft_service.draft_to_dict(draft),
        }
    except AppError:
        raise
    except Exception as e:
        await db.rollback()
        logger.error("Discard skill draft failed: %s", type(e).__name__)
        raise AppError("丢弃草稿失败") from e


@router.post("/{draft_id}/submit", response_model=dict)
async def submit_skill_draft(
    draft_id: str,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(require_jwt_user),
):
    """提交草稿 → 组织 pending 版本（绝不自动启用）。"""
    try:
        org_id = await require_organization(current_user, db)
        skill, version = await draft_service.submit_draft(
            db,
            organization_id=org_id,
            user_id=current_user.id,
            draft_id=draft_id,
        )
        await audit_service.log_activity(
            user_id=current_user.id,
            action="submit_user_skill_draft",
            target_type="user_skill_draft",
            target_id=draft_id,
            detail=_audit_detail(
                org_id,
                current_user.id,
                draft_id=draft_id,
                skill_id=skill.id,
                version_no=version.version_no,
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
                "review_status": version.review_status,
            },
        }
    except AppError:
        raise
    except Exception as e:
        await db.rollback()
        logger.error("Submit skill draft failed: %s", type(e).__name__)
        raise AppError("提交草稿失败") from e

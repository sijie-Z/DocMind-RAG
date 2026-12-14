"""通用评测平台 API（批次七十三）：数据集 / 标注队列 / 在线采样 / A-B 实验。

与既有评测面的分工（UI 文案保持一致）：

- ``/knowledge/eval/*``：检索评测（recall@k / MRR）；
- ``/eval/rubrics``：答案对加权 yes/no 评分表的满足度；
- ``/eval/answer-quality``：答案三维连续分；
- ``/evaluation/*``：可复用数据集 + 人工标注队列 + 在线采样 + 跨配置实验。
  实验只给描述统计，显式 ``significance.evaluated=false``，不做统计承诺。

权限：
- 读：API Key scope ``knowledge:read`` + RBAC ``SEARCH_KNOWLEDGE_BASE``；
- 写：API Key scope ``knowledge:write`` + RBAC ``SEARCH_KNOWLEDGE_BASE``；
- 组织管理员：组织作用域数据集写入/删除、标注队列建队、采样设定/采集/样本
  列表、在线看板与回归告警、查看全组织实验；普通成员可建个人数据集、认领/完成标注、读自己创建
  的数据集与实验。跨组织一律 404（服务层统一过滤）。

隐私：审计只记 org/user/id/条数/状态等元数据；用例正文、payload、标注标签/
备注、秘密扫描命中片段绝不进审计或日志。
"""

from __future__ import annotations

import json
import logging
from typing import Any, Literal

from fastapi import APIRouter, Depends, Query, Request, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.security import (
    get_current_user,
    is_org_admin,
    permission_required,
    require_organization,
    require_scope,
)
from app.exceptions import AppError, AuthorizationError, ServiceUnavailableError
from app.models.rbac import PermissionType
from app.models.user import User
from app.schemas.eval_platform import (
    AnnotationClaimRequest,
    AnnotationCompleteRequest,
    AnnotationSkipRequest,
    CaseCreate,
    CaseUpdate,
    DatasetCreate,
    DatasetFromSourceRequest,
    DatasetImportRequest,
    DatasetUpdate,
    ExperimentCreate,
    PromoteSamplesRequest,
    RegressionAlertCheckRequest,
    SampleCaptureRequest,
    SampleJudgeRequest,
    SamplingSettingsUpdate,
)
from app.services import eval_online_loop_service as online_service
from app.services import eval_platform_service as eval_service
from app.services.audit_service import audit_service

router = APIRouter()
logger = logging.getLogger(__name__)

_READ_DEPS = [
    Depends(require_scope("knowledge:read")),
    Depends(permission_required([PermissionType.SEARCH_KNOWLEDGE_BASE])),
]
_WRITE_DEPS = [
    Depends(require_scope("knowledge:write")),
    Depends(permission_required([PermissionType.SEARCH_KNOWLEDGE_BASE])),
]


def _audit_detail(organization_id: int, user_id: int, **extra: Any) -> str:
    """审计 detail：只记元数据；正文/标签/备注/payload 绝不出现。"""
    return json.dumps(
        {"organization_id": organization_id, "user_id": user_id, **extra},
        ensure_ascii=False,
        sort_keys=True,
    )


async def _context(
    current_user: User, db: AsyncSession, *, admin_required: bool = False
) -> tuple[int, bool]:
    org_id = await require_organization(current_user, db)
    admin = await is_org_admin(db, current_user, org_id)
    if admin_required and not admin:
        raise AuthorizationError("该评测操作需要组织管理员权限")
    return org_id, admin


# ── 数据集 ────────────────────────────────────────────────────────────────


@router.get("/datasets", response_model=dict, dependencies=_READ_DEPS)
async def list_datasets(
    scope: Literal["org", "personal"] | None = Query(None),
    q: str | None = Query(None, max_length=100),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    try:
        org_id, admin = await _context(current_user, db)
        data = await eval_service.list_datasets(
            db,
            organization_id=org_id,
            user_id=current_user.id,
            is_admin=admin,
            scope=scope,
            q=q,
            page=page,
            page_size=page_size,
        )
        return {"success": True, "data": data}
    except AppError:
        raise
    except Exception as exc:  # noqa: BLE001
        logger.error("List eval datasets failed: %s", type(exc).__name__)
        raise AppError("获取数据集列表失败") from exc


@router.post("/datasets", response_model=dict, dependencies=_WRITE_DEPS)
async def create_dataset(
    payload: DatasetCreate,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    try:
        org_id, admin = await _context(current_user, db)
        data = await eval_service.create_dataset(
            db,
            organization_id=org_id,
            user_id=current_user.id,
            is_admin=admin,
            name=payload.name,
            description=payload.description,
            scope=payload.scope,
        )
        await audit_service.log_activity(
            user_id=current_user.id,
            action="eval_dataset_create",
            target_type="eval_dataset",
            target_id=str(data["id"]),
            detail=_audit_detail(org_id, current_user.id, scope=data["scope"]),
            request=request,
            db=db,
        )
        return {"success": True, "data": data}
    except AppError:
        raise
    except Exception as exc:  # noqa: BLE001
        logger.error("Create eval dataset failed: %s", type(exc).__name__)
        raise AppError("创建数据集失败") from exc


@router.get("/datasets/{dataset_id}", response_model=dict, dependencies=_READ_DEPS)
async def get_dataset(
    dataset_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    try:
        org_id, admin = await _context(current_user, db)
        data = await eval_service.get_dataset_detail(
            db,
            organization_id=org_id,
            dataset_id=dataset_id,
            user_id=current_user.id,
            is_admin=admin,
        )
        return {"success": True, "data": data}
    except AppError:
        raise
    except Exception as exc:  # noqa: BLE001
        logger.error("Get eval dataset failed: %s", type(exc).__name__)
        raise AppError("获取数据集失败") from exc


@router.patch("/datasets/{dataset_id}", response_model=dict, dependencies=_WRITE_DEPS)
async def update_dataset(
    dataset_id: int,
    payload: DatasetUpdate,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    try:
        org_id, admin = await _context(current_user, db)
        changes = payload.model_dump(exclude_unset=True)
        data = await eval_service.update_dataset(
            db,
            organization_id=org_id,
            dataset_id=dataset_id,
            user_id=current_user.id,
            is_admin=admin,
            name=changes.get("name"),
            description=changes.get("description"),
        )
        await audit_service.log_activity(
            user_id=current_user.id,
            action="eval_dataset_update",
            target_type="eval_dataset",
            target_id=str(dataset_id),
            detail=_audit_detail(org_id, current_user.id),
            request=request,
            db=db,
        )
        return {"success": True, "data": data}
    except AppError:
        raise
    except Exception as exc:  # noqa: BLE001
        logger.error("Update eval dataset failed: %s", type(exc).__name__)
        raise AppError("更新数据集失败") from exc


@router.delete("/datasets/{dataset_id}", response_model=dict, dependencies=_WRITE_DEPS)
async def delete_dataset(
    dataset_id: int,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    try:
        org_id, admin = await _context(current_user, db)
        data = await eval_service.delete_dataset(
            db,
            organization_id=org_id,
            dataset_id=dataset_id,
            user_id=current_user.id,
            is_admin=admin,
        )
        await audit_service.log_activity(
            user_id=current_user.id,
            action="eval_dataset_delete",
            target_type="eval_dataset",
            target_id=str(dataset_id),
            detail=_audit_detail(org_id, current_user.id, deleted_cases=data["deleted_cases"]),
            request=request,
            db=db,
        )
        return {"success": True, "data": data}
    except AppError:
        raise
    except Exception as exc:  # noqa: BLE001
        logger.error("Delete eval dataset failed: %s", type(exc).__name__)
        raise AppError("删除数据集失败") from exc


# ── 数据集用例 ────────────────────────────────────────────────────────────


@router.get("/datasets/{dataset_id}/cases", response_model=dict, dependencies=_READ_DEPS)
async def list_cases(
    dataset_id: int,
    source: Literal["golden", "custom", "online", "badcase"] | None = Query(None),
    q: str | None = Query(None, max_length=100),
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=200),
    after_id: int | None = Query(None, ge=1, description="keyset：只取 id > after_id 的下一页"),
    view: Literal["full", "lean"] = Query("full", description="lean=省略 context/expected 正文"),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    try:
        org_id, admin = await _context(current_user, db)
        data = await eval_service.list_cases(
            db,
            organization_id=org_id,
            dataset_id=dataset_id,
            user_id=current_user.id,
            is_admin=admin,
            source=source,
            q=q,
            page=page,
            page_size=page_size,
            after_id=after_id,
            view=view,
        )
        return {"success": True, "data": data}
    except AppError:
        raise
    except Exception as exc:  # noqa: BLE001
        logger.error("List eval cases failed: %s", type(exc).__name__)
        raise AppError("获取用例列表失败") from exc


@router.post("/datasets/{dataset_id}/cases", response_model=dict, dependencies=_WRITE_DEPS)
async def create_case(
    dataset_id: int,
    payload: CaseCreate,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    try:
        org_id, admin = await _context(current_user, db)
        data = await eval_service.create_case(
            db,
            organization_id=org_id,
            dataset_id=dataset_id,
            user_id=current_user.id,
            is_admin=admin,
            case_key=payload.case_key,
            input_text=payload.input,
            expected_output=payload.expected_output,
            context=payload.context,
            metadata=payload.metadata,
            tags=payload.tags,
            source=payload.source,
        )
        await audit_service.log_activity(
            user_id=current_user.id,
            action="eval_case_create",
            target_type="eval_dataset_case",
            target_id=str(data["id"]),
            detail=_audit_detail(
                org_id, current_user.id, dataset_id=dataset_id, source=data["source"]
            ),
            request=request,
            db=db,
        )
        return {"success": True, "data": data}
    except AppError:
        raise
    except Exception as exc:  # noqa: BLE001
        logger.error("Create eval case failed: %s", type(exc).__name__)
        raise AppError("创建用例失败") from exc


@router.patch(
    "/datasets/{dataset_id}/cases/{case_id}",
    response_model=dict,
    dependencies=_WRITE_DEPS,
)
async def update_case(
    dataset_id: int,
    case_id: int,
    payload: CaseUpdate,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    try:
        org_id, admin = await _context(current_user, db)
        changes = payload.model_dump(exclude_unset=True)
        data = await eval_service.update_case(
            db,
            organization_id=org_id,
            dataset_id=dataset_id,
            case_id=case_id,
            user_id=current_user.id,
            is_admin=admin,
            **changes,
        )
        await audit_service.log_activity(
            user_id=current_user.id,
            action="eval_case_update",
            target_type="eval_dataset_case",
            target_id=str(case_id),
            detail=_audit_detail(org_id, current_user.id, dataset_id=dataset_id),
            request=request,
            db=db,
        )
        return {"success": True, "data": data}
    except AppError:
        raise
    except Exception as exc:  # noqa: BLE001
        logger.error("Update eval case failed: %s", type(exc).__name__)
        raise AppError("更新用例失败") from exc


@router.delete(
    "/datasets/{dataset_id}/cases/{case_id}",
    response_model=dict,
    dependencies=_WRITE_DEPS,
)
async def delete_case(
    dataset_id: int,
    case_id: int,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    try:
        org_id, admin = await _context(current_user, db)
        data = await eval_service.delete_case(
            db,
            organization_id=org_id,
            dataset_id=dataset_id,
            case_id=case_id,
            user_id=current_user.id,
            is_admin=admin,
        )
        await audit_service.log_activity(
            user_id=current_user.id,
            action="eval_case_delete",
            target_type="eval_dataset_case",
            target_id=str(case_id),
            detail=_audit_detail(org_id, current_user.id, dataset_id=dataset_id),
            request=request,
            db=db,
        )
        return {"success": True, "data": data}
    except AppError:
        raise
    except Exception as exc:  # noqa: BLE001
        logger.error("Delete eval case failed: %s", type(exc).__name__)
        raise AppError("删除用例失败") from exc


@router.post("/datasets/{dataset_id}/import", response_model=dict, dependencies=_WRITE_DEPS)
async def import_cases(
    dataset_id: int,
    payload: DatasetImportRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    try:
        org_id, admin = await _context(current_user, db)
        data = await eval_service.import_cases(
            db,
            organization_id=org_id,
            dataset_id=dataset_id,
            user_id=current_user.id,
            is_admin=admin,
            fmt=payload.format,
            content=payload.content,
            source=payload.source,
        )
        await audit_service.log_activity(
            user_id=current_user.id,
            action="eval_dataset_import",
            target_type="eval_dataset",
            target_id=str(dataset_id),
            detail=_audit_detail(
                org_id,
                current_user.id,
                imported=data["imported"],
                skipped=data["skipped"],
                failed=data["failed"],
                format=payload.format,
            ),
            request=request,
            db=db,
        )
        return {"success": True, "data": data}
    except AppError:
        raise
    except Exception as exc:  # noqa: BLE001
        logger.error("Import eval cases failed: %s", type(exc).__name__)
        raise AppError("导入用例失败") from exc


@router.get("/datasets/{dataset_id}/export", dependencies=_READ_DEPS, response_class=Response)
async def export_dataset(
    dataset_id: int,
    format: Literal["json", "csv"] = Query("json"),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    try:
        org_id, admin = await _context(current_user, db)
        filename, content = await eval_service.export_dataset(
            db,
            organization_id=org_id,
            dataset_id=dataset_id,
            user_id=current_user.id,
            is_admin=admin,
            fmt=format,
        )
        if format == "csv":
            # UTF-8 BOM：与既有导出（prompt playground）一致，Excel 直接可读。
            return Response(
                content="﻿" + content,
                media_type="text/csv; charset=utf-8",
                headers={"Content-Disposition": f'attachment; filename="{filename}"'},
            )
        return Response(
            content=content,
            media_type="application/json; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )
    except AppError:
        raise
    except Exception as exc:  # noqa: BLE001
        logger.error("Export eval dataset failed: %s", type(exc).__name__)
        raise AppError("导出数据集失败") from exc


@router.post(
    "/datasets/{dataset_id}/import-source",
    response_model=dict,
    dependencies=_WRITE_DEPS,
)
async def import_source_cases(
    dataset_id: int,
    payload: DatasetFromSourceRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    try:
        org_id, admin = await _context(current_user, db)
        data = await eval_service.add_cases_from_source(
            db,
            organization_id=org_id,
            dataset_id=dataset_id,
            user_id=current_user.id,
            is_admin=admin,
            source=payload.source,
            source_ids=payload.source_ids,
            limit=payload.limit,
        )
        await audit_service.log_activity(
            user_id=current_user.id,
            action="eval_dataset_import_source",
            target_type="eval_dataset",
            target_id=str(dataset_id),
            detail=_audit_detail(
                org_id,
                current_user.id,
                source=payload.source,
                imported=data["imported"],
                skipped=data["skipped"],
            ),
            request=request,
            db=db,
        )
        return {"success": True, "data": data}
    except AppError:
        raise
    except Exception as exc:  # noqa: BLE001
        logger.error("Import source eval cases failed: %s", type(exc).__name__)
        raise AppError("从来源导入用例失败") from exc


@router.post("/datasets/{dataset_id}/queue", response_model=dict, dependencies=_WRITE_DEPS)
async def enqueue_dataset(
    dataset_id: int,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    try:
        org_id, admin = await _context(current_user, db)
        data = await eval_service.enqueue_dataset_cases(
            db,
            organization_id=org_id,
            dataset_id=dataset_id,
            user_id=current_user.id,
            is_admin=admin,
        )
        await audit_service.log_activity(
            user_id=current_user.id,
            action="eval_annotation_enqueue",
            target_type="eval_dataset",
            target_id=str(dataset_id),
            detail=_audit_detail(org_id, current_user.id, created=data["created"]),
            request=request,
            db=db,
        )
        return {"success": True, "data": data}
    except AppError:
        raise
    except Exception as exc:  # noqa: BLE001
        logger.error("Enqueue eval dataset failed: %s", type(exc).__name__)
        raise AppError("加入标注队列失败") from exc


# ── 标注队列 ──────────────────────────────────────────────────────────────


@router.get("/annotations", response_model=dict, dependencies=_READ_DEPS)
async def list_annotations(
    dataset_id: int | None = Query(None, ge=1),
    status: Literal["pending", "done", "skip"] | None = Query(None),
    mine: bool = Query(False),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    after_id: int | None = Query(None, ge=1, description="keyset：只取 id > after_id 的下一页"),
    view: Literal["full", "lean"] = Query("full", description="lean=用例只返回摘要"),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    try:
        org_id, admin = await _context(current_user, db)
        data = await eval_service.list_annotations(
            db,
            organization_id=org_id,
            user_id=current_user.id,
            is_admin=admin,
            dataset_id=dataset_id,
            status=status,
            mine=mine,
            page=page,
            page_size=page_size,
            after_id=after_id,
            view=view,
        )
        return {"success": True, "data": data}
    except AppError:
        raise
    except Exception as exc:  # noqa: BLE001
        logger.error("List eval annotations failed: %s", type(exc).__name__)
        raise AppError("获取标注队列失败") from exc


@router.get("/annotations/stats", response_model=dict, dependencies=_READ_DEPS)
async def annotation_stats(
    dataset_id: int | None = Query(None, ge=1),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    try:
        org_id, admin = await _context(current_user, db)
        data = await eval_service.annotation_stats(
            db,
            organization_id=org_id,
            user_id=current_user.id,
            is_admin=admin,
            dataset_id=dataset_id,
        )
        return {"success": True, "data": data}
    except AppError:
        raise
    except Exception as exc:  # noqa: BLE001
        logger.error("Eval annotation stats failed: %s", type(exc).__name__)
        raise AppError("获取标注统计失败") from exc


@router.post("/annotations/claim", response_model=dict, dependencies=_WRITE_DEPS)
async def claim_annotations(
    payload: AnnotationClaimRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    try:
        org_id, admin = await _context(current_user, db)
        items = await eval_service.claim_annotations(
            db,
            organization_id=org_id,
            user_id=current_user.id,
            dataset_id=payload.dataset_id,
            limit=payload.limit,
            is_admin=admin,
        )
        await audit_service.log_activity(
            user_id=current_user.id,
            action="eval_annotation_claim",
            target_type="eval_annotation",
            detail=_audit_detail(
                org_id, current_user.id, claimed=len(items), dataset_id=payload.dataset_id
            ),
            request=request,
            db=db,
        )
        return {"success": True, "data": {"items": items, "claimed": len(items)}}
    except AppError:
        raise
    except Exception as exc:  # noqa: BLE001
        logger.error("Claim eval annotations failed: %s", type(exc).__name__)
        raise AppError("认领标注失败") from exc


@router.post(
    "/annotations/{annotation_id}/complete",
    response_model=dict,
    dependencies=_WRITE_DEPS,
)
async def complete_annotation(
    annotation_id: int,
    payload: AnnotationCompleteRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    try:
        org_id, admin = await _context(current_user, db)
        data = await eval_service.complete_annotation(
            db,
            organization_id=org_id,
            annotation_id=annotation_id,
            user_id=current_user.id,
            is_admin=admin,
            label=payload.label,
            score=payload.score,
            notes=payload.notes,
        )
        await audit_service.log_activity(
            user_id=current_user.id,
            action="eval_annotation_complete",
            target_type="eval_annotation",
            target_id=str(annotation_id),
            detail=_audit_detail(
                org_id,
                current_user.id,
                dataset_id=data["dataset_id"],
                status=data["status"],
            ),
            request=request,
            db=db,
        )
        return {"success": True, "data": data}
    except AppError:
        raise
    except Exception as exc:  # noqa: BLE001
        logger.error("Complete eval annotation failed: %s", type(exc).__name__)
        raise AppError("完成标注失败") from exc


@router.post("/annotations/{annotation_id}/skip", response_model=dict, dependencies=_WRITE_DEPS)
async def skip_annotation(
    annotation_id: int,
    payload: AnnotationSkipRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    try:
        org_id, admin = await _context(current_user, db)
        data = await eval_service.skip_annotation(
            db,
            organization_id=org_id,
            annotation_id=annotation_id,
            user_id=current_user.id,
            is_admin=admin,
            notes=payload.notes,
        )
        await audit_service.log_activity(
            user_id=current_user.id,
            action="eval_annotation_skip",
            target_type="eval_annotation",
            target_id=str(annotation_id),
            detail=_audit_detail(
                org_id,
                current_user.id,
                dataset_id=data["dataset_id"],
                status=data["status"],
            ),
            request=request,
            db=db,
        )
        return {"success": True, "data": data}
    except AppError:
        raise
    except Exception as exc:  # noqa: BLE001
        logger.error("Skip eval annotation failed: %s", type(exc).__name__)
        raise AppError("跳过标注失败") from exc


# ── 在线采样 ──────────────────────────────────────────────────────────────


@router.get("/sampling/settings", response_model=dict, dependencies=_READ_DEPS)
async def get_sampling_settings(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    try:
        org_id, _admin = await _context(current_user, db, admin_required=True)
        data = await eval_service.get_sampling_settings(db, organization_id=org_id)
        return {"success": True, "data": data}
    except AppError:
        raise
    except Exception as exc:  # noqa: BLE001
        logger.error("Get eval sampling settings failed: %s", type(exc).__name__)
        raise AppError("获取采样设置失败") from exc


@router.put("/sampling/settings", response_model=dict, dependencies=_WRITE_DEPS)
async def update_sampling_settings(
    payload: SamplingSettingsUpdate,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    try:
        org_id, _admin = await _context(current_user, db, admin_required=True)
        changes = payload.model_dump(exclude_unset=True)
        data = await eval_service.update_sampling_settings(
            db,
            organization_id=org_id,
            user_id=current_user.id,
            changes=changes,
        )
        await audit_service.log_activity(
            user_id=current_user.id,
            action="eval_sampling_update",
            target_type="eval_sampling_settings",
            target_id=str(org_id),
            detail=_audit_detail(
                org_id,
                current_user.id,
                enabled=data["enabled"],
                sample_rate=data["sample_rate"],
            ),
            request=request,
            db=db,
        )
        return {"success": True, "data": data}
    except AppError:
        raise
    except Exception as exc:  # noqa: BLE001
        logger.error("Update eval sampling settings failed: %s", type(exc).__name__)
        raise AppError("更新采样设置失败") from exc


@router.post("/sampling/capture", response_model=dict, dependencies=_WRITE_DEPS)
async def capture_sample(
    payload: SampleCaptureRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    try:
        org_id, _admin = await _context(current_user, db, admin_required=True)
        result = await eval_service.capture_sample(
            db,
            organization_id=org_id,
            source=payload.source,
            source_ref=payload.source_ref,
            payload=payload.payload,
            force=payload.force,
        )
        await audit_service.log_activity(
            user_id=current_user.id,
            action="eval_sampling_capture",
            target_type="eval_online_sample",
            target_id=str(result["sample"]["id"]) if result.get("sample") else None,
            detail=_audit_detail(
                org_id,
                current_user.id,
                source=payload.source,
                status=result["status"],
                reason=result.get("reason"),
            ),
            request=request,
            db=db,
        )
        return {"success": True, "data": result}
    except AppError:
        raise
    except Exception as exc:  # noqa: BLE001
        logger.error("Capture eval sample failed: %s", type(exc).__name__)
        raise AppError("在线采样失败") from exc


@router.get("/sampling/samples", response_model=dict, dependencies=_READ_DEPS)
async def list_samples(
    status: Literal["pending", "labeled", "discarded"] | None = Query(None),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    cursor: str | None = Query(None, max_length=256, description="keyset 游标（next_cursor）"),
    view: Literal["full", "lean"] = Query("full", description="lean=省略完整 payload"),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    try:
        org_id, _admin = await _context(current_user, db, admin_required=True)
        data = await eval_service.list_samples(
            db,
            organization_id=org_id,
            status=status,
            page=page,
            page_size=page_size,
            cursor=cursor,
            view=view,
        )
        return {"success": True, "data": data}
    except AppError:
        raise
    except Exception as exc:  # noqa: BLE001
        logger.error("List eval samples failed: %s", type(exc).__name__)
        raise AppError("获取在线样本失败") from exc


@router.post("/sampling/promote", response_model=dict, dependencies=_WRITE_DEPS)
async def promote_samples(
    payload: PromoteSamplesRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    try:
        org_id, admin = await _context(current_user, db)
        data = await eval_service.promote_samples(
            db,
            organization_id=org_id,
            dataset_id=payload.dataset_id,
            sample_ids=payload.sample_ids,
            user_id=current_user.id,
            is_admin=admin,
        )
        await audit_service.log_activity(
            user_id=current_user.id,
            action="eval_sampling_promote",
            target_type="eval_dataset",
            target_id=str(payload.dataset_id),
            detail=_audit_detail(
                org_id,
                current_user.id,
                promoted=data["promoted"],
                skipped=data["skipped"],
            ),
            request=request,
            db=db,
        )
        return {"success": True, "data": data}
    except AppError:
        raise
    except Exception as exc:  # noqa: BLE001
        logger.error("Promote eval samples failed: %s", type(exc).__name__)
        raise AppError("推进在线样本失败") from exc


@router.post(
    "/sampling/samples/{sample_id}/judge",
    response_model=dict,
    dependencies=_WRITE_DEPS,
)
async def judge_sample(
    sample_id: int,
    request: Request,
    payload: SampleJudgeRequest | None = None,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """显式触发单条在线样本的自动评委（失败不写分数；不覆盖人工评分）。"""
    try:
        org_id, _admin = await _context(current_user, db, admin_required=True)
        data = await online_service.judge_sample(
            db,
            organization_id=org_id,
            sample_id=sample_id,
            user_id=current_user.id,
            request=request,
            force=bool(payload.force) if payload is not None else False,
        )
        sample = data.get("sample") or {}
        await audit_service.log_activity(
            user_id=current_user.id,
            action="eval_sampling_judge",
            target_type="eval_online_sample",
            target_id=str(sample_id),
            detail=_audit_detail(
                org_id,
                current_user.id,
                status=data.get("status"),
                judge_status=sample.get("judge_status"),
                judge_model=sample.get("judge_model"),
                judge_error=sample.get("judge_error"),
                judged_score=sample.get("judged_score"),
            ),
            request=request,
            db=db,
        )
        return {"success": True, "data": data}
    except AppError:
        raise
    except Exception as exc:  # noqa: BLE001
        logger.error("Judge eval sample failed: %s", type(exc).__name__)
        raise AppError("在线样本自动评分失败") from exc


@router.get("/sampling/dashboard", response_model=dict, dependencies=_READ_DEPS)
async def sampling_dashboard(
    window_days: int = Query(7, ge=1, le=90),
    source: Literal["run", "chat", "agent", "workflow", "public_kb"] | None = Query(None),
    dataset_id: int | None = Query(None, ge=1),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """在线评测看板：采样量 / 完成率 / 自动与人工分数分布 / 成本（按窗口与过滤）。"""
    try:
        org_id, _admin = await _context(current_user, db, admin_required=True)
        data = await online_service.online_dashboard(
            db,
            organization_id=org_id,
            window_days=window_days,
            source=source,
            dataset_id=dataset_id,
        )
        return {"success": True, "data": data}
    except AppError:
        raise
    except Exception as exc:  # noqa: BLE001
        logger.error("Eval sampling dashboard failed: %s", type(exc).__name__)
        raise AppError("获取在线评测看板失败") from exc


@router.post("/sampling/regression/check", response_model=dict, dependencies=_WRITE_DEPS)
async def check_regression_alert(
    request: Request,
    payload: RegressionAlertCheckRequest | None = None,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """立即检查一次回归告警（默认关闭；按组织采样设定里的窗口/阈值）。"""
    try:
        org_id, _admin = await _context(current_user, db, admin_required=True)
        data = await online_service.evaluate_regression_alert(
            db,
            organization_id=org_id,
            source=payload.source if payload is not None else None,
            dataset_id=payload.dataset_id if payload is not None else None,
        )
        await audit_service.log_activity(
            user_id=current_user.id,
            action="eval_regression_check",
            target_type="eval_regression_alert",
            target_id=str(data["alert_id"]) if data.get("alert_id") is not None else None,
            detail=_audit_detail(
                org_id,
                current_user.id,
                status=data.get("status"),
                metric=data.get("metric"),
                current=data.get("current"),
                baseline=data.get("baseline"),
                drop_ratio=data.get("drop_ratio"),
                threshold=data.get("threshold"),
                alert_created=bool(data.get("alert_created")),
            ),
            request=request,
            db=db,
        )
        return {"success": True, "data": data}
    except AppError:
        raise
    except Exception as exc:  # noqa: BLE001
        logger.error("Check eval regression alert failed: %s", type(exc).__name__)
        raise AppError("检查回归告警失败") from exc


@router.get("/sampling/regression/alerts", response_model=dict, dependencies=_READ_DEPS)
async def list_regression_alerts(
    limit: int = Query(20, ge=1, le=100),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    try:
        org_id, _admin = await _context(current_user, db, admin_required=True)
        data = await online_service.list_regression_alerts(db, organization_id=org_id, limit=limit)
        return {"success": True, "data": data}
    except AppError:
        raise
    except Exception as exc:  # noqa: BLE001
        logger.error("List eval regression alerts failed: %s", type(exc).__name__)
        raise AppError("获取回归告警列表失败") from exc


# ── 实验（A/B）────────────────────────────────────────────────────────────


@router.post("/experiments", response_model=dict, dependencies=_WRITE_DEPS)
async def create_experiment(
    payload: ExperimentCreate,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    try:
        org_id, admin = await _context(current_user, db)
        data = await eval_service.create_experiment(
            db,
            organization_id=org_id,
            user_id=current_user.id,
            is_admin=admin,
            name=payload.name,
            dataset_id=payload.dataset_id,
            config_a=payload.config_a.model_dump(),
            config_b=payload.config_b.model_dump(),
        )
        await audit_service.log_activity(
            user_id=current_user.id,
            action="eval_experiment_create",
            target_type="eval_experiment",
            target_id=str(data["id"]),
            detail=_audit_detail(org_id, current_user.id, dataset_id=payload.dataset_id),
            request=request,
            db=db,
        )
        return {"success": True, "data": data}
    except AppError:
        raise
    except Exception as exc:  # noqa: BLE001
        logger.error("Create eval experiment failed: %s", type(exc).__name__)
        raise AppError("创建实验失败") from exc


@router.get("/experiments", response_model=dict, dependencies=_READ_DEPS)
async def list_experiments(
    status: Literal["draft", "running", "completed", "failed"] | None = Query(None),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    try:
        org_id, admin = await _context(current_user, db)
        data = await eval_service.list_experiments(
            db,
            organization_id=org_id,
            user_id=current_user.id,
            is_admin=admin,
            status=status,
            page=page,
            page_size=page_size,
        )
        return {"success": True, "data": data}
    except AppError:
        raise
    except Exception as exc:  # noqa: BLE001
        logger.error("List eval experiments failed: %s", type(exc).__name__)
        raise AppError("获取实验列表失败") from exc


@router.get("/experiments/{experiment_id}", response_model=dict, dependencies=_READ_DEPS)
async def get_experiment(
    experiment_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    try:
        org_id, admin = await _context(current_user, db)
        data = await eval_service.get_experiment_detail(
            db,
            organization_id=org_id,
            experiment_id=experiment_id,
            user_id=current_user.id,
            is_admin=admin,
        )
        return {"success": True, "data": data}
    except AppError:
        raise
    except Exception as exc:  # noqa: BLE001
        logger.error("Get eval experiment failed: %s", type(exc).__name__)
        raise AppError("获取实验失败") from exc


@router.post("/experiments/{experiment_id}/run", response_model=dict, dependencies=_WRITE_DEPS)
async def run_experiment(
    experiment_id: int,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    try:
        org_id, admin = await _context(current_user, db)
        llm_completer = None
        experiment = await eval_service.get_experiment(
            db,
            organization_id=org_id,
            experiment_id=experiment_id,
            user_id=current_user.id,
            is_admin=admin,
        )
        configs = (experiment.config_a_json or {}, experiment.config_b_json or {})
        if any(config.get("mode") == "live" for config in configs):
            from app.core.llm_failfast import create_chat_completion
            from app.services.llm_settings_service import resolve_for_user

            resolution = await resolve_for_user(db, current_user)
            if resolution.client is None:
                raise ServiceUnavailableError(
                    "LLM 服务未配置，live 实验无法执行",
                    error_code="LLM_NOT_CONFIGURED",
                )

            async def _completer(messages, model):
                return await create_chat_completion(
                    resolution.client,
                    read_timeout=20,
                    allow_failover=resolution.source != "user",
                    model=model or resolution.model,
                    messages=messages,
                )

            llm_completer = _completer
        data = await eval_service.run_experiment(
            db,
            organization_id=org_id,
            experiment_id=experiment_id,
            user_id=current_user.id,
            is_admin=admin,
            llm_completer=llm_completer,
        )
        await audit_service.log_activity(
            user_id=current_user.id,
            action="eval_experiment_run",
            target_type="eval_experiment",
            target_id=str(experiment_id),
            detail=_audit_detail(
                org_id,
                current_user.id,
                dataset_id=data["dataset_id"],
                status=data["status"],
                error_code=data["error_code"],
            ),
            request=request,
            db=db,
        )
        return {"success": True, "data": data}
    except AppError:
        raise
    except Exception as exc:  # noqa: BLE001
        logger.error("Run eval experiment failed: %s", type(exc).__name__)
        raise AppError("运行实验失败") from exc


@router.get(
    "/experiments/{experiment_id}/comparison",
    response_model=dict,
    dependencies=_READ_DEPS,
)
async def compare_experiment(
    experiment_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    try:
        org_id, admin = await _context(current_user, db)
        data = await eval_service.compare_experiment(
            db,
            organization_id=org_id,
            experiment_id=experiment_id,
            user_id=current_user.id,
            is_admin=admin,
        )
        return {"success": True, "data": data}
    except AppError:
        raise
    except Exception as exc:  # noqa: BLE001
        logger.error("Compare eval experiment failed: %s", type(exc).__name__)
        raise AppError("获取实验对比失败") from exc

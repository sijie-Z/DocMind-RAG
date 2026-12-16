"""工作流触发器管理 API（批次七十二）。

RBAC：
- 读（列表/详情/运行历史）：组织成员只读（组织边界内可见；跨组织 404）；
- 写（创建/更新/删除/轮换/测试触发）：组织管理员或显式 organization:update，
  普通成员 403；
- API Key：读端点声明 ``workflow:read``，写端点声明 ``workflow:write``。

凭据纪律：secret/token 明文只出现在创建与轮换响应里；列表/详情/审计/运行
记录永不含明文或哈希。
"""

from __future__ import annotations

import json
import logging
from datetime import datetime
from typing import Any

from fastapi import APIRouter, Depends, Query, Request
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

# 复用工作流端点的可见性/管理权限口径（同组织边界、跨组织 404）。
from app.api.v1.endpoints.workflow import (  # noqa: E402
    _get_visible_workflow,
    _require_version_admin,
)
from app.core.database import get_db
from app.core.security import is_org_admin, is_platform_admin_unbound, require_scope
from app.core.time_utils import utcnow
from app.exceptions import NotFoundError, ValidationError
from app.models.user import User
from app.models.workflow import WorkflowVersion
from app.models.workflow_trigger import WorkflowTrigger, WorkflowTriggerRun
from app.schemas.workflow_trigger import (
    WorkflowTriggerCreate,
    WorkflowTriggerTestFire,
    WorkflowTriggerUpdate,
)
from app.services.audit_service import audit_service
from app.services.organization_settings_service import organization_settings_service
from app.services.workflow_run_service import session_factory_for
from app.services.workflow_trigger_service import (
    execute_trigger,
    issue_webhook_credentials,
    validate_schedule,
)
from app.services.workflow_version_service import (
    get_version_by_id,
    resolve_execution_version,
)

router = APIRouter()
logger = logging.getLogger(__name__)

_MAX_MAPPING_BYTES = 32 * 1024


async def _load_trigger(db: AsyncSession, workflow_id: int, trigger_id: int) -> WorkflowTrigger:
    trigger = await db.get(WorkflowTrigger, trigger_id)
    if trigger is None or trigger.workflow_id != workflow_id:
        raise NotFoundError(detail="触发器不存在")
    return trigger


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def _serialize_trigger(
    trigger: WorkflowTrigger, *, version_number: int | None = None
) -> dict[str, Any]:
    """对外序列化：绝不包含 token/secret 明文或哈希。"""
    return {
        "id": trigger.id,
        "workflow_id": trigger.workflow_id,
        "type": trigger.trigger_type,
        "trigger_type": trigger.trigger_type,
        "cron": trigger.cron,
        "timezone": trigger.timezone,
        "enabled": trigger.enabled,
        "workflow_version_id": trigger.workflow_version_id,
        "version_number": version_number,
        "input_mapping": trigger.input_mapping_json,
        "next_run_at": _iso(trigger.next_run_at),
        "last_run_at": _iso(trigger.last_run_at),
        "last_status": trigger.last_status,
        "webhook_token_hint": trigger.webhook_token_hint,
        "has_webhook_secret": bool(trigger.secret_encrypted),
        "created_by": trigger.created_by,
        "created_at": _iso(trigger.created_at),
        "updated_at": _iso(trigger.updated_at),
    }


def _serialize_run(run: WorkflowTriggerRun) -> dict[str, Any]:
    return {
        "id": run.id,
        "trigger_id": run.trigger_id,
        "execution_id": run.execution_id,
        "status": run.status,
        "scheduled_for": _iso(run.scheduled_for),
        "attempts": run.attempts,
        "is_test": run.is_test,
        "error": run.error,
        "started_at": _iso(run.started_at),
        "finished_at": _iso(run.finished_at),
        "created_at": _iso(run.created_at),
    }


def _validate_mapping_size(mapping: dict[str, str] | None) -> None:
    if mapping is None:
        return
    try:
        size = len(json.dumps(mapping, ensure_ascii=False).encode("utf-8"))
    except (TypeError, ValueError) as exc:
        raise ValidationError(detail="input_mapping 必须是可 JSON 化的对象") from exc
    if size > _MAX_MAPPING_BYTES:
        raise ValidationError(detail=f"input_mapping 不能超过 {_MAX_MAPPING_BYTES} 字节")


async def _validate_version(
    db: AsyncSession, trigger_or_workflow_id: int, version_id: int | None
) -> None:
    if version_id is None:
        return
    version = await get_version_by_id(db, trigger_or_workflow_id, version_id)
    if version is None:
        raise ValidationError(detail="workflow_version_id 不属于该工作流")


def _webhook_url(request: Request, token: str) -> str:
    base = str(request.base_url).rstrip("/")
    return f"{base}/api/v1/workflow-hooks/{token}"


# ── 列表 / 详情 ─────────────────────────────────────────────────────


@router.get("/{workflow_id}/triggers", response_model=dict[str, Any])
async def list_triggers(
    workflow_id: int,
    current_user: User = Depends(require_scope("workflow:read")),
    db: AsyncSession = Depends(get_db),
):
    workflow, _org_id = await _get_visible_workflow(db, workflow_id, current_user, management=True)
    rows = (
        await db.execute(
            select(WorkflowTrigger, WorkflowVersion.version_number)
            .outerjoin(WorkflowVersion, WorkflowVersion.id == WorkflowTrigger.workflow_version_id)
            .where(WorkflowTrigger.workflow_id == workflow.id)
            .order_by(WorkflowTrigger.created_at.desc(), WorkflowTrigger.id.desc())
        )
    ).all()
    return {
        "success": True,
        "data": {
            "items": [
                _serialize_trigger(trigger, version_number=version_number)
                for trigger, version_number in rows
            ]
        },
    }


@router.get("/{workflow_id}/triggers/{trigger_id}", response_model=dict[str, Any])
async def get_trigger(
    workflow_id: int,
    trigger_id: int,
    current_user: User = Depends(require_scope("workflow:read")),
    db: AsyncSession = Depends(get_db),
):
    workflow, _org_id = await _get_visible_workflow(db, workflow_id, current_user, management=True)
    trigger = await _load_trigger(db, workflow.id, trigger_id)
    version = (
        await get_version_by_id(db, workflow.id, trigger.workflow_version_id)
        if trigger.workflow_version_id is not None
        else None
    )
    return {
        "success": True,
        "data": _serialize_trigger(
            trigger, version_number=version.version_number if version else None
        ),
    }


# ── 创建 / 更新 / 删除 ──────────────────────────────────────────────


@router.post("/{workflow_id}/triggers", response_model=dict[str, Any])
async def create_trigger(
    workflow_id: int,
    payload: WorkflowTriggerCreate,
    request: Request,
    current_user: User = Depends(require_scope("workflow:write")),
    db: AsyncSession = Depends(get_db),
):
    workflow, org_id = await _get_visible_workflow(db, workflow_id, current_user, management=True)
    await _require_version_admin(db, current_user, workflow, org_id)
    if workflow.organization_id is None:
        raise ValidationError(detail="工作流缺少组织归属，无法创建触发器")

    _validate_mapping_size(payload.input_mapping)
    if payload.type == "schedule":
        if not payload.cron:
            raise ValidationError(detail="schedule 触发器必须提供 cron 表达式")
        next_run = validate_schedule(payload.cron, payload.timezone)
        if not payload.enabled:
            next_run = None
    else:
        if payload.cron:
            raise ValidationError(detail="webhook 触发器不能设置 cron")
        next_run = None
    # 版本固定策略（安全默认）：未显式指定版本时，把创建当刻的
    # published→current 快照钉死，避免工作流作者事后改草稿、触发器却以
    # 创建者身份执行未审阅内容；显式传 null 才表示「运行时解析 latest」。
    if "workflow_version_id" in payload.model_fields_set:
        pinned_version_id = payload.workflow_version_id
        await _validate_version(db, workflow.id, pinned_version_id)
    else:
        resolved = await resolve_execution_version(db, workflow)
        pinned_version_id = resolved.id if resolved is not None else None

    trigger = WorkflowTrigger(
        organization_id=workflow.organization_id,
        workflow_id=workflow.id,
        workflow_version_id=pinned_version_id,
        trigger_type=payload.type,
        cron=payload.cron if payload.type == "schedule" else None,
        timezone=payload.timezone if payload.type == "schedule" else "UTC",
        input_mapping_json=payload.input_mapping,
        enabled=payload.enabled,
        next_run_at=next_run,
        created_by=current_user.id,
    )
    credentials: dict[str, str] | None = None
    if payload.type == "webhook":
        credentials = issue_webhook_credentials()
        trigger.webhook_token_hash = credentials["token_hash"]
        trigger.webhook_token_hint = credentials["token_hint"]
        trigger.secret_hash = credentials["secret_hash"]
        trigger.secret_encrypted = credentials["secret_encrypted"]

    db.add(trigger)
    await db.commit()
    await db.refresh(trigger)

    await audit_service.log_activity(
        current_user.id,
        "workflow_trigger_create",
        target_type="workflow_trigger",
        target_id=str(trigger.id),
        detail=f"type={trigger.trigger_type} workflow={workflow.id}",
        request=request,
        db=db,
    )

    pinned_version = (
        await get_version_by_id(db, workflow.id, trigger.workflow_version_id)
        if trigger.workflow_version_id is not None
        else None
    )
    data = _serialize_trigger(
        trigger, version_number=pinned_version.version_number if pinned_version else None
    )
    if credentials is not None:
        # 一次性展示：此后任何接口都不再返回明文。同时给顶层别名，方便
        # 客户端/文档按扁平字段消费（列表/详情永不包含这些字段）。
        url = _webhook_url(request, credentials["token"])
        data["webhook"] = {
            "url": url,
            "token": credentials["token"],
            "secret": credentials["secret"],
        }
        data["webhook_url"] = url
        data["token"] = credentials["token"]
        data["secret"] = credentials["secret"]
    return {"success": True, "data": data}


@router.put("/{workflow_id}/triggers/{trigger_id}", response_model=dict[str, Any])
@router.patch("/{workflow_id}/triggers/{trigger_id}", response_model=dict[str, Any])
async def update_trigger(
    workflow_id: int,
    trigger_id: int,
    payload: WorkflowTriggerUpdate,
    request: Request,
    current_user: User = Depends(require_scope("workflow:write")),
    db: AsyncSession = Depends(get_db),
):
    workflow, org_id = await _get_visible_workflow(db, workflow_id, current_user, management=True)
    await _require_version_admin(db, current_user, workflow, org_id)
    trigger = await _load_trigger(db, workflow.id, trigger_id)
    fields = payload.model_fields_set

    if "input_mapping" in fields:
        _validate_mapping_size(payload.input_mapping)
        trigger.input_mapping_json = payload.input_mapping
    if "workflow_version_id" in fields:
        await _validate_version(db, workflow.id, payload.workflow_version_id)
        trigger.workflow_version_id = payload.workflow_version_id

    if trigger.is_schedule:
        if "cron" in fields:
            if not payload.cron:
                raise ValidationError(detail="schedule 触发器必须提供 cron 表达式")
            trigger.cron = payload.cron
        if "timezone" in fields:
            if not payload.timezone:
                raise ValidationError(detail="timezone 不能为空")
            trigger.timezone = payload.timezone
        if "cron" in fields or "timezone" in fields:
            # 无论启用与否都先校验规格（停用状态下保存非法 cron 也应 422）。
            validate_schedule(trigger.cron or "", trigger.timezone)
    elif ("cron" in fields and payload.cron is not None) or (
        "timezone" in fields and payload.timezone is not None
    ):
        raise ValidationError(detail="webhook 触发器不能设置 cron/timezone")

    if "enabled" in fields:
        trigger.enabled = bool(payload.enabled)
        if trigger.enabled and trigger.last_status == "auto_disabled":
            # 重新启用后不应继续展示「已自动停用」的陈旧状态。
            trigger.last_status = None
    if trigger.is_schedule:
        if trigger.enabled:
            trigger.next_run_at = validate_schedule(trigger.cron or "", trigger.timezone)
        else:
            trigger.next_run_at = None

    trigger.updated_at = utcnow()
    await db.commit()
    await db.refresh(trigger)
    await audit_service.log_activity(
        current_user.id,
        "workflow_trigger_update",
        target_type="workflow_trigger",
        target_id=str(trigger.id),
        detail=f"fields={sorted(fields)} enabled={trigger.enabled}",
        request=request,
        db=db,
    )
    return {"success": True, "data": _serialize_trigger(trigger)}


@router.delete("/{workflow_id}/triggers/{trigger_id}", response_model=dict)
async def delete_trigger(
    workflow_id: int,
    trigger_id: int,
    request: Request,
    current_user: User = Depends(require_scope("workflow:write")),
    db: AsyncSession = Depends(get_db),
):
    workflow, org_id = await _get_visible_workflow(db, workflow_id, current_user, management=True)
    await _require_version_admin(db, current_user, workflow, org_id)
    trigger = await _load_trigger(db, workflow.id, trigger_id)
    trigger_pk = trigger.id
    # 运行记录属于触发器自身；先删记录再删触发器（FK 顺序）。
    await db.execute(delete(WorkflowTriggerRun).where(WorkflowTriggerRun.trigger_id == trigger_pk))
    await db.execute(delete(WorkflowTrigger).where(WorkflowTrigger.id == trigger_pk))
    await db.commit()
    await audit_service.log_activity(
        current_user.id,
        "workflow_trigger_delete",
        target_type="workflow_trigger",
        target_id=str(trigger_pk),
        detail=f"workflow={workflow.id}",
        request=request,
        db=db,
    )
    return {"success": True, "message": "删除成功"}


# ── 轮换 / 测试触发 / 运行历史 ──────────────────────────────────────


@router.post("/{workflow_id}/triggers/{trigger_id}/rotate-secret", response_model=dict[str, Any])
@router.post("/{workflow_id}/triggers/{trigger_id}/rotate", response_model=dict[str, Any])
async def rotate_webhook_credentials(
    workflow_id: int,
    trigger_id: int,
    request: Request,
    current_user: User = Depends(require_scope("workflow:write")),
    db: AsyncSession = Depends(get_db),
):
    workflow, org_id = await _get_visible_workflow(db, workflow_id, current_user, management=True)
    await _require_version_admin(db, current_user, workflow, org_id)
    trigger = await _load_trigger(db, workflow.id, trigger_id)
    if not trigger.is_webhook:
        raise ValidationError(detail="只有 webhook 触发器可以轮换凭据")

    credentials = issue_webhook_credentials()
    trigger.webhook_token_hash = credentials["token_hash"]
    trigger.webhook_token_hint = credentials["token_hint"]
    trigger.secret_hash = credentials["secret_hash"]
    trigger.secret_encrypted = credentials["secret_encrypted"]
    trigger.updated_at = utcnow()
    await db.commit()
    await db.refresh(trigger)
    await audit_service.log_activity(
        current_user.id,
        "workflow_trigger_rotate",
        target_type="workflow_trigger",
        target_id=str(trigger.id),
        detail="webhook credentials rotated",
        request=request,
        db=db,
    )
    data = _serialize_trigger(trigger)
    url = _webhook_url(request, credentials["token"])
    data["webhook"] = {
        "url": url,
        "token": credentials["token"],
        "secret": credentials["secret"],
    }
    data["webhook_url"] = url
    data["token"] = credentials["token"]
    data["secret"] = credentials["secret"]
    return {"success": True, "data": data}


@router.post("/{workflow_id}/triggers/{trigger_id}/test-fire", response_model=dict[str, Any])
@router.post("/{workflow_id}/triggers/{trigger_id}/test", response_model=dict[str, Any])
async def test_fire_trigger(
    workflow_id: int,
    trigger_id: int,
    payload: WorkflowTriggerTestFire,
    request: Request,
    current_user: User = Depends(require_scope("workflow:write")),
    db: AsyncSession = Depends(get_db),
):
    workflow, org_id = await _get_visible_workflow(db, workflow_id, current_user, management=True)
    await _require_version_admin(db, current_user, workflow, org_id)
    trigger = await _load_trigger(db, workflow.id, trigger_id)

    # 建执行记录前检查配额：QuotaExceededError → 429，且不留下任何运行记录。
    await organization_settings_service.ensure_monthly_quota(
        db, trigger.organization_id, user=current_user
    )
    # 结束读事务后再执行（测试触发可能跑满时间预算，不能占着请求连接）。
    factory = session_factory_for(db)
    await db.commit()

    outcome = await execute_trigger(
        trigger.id,
        input_data=payload.input,
        is_test=True,
        session_factory=factory,
    )
    run = WorkflowTriggerRun(
        trigger_id=trigger.id,
        execution_id=outcome.execution_id,
        status=outcome.status,
        is_test=True,
        attempts=1,
        error=outcome.error[:2000] if outcome.error else None,
        started_at=utcnow(),
        finished_at=utcnow() if outcome.status != "paused" else None,
    )
    db.add(run)
    await db.commit()
    await db.refresh(run)
    await audit_service.log_activity(
        current_user.id,
        "workflow_trigger_test_fire",
        target_type="workflow_trigger",
        target_id=str(trigger.id),
        detail=f"status={outcome.status} execution={outcome.execution_id}",
        request=request,
        db=db,
    )
    return {
        "success": outcome.status in {"success", "paused"},
        "data": {
            "trigger_run_id": run.id,
            "execution_id": outcome.execution_id,
            "status": outcome.status,
            "is_test": True,
            "error": outcome.error,
        },
    }


@router.get("/{workflow_id}/triggers/{trigger_id}/runs", response_model=dict[str, Any])
async def list_trigger_runs(
    workflow_id: int,
    trigger_id: int,
    limit: int = Query(50, ge=1, le=100),
    current_user: User = Depends(require_scope("workflow:read")),
    db: AsyncSession = Depends(get_db),
):
    workflow, _org_id = await _get_visible_workflow(db, workflow_id, current_user, management=True)
    trigger = await _load_trigger(db, workflow.id, trigger_id)
    # H-04：运行历史含 execution_id/error（触发器执行输出的定位与失败细节），
    # 只对触发器创建者/组织管理员/平台超管可见；普通成员统一 404 不泄露存在性。
    # V4-H3：组织绑定超管 Key 只在绑定组织内生效（_get_visible_workflow 已按
    # 绑定组织限定作用域），不得跨组织读取运行历史。
    if not is_platform_admin_unbound(current_user) and trigger.created_by != current_user.id:
        if workflow.organization_id is None or not await is_org_admin(
            db, current_user, workflow.organization_id
        ):
            raise NotFoundError(detail="触发器不存在")
    rows = (
        (
            await db.execute(
                select(WorkflowTriggerRun)
                .where(WorkflowTriggerRun.trigger_id == trigger.id)
                .order_by(WorkflowTriggerRun.created_at.desc(), WorkflowTriggerRun.id.desc())
                .limit(limit)
            )
        )
        .scalars()
        .all()
    )
    return {"success": True, "data": {"items": [_serialize_run(run) for run in rows]}}

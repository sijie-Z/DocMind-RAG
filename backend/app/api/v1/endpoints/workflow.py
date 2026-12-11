"""
Agent 工作流 API 端点
"""

import asyncio
import inspect
import json
import logging
from typing import Any

import anyio
from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import StreamingResponse
from sqlalchemy import and_, desc, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import AsyncSessionLocal, get_db
from app.core.security import (
    get_current_user,
    get_user_org_id,
    is_org_admin,
    is_platform_admin,
    require_organization,
)
from app.core.time_utils import utcnow
from app.exceptions import (
    AppError,
    AuthorizationError,
    ConflictError,
    NotFoundError,
    ValidationError,
)
from app.models.rbac import PermissionType
from app.models.user import User
from app.models.workflow import NodeDefinition, Workflow, WorkflowExecution, WorkflowVersion
from app.schemas.workflow import (
    WorkflowCreate,
    WorkflowUpdate,
    WorkflowVersionAction,
)
from app.services.organization_settings_service import organization_settings_service
from app.services.permission_service import permission_service
from app.services.workflow_engine import WorkflowEngine
from app.services.workflow_version_service import (
    create_version,
    diff_flow_data,
    get_version_by_id,
    get_version_by_number,
    get_version_number_by_id,
    publish_version,
    resolve_execution_version,
    rollback_to_version,
    save_workflow_version,
)

router = APIRouter()
logger = logging.getLogger(__name__)


def _workspace_session_from_input(input_data: Any) -> str | None:
    """代码节点工作区会话 id：只接受原始 id；归属由引擎挂载前校验。"""
    if not isinstance(input_data, dict):
        return None
    raw = input_data.get("session_id") or input_data.get("conversation_id")
    if isinstance(raw, str) and raw and len(raw) <= 36 and not raw.startswith("session:"):
        return raw
    return None


async def _apply_workflow_scope(db: AsyncSession, stmt, current_user: User, org_id: int):
    """租户边界（A2 P0）+ 组织内可见性（W0-1 per-org 管理员）。

    - 平台超管：全局可见（调用方不传 org_id）；
    - 组织管理员（OrgAdmin 组织角色）：本组织全部工作流；
    - 普通用户（含仅 users.role='admin' 的账号）：本组织内仅自己创建的工作流。
    """
    if is_platform_admin(current_user):
        return stmt
    stmt = stmt.where(Workflow.organization_id == org_id)
    if not await is_org_admin(db, current_user, org_id):
        stmt = stmt.where(Workflow.created_by == current_user.id)
    return stmt


async def _get_visible_workflow(
    db: AsyncSession,
    workflow_id: int,
    current_user: User,
    *,
    only_active: bool = True,
    management: bool = False,
) -> tuple[Workflow, int | None]:
    """按既有读作用域取工作流；不可见/跨组织/已软删一律 404（不泄露存在性）。

    ``management=True`` 用于发布/回滚：只施加组织边界（不按创建者过滤），
    同组织普通用户由 ``_require_version_admin`` 返回 403（他们本来就能看到
    「自己的」工作流；有 ``organization:update`` 的成员需要能管理组织内他人
    工作流，否则该权限永远无法生效）。

    返回 ``(workflow, effective_org_id)``；平台超管无组织上下文时为 ``None``。
    """
    stmt = select(Workflow).where(Workflow.id == workflow_id)
    if only_active:
        stmt = stmt.where(Workflow.is_active)
    effective_org_id: int | None = None
    if not current_user.is_superuser:
        effective_org_id = await require_organization(current_user, db)
        if management:
            stmt = stmt.where(Workflow.organization_id == effective_org_id)
        else:
            stmt = await _apply_workflow_scope(db, stmt, current_user, effective_org_id)
    result = await db.execute(stmt)
    workflow = result.scalar_one_or_none()
    if not workflow:
        raise NotFoundError(detail="工作流不存在")
    return workflow, effective_org_id


async def _require_version_admin(
    db: AsyncSession,
    current_user: User,
    workflow: Workflow,
    effective_org_id: int | None,
) -> None:
    """发布/回滚管理权限：平台超管，或组织管理员 / 显式 organization:update。

    读作用域已保证调用者能看到该工作流；普通创建者能读但不能发布/回滚（403），
    跨组织在读作用域阶段已被 404 拦下。
    """
    if is_platform_admin(current_user):
        return
    org_id = effective_org_id if effective_org_id is not None else workflow.organization_id
    if org_id is None or workflow.organization_id != org_id:
        raise NotFoundError(detail="工作流不存在")
    if await is_org_admin(db, current_user, org_id):
        return
    permissions = await permission_service.get_user_permissions(db, current_user, org_id)
    if PermissionType.UPDATE_ORGANIZATION.value in permissions:
        return
    raise AuthorizationError("需要组织管理员权限")


def _version_number(version: WorkflowVersion | None) -> int | None:
    return version.version_number if version is not None else None


def _serialize_version(
    version: WorkflowVersion,
    workflow: Workflow,
    *,
    include_flow: bool = False,
) -> dict[str, Any]:
    return _serialize_version_values(
        version,
        workflow,
        include_flow=include_flow,
    )


def _serialize_version_values(
    version: Any,
    workflow: Workflow,
    *,
    include_flow: bool = False,
) -> dict[str, Any]:
    """版本摘要序列化（实体与 summary Row 共用，避免列表 hydrate flow_data）。"""
    data: dict[str, Any] = {
        "id": version.id,
        "workflow_id": version.workflow_id,
        "version_number": version.version_number,
        "name": version.name,
        "description": version.description,
        "created_by": version.created_by,
        "created_at": version.created_at.isoformat() if version.created_at else None,
        "published_at": version.published_at.isoformat() if version.published_at else None,
        "is_current": workflow.current_version_id == version.id,
        "is_published": workflow.published_version_id == version.id,
    }
    if include_flow:
        data["flow_data"] = version.flow_data
    return data


def _version_summary_columns() -> tuple[Any, ...]:
    """列表只取摘要列：``flow_data`` 可能是数百 KB，hydrate 后丢弃会拖慢列表。"""
    return (
        WorkflowVersion.id,
        WorkflowVersion.workflow_id,
        WorkflowVersion.version_number,
        WorkflowVersion.name,
        WorkflowVersion.description,
        WorkflowVersion.created_by,
        WorkflowVersion.created_at,
        WorkflowVersion.published_at,
    )


async def _version_pointer_payload(db: AsyncSession, workflow: Workflow) -> dict[str, Any]:
    """工作流响应里的版本指针（只查 version_number，不读 flow_data）。"""
    current_number = await get_version_number_by_id(db, workflow.id, workflow.current_version_id)
    published_number = await get_version_number_by_id(
        db, workflow.id, workflow.published_version_id
    )
    return {
        "current_version_id": (workflow.current_version_id if current_number is not None else None),
        "current_version_number": current_number,
        "published_version_id": (
            workflow.published_version_id if published_number is not None else None
        ),
        "published_version_number": published_number,
    }


def _build_workflow_engine(workflow_config: Any, **kwargs: Any) -> WorkflowEngine:
    """构造工作流引擎（M-11 兼容层）。

    测试替身/外部引擎实现可能不接受新增的 ``quota_check`` 关键字；按实际
    ``__init__`` 签名决定是否传参，避免新增安全钩子变成破坏性签名变更。
    """
    quota_check = kwargs.pop("quota_check", None)
    try:
        parameters = inspect.signature(WorkflowEngine).parameters
        accepts_quota_check = "quota_check" in parameters or any(
            parameter.kind == inspect.Parameter.VAR_KEYWORD for parameter in parameters.values()
        )
    except (TypeError, ValueError):
        accepts_quota_check = False
    if accepts_quota_check and quota_check is not None:
        kwargs["quota_check"] = quota_check
    return WorkflowEngine(workflow_config, **kwargs)


def _workflow_quota_check(organization_id: int | None, user_id: int | None):
    """M-11：工作流每个 LLM 节点前的组织配额复查回调。

    用短会话复用 ``enforce_organization_quota``（与入口检查同一评估器）；
    读取失败按其既有 fail-open 策略放行，不让 DB 抖动打死执行中的工作流。
    """

    async def _check() -> None:
        from app.core.database import AsyncSessionLocal
        from app.services.organization_settings_service import enforce_organization_quota

        await enforce_organization_quota(AsyncSessionLocal, organization_id, user_id=user_id)

    return _check


async def _record_workflow_token_usage(
    *,
    engine: WorkflowEngine | None,
    db: AsyncSession,
    organization_id: int | None,
    user_id: int,
    request: Request | None,
) -> None:
    """把本次工作流所有 LLM 节点的真实用量写入 ``token_usage_records``。

    批次十四 B1：否则配额对 workflow 入口空转。只汇总
    ``NodeResult.tokens_in/out``（provider 未给 usage 的节点为 None，不按字符数
    估算），按 model 合并为一次记录；失败节点已完成的 LLM 调用同样计入。
    记账是旁路：任何异常只 warning，绝不影响工作流结果。
    """
    if engine is None:
        return
    try:
        node_results = engine.get_node_results()
    except Exception:  # noqa: BLE001 — 记账旁路
        # CodeQL：完全固定文案、无参数。
        logger.warning("工作流 token 记账读取节点结果失败（不影响执行）")
        return

    totals: dict[str, list[int]] = {}
    for node_result in node_results:
        if not str(getattr(node_result, "node_type", "")).startswith("llm_"):
            continue
        tokens_in = getattr(node_result, "tokens_in", None)
        tokens_out = getattr(node_result, "tokens_out", None)
        if tokens_in is None and tokens_out is None:
            continue
        if type(tokens_in) is not int:
            tokens_in = 0
        if type(tokens_out) is not int:
            tokens_out = 0
        if tokens_in <= 0 and tokens_out <= 0:
            continue
        raw_model = getattr(node_result, "model", None)
        model = raw_model if isinstance(raw_model, str) and raw_model else "unknown"
        bucket = totals.setdefault(model, [0, 0])
        bucket[0] += tokens_in
        bucket[1] += tokens_out

    if not totals:
        return
    try:
        from app.api.v1.endpoints.token_usage import record_token_usage
        from app.core.error_mapping import resolve_request_id

        request_id = resolve_request_id(request) if request is not None else None
        for model, (tokens_in, tokens_out) in totals.items():
            await record_token_usage(
                db=db,
                user_id=user_id,
                organization_id=organization_id,
                model=model,
                source="workflow",
                input_tokens=tokens_in,
                output_tokens=tokens_out,
                feature="workflow",
                request_id=request_id,
            )
    except Exception:  # noqa: BLE001 — 记账旁路
        # CodeQL：完全固定文案、无参数。
        logger.warning("工作流 token 记账失败（不影响执行结果）")


@router.get("/", response_model=dict[str, Any])
async def list_workflows(
    skip: int = Query(0, ge=0),
    limit: int = Query(20, ge=1, le=100),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """获取工作流列表"""
    conditions = [Workflow.is_active]
    if not current_user.is_superuser:
        org_id = await require_organization(current_user, db)
        conditions.append(Workflow.organization_id == org_id)
        if not await is_org_admin(db, current_user, org_id):
            conditions.append(Workflow.created_by == current_user.id)

    # 统计总数
    count_stmt = select(func.count(Workflow.id)).where(*conditions)
    total = (await db.execute(count_stmt)).scalar() or 0

    # 查询列表
    stmt = (
        select(Workflow)
        .where(*conditions)
        .order_by(desc(Workflow.updated_at))
        .offset(skip)
        .limit(limit)
    )
    result = await db.execute(stmt)
    workflows = result.scalars().all()

    return {
        "success": True,
        "data": {
            "items": [
                {
                    "id": w.id,
                    "name": w.name,
                    "description": w.description,
                    "is_active": w.is_active,
                    "created_at": w.created_at.isoformat() if w.created_at else None,
                    "updated_at": w.updated_at.isoformat() if w.updated_at else None,
                }
                for w in workflows
            ],
            "total": total,
        },
    }


@router.post("/", response_model=dict[str, Any])
async def create_workflow(
    workflow_in: WorkflowCreate,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """创建工作流"""
    # 租户边界：创建必须落在调用者的组织（无组织的超管按既有约定回源真实组织）。
    org_id = await require_organization(current_user, db)
    workflow = Workflow(
        name=workflow_in.name,
        description=workflow_in.description,
        flow_data=workflow_in.flow_data.model_dump() if workflow_in.flow_data else None,
        organization_id=org_id,
        created_by=current_user.id,
    )
    db.add(workflow)
    await db.flush()
    # 批次五十一：创建即生成 v1，并默认设为当前 + 已发布——保持「新建后可直接
    # 执行」的旧行为；后续保存只推进 current，发布需显式 publish。
    try:
        version = await create_version(
            db,
            workflow,
            flow_data=workflow.flow_data,
            name=workflow.name,
            description=workflow.description,
            actor_id=current_user.id,
            published=True,
        )
        workflow.current_version_id = version.id
        workflow.published_version_id = version.id
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise ConflictError("版本号冲突，请重试") from exc
    await db.refresh(workflow)

    return {
        "success": True,
        "data": {
            "id": workflow.id,
            "name": workflow.name,
            "description": workflow.description,
            "flow_data": workflow.flow_data,
            "created_at": workflow.created_at.isoformat(),
            **await _version_pointer_payload(db, workflow),
        },
    }


@router.get("/executions", response_model=dict[str, Any])
async def list_executions(
    workflow_id: int | None = None,
    skip: int = Query(0, ge=0),
    limit: int = Query(20, ge=1, le=100),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """列出执行历史（按工作流过滤；只返回当前用户可见工作流的记录）。

    必须注册在 /{workflow_id} 之前，否则 "executions" 会被当作 int 路径参数。
    """
    stmt = select(WorkflowExecution, WorkflowVersion.version_number).outerjoin(
        WorkflowVersion,
        and_(
            WorkflowExecution.workflow_version_id == WorkflowVersion.id,
            # 软引用可能被写脏：版本必须属于同一条执行记录所属的 workflow，
            # 否则列表会把别的 workflow 的版本号当成本执行的版本。
            WorkflowVersion.workflow_id == WorkflowExecution.workflow_id,
        ),
    )
    if workflow_id is not None:
        stmt = stmt.where(WorkflowExecution.workflow_id == workflow_id)

    if not current_user.is_superuser:
        org_id = await require_organization(current_user, db)
        visible = await _apply_workflow_scope(db, select(Workflow.id), current_user, org_id)
        # 软删工作流（is_active=False）不在列表/不可执行，其历史也不该从
        # 已知 workflow_id 直接列出（与 get_workflow/list_workflows 同口径）
        visible = visible.where(Workflow.is_active.is_(True))
        stmt = stmt.where(WorkflowExecution.workflow_id.in_(visible))

    total = (await db.execute(select(func.count()).select_from(stmt.subquery()))).scalar() or 0
    rows = (
        await db.execute(
            stmt.order_by(desc(WorkflowExecution.created_at)).offset(skip).limit(limit)
        )
    ).all()

    return {
        "success": True,
        "data": {
            "items": [
                {
                    "id": e.id,
                    "workflow_id": e.workflow_id,
                    "workflow_version_id": e.workflow_version_id,
                    "version_number": version_number,
                    "status": e.status,
                    "error_message": e.error_message,
                    "started_at": e.started_at.isoformat() if e.started_at else None,
                    "completed_at": e.completed_at.isoformat() if e.completed_at else None,
                    "created_at": e.created_at.isoformat(),
                }
                for e, version_number in rows
            ],
            "total": total,
        },
    }


@router.get("/{workflow_id}", response_model=dict[str, Any])
async def get_workflow(
    workflow_id: int,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """获取工作流详情"""
    # A4 生命周期：软删（is_active=False）后的工作流对详情不可见——与列表/执行
    # 端点同一口径，统一返回 404（不泄露存在性），避免软删后仍可被读取/深链。
    stmt = select(Workflow).where(Workflow.id == workflow_id, Workflow.is_active)
    if not current_user.is_superuser:
        org_id = await require_organization(current_user, db)
        stmt = await _apply_workflow_scope(db, stmt, current_user, org_id)
    result = await db.execute(stmt)
    workflow = result.scalar_one_or_none()

    if not workflow:
        raise NotFoundError(detail="工作流不存在")

    return {
        "success": True,
        "data": {
            "id": workflow.id,
            "name": workflow.name,
            "description": workflow.description,
            "flow_data": workflow.flow_data,
            "is_active": workflow.is_active,
            "created_at": workflow.created_at.isoformat(),
            "updated_at": workflow.updated_at.isoformat(),
            **await _version_pointer_payload(db, workflow),
        },
    }


@router.put("/{workflow_id}", response_model=dict[str, Any])
async def update_workflow(
    workflow_id: int,
    workflow_in: WorkflowUpdate,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """更新工作流"""
    # A4 生命周期：软删后的工作流不可再被 PUT 修改——否则「删除」只是从列表
    # 消失，仍可被写回（is_active 也可被 update_data 直接翻回 True）。
    stmt = select(Workflow).where(Workflow.id == workflow_id, Workflow.is_active)
    if not current_user.is_superuser:
        org_id = await require_organization(current_user, db)
        stmt = await _apply_workflow_scope(db, stmt, current_user, org_id)
    result = await db.execute(stmt)
    workflow = result.scalar_one_or_none()

    if not workflow:
        raise NotFoundError(detail="工作流不存在")

    update_data = workflow_in.model_dump(exclude_unset=True)
    if "flow_data" in update_data and update_data["flow_data"]:
        if hasattr(update_data["flow_data"], "model_dump"):
            update_data["flow_data"] = update_data["flow_data"].model_dump()

    for key, value in update_data.items():
        setattr(workflow, key, value)

    workflow.updated_at = utcnow()
    # 批次五十一：保存即生成新不可变版本（version_number+1），current 指向新
    # 版本；已发布版本不变，直到显式 publish。内容与当前版本完全一致时跳过，
    # 避免 500ms 自动保存制造重复快照。并发保存由 (workflow_id, version_number)
    # 唯一键兜底，冲突返回 409（客户端可重试）。
    try:
        _version, version_created = await save_workflow_version(db, workflow, current_user.id)
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise ConflictError("版本号冲突，请重试") from exc
    await db.refresh(workflow)

    return {
        "success": True,
        "data": {
            "id": workflow.id,
            "name": workflow.name,
            "description": workflow.description,
            "flow_data": workflow.flow_data,
            "version_created": version_created,
            **await _version_pointer_payload(db, workflow),
        },
    }


@router.get("/{workflow_id}/versions", response_model=dict[str, Any])
async def list_workflow_versions(
    workflow_id: int,
    skip: int = Query(0, ge=0),
    limit: int = Query(20, ge=1, le=100),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """版本历史（只读）：按 version_number 倒序分页。

    读取沿用工作流既有 org/creator 作用域；跨组织/软删工作流 404。
    只 SELECT 摘要列（不 hydrate ``flow_data``）——大流程快照只在详情接口返回。
    """
    workflow, _org_id = await _get_visible_workflow(db, workflow_id, current_user)

    condition = WorkflowVersion.workflow_id == workflow.id
    total = (
        await db.execute(select(func.count()).select_from(WorkflowVersion).where(condition))
    ).scalar() or 0
    rows = (
        await db.execute(
            select(*_version_summary_columns())
            .where(condition)
            .order_by(desc(WorkflowVersion.version_number))
            .offset(skip)
            .limit(limit)
        )
    ).all()

    return {
        "success": True,
        "data": {
            "items": [_serialize_version_values(row, workflow) for row in rows],
            "total": total,
            **await _version_pointer_payload(db, workflow),
        },
    }


@router.get("/{workflow_id}/versions/diff", response_model=dict[str, Any])
async def diff_workflow_versions(
    workflow_id: int,
    from_version: int = Query(..., ge=1, alias="from"),
    to_version: int = Query(..., ge=1, alias="to"),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """结构化版本 diff（节点/边增删改；列表与 data 键名有界，不含原文）。"""
    workflow, _org_id = await _get_visible_workflow(db, workflow_id, current_user)
    source = await get_version_by_number(db, workflow.id, from_version)
    target = await get_version_by_number(db, workflow.id, to_version)
    if source is None or target is None:
        raise NotFoundError(detail="版本不存在")

    diff = diff_flow_data(source.flow_data, target.flow_data)
    return {
        "success": True,
        "data": {
            "from": _serialize_version(source, workflow),
            "to": _serialize_version(target, workflow),
            "name_changed": source.name != target.name,
            "description_changed": source.description != target.description,
            **diff,
        },
    }


@router.get("/{workflow_id}/versions/{version_number}", response_model=dict[str, Any])
async def get_workflow_version(
    workflow_id: int,
    version_number: int,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """版本详情（含不可变 flow_data 快照）。"""
    workflow, _org_id = await _get_visible_workflow(db, workflow_id, current_user)
    version = await get_version_by_number(db, workflow.id, version_number)
    if version is None:
        raise NotFoundError(detail="版本不存在")
    return {"success": True, "data": _serialize_version(version, workflow, include_flow=True)}


@router.post("/{workflow_id}/publish", response_model=dict[str, Any])
async def publish_workflow_version(
    workflow_id: int,
    action: WorkflowVersionAction,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """显式发布指定版本（组织管理员 / organization:update）。

    只改 ``workflows.published_version_id`` 与版本首次发布时间，不改写快照；
    发布后执行绑定该版本。普通创建者可读但发布返回 403，跨组织 404。
    """
    workflow, effective_org_id = await _get_visible_workflow(
        db, workflow_id, current_user, management=True
    )
    await _require_version_admin(db, current_user, workflow, effective_org_id)

    version = await get_version_by_number(db, workflow.id, action.version_number)
    if version is None:
        raise NotFoundError(detail="版本不存在")

    await publish_version(db, workflow, version)
    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise ConflictError("版本号冲突，请重试") from exc
    await db.refresh(workflow)

    return {
        "success": True,
        "data": {
            "version": _serialize_version(version, workflow),
            **await _version_pointer_payload(db, workflow),
        },
    }


@router.post("/{workflow_id}/rollback", response_model=dict[str, Any])
async def rollback_workflow_version(
    workflow_id: int,
    action: WorkflowVersionAction,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """回滚到指定版本：复制旧快照为**新版本**并设为 current（历史不改写）。

    只恢复流程内容（flow_data）；工作流名称/描述保持当前值。已发布版本不变，
    需要让回滚结果生效必须再显式 publish。
    """
    workflow, effective_org_id = await _get_visible_workflow(
        db, workflow_id, current_user, management=True
    )
    await _require_version_admin(db, current_user, workflow, effective_org_id)

    source = await get_version_by_number(db, workflow.id, action.version_number)
    if source is None:
        raise NotFoundError(detail="版本不存在")

    try:
        new_version = await rollback_to_version(db, workflow, source, current_user.id)
        workflow.updated_at = utcnow()
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise ConflictError("版本号冲突，请重试") from exc
    await db.refresh(workflow)

    return {
        "success": True,
        "data": {
            "rolled_back_to": source.version_number,
            "version": _serialize_version(new_version, workflow),
            **await _version_pointer_payload(db, workflow),
        },
    }


@router.delete("/{workflow_id}", response_model=dict)
async def delete_workflow(
    workflow_id: int,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """删除工作流（软删除）"""
    stmt = select(Workflow).where(Workflow.id == workflow_id)
    if not current_user.is_superuser:
        org_id = await require_organization(current_user, db)
        stmt = await _apply_workflow_scope(db, stmt, current_user, org_id)
    result = await db.execute(stmt)
    workflow = result.scalar_one_or_none()

    if not workflow:
        raise NotFoundError(detail="工作流不存在")

    workflow.is_active = False
    await db.commit()

    return {"success": True, "message": "删除成功"}


@router.post("/{workflow_id}/execute")
async def execute_workflow(
    workflow_id: int,
    request: Request,
    body: dict[str, Any] | None = None,
    stream: bool = True,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """执行工作流 - 支持流式和非流式两种模式"""
    stmt = select(Workflow).where(Workflow.id == workflow_id, Workflow.is_active)
    if current_user.is_superuser:
        effective_org_id = get_user_org_id(current_user)
    else:
        effective_org_id = await require_organization(current_user, db)
        stmt = await _apply_workflow_scope(db, stmt, current_user, effective_org_id)
    result = await db.execute(stmt)
    workflow = result.scalar_one_or_none()

    if not workflow:
        raise NotFoundError(detail="工作流不存在")

    # 批次五十一：执行只绑定已发布版本（无发布版本回退 current）；迁移前历史
    # 工作流两者皆无时回退旧 flow_data，执行记录如实写 NULL（未知版本）。
    execution_version = await resolve_execution_version(db, workflow)
    execution_flow_data = (
        execution_version.flow_data if execution_version is not None else workflow.flow_data
    )
    if not execution_flow_data:
        raise ValidationError(detail="工作流配置为空")

    # 批次十四 C4：工作流执行会真实调用 LLM——配额必须在建执行记录 / 返回
    # StreamingResponse 之前检查（429 是 HTTP 语义，不能塞进 SSE 首帧）。
    # 放在 404/400 校验之后：无效请求仍得到原来的状态码，不被配额掩盖。
    await organization_settings_service.ensure_monthly_quota(
        db, effective_org_id, user=current_user, request=request
    )

    # 从请求体获取输入数据
    input_data = body if body else {}

    # 安全修复（R0）：知识库检索范围由服务端根据认证用户推导（参考 /knowledge/search），
    # 忽略请求体中客户端可传的 organization_id，防止跨租户读取。
    # 安全加固（issue #268）：不再 `or 1` 兜底——无组织如实传 None（含 token 组织回退，
    # 与 get_user_org_id 的其它调用方一致）；引擎侧对缺组织的检索节点显式失败，
    # 绝不静默检索 1 号组织。
    # A2：非超管走 require_organization（fail-closed），与上面的查询作用域同源。

    # 创建执行记录（批次五十一：写入绑定版本/组织/发起人；历史行保持 NULL）
    execution = WorkflowExecution(
        workflow_id=workflow_id,
        workflow_version_id=execution_version.id if execution_version is not None else None,
        organization_id=effective_org_id,
        executed_by=current_user.id,
        status="pending",
        input_data=input_data,
    )
    db.add(execution)
    await db.commit()
    await db.refresh(execution)

    if stream:
        # 流式执行 - 使用 SSE
        # #281：失败收尾助手——执行记录必须落 failed（错误信息 + 完成时间），
        # 不再因事件序列化等异常永卡 running。rollback 先行：异常可能来自上一次
        # commit 失败（会话处于 PendingRollback，直接 commit 会再抛）；收尾自身
        # 失败只记日志、不向上抛——不得掩盖原始错误，也不得吞掉事件流收口。
        async def mark_execution_failed(error_text: str | None) -> None:
            try:
                await db.rollback()
            except Exception:
                pass
            try:
                execution.status = "failed"
                execution.error_message = error_text
                execution.completed_at = utcnow()
                await db.commit()
            except Exception as finalize_err:
                logger.warning(f"执行记录（id={execution.id}）failed 收尾失败: {finalize_err}")

        async def event_generator():
            # 批次十四 B1：每次执行只记一次账（成功/失败/异常出口共用此闸）。
            engine: WorkflowEngine | None = None
            usage_recorded = False
            run_task: asyncio.Task | None = None

            async def record_usage_once() -> None:
                nonlocal usage_recorded
                if usage_recorded:
                    return
                usage_recorded = True
                await _record_workflow_token_usage(
                    engine=engine,
                    db=db,
                    organization_id=effective_org_id,
                    user_id=current_user.id,
                    request=request,
                )

            async def finalize_stream_abort() -> None:
                """断连/取消收口：停后台任务 + 独立 session 落终态 + 补记账。

                客户端断开后请求 ``db`` 可能已被关闭，必须用独立
                ``AsyncSessionLocal``；否则执行记录永卡 running、后台
                ``run_workflow`` 继续烧 LLM 且 token 不入账（可被反复
                “启动→断连”无限消耗）。
                """
                nonlocal usage_recorded
                # 1) 先取消并等待后台执行，避免断连后继续消耗 LLM。
                if run_task is not None:
                    if not run_task.done():
                        run_task.cancel()
                    try:
                        await asyncio.gather(run_task, return_exceptions=True)
                    except asyncio.CancelledError:
                        pass

                # 2) 独立 session 收口（正常完成/已失败的行不覆盖）。
                try:
                    async with AsyncSessionLocal() as final_db:
                        row = await final_db.get(WorkflowExecution, execution.id)
                        if row is not None and row.status in ("pending", "running"):
                            row.status = "failed"
                            row.error_message = "客户端断开或取消，工作流执行已中止"
                            row.completed_at = utcnow()
                            if engine is not None:
                                row.node_results = [
                                    r.model_dump(mode="json") for r in engine.get_node_results()
                                ]
                            await final_db.commit()
                        # 3) 已发生但尚未记账的 LLM 用量补记（成功路径已记则跳过）。
                        if not usage_recorded:
                            usage_recorded = True
                            await _record_workflow_token_usage(
                                engine=engine,
                                db=final_db,
                                organization_id=effective_org_id,
                                user_id=current_user.id,
                                request=request,
                            )
                except asyncio.CancelledError:
                    # shield 内理论上不应被外层取消打断；若仍发生（驱动实现差异），
                    # 记录后继续让外层取消在 shield 退出后传播，绝不半途主动退出
                    # 收口（否则 execution 会停在 running、账本为 0）。
                    logger.warning("流式工作流断连收口期间收到取消，已尽力完成的部分保持不变")
                except Exception:  # noqa: BLE001 — 收口尽力而为
                    # CodeQL：完全固定文案、无参数。
                    logger.warning("流式工作流断连收口失败")

            try:
                from app.schemas.workflow import WorkflowConfig as WConfig

                config = WConfig(**execution_flow_data)

                engine = _build_workflow_engine(
                    config,
                    organization_id=effective_org_id,
                    user_id=current_user.id,
                    session_id=_workspace_session_from_input(input_data),
                    quota_check=_workflow_quota_check(effective_org_id, current_user.id),
                )

                # 收集所有事件
                events_queue = asyncio.Queue()

                async def callback(event_type: str, data: dict[str, Any]):
                    await events_queue.put({"event": event_type, "data": data})

                engine.set_event_callback(callback)

                # 发送开始事件
                yield f"event: workflow_start\ndata: {json.dumps({'execution_id': execution.id, 'workflow_name': workflow.name}, ensure_ascii=False)}\n\n"

                # 更新执行状态
                execution.status = "running"
                execution.started_at = utcnow()
                await db.commit()

                # 在后台执行工作流
                async def run_workflow():
                    try:
                        result = await engine.execute(input_data)
                        await events_queue.put({"event": "workflow_result", "data": result})
                    except Exception as e:
                        await events_queue.put(
                            {"event": "workflow_error", "data": {"error": str(e)}}
                        )

                # 启动执行任务（保存引用：断连时由 finally 取消）
                run_task = asyncio.create_task(run_workflow())

                # 实时发送事件
                while True:
                    try:
                        event = await asyncio.wait_for(events_queue.get(), timeout=30.0)
                        event_type = event["event"]
                        event_data = event["data"]

                        if event_type == "workflow_result":
                            # 执行完成（issue #301 批 A #5：按引擎总体结果如实
                            # 落终态——节点失败时记录 failed + error_message，
                            # 此前无条件 completed）
                            result_ok = event_data.get("success") is not False
                            if result_ok:
                                execution.status = "completed"
                            else:
                                execution.status = "failed"
                                execution.error_message = (
                                    event_data.get("error") or "工作流节点执行失败"
                                )
                            execution.completed_at = utcnow()
                            execution.output_data = event_data
                            # mode="json"：node_results 含 datetime（started_at/completed_at），
                            # python 模式的 datetime 对象写不进 JSON 列（StatementError:
                            # Object of type datetime is not JSON serializable）
                            execution.node_results = [
                                r.model_dump(mode="json") for r in engine.get_node_results()
                            ]
                            await db.commit()
                            # 成功/节点失败都真实消耗了 LLM token：落账一次。
                            await record_usage_once()

                            # 发送节点结果
                            for node_result in engine.get_node_results():
                                yield f"event: node_complete\ndata: {json.dumps(node_result.model_dump(mode='json'), ensure_ascii=False)}\n\n"

                            # 发送最终结果
                            yield f"event: complete\ndata: {json.dumps(event_data, ensure_ascii=False)}\n\n"
                            break
                        elif event_type == "workflow_error":
                            await mark_execution_failed(event_data.get("error"))
                            # 引擎异常前已完成的 LLM 节点用量同样要记账。
                            await record_usage_once()

                            yield f"event: error\ndata: {json.dumps(event_data, ensure_ascii=False)}\n\n"
                            # #281：错误路径与 /chat 的 SSE 契约对齐（agent.py 错误路径
                            # error 事件后照常补发 done，评审 r201p2 实测口径）——工作流
                            # 的全部失败出口（workflow_error 事件、事件泵异常、外层异常）
                            # 都是先 error 再 done，客户端始终能等到流终信号。
                            yield f"event: done\ndata: {json.dumps({'success': False, 'execution_id': execution.id}, ensure_ascii=False)}\n\n"
                            break
                        else:
                            yield f"event: {event_type}\ndata: {json.dumps(event_data, ensure_ascii=False)}\n\n"
                    except TimeoutError:
                        # 发送心跳保持连接
                        yield f"event: heartbeat\ndata: {json.dumps({'timestamp': utcnow().isoformat()})}\n\n"
                    except Exception as e:
                        # #281：事件泵内异常（此前实测：node_complete 载荷含
                        # HumanMessage → json.dumps 抛 TypeError）只发 error 事件便
                        # break，执行记录永卡 running、node_results 不落库（评审 #280
                        # §7）。现在统一收尾：落 failed + error 后补 done。
                        await mark_execution_failed(str(e))
                        await record_usage_once()
                        yield f"event: error\ndata: {json.dumps({'error': str(e)}, ensure_ascii=False)}\n\n"
                        yield f"event: done\ndata: {json.dumps({'success': False, 'execution_id': execution.id}, ensure_ascii=False)}\n\n"
                        break

                # 等待执行任务完成
                await run_task

            except Exception as e:
                # #281：开流前/开流中的装配类异常同样按"落 failed + error 后补 done"
                # 收口（与 /chat 错误路径同模式）。
                await mark_execution_failed(str(e))
                await record_usage_once()

                yield f"event: error\ndata: {json.dumps({'error': str(e)}, ensure_ascii=False)}\n\n"
                yield f"event: done\ndata: {json.dumps({'success': False, 'execution_id': execution.id}, ensure_ascii=False)}\n\n"
            finally:
                # 断连（GeneratorExit）/取消/正常结束统一收口。ASGI 2.3 的
                # http.disconnect 会让 StreamingResponse 在 anyio 已取消的
                # cancel scope 中关闭生成器：先 cancel 后台任务（取消本身立即
                # 生效），再用 shield 包住 DB 终态 + 记账的全部 await——
                # 否则 await AsyncSessionLocal() 会立刻再抛 CancelledError，
                # execution 永卡 running、账本为 0（复审 blocker）。
                if run_task is not None and not run_task.done():
                    run_task.cancel()
                with anyio.CancelScope(shield=True):
                    await finalize_stream_abort()

        return StreamingResponse(
            event_generator(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )
    # 非流式执行
    engine: WorkflowEngine | None = None
    try:
        from app.schemas.workflow import WorkflowConfig as WConfig

        config = WConfig(**execution_flow_data)

        engine = _build_workflow_engine(
            config,
            organization_id=effective_org_id,
            user_id=current_user.id,
            session_id=_workspace_session_from_input(input_data),
            quota_check=_workflow_quota_check(effective_org_id, current_user.id),
        )

        execution.status = "running"
        execution.started_at = utcnow()
        await db.commit()

        result = await engine.execute(input_data)

        # issue #301（批 A #5）：按引擎总体结果如实落执行记录——节点失败时
        # status=failed + error_message（此前无条件 completed、error_message=null，
        # 响应也恒为 success=true）。
        result_ok = result.get("success") is not False
        if result_ok:
            execution.status = "completed"
        else:
            execution.status = "failed"
            execution.error_message = result.get("error") or "工作流节点执行失败"
        execution.completed_at = utcnow()
        execution.output_data = result
        # mode="json"：node_results 含 datetime（started_at/completed_at），python
        # 模式的 datetime 对象写不进 JSON 列（StatementError: Object of type
        # datetime is not JSON serializable）
        execution.node_results = [r.model_dump(mode="json") for r in engine.get_node_results()]
        await db.commit()

        return {
            "success": result_ok,
            "data": {
                "execution_id": execution.id,
                "workflow_version_id": execution.workflow_version_id,
                "version_number": (
                    execution_version.version_number if execution_version is not None else None
                ),
                "status": execution.status,
                "output": result,
                "node_results": execution.node_results,
            },
        }

    except Exception as e:
        execution.status = "failed"
        execution.error_message = str(e)
        execution.completed_at = utcnow()
        await db.commit()

        raise AppError(detail=str(e))
    finally:
        # 批次十四 B1：成功/失败出口都按真实 LLM 节点用量落账一次。
        await _record_workflow_token_usage(
            engine=engine,
            db=db,
            organization_id=effective_org_id,
            user_id=current_user.id,
            request=request,
        )


@router.get("/executions/{execution_id}", response_model=dict[str, Any])
async def get_execution(
    execution_id: int,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """获取执行记录详情"""
    result = await db.execute(select(WorkflowExecution).where(WorkflowExecution.id == execution_id))
    execution = result.scalar_one_or_none()

    if not execution:
        raise NotFoundError(detail="执行记录不存在")

    # 权限校验（A2 租户边界）：非超管必须同时满足「工作流属于本组织」
    # 与「组织管理员或创建者本人」，否则一律 404（不泄露跨组织记录的存在性）。
    if not current_user.is_superuser:
        org_id = await require_organization(current_user, db)
        workflow_stmt = select(Workflow).where(Workflow.id == execution.workflow_id)
        workflow_stmt = await _apply_workflow_scope(db, workflow_stmt, current_user, org_id)
        workflow_result = await db.execute(workflow_stmt)
        workflow = workflow_result.scalar_one_or_none()
        if not workflow:
            raise NotFoundError(detail="执行记录不存在")
        # SQL 作用域之外再做一次显式属主校验（防御纵深）：非管理员不得查看
        # 同组织他人工作流的执行记录。
        if (
            not await is_org_admin(db, current_user, org_id)
            and workflow.created_by != current_user.id
        ):
            raise NotFoundError(detail="执行记录不存在")

    # 批次五十一：执行绑定版本号；历史执行（version_id NULL）如实返回 None，
    # 前端显示「未知版本」，绝不按当前草稿猜测。
    bound_version = await get_version_by_id(
        db, execution.workflow_id, execution.workflow_version_id
    )

    return {
        "success": True,
        "data": {
            "id": execution.id,
            "workflow_id": execution.workflow_id,
            "workflow_version_id": execution.workflow_version_id,
            "version_number": _version_number(bound_version),
            "status": execution.status,
            "input_data": execution.input_data,
            "output_data": execution.output_data,
            "node_results": execution.node_results,
            "error_message": execution.error_message,
            "started_at": execution.started_at.isoformat() if execution.started_at else None,
            "completed_at": execution.completed_at.isoformat() if execution.completed_at else None,
            "created_at": execution.created_at.isoformat(),
        },
    }


@router.get("/nodes/definitions", response_model=dict[str, Any])
async def get_node_definitions(
    current_user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)
):
    """获取节点定义列表"""
    result = await db.execute(select(NodeDefinition).where(NodeDefinition.is_active))
    definitions = result.scalars().all()

    # 如果没有定义，初始化默认节点
    if not definitions:
        default_nodes = [
            NodeDefinition(
                node_type="input",
                name="输入节点",
                category="io",
                description="工作流的输入入口，定义用户输入的提示词模板",
                default_config={"prompt": ""},
                input_schema={},
                output_schema={"text": "string"},
                icon="EditOutlined",
            ),
            NodeDefinition(
                node_type="output",
                name="输出节点",
                category="io",
                description="工作流的输出出口，返回最终结果",
                default_config={},
                input_schema={"text": "string"},
                output_schema={"output": "string"},
                icon="ExportOutlined",
            ),
            NodeDefinition(
                node_type="llm_openai",
                name="OpenAI GPT",
                category="llm",
                description="使用 OpenAI GPT 模型进行文本生成",
                default_config={"model": "gpt-4o-mini", "temperature": 0.7, "systemPrompt": ""},
                input_schema={"text": "string"},
                output_schema={"content": "string"},
                icon="RobotOutlined",
            ),
            NodeDefinition(
                node_type="llm_deepseek",
                name="DeepSeek",
                category="llm",
                description="使用 DeepSeek 模型进行文本生成",
                default_config={
                    "model": "deepseek-v4-flash",
                    "temperature": 0.7,
                    "systemPrompt": "",
                },
                input_schema={"text": "string"},
                output_schema={"content": "string"},
                icon="RobotOutlined",
            ),
            NodeDefinition(
                node_type="llm_qwen",
                name="通义千问",
                category="llm",
                description="使用阿里云通义千问模型",
                default_config={"model": "qwen-plus", "temperature": 0.7, "systemPrompt": ""},
                input_schema={"text": "string"},
                output_schema={"content": "string"},
                icon="RobotOutlined",
            ),
            NodeDefinition(
                node_type="tool_search",
                name="知识库检索",
                category="tool",
                description="从知识库中检索相关文档内容",
                default_config={"top_k": 5},
                input_schema={"query": "string"},
                output_schema={"context": "string", "sources": "array"},
                icon="SearchOutlined",
            ),
            NodeDefinition(
                node_type="tool_tts",
                name="语音合成",
                category="tool",
                description="将文本转换为语音",
                default_config={"voice": "alloy"},
                input_schema={"text": "string"},
                output_schema={"audio_url": "string"},
                icon="SoundOutlined",
            ),
            NodeDefinition(
                node_type="condition",
                name="条件分支",
                category="logic",
                description="根据条件选择不同的执行路径",
                default_config={"condition": ""},
                input_schema={"text": "string"},
                output_schema={"result": "string"},
                icon="BranchesOutlined",
            ),
            NodeDefinition(
                node_type="router",
                name="智能路由",
                category="logic",
                description="使用LLM进行智能内容路由",
                default_config={"routes": []},
                input_schema={"text": "string"},
                output_schema={"route_result": "string"},
                icon="CompassOutlined",
            ),
            NodeDefinition(
                node_type="memory",
                name="记忆节点",
                category="data",
                description="Agent记忆系统，支持存储和检索",
                default_config={"memoryType": "short_term", "action": "store"},
                input_schema={"text": "string"},
                output_schema={"memory": "object"},
                icon="DatabaseOutlined",
            ),
            NodeDefinition(
                node_type="code",
                name="代码执行",
                category="data",
                description="执行Python代码进行数据处理",
                default_config={"language": "python", "code": ""},
                input_schema={"input": "object"},
                output_schema={"result": "any"},
                icon="CodeOutlined",
            ),
            NodeDefinition(
                node_type="api_call",
                name="API调用",
                category="data",
                description="调用外部HTTP API",
                default_config={"method": "GET", "url": "", "timeout": 30},
                input_schema={"params": "object"},
                output_schema={"response": "object"},
                icon="CloudOutlined",
            ),
            NodeDefinition(
                node_type="transform",
                name="数据转换",
                category="data",
                description="JSON提取、文本处理、正则匹配",
                default_config={"transformType": "json_extract", "jsonPath": "$"},
                input_schema={"data": "any"},
                output_schema={"result": "any"},
                icon="FilterOutlined",
            ),
        ]

        # 安全修复：幂等播种——只插入不存在的 node_type，防止并发请求重复插入
        existing_types = {d.node_type for d in definitions}
        for node in default_nodes:
            if node.node_type not in existing_types:
                db.add(node)
        await db.commit()

        result = await db.execute(select(NodeDefinition).where(NodeDefinition.is_active))
        definitions = result.scalars().all()

    return {
        "success": True,
        "data": [
            {
                "id": d.id,
                "node_type": d.node_type,
                "name": d.name,
                "category": d.category,
                "description": d.description,
                "default_config": d.default_config,
                "input_schema": d.input_schema,
                "output_schema": d.output_schema,
                "icon": d.icon,
            }
            for d in definitions
        ],
    }

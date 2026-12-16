"""
Agent 工作流 API 端点
"""

import asyncio
import hmac
import inspect
import json
import logging
import secrets
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any

import anyio
from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import StreamingResponse
from sqlalchemy import and_, desc, func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.database import AsyncSessionLocal, get_db
from app.core.security import (
    get_current_user,
    get_user_org_id,
    is_org_admin,
    is_platform_admin_unbound,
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
from app.models.organization import user_organization
from app.models.rbac import PermissionType
from app.models.user import User
from app.models.workflow import NodeDefinition, Workflow, WorkflowExecution, WorkflowVersion
from app.schemas.workflow import (
    ExecutionRejectRequest,
    ExecutionResumeRequest,
    WorkflowConfig,
    WorkflowCreate,
    WorkflowUpdate,
    WorkflowVersionAction,
)
from app.services import eval_online_loop_service
from app.services.audit_service import audit_service
from app.services.organization_settings_service import organization_settings_service
from app.services.permission_service import permission_service
from app.services.workflow_engine import WorkflowCancelledError, WorkflowEngine
from app.services.workflow_graph import (
    WorkflowGraphValidationError,
    preflight_workflow_graph,
    validate_workflow_graph,
)
from app.services.workflow_provenance import (
    TRIGGER_CREATOR_MARKER,
    TRIGGER_ID_MARKER,
    strip_reserved_input_keys,
)
from app.services.workflow_run_service import (
    checkpoint_pause_info,
    expire_overdue_paused,
    is_jsonable,
    load_completed_node_outputs,
    record_node_run_on_session,
    session_factory_for,
)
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

# 批次八十二：区分「不校验租约」与「要求 resume_token 为 NULL」的哨兵。
_LEASE_UNSET = object()


def _workflow_sample_context(payload: dict[str, Any] | None) -> list[dict[str, str]]:
    """批次八十三：把工作流节点输出整理为有界 context（交给在线采样脱敏）。"""
    if not isinstance(payload, dict):
        return []
    node_outputs = payload.get("node_outputs")
    items: list[dict[str, str]] = []
    if isinstance(node_outputs, dict):
        for node_id, value in list(node_outputs.items())[:8]:
            if isinstance(value, dict):
                text = value.get("output") or value.get("text") or value.get("result")
                if not text:
                    text = json.dumps(value, ensure_ascii=False, sort_keys=True)
            else:
                text = value
            if text:
                items.append({"title": str(node_id)[:120], "prompt_text": str(text)[:4000]})
    elif isinstance(node_outputs, list):
        for index, value in enumerate(node_outputs[:8]):
            text = (
                json.dumps(value, ensure_ascii=False, sort_keys=True)
                if not isinstance(value, str)
                else value
            )
            if text:
                items.append({"title": f"node-{index}", "prompt_text": text[:4000]})
    return items


def _schedule_workflow_sample(
    *,
    organization_id: int | None,
    user_id: int,
    execution_id: int,
    input_data: Any,
    payload: dict[str, Any] | None,
) -> None:
    """批次八十三：工作流成功终态 → 后台在线采样（同一 execution 幂等）。"""
    data = payload if isinstance(payload, dict) else {}
    answer = data.get("output")
    if not answer:
        answer = data.get("node_outputs") or ""
    eval_online_loop_service.schedule_production_sample(
        organization_id=organization_id,
        source="workflow",
        run_ref=f"workflow:{execution_id}",
        source_ref=str(execution_id),
        user_id=user_id,
        payload=eval_online_loop_service.sanitize_sample_payload(
            input_text=input_data if input_data is not None else {},
            answer=answer,
            context=_workflow_sample_context(data),
        ),
    )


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

    - 未绑定平台超管：全局可见（调用方不传 org_id）；
    - 组织管理员（OrgAdmin 组织角色）：本组织全部工作流；
    - 普通用户（含仅 users.role='admin' 的账号）：本组织内仅自己创建的工作流。
    - 组织绑定超管 Key（V4-H3）：只在绑定组织内拥有管理员视图，不得跨租户。
    """
    if is_platform_admin_unbound(current_user):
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
    if not is_platform_admin_unbound(current_user):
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
    if is_platform_admin_unbound(current_user):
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


def _workflow_citation_session_factory(db_or_factory: Any) -> Any:
    """知识库节点独立核验的短会话工厂（请求 session → 绑定 engine 的 factory）。"""
    if isinstance(db_or_factory, AsyncSession):
        try:
            return session_factory_for(db_or_factory)
        except RuntimeError:
            return None
    return db_or_factory


def _build_workflow_engine(workflow_config: Any, **kwargs: Any) -> WorkflowEngine:
    """构造工作流引擎（M-11 兼容层）。

    测试替身/外部引擎实现可能不接受新增的 ``quota_check`` /
    ``citation_session_factory`` 关键字；按实际 ``__init__`` 签名决定是否
    传参，避免新增安全钩子变成破坏性签名变更。
    """
    optional_kwargs = {
        name: kwargs.pop(name, None) for name in ("quota_check", "citation_session_factory")
    }
    try:
        parameters = inspect.signature(WorkflowEngine).parameters
        accepts_extra = any(
            parameter.kind == inspect.Parameter.VAR_KEYWORD for parameter in parameters.values()
        )
    except (TypeError, ValueError):
        parameters = {}
        accepts_extra = False
    for name, value in optional_kwargs.items():
        if value is not None and (name in parameters or accepts_extra):
            kwargs[name] = value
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


def _preflight_or_raise(config: WorkflowConfig | None) -> None:
    """保存/发布前的结构性校验；空画布草稿允许（编辑器中间态）。"""
    if config is None:
        return
    try:
        preflight_workflow_graph(config)
    except WorkflowGraphValidationError as exc:
        raise ValidationError(detail=str(exc)) from exc


def _preflight_raw_flow(raw: Any) -> None:
    if not raw:
        return
    try:
        config = WorkflowConfig(**raw)
    except Exception as exc:  # noqa: BLE001 — 快照配置非法是确定性失败
        raise ValidationError(detail=f"工作流配置非法: {exc}") from exc
    _preflight_or_raise(config)


# 触发器执行的持久归属标记（写入 execution.input_data，保留键）。
# 运行记录会被删除/重试覆盖（trigger delete、test-fire、scheduler retry），
# 仅靠 workflow_trigger_runs.execution_id 会让旧执行变成「无人认领」而回落到
# 默认可见——工作流作者即可读到管理员触发器输出。标记随执行记录本身持久化。
# V4-H1：标记只允许服务端写入；所有客户端可控输入/映射先剥离保留键。
_TRIGGER_CREATOR_MARKER = TRIGGER_CREATOR_MARKER
_TRIGGER_ID_MARKER = TRIGGER_ID_MARKER
_MAX_PARENT_PROVENANCE_HOPS = 64


def _trigger_marker_creator(execution: WorkflowExecution) -> int | None:
    # V4-H1：子执行（parent_execution_id 非空）的 input_data 由子流程映射产生，
    # 永不信任其自带标记；归属只沿服务端父链继承。
    if _strict_int_id(getattr(execution, "parent_execution_id", None)) is not None:
        return None
    data = execution.input_data
    if not isinstance(data, dict):
        return None
    value = data.get(_TRIGGER_CREATOR_MARKER)
    return value if type(value) is int else None


def _strict_int_id(value: Any) -> int | None:
    """只有真实 int 才是 id；MagicMock/None/bool 不得冒充（测试替身安全）。"""
    return value if type(value) is int else None


async def _run_trigger_creators(db: AsyncSession, execution_ids: list[int]) -> dict[int, int]:
    """运行记录关联的触发器创建者（不触碰 ORM execution 属性）。"""
    if not execution_ids:
        return {}
    from app.models.workflow_trigger import WorkflowTrigger, WorkflowTriggerRun

    rows = (
        await db.execute(
            select(WorkflowTriggerRun.execution_id, WorkflowTrigger.created_by)
            .join(WorkflowTrigger, WorkflowTrigger.id == WorkflowTriggerRun.trigger_id)
            .where(WorkflowTriggerRun.execution_id.in_(execution_ids))
            .order_by(WorkflowTriggerRun.id)
        )
    ).all()
    return {
        int(execution_id): int(created_by)
        for execution_id, created_by in rows
        if execution_id is not None and created_by is not None
    }


async def _resolve_parent_trigger_creators(
    db: AsyncSession, child_executions: list[WorkflowExecution]
) -> dict[int, int]:
    """子执行归属：沿服务端拥有的 ``parent_execution_id`` 链回溯父执行。

    V4-H1：子执行为子流程 inputMapping 产生，其 ``input_data`` 可能被作者
    写入历史伪造标记；因此绝不以子执行自身标记为准。只有父链上的
    ``WorkflowTriggerRun`` 关联或根执行（无 parent）的服务端标记才可信。
    悬空/成环父链 → 无触发器归属（不会授予创建者/管理员可见性）。
    """
    resolved: dict[int, int] = {}
    frontier: dict[int, WorkflowExecution] = {}
    # 每条原始子执行独立的已访问链集合：不能用全局 seen，否则同批包含
    # 祖先+后代（或共享祖先的多条链）时，祖先先被标记会截断后代回溯。
    visited: dict[int, set[int]] = {}
    for execution in child_executions:
        ex_id = _strict_int_id(getattr(execution, "id", None))
        if ex_id is None:
            continue
        frontier[ex_id] = execution
        visited[ex_id] = {ex_id}
    for _ in range(_MAX_PARENT_PROVENANCE_HOPS):
        if not frontier:
            break
        node_ids: list[int] = []
        seen_nodes: set[int] = set()
        for node in frontier.values():
            node_id = _strict_int_id(getattr(node, "id", None))
            if node_id is not None and node_id not in seen_nodes:
                seen_nodes.add(node_id)
                node_ids.append(node_id)
        run_creators = await _run_trigger_creators(db, node_ids)
        next_parent_ids: dict[int, int] = {}
        for original_id, node in frontier.items():
            node_id = _strict_int_id(getattr(node, "id", None))
            if node_id in run_creators:
                resolved[original_id] = run_creators[node_id]
                continue
            parent_id = _strict_int_id(getattr(node, "parent_execution_id", None))
            if parent_id is None:
                marker = _trigger_marker_creator(node)
                if marker is not None:
                    resolved[original_id] = marker
                continue
            chain_seen = visited.setdefault(original_id, {original_id})
            if parent_id in chain_seen:
                # 成环父链：终止该链，不授予触发器可见性。
                continue
            chain_seen.add(parent_id)
            next_parent_ids[original_id] = parent_id
        if not next_parent_ids:
            break
        rows = (
            (
                await db.execute(
                    select(WorkflowExecution).where(
                        WorkflowExecution.id.in_(set(next_parent_ids.values()))
                    )
                )
            )
            .scalars()
            .all()
        )
        parents = {
            int(row.id): row for row in rows if _strict_int_id(getattr(row, "id", None)) is not None
        }
        frontier = {}
        for original_id, parent_id in next_parent_ids.items():
            parent = parents.get(parent_id)
            if parent is not None:
                frontier[original_id] = parent
    return resolved


async def _trigger_execution_creators(
    db: AsyncSession, executions: list[WorkflowExecution]
) -> dict[int, int]:
    """执行 id → 触发器创建者 id（运行关联优先，服务端标记兜底）。

    批次七十五 H-04：触发器执行以工作流所有者身份运行（最小权限），且执行
    记录只对触发器创建者/组织管理员可见。``workflow_trigger_runs`` 关联可能
    因触发器删除、test-fire 尚未建运行行、调度重试覆盖而缺失，因此执行
    创建时同时写入 input_data 标记，保证任何路径都不会回落到默认可见。

    V4-H1：子执行（``parent_execution_id`` 非空）不从自身 input_data 读取
    标记，而是通过服务端父链继承父执行的触发器归属，避免作者用子流程
    ``inputMapping`` 伪造创建者后读取管理员代执行输出。
    """
    if not executions:
        return {}
    creators = await _run_trigger_creators(db, [execution.id for execution in executions])
    root_executions: list[WorkflowExecution] = []
    child_executions: list[WorkflowExecution] = []
    for execution in executions:
        if execution.id in creators:
            continue
        parent_id = _strict_int_id(getattr(execution, "parent_execution_id", None))
        own_id = _strict_int_id(getattr(execution, "id", None))
        if parent_id is not None and (own_id is None or parent_id != own_id):
            child_executions.append(execution)
        else:
            root_executions.append(execution)
    for execution in root_executions:
        marker = _trigger_marker_creator(execution)
        if marker is not None:
            creators[execution.id] = marker
    if child_executions:
        creators.update(await _resolve_parent_trigger_creators(db, child_executions))
    return creators


async def _assert_trigger_execution_visible(
    db: AsyncSession,
    execution: WorkflowExecution,
    current_user: User,
    org_id: int | None,
) -> None:
    """触发器执行的额外可见性：创建者 / 组织管理员 / 平台超管。"""
    if is_platform_admin_unbound(current_user):
        return
    creators = await _trigger_execution_creators(db, [execution])
    creator_id = creators.get(execution.id)
    if creator_id is None or creator_id == current_user.id:
        return
    if org_id is not None and await is_org_admin(db, current_user, org_id):
        return
    raise NotFoundError(detail="执行记录不存在")


async def _execution_visible_to_actor(
    db: AsyncSession,
    execution: WorkflowExecution,
    current_user: User,
    *,
    is_admin: bool,
    workflow_created_by: int | None = None,
) -> bool:
    """批次八十 H04：执行详情/续跑能力对**执行主体本人 / 工作流所有者**或
    组织管理员可见。

    只隐藏「管理员代非管理员工作流作者执行」的 output_data 与 resume_token：
    正常手工执行（executed_by 为空的历史行）仍保留工作流作者可见性；触发器
    执行继续只对触发器创建者/组织管理员可见。
    """
    if is_admin:
        return True
    creators = await _trigger_execution_creators(db, [execution])
    if execution.id in creators:
        # 触发器执行以工作流所有者身份运行；「执行主体=作者」不代表作者
        # 应看到自动化创建者（可能是管理员）的输入/输出。沿用 H-04：
        # 仅触发器创建者或组织管理员可见。
        return creators.get(execution.id) == current_user.id
    executed_by = _strict_int_id(getattr(execution, "executed_by", None))
    if executed_by is not None:
        return executed_by == int(current_user.id)
    owner_id = _strict_int_id(workflow_created_by)
    return owner_id is not None and owner_id == int(current_user.id)


async def _resolve_execution_actor(
    db: AsyncSession,
    *,
    execution_id: int,
    executed_by: int | None,
    organization_id: int | None,
    workflow_created_by: int | None,
    marker_creator: int | None,
    current_user: User,
) -> User:
    """恢复/HITL 续跑的执行主体 = 原执行主体（触发器已改为工作流所有者）。

    只接收标量快照，不触碰可能是 expired 的 ORM 属性（claim commit 后并发
    共享连接会让属性 reload 变成 MissingGreenlet → 500）。审批人只授权，
    不得把自己的 ACL 带进他人工作流；**触发器发起**的执行在主体失效时
    fail-closed，历史手工执行在主体不可解析时回退审批人。
    """
    run_creators = await _run_trigger_creators(db, [execution_id])
    is_trigger_execution = execution_id in run_creators or marker_creator is not None
    actor_id = executed_by if executed_by is not None else workflow_created_by
    actor = await db.get(User, int(actor_id)) if actor_id is not None else None
    if actor is None or not actor.is_active:
        if is_trigger_execution:
            raise AuthorizationError("原执行主体已停用，无法恢复")
        return current_user
    if organization_id is not None:
        membership = await db.execute(
            select(user_organization.c.user_id).where(
                user_organization.c.user_id == actor.id,
                user_organization.c.organization_id == organization_id,
            )
        )
        if membership.first() is None and actor.organization_id != organization_id:
            if is_trigger_execution:
                raise AuthorizationError("原执行主体已不在该组织，无法恢复")
            return current_user
    return actor


async def _get_visible_execution(
    db: AsyncSession, execution_id: int, current_user: User
) -> tuple[WorkflowExecution, Workflow | None]:
    """执行记录可见性（与 get_execution 同口径；跨组织/他人工作流一律 404）。"""
    result = await db.execute(select(WorkflowExecution).where(WorkflowExecution.id == execution_id))
    execution = result.scalar_one_or_none()
    if not execution:
        raise NotFoundError(detail="执行记录不存在")
    if is_platform_admin_unbound(current_user):
        workflow = (
            await db.execute(select(Workflow).where(Workflow.id == execution.workflow_id))
        ).scalar_one_or_none()
        return execution, workflow

    org_id = await require_organization(current_user, db)
    workflow_stmt = select(Workflow).where(Workflow.id == execution.workflow_id)
    workflow_stmt = await _apply_workflow_scope(db, workflow_stmt, current_user, org_id)
    workflow = (await db.execute(workflow_stmt)).scalar_one_or_none()
    if not workflow:
        raise NotFoundError(detail="执行记录不存在")
    # 批次八十 H04：非管理员只对**自己发起**的执行（或自己创建的触发器运行）
    # 可见；工作流作者身份本身不再放行他人执行的 output/resume_token。
    is_admin = await is_org_admin(db, current_user, org_id)
    if not await _execution_visible_to_actor(
        db,
        execution,
        current_user,
        is_admin=is_admin,
        workflow_created_by=getattr(workflow, "created_by", None),
    ):
        raise NotFoundError(detail="执行记录不存在")
    return execution, workflow


def _execution_db_callbacks(
    db: AsyncSession,
    *,
    execution_id: int,
    workflow_id: int,
    lock: asyncio.Lock | None = None,
    lease_token: str | None = None,
) -> tuple[Any, Any, asyncio.Lock]:
    """节点运行/checkpoint 回调（复用请求会话 + 串行化）。

    流式请求的会话在执行期间没有其它写者；并行分支的回调通过同一把锁串行，
    避免并发使用 AsyncSession。SQLite（StaticPool）下尤其不能另开 session：
    独立连接会与请求会话抢同一底层连接，导致主事务状态被回滚。
    回调失败由引擎吞掉，不影响执行结果（如序列化毒化场景）。

    批次八十二：``lease_token`` 非空时，checkpoint/心跳只写**仍持有该租约**的
    行——租约过期被新 resume 接管后，旧引擎的迟到写入不得覆盖新执行状态。
    """
    write_lock = lock or asyncio.Lock()

    async def checkpoint_callback(checkpoint: dict[str, Any]) -> None:
        if not is_jsonable(checkpoint):
            # 毒化回归场景：跳过观测落库，绝不让坏载荷把请求会话打成
            # PendingRollback（真正的失败收口仍由事件泵负责）。
            raise ValueError("checkpoint 不可 JSON 化，已跳过持久化")
        stmt = update(WorkflowExecution).where(WorkflowExecution.id == execution_id)
        if lease_token is not None:
            stmt = stmt.where(WorkflowExecution.resume_token == lease_token)
        async with write_lock:
            try:
                await db.execute(stmt.values(checkpoint_json=checkpoint, checkpoint_version=1))
                await db.commit()
            except Exception:
                await db.rollback()
                raise

    async def node_run_callback(payload: dict[str, Any]) -> None:
        merged = dict(payload)
        merged["execution_id"] = execution_id
        merged["workflow_id"] = workflow_id
        async with write_lock:
            # 批次八十二：原子条件插入（lease token 与插入同一条 SQL），不存在
            # 「先读租约再写」的 TOCTOU 窗口；接管后的旧引擎写入 rowcount=0。
            await record_node_run_on_session(db, merged, lease_token=lease_token)

    async def heartbeat_callback() -> None:
        """长节点执行期间的租约心跳：只刷新 running + 本租约行的 saved_at。

        批次八十二：读行后的 token 检查存在 TOCTOU——检查与提交之间可能被新
        resume 接管。写入改为**原子条件 UPDATE**（id + status + lease token），
        rowcount=0 即表示租约已易主，旧心跳不得覆盖新租约的 checkpoint。
        """
        async with write_lock:
            row = await db.get(WorkflowExecution, execution_id)
            if row is None or row.status != "running":
                return
            token = row.resume_token or ""
            if lease_token is not None:
                if token != lease_token:
                    return
            elif not token.startswith("lease:"):
                return
            checkpoint = dict(row.checkpoint_json) if isinstance(row.checkpoint_json, dict) else {}
            checkpoint["saved_at"] = datetime.now(UTC).isoformat()
            stmt = update(WorkflowExecution).where(
                WorkflowExecution.id == execution_id,
                WorkflowExecution.status == "running",
            )
            if lease_token is not None:
                stmt = stmt.where(WorkflowExecution.resume_token == lease_token)
            else:
                stmt = stmt.where(WorkflowExecution.resume_token.like("lease:%"))
            await db.execute(stmt.values(checkpoint_json=checkpoint))
            await db.commit()

    return checkpoint_callback, node_run_callback, heartbeat_callback, write_lock


def _initial_run_lease_values(workflow_id: int) -> dict[str, Any]:
    """首跑也持有恢复租约：未租约的 running 行不允许被 resume 并发接管。"""
    return {
        "resume_token": f"lease:{secrets.token_urlsafe(16)}",
        "checkpoint_json": {
            "status": "running",
            "workflow_id": workflow_id,
            "saved_at": datetime.now(UTC).isoformat(),
        },
    }


def _checkpoint_saved_at(checkpoint: Any) -> datetime | None:
    """checkpoint 最近保存时间（时区感知 UTC）；旧快照缺失时返回 None。"""
    if not isinstance(checkpoint, dict):
        return None
    raw = checkpoint.get("saved_at")
    if not isinstance(raw, str) or not raw:
        return None
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


async def _conditional_execution_update(
    db: AsyncSession,
    execution_id: int,
    allowed_statuses: tuple[str, ...],
    values: dict[str, Any],
    *,
    expected_lease_token: Any = _LEASE_UNSET,
) -> bool:
    """仅当执行仍处于允许状态时落终态（cancel/completion 竞态的最后防线）。

    取消与完成并发时，先提交者获胜：条件 UPDATE rowcount=0 表示状态已被
    对方迁移，调用方必须读回真实状态而不是覆盖。

    批次八十二：``expected_lease_token`` 额外把写入绑定到当前恢复租约——租约
    过期被新 resume 接管后，旧引擎的迟到终态/检查点写入 rowcount=0，不再
    可能覆盖新执行（崩溃窗口不双写）。传 None 表示要求该列确为 NULL。
    """
    stmt = update(WorkflowExecution).where(
        WorkflowExecution.id == execution_id,
        WorkflowExecution.status.in_(allowed_statuses),
    )
    if expected_lease_token is not _LEASE_UNSET:
        if expected_lease_token is None:
            stmt = stmt.where(WorkflowExecution.resume_token.is_(None))
        else:
            stmt = stmt.where(WorkflowExecution.resume_token == expected_lease_token)
    result = await db.execute(stmt.values(**values))
    await db.commit()
    return result.rowcount == 1


def _make_cancel_check(db: AsyncSession, execution_id: int, lock: asyncio.Lock):
    """每个超步前查询执行状态；用户取消后引擎 fail-closed 中止。"""

    async def _check() -> None:
        async with lock:
            status = await db.scalar(
                select(WorkflowExecution.status).where(WorkflowExecution.id == execution_id)
            )
        if status == "cancelled":
            raise WorkflowCancelledError("工作流执行已取消")

    return _check


@asynccontextmanager
async def _db_scope(db_or_factory: Any):
    """请求会话直接用；sessionmaker 每次开一个短会话。

    批次七十七 P1：触发器执行把 ``AsyncSessionLocal``（sessionmaker）传给
    子流程 runner——子流程真正运行前不 checkout 连接，校验/创建子执行/
    终态落库各自使用短会话。手工执行/流式请求仍复用请求会话（既有语义）。
    """
    if isinstance(db_or_factory, AsyncSession):
        yield db_or_factory
        return
    async with db_or_factory() as session:
        yield session


def _make_subworkflow_runner(
    db: AsyncSession | Any,
    *,
    current_user: User,
    effective_org_id: int | None,
    lock: asyncio.Lock,
):
    """子流程 runner：权限 → 加载版本 → 子执行记录 → 嵌套引擎 → 结果/用量。

    子执行独立落 ``workflow_executions``（``parent_execution_id`` 关联父执行），
    与父执行共用 deadline / 取消信号；预算余量在创建子引擎时收紧，子流程
    真实用量返回给父引擎并入累计值（合并预算，不是各算各的）。

    ``db`` 可以是 ``AsyncSession``（请求作用域），也可以是返回会话的
    sessionmaker（触发器执行）：后者在子流程执行期间不持有池化连接。
    """

    async def runner(
        workflow_id: int,
        version: Any,
        child_input: dict[str, Any],
        *,
        depth: int,
        chain: list[int],
        remaining_tokens: int | None,
        remaining_cost: float | None,
        deadline: Any,
        parent_execution_id: int | None,
        cancel_check: Any,
        **_kwargs: Any,
    ) -> dict[str, Any]:
        # V4-H1：子流程 runner 入口再次剥离保留键（纵深防御；引擎侧已过滤）。
        if isinstance(child_input, dict):
            child_input = strip_reserved_input_keys(child_input)
        async with lock:
            async with _db_scope(db) as session:
                stmt = select(Workflow).where(Workflow.id == workflow_id, Workflow.is_active)
                if not is_platform_admin_unbound(current_user):
                    if effective_org_id is None:
                        raise PermissionError("调用者缺少组织上下文")
                    stmt = await _apply_workflow_scope(
                        session, stmt, current_user, effective_org_id
                    )
                child = (await session.execute(stmt)).scalar_one_or_none()
                if child is None:
                    raise PermissionError("子流程不存在或当前用户无权执行")

                # 版本语义：latest = 已发布版本（无发布回退当前草稿）；整数/数字串 =
                # 固定版本号（精确绑定，不回落 latest）。
                requested_number: int | None = None
                if isinstance(version, bool):
                    requested_number = None
                elif isinstance(version, int):
                    requested_number = version
                elif isinstance(version, str) and version.strip().isdigit():
                    requested_number = int(version.strip())
                if requested_number is not None:
                    if requested_number <= 0:
                        raise ValueError("子流程固定版本号必须为正整数")
                    execution_version = await get_version_by_number(
                        session, child.id, requested_number
                    )
                    if execution_version is None:
                        raise ValueError(f"子流程固定版本 v{requested_number} 不存在")
                else:
                    execution_version = await resolve_execution_version(session, child)
                child_flow = (
                    execution_version.flow_data
                    if execution_version is not None
                    else child.flow_data
                )
                if not child_flow:
                    raise ValueError("子流程配置为空")
                try:
                    child_config = WorkflowConfig(**child_flow)
                except Exception as exc:  # noqa: BLE001 — 配置非法是确定性失败
                    raise ValueError(f"子流程配置非法: {exc}") from exc
                try:
                    validate_workflow_graph(child_config)
                except WorkflowGraphValidationError as exc:
                    raise ValueError(f"子流程图校验失败: {exc}") from exc

                child_execution = WorkflowExecution(
                    workflow_id=child.id,
                    workflow_version_id=(
                        execution_version.id if execution_version is not None else None
                    ),
                    organization_id=effective_org_id,
                    executed_by=current_user.id,
                    status="running",
                    input_data=child_input,
                    parent_execution_id=parent_execution_id,
                    started_at=utcnow(),
                )
                session.add(child_execution)
                await session.commit()
                await session.refresh(child_execution)
                child_execution_id = int(child_execution.id)
                child_workflow_id = int(child.id)

            child_engine = WorkflowEngine(
                child_config,
                organization_id=effective_org_id,
                user_id=current_user.id,
                workflow_id=child_workflow_id,
                execution_id=child_execution_id,
                subworkflow_depth=depth,
                workflow_chain=list(chain),
                deadline=deadline,
                quota_check=_workflow_quota_check(effective_org_id, current_user.id),
                citation_session_factory=_workflow_citation_session_factory(db),
            )
            if remaining_tokens is not None:
                child_engine.max_tokens = (
                    min(child_engine.max_tokens, remaining_tokens)
                    if child_engine.max_tokens is not None
                    else remaining_tokens
                )
            if remaining_cost is not None:
                child_engine.max_cost_usd = (
                    min(child_engine.max_cost_usd, remaining_cost)
                    if child_engine.max_cost_usd is not None
                    else remaining_cost
                )
            # 嵌套子流程沿用同一 runner（深度/环检测在引擎侧继续生效）。
            child_engine.set_subworkflow_runner(runner)
            if cancel_check is not None:
                child_engine.set_cancel_check(cancel_check)

        # 子执行期间释放锁与会话：嵌套子流程需要再次进入 runner；DB 写入由
        # parent 的 node-run/checkpoint 回调各自持锁串行化。
        try:
            result = await child_engine.execute(child_input)
        except Exception as exc:  # noqa: BLE001 — 子执行失败如实落库后传播
            async with lock:
                async with _db_scope(db) as session:
                    await session.execute(
                        update(WorkflowExecution)
                        .where(WorkflowExecution.id == child_execution_id)
                        .values(
                            status="failed",
                            error_message=str(exc),
                            completed_at=utcnow(),
                        )
                    )
                    await session.commit()
            raise ValueError(f"子流程执行失败: {exc}") from exc

        async with lock:
            async with _db_scope(db) as session:
                await _record_workflow_token_usage(
                    engine=child_engine,
                    db=session,
                    organization_id=effective_org_id,
                    user_id=current_user.id,
                    request=None,
                )
                child_status = result.get("status")
                if child_status == "paused":
                    # V4-L14：子流程暂停转 failed 时不得把恢复令牌持久化到输出。
                    safe_paused_output = dict(result) if isinstance(result, dict) else result
                    if isinstance(safe_paused_output, dict):
                        safe_paused_output.pop("resume_token", None)
                        pause_info = safe_paused_output.get("pause")
                        if isinstance(pause_info, dict):
                            pause_info = dict(pause_info)
                            pause_info.pop("resume_token", None)
                            safe_paused_output["pause"] = pause_info
                    await session.execute(
                        update(WorkflowExecution)
                        .where(WorkflowExecution.id == child_execution_id)
                        .values(
                            status="failed",
                            error_message="子流程在审批节点暂停；嵌套审批暂不支持",
                            completed_at=utcnow(),
                            output_data=safe_paused_output,
                        )
                    )
                    await session.commit()
                    return {
                        "success": False,
                        "execution_id": child_execution_id,
                        "error": "子流程在审批节点暂停；嵌套审批暂不支持",
                        "tokens_used": child_engine._tokens_used,
                        "cost_used": child_engine._cost_used,
                    }

                child_ok = result.get("success") is not False and child_status != "cancelled"
                values: dict[str, Any] = {
                    "status": "completed" if child_ok else "failed",
                    "completed_at": utcnow(),
                    "output_data": result,
                    "node_results": [
                        node_result.model_dump(mode="json")
                        for node_result in child_engine.get_node_results()
                    ],
                }
                if not child_ok:
                    values["error_message"] = result.get("error") or "子流程执行失败"
                await session.execute(
                    update(WorkflowExecution)
                    .where(WorkflowExecution.id == child_execution_id)
                    .values(**values)
                )
                await session.commit()
                return {
                    "success": child_ok,
                    "execution_id": child_execution_id,
                    "output": result.get("output"),
                    "context": result.get("context"),
                    "node_outputs": result.get("node_outputs"),
                    "error": result.get("error"),
                    "tokens_used": child_engine._tokens_used,
                    "cost_used": child_engine._cost_used,
                }

    return runner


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
    if not is_platform_admin_unbound(current_user):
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
    _preflight_or_raise(workflow_in.flow_data)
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

    if not is_platform_admin_unbound(current_user):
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

    # 批次八十 H04：非管理员列表只展示自己发起的执行 / 自己创建的触发器
    # 运行（与详情同一主体口径）。total 仍是 SQL 计数，仅用于分页提示。
    if not is_platform_admin_unbound(current_user):
        creators = await _trigger_execution_creators(db, [e for e, _ in rows])
        admin = await is_org_admin(db, current_user, org_id)
        original_rows = rows
        rows = []
        for execution_row, version_number in original_rows:
            if admin:
                rows.append((execution_row, version_number))
                continue
            trigger_creator = creators.get(execution_row.id)
            if trigger_creator is not None:
                # 触发器运行：只对触发器创建者/管理员可见（H-04）。
                if trigger_creator == current_user.id:
                    rows.append((execution_row, version_number))
                continue
            # 手工执行：执行主体本人可见；executed_by 为空的历史行保留
            # 工作流所有者可见性（scope 已把非管理员限制在本人创建工作流）。
            executed_by = _strict_int_id(execution_row.executed_by)
            if executed_by is None or executed_by == int(current_user.id):
                rows.append((execution_row, version_number))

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
    if not is_platform_admin_unbound(current_user):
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
    if not is_platform_admin_unbound(current_user):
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
        _preflight_raw_flow(update_data["flow_data"])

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

    # 批次七十二：工作流停用 → 触发器联动停用（避免停用后仍按 cron 触发）。
    if workflow.is_active is False:
        from app.services.workflow_trigger_service import disable_triggers_for_workflow

        await disable_triggers_for_workflow(db, workflow.id, reason="workflow_disabled")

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


@router.post("/{workflow_id}/validate", response_model=dict[str, Any])
async def validate_workflow_config(
    workflow_id: int,
    version_number: int | None = Query(None, ge=1),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """执行前的严格图校验（不运行工作流）。

    默认校验当前草稿；传入 ``version_number`` 时校验该固定版本快照——发布前
    应显式校验即将发布的 target，而不是只看草稿（两者可能不同）。
    """
    workflow, _org_id = await _get_visible_workflow(db, workflow_id, current_user)
    target_version = None
    if version_number is not None:
        target_version = await get_version_by_number(db, workflow.id, version_number)
        if target_version is None:
            raise NotFoundError(detail="版本不存在")
        raw = target_version.flow_data
    else:
        raw = workflow.flow_data
    target = {
        "version_number": (target_version.version_number if target_version is not None else None),
        "source": "version" if target_version is not None else "draft",
    }
    if not raw:
        return {
            "success": True,
            "data": {"valid": False, "issues": ["工作流配置为空"], **target},
        }
    try:
        config = WorkflowConfig(**raw)
    except Exception as exc:  # noqa: BLE001
        return {
            "success": True,
            "data": {"valid": False, "issues": [f"工作流配置非法: {exc}"], **target},
        }
    try:
        analysis = validate_workflow_graph(config)
    except WorkflowGraphValidationError as exc:
        return {
            "success": True,
            "data": {"valid": False, "issues": exc.issues, **target},
        }
    return {
        "success": True,
        "data": {
            "valid": True,
            "issues": [],
            "entry_id": analysis.entry_id,
            "end_ids": list(analysis.end_ids),
            "depth": analysis.depth,
            **target,
        },
    }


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

    # 发布前结构性校验（允许编辑器中间态/孤立节点；执行入口仍严格校验）。
    _preflight_raw_flow(version.flow_data)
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
    if not is_platform_admin_unbound(current_user):
        org_id = await require_organization(current_user, db)
        stmt = await _apply_workflow_scope(db, stmt, current_user, org_id)
    result = await db.execute(stmt)
    workflow = result.scalar_one_or_none()

    if not workflow:
        raise NotFoundError(detail="工作流不存在")

    workflow.is_active = False
    await db.commit()

    # 批次七十二：软删工作流 → 其触发器立即停用（删除联动；行保留供审计）。
    from app.services.workflow_trigger_service import disable_triggers_for_workflow

    await disable_triggers_for_workflow(db, workflow.id, reason="workflow_deleted")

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
    if is_platform_admin_unbound(current_user):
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

    # 从请求体获取输入数据（V4-H1：剥离客户端伪造的触发器保留键）
    input_data = strip_reserved_input_keys(body if isinstance(body, dict) else {})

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
        # 事件泵与收口可能在回滚/断连后运行；主键先缓存，避免 ORM 属性过期
        # 在同步上下文触发 MissingGreenlet。
        stream_execution_id = execution.id

        # #281：失败收尾助手——执行记录必须落 failed（错误信息 + 完成时间），
        # 不再因事件序列化等异常永卡 running。rollback 先行：异常可能来自上一次
        # commit 失败（会话处于 PendingRollback，直接 commit 会再抛）；收尾自身
        # 失败只记日志、不向上抛——不得掩盖原始错误，也不得吞掉事件流收口。
        async def mark_execution_failed(
            error_text: str | None, *, expected_lease_token: Any = _LEASE_UNSET
        ) -> None:
            # rollback 会 expire ORM 属性；同步 f-string/参数取值前先缓存主键，
            # 否则在事件泵同步上下文里触发 MissingGreenlet。
            execution_id = stream_execution_id
            try:
                await db.rollback()
            except Exception:
                pass
            try:
                await _conditional_execution_update(
                    db,
                    execution_id,
                    ("pending", "running"),
                    {
                        "status": "failed",
                        "error_message": error_text,
                        "completed_at": utcnow(),
                        "resume_token": None,
                    },
                    expected_lease_token=expected_lease_token,
                )
            except Exception as finalize_err:
                logger.warning(f"执行记录（id={execution_id}）failed 收尾失败: {finalize_err}")

        async def event_generator():
            # 批次十四 B1：每次执行只记一次账（成功/失败/异常出口共用此闸）。
            engine: WorkflowEngine | None = None
            usage_recorded = False
            run_task: asyncio.Task | None = None
            # 批次八十二：首跑租约在开流前生成；所有终态/断连收口都绑定该
            # token。租约过期被 resume 接管后，本流的迟到写不得覆盖新状态。
            # guard 在租约真正 commit 前保持 None（pending 行 token 为 NULL），
            # 避免装配期异常用未落库的 token 去 fence 而把行卡在 pending。
            lease_values = _initial_run_lease_values(workflow_id)
            stream_lease_token: str = lease_values["resume_token"]
            stream_lease_guard: dict[str, str | None] = {"token": None}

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
                        values: dict[str, Any] = {
                            "status": "failed",
                            "error_message": "客户端断开或取消，工作流执行已中止",
                            "completed_at": utcnow(),
                            "resume_token": None,
                        }
                        if engine is not None:
                            values["node_results"] = [
                                r.model_dump(mode="json") for r in engine.get_node_results()
                            ]
                        await _conditional_execution_update(
                            final_db,
                            stream_execution_id,
                            ("pending", "running"),
                            values,
                            expected_lease_token=stream_lease_guard["token"],
                        )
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
                    citation_session_factory=_workflow_citation_session_factory(db),
                )
                checkpoint_cb, node_run_cb, heartbeat_cb, write_lock = _execution_db_callbacks(
                    db,
                    execution_id=stream_execution_id,
                    workflow_id=workflow_id,
                    lease_token=stream_lease_token,
                )
                if hasattr(engine, "set_checkpoint_callback"):
                    engine.set_checkpoint_callback(checkpoint_cb)
                    engine.set_node_run_callback(node_run_cb)
                if hasattr(engine, "set_heartbeat_callback"):
                    engine.set_heartbeat_callback(heartbeat_cb)
                if hasattr(engine, "set_subworkflow_runner"):
                    engine.set_subworkflow_runner(
                        _make_subworkflow_runner(
                            db,
                            current_user=current_user,
                            effective_org_id=effective_org_id,
                            lock=write_lock,
                        )
                    )
                if hasattr(engine, "set_cancel_check"):
                    engine.set_cancel_check(_make_cancel_check(db, stream_execution_id, write_lock))

                # 收集所有事件
                events_queue = asyncio.Queue()

                async def callback(event_type: str, data: dict[str, Any]):
                    await events_queue.put({"event": event_type, "data": data})

                engine.set_event_callback(callback)
                if hasattr(engine, "workflow_id"):
                    engine.workflow_id = workflow_id
                    engine.execution_id = stream_execution_id

                # 发送开始事件
                yield f"event: workflow_start\ndata: {json.dumps({'execution_id': stream_execution_id, 'workflow_name': workflow.name}, ensure_ascii=False)}\n\n"

                # 更新执行状态：首跑即持有恢复租约（心跳会持续刷新 saved_at）。
                execution.status = "running"
                execution.started_at = utcnow()
                execution.resume_token = lease_values["resume_token"]
                execution.checkpoint_json = lease_values["checkpoint_json"]
                await db.commit()
                # 租约已落库：从此迟到收口必须命中该 token 才能写。
                stream_lease_guard["token"] = stream_lease_token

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
                            result_status = event_data.get("status")
                            if result_status == "paused":
                                # HITL：执行暂停不是终态——持久化 checkpoint 与
                                # 一次性恢复令牌，等待 resume/reject/超时收口。
                                await _conditional_execution_update(
                                    db,
                                    stream_execution_id,
                                    ("pending", "running"),
                                    {
                                        "status": "paused",
                                        "checkpoint_json": getattr(engine, "last_checkpoint", None),
                                        "resume_token": event_data.get("resume_token"),
                                        "checkpoint_version": 1,
                                        "output_data": event_data,
                                        "node_results": [
                                            r.model_dump(mode="json")
                                            for r in engine.get_node_results()
                                        ],
                                    },
                                    expected_lease_token=stream_lease_guard["token"],
                                )
                                await db.refresh(execution)
                                await record_usage_once()
                                await audit_service.log_activity(
                                    current_user.id,
                                    "workflow_execution_pause",
                                    target_type="workflow_execution",
                                    target_id=str(stream_execution_id),
                                    detail=(
                                        f"node={(event_data.get('pause') or {}).get('node_id')}"
                                    ),
                                    request=request,
                                )
                                yield (
                                    "event: done\ndata: "
                                    + json.dumps(
                                        {
                                            "success": execution.status == "paused",
                                            "status": execution.status,
                                            "execution_id": stream_execution_id,
                                            "resume_token": (
                                                execution.resume_token
                                                if execution.status == "paused"
                                                else None
                                            ),
                                        },
                                        ensure_ascii=False,
                                    )
                                    + "\n\n"
                                )
                                break
                            if result_status == "cancelled":
                                await _conditional_execution_update(
                                    db,
                                    stream_execution_id,
                                    ("pending", "running", "paused"),
                                    {
                                        "status": "cancelled",
                                        "error_message": event_data.get("error"),
                                        "completed_at": utcnow(),
                                        "output_data": event_data,
                                        "resume_token": None,
                                        "node_results": [
                                            r.model_dump(mode="json")
                                            for r in engine.get_node_results()
                                        ],
                                    },
                                    expected_lease_token=stream_lease_guard["token"],
                                )
                                await db.refresh(execution)
                                await record_usage_once()
                                yield (
                                    "event: done\ndata: "
                                    + json.dumps(
                                        {
                                            "success": False,
                                            "status": "cancelled",
                                            "execution_id": stream_execution_id,
                                        },
                                        ensure_ascii=False,
                                    )
                                    + "\n\n"
                                )
                                break
                            # 执行完成（issue #301 批 A #5：按引擎总体结果如实
                            # 落终态——节点失败时记录 failed + error_message，
                            # 此前无条件 completed）
                            result_ok = event_data.get("success") is not False
                            final_status = "completed" if result_ok else "failed"
                            await _conditional_execution_update(
                                db,
                                stream_execution_id,
                                ("pending", "running", "paused"),
                                {
                                    "status": final_status,
                                    "error_message": (
                                        None
                                        if result_ok
                                        else (event_data.get("error") or "工作流节点执行失败")
                                    ),
                                    "completed_at": utcnow(),
                                    "output_data": event_data,
                                    "resume_token": None,
                                    # mode="json"：node_results 含 datetime，python 模式
                                    # 的 datetime 对象写不进 JSON 列。
                                    "node_results": [
                                        r.model_dump(mode="json") for r in engine.get_node_results()
                                    ],
                                },
                                expected_lease_token=stream_lease_guard["token"],
                            )
                            await db.refresh(execution)
                            result_ok = execution.status == "completed"
                            event_data = {
                                **event_data,
                                "status": execution.status,
                                "success": result_ok,
                            }
                            # 成功/节点失败都真实消耗了 LLM token：落账一次。
                            await record_usage_once()
                            if result_ok:
                                _schedule_workflow_sample(
                                    organization_id=effective_org_id,
                                    user_id=current_user.id,
                                    execution_id=stream_execution_id,
                                    input_data=input_data,
                                    payload=event_data,
                                )

                            # 发送节点结果
                            for node_result in engine.get_node_results():
                                yield f"event: node_complete\ndata: {json.dumps(node_result.model_dump(mode='json'), ensure_ascii=False)}\n\n"

                            # 发送最终结果
                            yield f"event: complete\ndata: {json.dumps(event_data, ensure_ascii=False)}\n\n"
                            break
                        elif event_type == "workflow_error":
                            await mark_execution_failed(
                                event_data.get("error"),
                                expected_lease_token=stream_lease_guard["token"],
                            )
                            # 引擎异常前已完成的 LLM 节点用量同样要记账。
                            await record_usage_once()

                            yield f"event: error\ndata: {json.dumps(event_data, ensure_ascii=False)}\n\n"
                            # #281：错误路径与 /chat 的 SSE 契约对齐（agent.py 错误路径
                            # error 事件后照常补发 done，评审 r201p2 实测口径）——工作流
                            # 的全部失败出口（workflow_error 事件、事件泵异常、外层异常）
                            # 都是先 error 再 done，客户端始终能等到流终信号。
                            yield f"event: done\ndata: {json.dumps({'success': False, 'execution_id': stream_execution_id}, ensure_ascii=False)}\n\n"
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
                        # 批次七十一：引擎会经同一 db 会话写节点运行/checkpoint；
                        # 收尾前必须先停掉后台执行，避免并发使用会话把事务关闭。
                        if run_task is not None and not run_task.done():
                            run_task.cancel()
                            await asyncio.gather(run_task, return_exceptions=True)
                        await mark_execution_failed(
                            str(e), expected_lease_token=stream_lease_guard["token"]
                        )
                        await record_usage_once()
                        yield f"event: error\ndata: {json.dumps({'error': str(e)}, ensure_ascii=False)}\n\n"
                        yield f"event: done\ndata: {json.dumps({'success': False, 'execution_id': stream_execution_id}, ensure_ascii=False)}\n\n"
                        break

                # 等待执行任务完成（事件泵错误路径会主动取消后台任务，
                # 此时 CancelledError 是预期收尾，不得再冒出生成器）。
                try:
                    await run_task
                except asyncio.CancelledError:
                    pass

            except Exception as e:
                # #281：开流前/开流中的装配类异常同样按"落 failed + error 后补 done"
                # 收口（与 /chat 错误路径同模式）。
                await mark_execution_failed(
                    str(e), expected_lease_token=stream_lease_guard["token"]
                )
                await record_usage_once()

                yield f"event: error\ndata: {json.dumps({'error': str(e)}, ensure_ascii=False)}\n\n"
                yield f"event: done\ndata: {json.dumps({'success': False, 'execution_id': stream_execution_id}, ensure_ascii=False)}\n\n"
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
    # 批次八十二：首跑租约 token（异常收口同样绑定；None = 尚未写入租约的
    # pending 行，期望 resume_token 为 NULL）。
    run_lease_token: str | None = None
    run_lease_committed = False
    try:
        from app.schemas.workflow import WorkflowConfig as WConfig

        config = WConfig(**execution_flow_data)

        engine = _build_workflow_engine(
            config,
            organization_id=effective_org_id,
            user_id=current_user.id,
            session_id=_workspace_session_from_input(input_data),
            quota_check=_workflow_quota_check(effective_org_id, current_user.id),
            citation_session_factory=_workflow_citation_session_factory(db),
        )
        if hasattr(engine, "workflow_id"):
            engine.workflow_id = workflow_id
            engine.execution_id = execution.id
        lease_values = _initial_run_lease_values(workflow_id)
        run_lease_token = lease_values["resume_token"]
        checkpoint_cb, node_run_cb, heartbeat_cb, write_lock = _execution_db_callbacks(
            db,
            execution_id=execution.id,
            workflow_id=workflow_id,
            lease_token=run_lease_token,
        )
        if hasattr(engine, "set_checkpoint_callback"):
            engine.set_checkpoint_callback(checkpoint_cb)
            engine.set_node_run_callback(node_run_cb)
        if hasattr(engine, "set_heartbeat_callback"):
            engine.set_heartbeat_callback(heartbeat_cb)
        if hasattr(engine, "set_subworkflow_runner"):
            engine.set_subworkflow_runner(
                _make_subworkflow_runner(
                    db,
                    current_user=current_user,
                    effective_org_id=effective_org_id,
                    lock=write_lock,
                )
            )
        if hasattr(engine, "set_cancel_check"):
            engine.set_cancel_check(_make_cancel_check(db, execution.id, write_lock))

        execution.status = "running"
        execution.started_at = utcnow()
        execution.resume_token = lease_values["resume_token"]
        execution.checkpoint_json = lease_values["checkpoint_json"]
        await db.commit()
        run_lease_committed = True

        result = await engine.execute(input_data)
        result_status = result.get("status")

        node_results_payload = [r.model_dump(mode="json") for r in engine.get_node_results()]
        if result_status == "paused":
            await _conditional_execution_update(
                db,
                execution.id,
                ("pending", "running"),
                {
                    "status": "paused",
                    "checkpoint_json": getattr(engine, "last_checkpoint", None),
                    "resume_token": result.get("resume_token"),
                    "checkpoint_version": 1,
                    "output_data": result,
                    "node_results": node_results_payload,
                },
                expected_lease_token=run_lease_token,
            )
            await db.refresh(execution)
            await audit_service.log_activity(
                current_user.id,
                "workflow_execution_pause",
                target_type="workflow_execution",
                target_id=str(execution.id),
                detail=f"node={(result.get('pause') or {}).get('node_id')}",
                request=request,
            )
            return {
                "success": True,
                "data": {
                    "execution_id": execution.id,
                    "workflow_version_id": execution.workflow_version_id,
                    "version_number": (
                        execution_version.version_number if execution_version is not None else None
                    ),
                    "status": execution.status,
                    "paused": execution.status == "paused",
                    "pause": result.get("pause") if execution.status == "paused" else None,
                    "resume_token": (
                        execution.resume_token if execution.status == "paused" else None
                    ),
                    "output": result,
                    "node_results": execution.node_results,
                },
            }

        # issue #301（批 A #5）：按引擎总体结果如实落执行记录——节点失败时
        # status=failed + error_message（此前无条件 completed、error_message=null，
        # 响应也恒为 success=true）。取消是独立终态，不混同失败。
        if result_status == "cancelled":
            final_status = "cancelled"
            error_message = result.get("error")
        elif result.get("success") is not False:
            final_status = "completed"
            error_message = None
        else:
            final_status = "failed"
            error_message = result.get("error") or "工作流节点执行失败"
        await _conditional_execution_update(
            db,
            execution.id,
            ("pending", "running", "paused"),
            {
                "status": final_status,
                "error_message": error_message,
                "completed_at": utcnow(),
                "output_data": result,
                "resume_token": None,
                "node_results": node_results_payload,
            },
            expected_lease_token=run_lease_token,
        )
        await db.refresh(execution)
        result_ok = execution.status == "completed"
        if result_ok:
            _schedule_workflow_sample(
                organization_id=effective_org_id,
                user_id=current_user.id,
                execution_id=execution.id,
                input_data=input_data,
                payload=result if isinstance(result, dict) else {},
            )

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
        await _conditional_execution_update(
            db,
            execution.id,
            ("pending", "running", "paused"),
            {
                "status": "failed",
                "error_message": str(e),
                "completed_at": utcnow(),
                "resume_token": None,
            },
            expected_lease_token=(run_lease_token if run_lease_committed else None),
        )
        await db.refresh(execution)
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


@router.get("/executions/paused", response_model=dict[str, Any])
async def list_paused_executions(
    workflow_id: int | None = None,
    limit: int = Query(50, ge=1, le=200),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """暂停中的执行列表（HITL 待审批）：含暂停原因、超时时间与恢复令牌。

    过期的暂停在执行列表读取时收口为 ``timed_out``（终态），不再出现。
    """
    stmt = (
        select(WorkflowExecution, Workflow.name)
        .join(Workflow, Workflow.id == WorkflowExecution.workflow_id)
        .where(WorkflowExecution.status == "paused")
    )
    if workflow_id is not None:
        stmt = stmt.where(WorkflowExecution.workflow_id == workflow_id)
    paused_admin = False
    if not is_platform_admin_unbound(current_user):
        org_id = await require_organization(current_user, db)
        visible = await _apply_workflow_scope(db, select(Workflow.id), current_user, org_id)
        visible = visible.where(Workflow.is_active.is_(True))
        stmt = stmt.where(WorkflowExecution.workflow_id.in_(visible))
        paused_admin = await is_org_admin(db, current_user, org_id)
    rows = (await db.execute(stmt.order_by(desc(WorkflowExecution.created_at)).limit(limit))).all()

    # H-04：触发器发起的暂停执行（含 resume_token 能力）只对触发器创建者/
    # 组织管理员可见；工作流作者不能读取管理员触发器的待审批运行。
    trigger_creators = await _trigger_execution_creators(
        db, [execution for execution, _name in rows]
    )

    items: list[dict[str, Any]] = []
    for execution, workflow_name in rows:
        creator_id = trigger_creators.get(execution.id)
        if not is_platform_admin_unbound(current_user) and not paused_admin:
            if creator_id is not None:
                if creator_id != current_user.id:
                    continue
            else:
                # 批次八十复审 H04：手工暂停运行对执行主体本人/管理员可见；
                # executed_by 为空的历史行保留工作流所有者可见性（scope 已
                # 把非管理员限制在本人创建工作流）。管理员代执行时 executed_by
                # 非空，作者不会拿到 resume_token。
                executed_by = _strict_int_id(getattr(execution, "executed_by", None))
                if executed_by is not None and executed_by != int(current_user.id):
                    continue
        if await expire_overdue_paused(db, execution):
            await audit_service.log_activity(
                current_user.id,
                "workflow_execution_timeout",
                target_type="workflow_execution",
                target_id=str(execution.id),
                detail="approval_timeout",
                db=db,
            )
            continue
        pause = checkpoint_pause_info(execution) or {}
        items.append(
            {
                "id": execution.id,
                "workflow_id": execution.workflow_id,
                "workflow_name": workflow_name,
                "status": execution.status,
                "approval_node_id": pause.get("node_id"),
                "pause_reason": pause.get("reason"),
                "expires_at": pause.get("expires_at"),
                "resume_token": execution.resume_token,
                "started_at": execution.started_at.isoformat() if execution.started_at else None,
                "created_at": execution.created_at.isoformat() if execution.created_at else None,
            }
        )
    return {"success": True, "data": {"items": items, "total": len(items)}}


async def _resume_or_reject(
    db: AsyncSession,
    execution: WorkflowExecution,
    workflow: Workflow | None,
    *,
    current_user: User,
    request: Request,
    decision: str,
    comment: str | None,
    resume_token: str,
) -> dict[str, Any]:
    """恢复/拒绝暂停执行的核心逻辑（resume 与 reject 端点共用）。"""
    if execution.status not in {"paused", "running"}:
        raise ConflictError("执行不处于可恢复状态")
    if not isinstance(execution.checkpoint_json, dict):
        raise ConflictError("执行缺少检查点，无法恢复")

    if await expire_overdue_paused(db, execution):
        await audit_service.log_activity(
            current_user.id,
            "workflow_execution_timeout",
            target_type="workflow_execution",
            target_id=str(execution.id),
            detail="approval_timeout",
            request=request,
        )
        raise ConflictError("审批已超时，执行已终止")

    # 暂停执行必须持有一致的一次性令牌；崩溃恢复（running + 无令牌）不强制。
    if execution.status == "paused":
        stored = execution.resume_token or ""
        if not stored or not resume_token or not hmac.compare_digest(stored, resume_token):
            raise ValidationError(detail="恢复令牌无效或已过期")

    if decision == "reject":
        reject_stmt = (
            update(WorkflowExecution)
            .where(
                WorkflowExecution.id == execution.id,
                WorkflowExecution.status.in_(("paused", "running")),
            )
            .values(
                status="rejected",
                error_message=comment or "审批被拒绝",
                completed_at=utcnow(),
                resume_token=None,
            )
        )
        if execution.status == "paused":
            reject_stmt = reject_stmt.where(WorkflowExecution.resume_token == resume_token)
        result = await db.execute(reject_stmt)
        if result.rowcount != 1:
            await db.rollback()
            raise ConflictError("执行已被处理或令牌失效")
        await db.commit()
        # 批次七十二：触发器运行与 HITL 终态联动（rejected → failed）。
        from app.services.workflow_trigger_service import sync_trigger_run_status

        await sync_trigger_run_status(
            db,
            execution.id,
            "rejected",
            error=comment or "审批被拒绝",
        )
        await audit_service.log_activity(
            current_user.id,
            "workflow_execution_reject",
            target_type="workflow_execution",
            target_id=str(execution.id),
            detail=(comment or "审批被拒绝")[:500],
            request=request,
        )
        return {
            "success": True,
            "data": {
                "execution_id": execution.id,
                "workflow_id": execution.workflow_id,
                "status": "rejected",
                "error_message": comment or "审批被拒绝",
            },
        }

    if workflow is None:
        raise NotFoundError(detail="工作流不存在")
    workflow_created_by = workflow.created_by

    bound_version = await get_version_by_id(
        db, execution.workflow_id, execution.workflow_version_id
    )
    flow_data = bound_version.flow_data if bound_version is not None else workflow.flow_data
    if not flow_data:
        raise ValidationError(detail="工作流配置为空，无法恢复")
    try:
        config = WorkflowConfig(**flow_data)
        validate_workflow_graph(config)
    except WorkflowGraphValidationError as exc:
        raise ValidationError(detail=str(exc)) from exc
    except Exception as exc:  # noqa: BLE001
        raise ValidationError(detail=f"工作流配置非法: {exc}") from exc

    # 恢复租约：running 行必须持有未过期的 lease（saved_at 由节点完成/长节点
    # 心跳刷新）；窗口内重复 resume 一律 409，超过窗口视为 worker 崩溃可接管。
    # 未租约的 running 行（历史/异常状态）同样按 saved_at 年龄判定，不能直接
    # 再起一个引擎。
    if execution.status == "running":
        saved_at = _checkpoint_saved_at(execution.checkpoint_json)
        lease_seconds = max(1, int(getattr(settings, "WORKFLOW_RESUME_LEASE_SECONDS", 120)))
        age = (datetime.now(UTC) - saved_at).total_seconds() if saved_at is not None else None
        if age is None or age < lease_seconds:
            raise ConflictError("恢复执行已在进行中（租约未过期）")

    lease_token = f"lease:{secrets.token_urlsafe(16)}"
    checkpoint_for_claim = (
        dict(execution.checkpoint_json)
        if isinstance(execution.checkpoint_json, dict)
        else execution.checkpoint_json
    )
    if isinstance(checkpoint_for_claim, dict):
        checkpoint_for_claim["saved_at"] = datetime.now(UTC).isoformat()
    # 批次八十二：running 行同样按**观测到的租约令牌**做 CAS。两个并发 resume
    # 都读到同一份过期租约时，只有一个 UPDATE 能命中旧 token；另一个 rowcount=0
    # → 409。此前只校验 status，租约过期窗口内的并发请求会双起引擎。
    observed_lease_token = execution.resume_token
    claim = update(WorkflowExecution).where(
        WorkflowExecution.id == execution.id,
        WorkflowExecution.status.in_(("paused", "running")),
    )
    if execution.status == "paused":
        claim = claim.where(WorkflowExecution.resume_token == resume_token)
    elif observed_lease_token is None:
        claim = claim.where(WorkflowExecution.resume_token.is_(None))
    else:
        claim = claim.where(WorkflowExecution.resume_token == observed_lease_token)
    claimed = await db.execute(
        claim.values(
            status="running",
            resume_token=lease_token,
            checkpoint_json=checkpoint_for_claim,
            error_message=None,
        )
    )
    if claimed.rowcount != 1:
        await db.rollback()
        raise ConflictError("执行已被处理或令牌失效")
    await db.commit()

    execution = await db.get(WorkflowExecution, execution.id)
    if execution is None:  # pragma: no cover — 并发删除的防御
        raise NotFoundError(detail="执行记录不存在")
    # claim commit 后对象属性可能被并发共享连接失效；refresh 后立即快照标量，
    # 后续一律用局部变量，绝不在非 await 的 ORM 属性访问里触发隐式 IO。
    await db.refresh(execution)
    execution_id = execution.id
    execution_org_id = execution.organization_id
    execution_workflow_id = execution.workflow_id
    execution_input_data = execution.input_data
    execution_checkpoint = execution.checkpoint_json
    execution_executed_by = execution.executed_by
    execution_marker_creator = _trigger_marker_creator(execution)

    completed_outputs = await load_completed_node_outputs(db, execution_id)
    # H-04：审批人只授权，续跑仍以**原执行主体**的 ACL 运行；触发器执行
    # 的 executed_by 已是工作流所有者，因此不会把审批人的管理员 ACL 带进
    # 他人工作流的后续节点。
    actor = await _resolve_execution_actor(
        db,
        execution_id=execution_id,
        executed_by=execution_executed_by,
        organization_id=execution_org_id,
        workflow_created_by=workflow_created_by,
        marker_creator=execution_marker_creator,
        current_user=current_user,
    )
    engine = WorkflowEngine(
        config,
        organization_id=execution_org_id,
        user_id=actor.id,
        session_id=_workspace_session_from_input(execution_input_data),
        workflow_id=execution_workflow_id,
        execution_id=execution_id,
        resume_checkpoint=execution_checkpoint,
        completed_node_outputs=completed_outputs,
        approval_decision="approved" if decision == "approve" else "rejected",
        approval_comment=comment or "",
        quota_check=_workflow_quota_check(execution_org_id, actor.id),
        citation_session_factory=_workflow_citation_session_factory(db),
    )
    checkpoint_cb, node_run_cb, heartbeat_cb, write_lock = _execution_db_callbacks(
        db,
        execution_id=execution_id,
        workflow_id=execution_workflow_id,
        lease_token=lease_token,
    )
    engine.set_checkpoint_callback(checkpoint_cb)
    engine.set_node_run_callback(node_run_cb)
    engine.set_heartbeat_callback(heartbeat_cb)
    engine.set_subworkflow_runner(
        _make_subworkflow_runner(
            db,
            current_user=actor,
            effective_org_id=execution_org_id,
            lock=write_lock,
        )
    )
    engine.set_cancel_check(_make_cancel_check(db, execution_id, write_lock))

    result = await engine.execute(execution_input_data or {})
    result_status = result.get("status")
    await _record_workflow_token_usage(
        engine=engine,
        db=db,
        organization_id=execution_org_id,
        user_id=actor.id,
        request=request,
    )

    node_results_payload = [r.model_dump(mode="json") for r in engine.get_node_results()]
    if result_status == "paused":
        values: dict[str, Any] = {
            "status": "paused",
            "checkpoint_json": engine.last_checkpoint,
            "resume_token": result.get("resume_token"),
            "checkpoint_version": 1,
            "output_data": result,
            "node_results": node_results_payload,
        }
    elif result_status == "cancelled":
        values = {
            "status": "cancelled",
            "error_message": result.get("error"),
            "completed_at": utcnow(),
            "output_data": result,
            "node_results": node_results_payload,
            "resume_token": None,
        }
    elif result.get("success") is not False:
        values = {
            "status": "completed",
            "error_message": None,
            "completed_at": utcnow(),
            "output_data": result,
            "node_results": node_results_payload,
            "resume_token": None,
        }
    else:
        values = {
            "status": "failed",
            "error_message": result.get("error") or "工作流节点执行失败",
            "completed_at": utcnow(),
            "output_data": result,
            "node_results": node_results_payload,
            "resume_token": None,
        }
    # 与 cancel 并发时先提交者获胜；条件更新失败则保留真实终态。
    # 批次八十二：同时绑定本次 claim 的 lease token——若执行已被更新的 resume
    # 接管，本引擎的迟到终态不得覆盖新执行。
    await _conditional_execution_update(
        db,
        execution_id,
        ("running", "paused"),
        values,
        expected_lease_token=lease_token,
    )
    await db.refresh(execution)
    final_status = execution.status
    final_resume_token = execution.resume_token
    final_node_results = execution.node_results
    # 批次七十二：恢复后的终态（completed/failed/paused/cancelled）同步回
    # 触发器运行记录与 trigger.last_status，避免永远停在 paused。
    from app.services.workflow_trigger_service import sync_trigger_run_status

    await sync_trigger_run_status(
        db,
        execution_id,
        final_status,
        error=values.get("error_message"),
    )

    await audit_service.log_activity(
        current_user.id,
        "workflow_execution_resume",
        target_type="workflow_execution",
        target_id=str(execution_id),
        detail=f"decision={decision};status={final_status}",
        request=request,
    )
    return {
        "success": True,
        "data": {
            "execution_id": execution_id,
            "workflow_id": execution_workflow_id,
            "status": final_status,
            "paused": final_status == "paused",
            "pause": result.get("pause"),
            "resume_token": final_resume_token,
            "output": result,
            "node_results": final_node_results,
        },
    }


@router.post("/executions/{execution_id}/resume", response_model=dict[str, Any])
async def resume_execution(
    execution_id: int,
    body: ExecutionResumeRequest,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """恢复暂停执行：approve 继续（已完成节点不重跑）/ reject 拒绝（终态）。"""
    execution, workflow = await _get_visible_execution(db, execution_id, current_user)
    return await _resume_or_reject(
        db,
        execution,
        workflow,
        current_user=current_user,
        request=request,
        decision=body.decision,
        comment=body.comment,
        resume_token=body.resume_token,
    )


@router.post("/executions/{execution_id}/reject", response_model=dict[str, Any])
async def reject_execution(
    execution_id: int,
    body: ExecutionRejectRequest,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """拒绝暂停执行（resume decision=reject 的便捷入口）。"""
    execution, workflow = await _get_visible_execution(db, execution_id, current_user)
    return await _resume_or_reject(
        db,
        execution,
        workflow,
        current_user=current_user,
        request=request,
        decision="reject",
        comment=body.reason,
        resume_token=body.resume_token,
    )


@router.post("/executions/{execution_id}/cancel", response_model=dict[str, Any])
async def cancel_execution(
    execution_id: int,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """取消执行（pending/running/paused → cancelled），清理暂停令牌与检查点。

    运行中的引擎在每个超步前复查执行状态；本端点的状态迁移先落库，跨进程
    worker 在下一次检查时 fail-closed 停止。终态执行不可再取消。
    """
    execution, _workflow = await _get_visible_execution(db, execution_id, current_user)
    if execution.status in {"completed", "failed", "cancelled", "rejected", "timed_out"}:
        raise ConflictError("执行已处于终态，不能取消")
    result = await db.execute(
        update(WorkflowExecution)
        .where(
            WorkflowExecution.id == execution.id,
            WorkflowExecution.status.in_(("pending", "running", "paused")),
        )
        .values(
            status="cancelled",
            error_message="用户取消",
            completed_at=utcnow(),
            resume_token=None,
            checkpoint_json=None,
            checkpoint_version=None,
        )
    )
    if result.rowcount != 1:
        await db.rollback()
        raise ConflictError("执行已被处理，无法取消")
    await db.commit()
    # 批次七十二：取消触发器发起的执行时同步运行记录（cancelled）。
    from app.services.workflow_trigger_service import sync_trigger_run_status

    await sync_trigger_run_status(db, execution.id, "cancelled", error="用户取消")
    await audit_service.log_activity(
        current_user.id,
        "workflow_execution_cancel",
        target_type="workflow_execution",
        target_id=str(execution.id),
        detail="user_cancel",
        request=request,
    )
    return {
        "success": True,
        "data": {"execution_id": execution.id, "status": "cancelled"},
    }


@router.get("/executions/{execution_id}", response_model=dict[str, Any])
async def get_execution(
    execution_id: int,
    node_results_offset: int = Query(0, ge=0),
    node_results_limit: int = Query(50, ge=1, le=200),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """获取执行记录详情（批次七十七：node_results 有界分页）。

    大执行（数百节点/子流程）不再一次性返回整份 node_results；调用方按
    ``node_results_offset``/``node_results_limit`` 翻页，响应携带总数与
    ``has_more``。``output_data`` 仍为执行终态输出（不是逐节点累积）。
    """
    result = await db.execute(select(WorkflowExecution).where(WorkflowExecution.id == execution_id))
    execution = result.scalar_one_or_none()

    if not execution:
        raise NotFoundError(detail="执行记录不存在")

    # 权限校验（A2 租户边界）：非超管必须同时满足「工作流属于本组织」
    # 与「组织管理员或创建者本人」，否则一律 404（不泄露跨组织记录的存在性）。
    if not is_platform_admin_unbound(current_user):
        org_id = await require_organization(current_user, db)
        workflow_stmt = select(Workflow).where(Workflow.id == execution.workflow_id)
        workflow_stmt = await _apply_workflow_scope(db, workflow_stmt, current_user, org_id)
        workflow_result = await db.execute(workflow_stmt)
        workflow = workflow_result.scalar_one_or_none()
        if not workflow:
            raise NotFoundError(detail="执行记录不存在")
        # SQL 作用域之外再做一次显式主体校验（防御纵深，批次八十 H04）：
        # 执行主体本人/工作流所有者/组织管理员可见；仅隐藏管理员代执行时
        # 非管理员工作流作者对 output_data 与 resume_token 的读取。
        is_admin = await is_org_admin(db, current_user, org_id)
        if not await _execution_visible_to_actor(
            db,
            execution,
            current_user,
            is_admin=is_admin,
            workflow_created_by=getattr(workflow, "created_by", None),
        ):
            raise NotFoundError(detail="执行记录不存在")

    # 批次五十一：执行绑定版本号；历史执行（version_id NULL）如实返回 None，
    # 前端显示「未知版本」，绝不按当前草稿猜测。
    bound_version = await get_version_by_id(
        db, execution.workflow_id, execution.workflow_version_id
    )
    all_node_results = execution.node_results if isinstance(execution.node_results, list) else []
    node_results_total = len(all_node_results)
    node_results_page = all_node_results[
        node_results_offset : node_results_offset + node_results_limit
    ]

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
            "node_results": node_results_page,
            "node_results_total": node_results_total,
            "node_results_offset": node_results_offset,
            "node_results_limit": node_results_limit,
            "node_results_has_more": (
                node_results_offset + len(node_results_page) < node_results_total
            ),
            "error_message": execution.error_message,
            "started_at": execution.started_at.isoformat() if execution.started_at else None,
            "completed_at": execution.completed_at.isoformat() if execution.completed_at else None,
            "created_at": execution.created_at.isoformat(),
            # 批次七十一：HITL 暂停信息（原因/待审批节点/超时）。
            "pause": checkpoint_pause_info(execution),
            "resume_token": execution.resume_token if execution.status == "paused" else None,
            "parent_execution_id": execution.parent_execution_id,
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

    # 批次七十一：存量库的节点定义表已存在时，补齐新增执行语义节点定义
    # （幂等：只插入缺失 node_type，不改动既有行）。
    existing_types = {d.node_type for d in definitions}
    batch71_nodes = [
        NodeDefinition(
            node_type="approval",
            name="人工审批",
            category="logic",
            description="暂停执行等待人工通过/拒绝（HITL，检查点可恢复）",
            default_config={"reason": "", "timeoutSeconds": 86400},
            input_schema={},
            output_schema={"decision": "string", "comment": "string"},
            icon="CheckmarkCircleOutline",
        ),
        NodeDefinition(
            node_type="loop",
            name="循环",
            category="logic",
            description="经过 loop 节点的有界循环（continue/exit 分支）",
            default_config={"maxIterations": 3},
            input_schema={},
            output_schema={"iteration": "number", "decision": "string"},
            icon="SyncOutline",
        ),
        NodeDefinition(
            node_type="subworkflow",
            name="子流程",
            category="data",
            description="调用另一个工作流并按输入/输出映射回传",
            default_config={
                "workflowId": "",
                "version": "latest",
                "inputMapping": {},
                "outputMapping": {},
            },
            input_schema={"inputMapping": "object"},
            output_schema={"child_execution_id": "number", "output": "any"},
            icon="GitBranchOutline",
        ),
    ]
    missing = [node for node in batch71_nodes if node.node_type not in existing_types]
    if missing:
        for node in missing:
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

"""
DocMind 文档问答与合同核验平台 - 组织管理端点
"""

import asyncio
import csv
import io
import json
import logging
import re
from datetime import UTC, datetime
from typing import Any, Literal

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, EmailStr, Field, field_validator
from sqlalchemy import and_, delete, desc, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import defer

from app.agent.llm_call_reader import build_trace_tree, read_llm_calls
from app.agent.multi_agent import (
    MultiAgentBudgetExceededError,
    MultiAgentCancelledError,
    MultiAgentChildFailedError,
    MultiAgentOrchestrator,
    MultiAgentValidationError,
    build_plan,
    build_plan_from_rows,
    parse_roles,
    parse_task_nodes,
    project_subagent_row,
    project_subagent_tree,
    strip_subagent_summaries,
    validate_role_references,
)
from app.agent.observability_masking import mask_report_field
from app.agent.replay.engine import ReplayEngine
from app.api.v1.endpoints.knowledge_sources import require_connector_enabled
from app.api.v1.endpoints.notifications import create_notification
from app.api.v1.endpoints.token_usage import _estimate_cost
from app.core.config import settings
from app.core.database import get_db
from app.core.security import (
    get_bound_api_key_org_id,
    get_current_user,
    get_user_org_id,
    is_platform_admin,
    permission_required,
    require_org_admin,
    require_scope,
)
from app.exceptions import (
    AppError,
    AuthorizationError,
    ConflictError,
    NotFoundError,
    ServiceUnavailableError,
    SubagentBudgetExceededError,
    SubagentCancelledError,
    SubagentFailedError,
    ValidationError,
)
from app.models.agent_task import AgentTask, TaskStatus
from app.models.organization import Organization, user_organization
from app.models.rbac import PermissionType, user_organization_role_association
from app.models.token_usage import TokenUsageRecord
from app.models.user import User
from app.schemas.knowledge_source import ConnectorHealthOverviewResponse
from app.schemas.organization import OrganizationCreate, OrganizationUpdate
from app.scim import groups as scim_groups
from app.services import email_service, identity_rate_limit
from app.services.approval_inbox_service import (
    DEFAULT_PAGE_SIZE as APPROVAL_DEFAULT_PAGE_SIZE,
)
from app.services.approval_inbox_service import (
    MAX_PAGE_SIZE as APPROVAL_MAX_PAGE_SIZE,
)
from app.services.approval_inbox_service import (
    get_approval,
    is_org_approval_supervisor,
    list_approvals,
    pending_counts,
    resolve_scope,
)
from app.services.audit_service import audit_service
from app.services.connector_service import connector_service
from app.services.invitation_service import invitation_service, invitation_status
from app.services.multi_agent_service import (
    aggregate_subagent_rows,
    create_template,
    delete_template,
    get_template,
    list_templates,
    subagent_rows_for_parent,
    template_roles,
    update_template,
)
from app.services.organization_service import organization_service
from app.services.organization_settings_service import organization_settings_service
from app.services.permission_service import permission_service
from app.services.public_kb_analytics_service import get_series
from app.services.public_kb_service import PUBLICATION_INVALID, get_publication
from app.services.session_service import revoke_session_shares

router = APIRouter()

logger = logging.getLogger(__name__)

_replay_engine = ReplayEngine()


def _ensure_org_membership(current_user: User, org_id: int) -> None:
    """S1 安全加固：非超管必须属于目标组织，否则抛出 403。

    W0-1（ADR-001 D3）：权限依赖按 per-org 角色判定（权限只在该组织内成立），
    成员资格仍需在这里显式校验，二者缺一不可。

    批次八十 H02：组织绑定 API Key 的目标组织必须等于绑定组织，该校验先于
    超管旁路（平台超管也不能用绑定 A 的 key 管理 B）。
    """
    bound_key_org_id = get_bound_api_key_org_id(current_user)
    if bound_key_org_id is not None and bound_key_org_id != org_id:
        raise AuthorizationError("无权访问该组织的数据")
    if getattr(current_user, "is_superuser", False):
        return
    if get_user_org_id(current_user) != org_id:
        raise AuthorizationError("无权访问该组织的数据")


async def _ensure_org_visible_or_404(
    org_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> None:
    """批次三十九：连接器健康概览的跨组织隔离 —— 非成员一律 404。

    与数据源家族的既有口径一致（跨组织/不存在统一 404，不泄露组织或数据源
    存在性）：本依赖先于 ``permission_required`` 执行；非成员看到的是
    「组织不存在」而不是 403，成员才进入 per-org 权限判定（普通成员 → 403）。
    超管保留平台审计可见性，但组织本身不存在时同样 404。
    """
    # 组织绑定 API Key 是不可漂移的唯一上下文（与 outbound_webhooks /
    # organization_settings 同口径）：key 绑定 A 时，即使 owner 同时属于 B，
    # 也绝不因 membership 放行 B 的数据。
    bound_key_org_id = get_bound_api_key_org_id(current_user)
    if bound_key_org_id is not None and bound_key_org_id != org_id:
        raise NotFoundError("组织不存在")
    if getattr(current_user, "is_superuser", False):
        # 只用主键列判存在性：db.get(Organization) 会触发 selectin 加载
        # documents/sessions/users/roles 等关系，纯存在性检查不应为此付代价。
        exists = (
            await db.execute(select(Organization.id).where(Organization.id == org_id))
        ).scalar_one_or_none()
        if exists is None:
            raise NotFoundError("组织不存在")
        return
    if get_user_org_id(current_user) == org_id:
        return
    membership = (
        await db.execute(
            select(user_organization.c.user_id).where(
                user_organization.c.user_id == current_user.id,
                user_organization.c.organization_id == org_id,
            )
        )
    ).scalar_one_or_none()
    if membership is None:
        raise NotFoundError("组织不存在")


@router.get("/tree", response_model=dict, summary="获取组织架构树")
async def get_organization_tree(
    current_user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)
):
    """获取组织架构树，包含层级关系和基础信息

    W0-2：不再挂 ``VIEW_ORGANIZATION`` 权限门——普通成员也应看到**自己所属**
    的组织树（数据范围由 service 按成员关系收口）；平台管理员看完整树。
    无组织用户由 service 抛 403。
    """
    try:
        # ✅ 修复：直接传整个 current_user 对象进去
        tree = await organization_service.get_organization_tree(db, current_user)
        return {"success": True, "message": "获取成功", "data": tree}
    except AppError:
        # 领域异常自带正确的状态码（如 AuthenticationError → 401，issue #82）。
        # 不先放行的话，它会被下面的 `except Exception` 重新包装成 500 —— 与
        # issue #90 是同一修法。本文件其余端点（如 create_organization）同理。
        raise
    except Exception as e:
        raise AppError(f"获取组织架构树失败: {str(e)}")


@router.post(
    "/",
    response_model=dict,
    summary="创建组织",
    dependencies=[Depends(permission_required([PermissionType.CREATE_ORGANIZATION]))],
)
async def create_organization(
    org_in: OrganizationCreate,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """创建新的组织或部门"""
    try:
        # 检查重名
        existing = await organization_service.get_organization_by_name(db, org_in.name)
        if existing:
            raise ValidationError("组织名称已存在")

        new_org = await organization_service.create_organization(
            db, org_in.model_dump(), current_user.id
        )
        await db.commit()

        return {
            "success": True,
            "message": "创建成功",
            "data": {"id": new_org.id, "name": new_org.name},
        }
    except (AppError, NotFoundError, ValidationError, AuthorizationError, ConflictError):
        raise
    except Exception as e:
        raise AppError(f"创建组织失败: {str(e)}")


@router.get(
    "/{org_id}/stats",
    response_model=dict,
    summary="获取组织统计信息",
    dependencies=[
        Depends(
            permission_required([PermissionType.VIEW_ORGANIZATION], organization_id_param="org_id")
        )
    ],
)
async def get_organization_stats(
    org_id: int, current_user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)
):
    """获取组织的成员数、文档数等统计数据"""
    _ensure_org_membership(current_user, org_id)
    stats = await organization_service.get_org_stats(db, org_id)
    return {"success": True, "data": stats}


@router.get("/", response_model=dict, summary="获取组织列表")
async def get_organizations(
    page: int = 1,
    page_size: int = 10,
    search: str | None = None,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """获取组织列表

    W0-2：不再挂 ``VIEW_ORGANIZATION`` 权限门——普通成员应看到**自己所属的
    全部组织**（成员表 / 组织角色关联 / 主组织），而不是只看 primary 单组织；
    平台管理员看全部；无组织用户 403。
    """
    try:
        skip = (page - 1) * page_size
        limit = page_size

        conditions = []
        # W0-2：组织列表是跨租户信息面——平台管理员可看全部；其余账号
        # 只看与自己有关系的组织（成员表 ∪ 组织角色关联 ∪ 主组织）。
        # 无组织 fail closed：403，不返回空列表冒充成功。
        visible_ids = await organization_service.resolve_visible_organization_ids(db, current_user)
        if visible_ids is not None:
            if not visible_ids:
                raise AuthorizationError("当前账号无组织上下文，无法查看组织列表")
            conditions.append(Organization.id.in_(sorted(visible_ids)))
        if search:
            conditions.append(Organization.name.contains(search))

        # 查询总数
        total_query = select(func.count(Organization.id)).where(*conditions)
        total_result = await db.execute(total_query)
        total = total_result.scalar() or 0

        # 查询分页数据
        query = (
            select(Organization)
            .where(*conditions)
            .order_by(Organization.sort_order.asc())
            .offset(skip)
            .limit(limit)
        )
        result = await db.execute(query)
        organizations = result.scalars().all()

        org_list = []
        for org in organizations:
            # W0-2：非平台管理员看到的是可见子集——父组织不在可见集时，
            # parent_id 一并清空，避免把不可见组织的 ID 泄露给调用方
            # （该值对调用方也无法用于任何合法操作）。
            parent_id = org.parent_id
            if visible_ids is not None and parent_id not in visible_ids:
                parent_id = None
            org_list.append(
                {
                    "id": org.id,
                    "name": org.name,
                    "description": org.description,
                    "color": org.color,
                    "is_private": org.is_private,
                    "parent_id": parent_id,
                    "level": org.level,
                    "sort_order": org.sort_order,
                    "owner_id": org.owner_id,
                    "created_at": org.created_at.isoformat() if org.created_at else None,
                }
            )

        return {
            "success": True,
            "message": "获取成功",
            "data": {"data": org_list, "total": total, "page": page, "page_size": page_size},
        }
    except AppError:
        # 放行：上面 fail-closed 的 403（以及其它业务异常）不得被降级为 500。
        raise
    except Exception as e:
        raise AppError(f"获取组织列表失败: {str(e)}")


@router.get(
    "/{org_id}",
    response_model=dict,
    summary="获取组织信息",
    dependencies=[
        Depends(
            permission_required([PermissionType.VIEW_ORGANIZATION], organization_id_param="org_id")
        )
    ],
)
async def get_organization(
    org_id: int, current_user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)
):
    """获取组织信息"""
    _ensure_org_membership(current_user, org_id)
    query = select(Organization).where(Organization.id == org_id)
    result = await db.execute(query)
    org = result.scalar_one_or_none()
    if not org:
        raise NotFoundError("组织不存在")
    # issue #169：这里曾直接外传 SQLAlchemy ORM 实例，FastAPI 序列化时抛
    # PydanticSerializationError → 必然 500。改为与 tree / list 端点同源的
    # 手工字典（_org_to_dict），只暴露前端 Organization 接口需要的字段，
    # 不顺带把 ORM 全字段（owner_id / updated_at 等）倒给调用方。
    return {"success": True, "data": organization_service._org_to_dict(org)}


@router.put(
    "/{org_id}",
    response_model=dict,
    summary="更新组织信息",
    dependencies=[
        Depends(
            permission_required(
                [PermissionType.UPDATE_ORGANIZATION], organization_id_param="org_id"
            )
        )
    ],
)
async def update_organization(
    org_id: int,
    org_in: OrganizationUpdate,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """更新组织信息，包括拖拽引起的父级和排序变更"""
    _ensure_org_membership(current_user, org_id)
    updates = org_in.model_dump(exclude_unset=True)
    # W0-1：组织层级（parent_id）是跨租户结构写——组织管理员可改本组织
    # 展示字段与排序，但不得把组织挂到其他组织下；层级调整仅平台管理员。
    # 只在「值确实变化」时拒绝：前端编辑/拖拽会回传未变化的 parent_id。
    if "parent_id" in updates and not is_platform_admin(current_user):
        current_org = await db.get(Organization, org_id)
        if current_org is None:
            raise NotFoundError("组织不存在")
        if updates["parent_id"] != current_org.parent_id:
            raise AuthorizationError("仅平台管理员可调整组织层级")
    try:
        updated_org = await organization_service.update_organization(db, org_id, updates)
        if not updated_org:
            raise NotFoundError("组织不存在")

        await db.commit()
        return {"success": True, "message": "更新成功"}
    except AppError:
        # issue #98：NotFoundError 等控制流异常自带正确状态码，先放行，
        # 否则会被下面的 except Exception 重新包装成 500。
        raise
    except ValueError as e:
        raise ValidationError(str(e))
    except Exception as e:
        raise AppError(f"更新失败: {str(e)}")


@router.delete(
    "/batch",
    response_model=dict,
    summary="批量删除组织",
    dependencies=[Depends(permission_required([PermissionType.DELETE_ORGANIZATION]))],
)
async def batch_delete_organizations(
    data: dict, current_user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)
):
    """批量删除选中的组织及其子组织"""
    ids = data.get("ids", [])
    if not ids:
        return {"success": True, "message": "无选中项"}

    # S1 安全加固：非超管必须对每一个待删除组织都有成员资格，杜绝跨组织批量删除
    try:
        org_ids = [int(i) for i in ids]
    except (TypeError, ValueError):
        raise ValidationError("无效的组织ID")
    for target_org_id in org_ids:
        _ensure_org_membership(current_user, target_org_id)

    success = await organization_service.batch_delete_organizations(db, ids)
    if success:
        await audit_service.log_activity(
            user_id=current_user.id,
            action="delete_organization",
            target_type="organization",
            target_id=",".join(str(i) for i in ids),
            detail=f"批量删除 {len(ids)} 个组织",
            db=db,
        )
        await db.commit()
        return {"success": True, "message": f"成功删除 {len(ids)} 个组织"}
    raise AppError("批量删除失败")


@router.delete(
    "/{org_id}",
    response_model=dict,
    summary="删除组织",
    dependencies=[
        Depends(
            permission_required(
                [PermissionType.DELETE_ORGANIZATION], organization_id_param="org_id"
            )
        )
    ],
)
async def delete_organization(
    org_id: int, current_user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)
):
    """彻底删除组织及其所有子组织"""
    _ensure_org_membership(current_user, org_id)
    success = await organization_service.delete_organization_thoroughly(db, org_id)
    if success:
        await audit_service.log_activity(
            user_id=current_user.id,
            action="delete_organization",
            target_type="organization",
            target_id=str(org_id),
            detail=f"删除组织 ID={org_id}",
            db=db,
        )
        await db.commit()
        return {"success": True, "message": "删除成功"}
    raise AppError("删除组织失败")


@router.get(
    "/{org_id}/members",
    response_model=dict,
    summary="获取组织成员列表",
    dependencies=[
        Depends(
            permission_required([PermissionType.VIEW_ORGANIZATION], organization_id_param="org_id")
        )
    ],
)
async def get_organization_members(
    org_id: int, current_user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)
):
    """获取组织成员列表"""
    _ensure_org_membership(current_user, org_id)
    try:
        # 检查组织是否存在
        org_query = select(Organization).where(Organization.id == org_id)
        org_result = await db.execute(org_query)
        if not org_result.scalar_one_or_none():
            raise NotFoundError("组织不存在")

        # 查询属于该组织的用户
        user_query = select(User).where(User.organization_id == org_id)
        user_result = await db.execute(user_query)
        users = user_result.scalars().all()

        member_list = []
        for user in users:
            member_list.append(
                {
                    "id": user.id,
                    "username": user.username,
                    "nickname": user.full_name or user.username,
                    "email": user.email,
                    "role": user.role,
                    "is_active": user.is_active,
                    "last_login_at": user.last_login_at.isoformat() if user.last_login_at else None,
                }
            )

        return {"success": True, "data": member_list}
    except AppError:
        # issue #98：NotFoundError 自带 404，先放行，避免被下面的 except Exception 降级为 500。
        raise
    except Exception as e:
        raise AppError(f"获取成员列表失败: {str(e)}")


@router.post(
    "/{org_id}/members/{user_id}",
    response_model=dict,
    summary="添加成员到组织",
    dependencies=[
        Depends(
            permission_required(
                [PermissionType.UPDATE_ORGANIZATION], organization_id_param="org_id"
            )
        )
    ],
)
async def add_organization_member(
    org_id: int,
    user_id: int,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    _ensure_org_membership(current_user, org_id)
    org = (
        await db.execute(select(Organization).where(Organization.id == org_id))
    ).scalar_one_or_none()
    if not org:
        raise NotFoundError("组织不存在")

    user = (await db.execute(select(User).where(User.id == user_id))).scalar_one_or_none()
    if not user:
        raise NotFoundError("用户不存在")

    user_obj: Any = user
    # W0-1（blocker）：非平台管理员不得跨组织拉人，也不得操作平台超管。
    # 先判跨组织归属（对所有非本组织目标同一响应），再判超管，避免枚举 oracle。
    if not current_user.is_superuser and user_obj.organization_id not in (None, org_id):
        raise AuthorizationError("无权将其他组织的用户加入本组织")
    if user_obj.is_superuser and not current_user.is_superuser:
        raise AuthorizationError("无权将其他组织的用户加入本组织")
    if not current_user.is_superuser:
        # NULL primary 不等于无归属。添加前汇总 primary、成员行和全部组织角色
        # 关联；任何外部 affiliation 都拒绝，且必须早于 primary/membership 写入。
        affiliation_ids = await organization_service.resolve_visible_organization_ids(db, user)
        if affiliation_ids is None or affiliation_ids.difference({org_id}):
            raise AuthorizationError("无权将其他组织的用户加入本组织")

    old_org_id = user_obj.organization_id
    # 批次二十六锁序：SCIM 成员行 → 角色关联 → 用户行。必须在任何用户行赋值
    # 之前完成 set_org_admin，否则 autoflush 会先发 UPDATE users，形成反向锁序。
    if old_org_id is not None and old_org_id != org_id:
        await scim_groups.remove_user_from_org_groups(db, old_org_id, user_id)
        # W0-1：调离组织时撤销旧组织的 OrgAdmin 关联，避免遗留跨组织管理权。
        await permission_service.set_org_admin(db, user_id, old_org_id, False)
    user_obj.organization_id = org_id
    if old_org_id is not None and old_org_id != org_id:
        user_obj.role = "user"
    # A2 P0：成员表是 token 组织回退的权威依据——加入组织必须同步写入
    # user_organization 成员关系，否则成员被移出后旧 token 仍会被成员校验放行。
    await organization_service.add_user_to_organization(db, user_obj, org)
    await db.commit()

    await create_notification(
        db,
        user_id=user_id,
        title="组织成员变更",
        content=f"您已被加入组织《{org.name}》。",
        type="organization",
        target_route="Organizations",
        target_id=str(org_id),
    )

    if old_org_id and old_org_id != org_id:
        await create_notification(
            db,
            user_id=current_user.id,
            title="组织成员已调整",
            content=f"成员 {user.username} 已从组织 {old_org_id} 调整到《{org.name}》。",
            type="organization",
            target_route="Organizations",
            target_id=str(org_id),
        )

    return {"success": True, "message": "成员已加入组织"}


@router.patch(
    "/{org_id}/members/{user_id}/role",
    response_model=dict,
    summary="更新组织成员角色",
    dependencies=[
        Depends(
            permission_required(
                [PermissionType.UPDATE_ORGANIZATION], organization_id_param="org_id"
            )
        )
    ],
)
async def update_organization_member_role(
    org_id: int,
    user_id: int,
    role: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    _ensure_org_membership(current_user, org_id)
    if role not in ["user", "admin"]:
        raise ValidationError("无效角色")

    user = (
        await db.execute(select(User).where(User.id == user_id, User.organization_id == org_id))
    ).scalar_one_or_none()
    if not user:
        raise NotFoundError("组织成员不存在")

    user_obj: Any = user
    # W0-1：非平台管理员不得改动平台超管的组织角色。
    if user_obj.is_superuser and not current_user.is_superuser:
        raise AuthorizationError("无权操作平台管理员账号")
    # W0-1：组织管理员权限的唯一权威是 org 角色关联；users.role 仅保留为
    # 展示标签（鉴权路径不再读取，见 CI 门禁 check_rbac_admin_bypass.py）。
    await permission_service.set_org_admin(db, user_id, org_id, role == "admin")
    user_obj.role = role
    await db.commit()

    await create_notification(
        db,
        user_id=user_id,
        title="组织角色变更",
        content=f"您在组织中的角色已调整为 {role}。",
        type="organization",
        target_route="Organizations",
        target_id=str(org_id),
    )

    return {"success": True, "message": "角色更新成功"}


@router.delete(
    "/{org_id}/members/{user_id}",
    response_model=dict,
    summary="移除组织成员",
    dependencies=[
        Depends(
            permission_required(
                [PermissionType.UPDATE_ORGANIZATION], organization_id_param="org_id"
            )
        )
    ],
)
async def remove_organization_member(
    org_id: int,
    user_id: int,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    _ensure_org_membership(current_user, org_id)
    user = (
        await db.execute(select(User).where(User.id == user_id, User.organization_id == org_id))
    ).scalar_one_or_none()
    if not user:
        raise NotFoundError("组织成员不存在")

    user_obj: Any = user
    # W0-1：非平台管理员不得移除平台超管（防组织管理员把超管踢出组织）。
    if user_obj.is_superuser and not current_user.is_superuser:
        raise AuthorizationError("无权操作平台管理员账号")
    # W0-1：移除成员即失去该组织的管理身份；users.role 展示标签同步降级
    # （权限判定只认角色关联，标签不参与鉴权）。
    # 批次二十六锁序：SCIM 成员行 → 角色关联 → 用户行，避免与组同步反向锁序。
    await scim_groups.remove_user_from_org_groups(db, org_id, user_id)
    # A2 P0：清理该用户在本组织的角色关联（重新加入不继承旧角色，也避免
    # 组织删除时因角色关联外键触发 1451）；关联行必须在用户行之前处理。
    await db.execute(
        delete(user_organization_role_association).where(
            and_(
                user_organization_role_association.c.user_id == user_id,
                user_organization_role_association.c.organization_id == org_id,
            )
        )
    )
    # A2（评审 m-4）：仅当用户的主组织正是被移除的组织时才清空主组织字段；
    # 用户若同时属于其他组织（主组织指向别处），不得被这次移除连带清空。
    if user_obj.organization_id == org_id:
        user_obj.organization_id = None
    user_obj.role = "user"
    # A2 P0：删除成员关系，使被移出成员的旧 token 组织回退立即失效（403），
    # 不等待 token 过期。
    await db.execute(
        delete(user_organization).where(
            and_(
                user_organization.c.user_id == user_id,
                user_organization.c.organization_id == org_id,
            )
        )
    )
    # 批次七十五 H-06：成员离开组织后，其在本组织的会话分享链接立即撤销，
    # 否则匿名链接会继续提供组织内容（详情端点已按组织作用域 404）。
    revoked_shares = await revoke_session_shares(db, user_id=user_id, organization_id=org_id)
    # 批次七十五 M-12：离组成员创建的触发器立即停用，不等调度器对账窗口。
    from app.services.workflow_trigger_service import disable_triggers_for_creator

    disabled_triggers = await disable_triggers_for_creator(
        db, user_id, organization_id=org_id, reason="member_removed"
    )
    await db.commit()

    await create_notification(
        db,
        user_id=user_id,
        title="组织成员变更",
        content="您已被移出当前组织。",
        type="organization",
        target_route="Organizations",
        target_id=str(org_id),
    )

    return {
        "success": True,
        "message": "成员已移除",
        "revoked_share_links": revoked_shares,
        "disabled_triggers": disabled_triggers,
    }


@router.get(
    "/{org_id}/documents",
    response_model=dict,
    summary="获取组织关联文档",
    dependencies=[
        Depends(
            permission_required([PermissionType.VIEW_ORGANIZATION], organization_id_param="org_id")
        )
    ],
)
async def get_organization_documents(
    org_id: int, current_user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)
):
    """获取组织关联的知识库文档"""
    _ensure_org_membership(current_user, org_id)
    try:
        from app.models.document import Document
        from app.services.document_acl import get_blocked_document_ids

        query = select(Document).where(Document.organization_id == org_id)

        # issue #511：私有文档的标题/ID 属于元数据，同样不能经组织文档列表
        # 泄漏给上传者与授权人以外的成员。与知识库列表同口径：按当前 viewer
        # 取 blocked_ids 后同时过滤列表和 count；超管保留既有审计可见性。
        if not getattr(current_user, "is_superuser", False):
            blocked = await get_blocked_document_ids(db, org_id, current_user.id)
            if blocked:
                query = query.where(Document.id.notin_(blocked))

        result = await db.execute(query)
        documents = result.scalars().all()

        doc_list = []
        for doc in documents:
            doc_list.append(
                {
                    "id": doc.id,
                    "title": doc.title,
                    "file_type": doc.file_type,
                    "status": doc.status,
                    "created_at": doc.created_at.isoformat() if doc.created_at else None,
                }
            )

        return {"success": True, "data": doc_list}
    except Exception as e:
        raise AppError(f"获取关联文档失败: {str(e)}")


async def _require_public_kb_enabled() -> None:
    """公开知识库总开关关闭时，统计接口按不存在处理（404，不回显开关状态）。"""
    if not settings.PUBLIC_KB_ENABLED:
        raise NotFoundError(PUBLICATION_INVALID)


@router.get(
    "/{org_id}/publications/{publication_id}/analytics",
    response_model=dict,
    summary="公开知识库访问/聊天分析（聚合日统计）",
    description=(
        "批次四十六：返回某发布最近 N 天（1–90，默认 30，服务层 clamp）的"
        "聚合日统计与窗口 totals。只统计成功的公开请求（元数据读取、匿名"
        "聊天），按 UTC 自然日聚合，仅保留最近 90 天；不含 IP/UA/访客标识/"
        "query/回答等个人数据。权限：目标组织管理员 + VIEW_ORGANIZATION；"
        "跨组织非成员统一 404；PUBLIC_KB_ENABLED=false 时 404。"
    ),
    dependencies=[
        # 与公开面一致：功能门控最先执行（关闭即 404）。
        Depends(_require_public_kb_enabled),
        # 先做跨组织 404（不泄露组织存在性），再做 per-org 权限判定。
        Depends(_ensure_org_visible_or_404),
        Depends(
            permission_required([PermissionType.VIEW_ORGANIZATION], organization_id_param="org_id")
        ),
    ],
)
async def get_publication_analytics(
    org_id: int,
    publication_id: str,
    days: int = Query(30, description="统计窗口天数（服务层收敛到 1–90，默认 30）"),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """组织管理员读取本组织发布的聚合统计；跨组织/不存在同形 404。"""
    # 管理员身份与 VIEW_ORGANIZATION 权限是两个独立门：普通成员即使被授予
    # 只读权限也不能读取发布使用分析。
    await require_org_admin(db, current_user, org_id)
    publication = await get_publication(db, publication_id=publication_id, organization_id=org_id)
    data = await get_series(db, publication_id=publication.id, days=days)
    return {"success": True, "data": data}


@router.get(
    "/{org_id}/operations/connectors/overview",
    response_model=ConnectorHealthOverviewResponse,
    summary="组织连接器健康概览（只读聚合）",
    description=(
        "批次三十九：组织级连接器健康概览，供运营面板一次读取失败源、错误项、"
        "运行中与即将同步计数。门控/scope 与数据源家族一致（CONNECTOR_ENABLED=false "
        "时 404；API Key 需 knowledge:read），权限为 per-org VIEW_ORGANIZATION"
        "（组织管理员/平台管理员），跨组织非成员统一 404。只读：不触发同步、"
        "不修改任何数据。sources 最多返回 100 条（失败优先、最近同步在前），"
        "超出 truncated=true，totals 始终覆盖全组织；last_error 截断到 200 "
        "字符；响应不含 URL/token/secret/知识库 id。"
    ),
    dependencies=[
        # 与 /knowledge-sources 家族一致：功能门控最先执行（关闭即 404）。
        Depends(require_connector_enabled),
        # 先做跨组织 404（不泄露组织存在性），再做 scope / per-org 权限判定。
        Depends(_ensure_org_visible_or_404),
        Depends(require_scope("knowledge:read")),
        Depends(
            permission_required([PermissionType.VIEW_ORGANIZATION], organization_id_param="org_id")
        ),
    ],
)
async def get_organization_connector_health_overview(
    org_id: int,
    db: AsyncSession = Depends(get_db),
):
    """组织连接器健康概览：两条聚合查询，不按数据源/条目逐条查询（无 N+1）。"""
    return await connector_service.get_health_overview(db, org_id)


# ── Agent Run Trace 与成本控制台（批次五十）─────────────────────────────────
# 路径：/api/v1/organizations/{org_id}/agent-runs[/{task_id}/trace[/export]]
# 权限：组织管理员 + per-org VIEW_ORGANIZATION；跨组织非成员统一 404。
# 数据边界：只返回 run 元数据、token/成本聚合、结构化步骤时间线与 LLM 调用
# 元数据；**绝不返回 query / 回答正文 / prompt / 密钥**。CSV 导出有界
# （≤10k 行）且表头固定，导出动作写审计 agent_trace_export。

AGENT_RUN_DEFAULT_PAGE_SIZE = 20
AGENT_RUN_MAX_PAGE_SIZE = 50
AGENT_RUN_EXPORT_MAX_ROWS = 10_000
AGENT_RUN_TRACE_MAX_CALLS = 1_000
AGENT_TRACE_EXPORT_ACTION = "agent_trace_export"

_AGENT_RUN_COLUMNS = (
    AgentTask.id,
    AgentTask.status,
    AgentTask.total_tokens,
    AgentTask.cost_usd,
    AgentTask.primary_model,
    AgentTask.completed_steps,
    AgentTask.total_steps,
    AgentTask.progress,
    AgentTask.created_at,
    AgentTask.completed_at,
    AgentTask.last_error_type,
    AgentTask.session_id,
)

_AGENT_RUN_CSV_HEADER = (
    "task_id",
    "status",
    "total_tokens",
    "cost_usd",
    "primary_model",
    "completed_steps",
    "total_steps",
    "created_at",
    "finished_at",
    "last_error_type",
)

_AGENT_TRACE_CSV_HEADER = (
    "time",
    "model",
    "input_tokens",
    "output_tokens",
    "total_tokens",
    "cost_usd",
    "latency_ms",
    "request_id",
    "tool_calls",
    "error",
)


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def _status_value(status: Any) -> str:
    return status.value if isinstance(status, TaskStatus) else str(status)


def _duration_ms(created_at: datetime | None, completed_at: datetime | None) -> float | None:
    if created_at is None or completed_at is None:
        return None
    return round(max(0.0, (completed_at - created_at).total_seconds() * 1000), 1)


def _agent_run_item(row: Any) -> dict[str, Any]:
    """run 列表/详情投影（绝不包含 query/context_snapshot 等正文列）。"""
    return {
        "id": row.id,
        "status": _status_value(row.status),
        "total_tokens": row.total_tokens,
        "cost_usd": row.cost_usd,
        "primary_model": row.primary_model,
        "completed_steps": row.completed_steps,
        "total_steps": row.total_steps,
        "progress": row.progress,
        "created_at": _iso(row.created_at),
        "finished_at": _iso(row.completed_at),
        "duration_ms": _duration_ms(row.created_at, row.completed_at),
        "last_error_type": row.last_error_type,
        "session_id": row.session_id,
    }


def _naive_utc(value: datetime | None) -> datetime | None:
    """把入参时间统一成 UTC naive（数据库 DATETIME 的存储口径）。

    SQLite/MySQL 的 DATETIME 绑定会丢弃 tzinfo；若不归一，``+08:00`` 上界会被
    当成同一墙钟时间比较，窗口偏移 8 小时。naive 入参按既有约定视为 UTC。
    """
    if value is None:
        return None
    if value.tzinfo is None:
        return value
    return value.astimezone(UTC).replace(tzinfo=None)


def _agent_run_conditions(
    org_id: int,
    *,
    created_after: datetime | None,
    created_before: datetime | None,
    status: TaskStatus | None,
    primary_model: str | None,
    error_type: str | None,
    task_id: str | None,
    session_id: str | None,
) -> list[Any]:
    created_after = _naive_utc(created_after)
    created_before = _naive_utc(created_before)
    if created_after is not None and created_before is not None:
        if created_after > created_before:
            raise ValidationError("时间范围无效：created_after 不能晚于 created_before")
    conditions: list[Any] = [AgentTask.organization_id == org_id]
    if created_after is not None:
        conditions.append(AgentTask.created_at >= created_after)
    if created_before is not None:
        conditions.append(AgentTask.created_at <= created_before)
    if status is not None:
        conditions.append(AgentTask.status == status)
    if primary_model:
        conditions.append(AgentTask.primary_model == primary_model)
    if error_type:
        conditions.append(AgentTask.last_error_type == error_type)
    if task_id:
        conditions.append(AgentTask.id == task_id)
    if session_id:
        conditions.append(AgentTask.session_id == session_id)
    return conditions


def _csv_safe(value: Any) -> str:
    """CSV 注入防护：以 = + - @ 制表符/回车开头的单元格加单引号前缀。

    表头由本模块固定（不接受任何用户输入）；数据行经 csv 模块统一加引号，
    换行/逗号不会破坏行结构。
    """
    if isinstance(value, datetime):
        text = value.isoformat()
    elif value is None:
        text = ""
    else:
        text = str(value)
    if text.startswith(("=", "+", "-", "@", "\t", "\r")):
        return "'" + text
    return text


def _csv_response(header: tuple[str, ...], rows: list[tuple[Any, ...]], filename: str):
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\n")
    writer.writerow(header)
    for row in rows:
        writer.writerow([_csv_safe(value) for value in row])
    safe_name = re.sub(r"[^A-Za-z0-9_.-]+", "_", filename)[:120] or "agent_trace"
    return StreamingResponse(
        iter([buffer.getvalue()]),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{safe_name}"'},
    )


def _safe_task_token(task_id: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]+", "_", str(task_id))[:64] or "task"


async def _load_run_usage(db: AsyncSession, task_id: str, org_id: int) -> list[dict[str, Any]]:
    """按模型聚合 token_usage_records（成本事实来源；无记录时返回空列表）。"""
    rows = (
        await db.execute(
            select(
                TokenUsageRecord.model,
                func.coalesce(func.sum(TokenUsageRecord.input_tokens), 0),
                func.coalesce(func.sum(TokenUsageRecord.output_tokens), 0),
                func.coalesce(func.sum(TokenUsageRecord.cost_usd), 0),
                func.count(TokenUsageRecord.id),
                func.min(TokenUsageRecord.created_at),
                func.max(TokenUsageRecord.created_at),
            )
            .where(
                TokenUsageRecord.task_id == task_id,
                TokenUsageRecord.organization_id == org_id,
            )
            .group_by(TokenUsageRecord.model)
            .order_by(desc(func.coalesce(func.sum(TokenUsageRecord.cost_usd), 0)))
        )
    ).all()
    result: list[dict[str, Any]] = []
    for model, input_tokens, output_tokens, cost_usd, requests, first_at, last_at in rows:
        input_count = int(input_tokens or 0)
        output_count = int(output_tokens or 0)
        result.append(
            {
                "model": str(model or "unknown"),
                "input_tokens": input_count,
                "output_tokens": output_count,
                "total_tokens": input_count + output_count,
                "cost_usd": round(float(cost_usd or 0), 6),
                "requests": int(requests or 0),
                "first_at": _iso(first_at),
                "last_at": _iso(last_at),
            }
        )
    return result


def _read_run_llm_calls(
    task_id: str, limit: int
) -> tuple[list[dict[str, Any]], bool, list[dict[str, Any]]]:
    """读取调用级 JSONL（可选能力）；缺失/关闭/损坏时返回 ([], False, []) 优雅降级。

    返回值第三项是原始白名单记录（供 span 树复用，避免重复读文件）。
    """
    try:
        # tail=True：默认单文件 JSONL 下 max_lines 是"从头扫描"上限，全局日志
        # 增长后最近 run 会落在窗口外；尾部读取保证近期调用仍可见。窗口放大
        # 到目标行数的 5 倍（≤50k 行），给同一文件里其它 run 的穿插留余量。
        scan_lines = min(max(limit * 5, limit + 1), 50_000)
        records = read_llm_calls(task_id=task_id, max_lines=scan_lines, tail=True)
    except Exception:  # noqa: BLE001 — 可观测能力缺失不得让 trace 端点失败
        return [], False, []
    truncated = False
    calls: list[dict[str, Any]] = []
    span_records: list[dict[str, Any]] = []
    for record in records:
        try:
            input_tokens = int(record.get("tokens_in") or 0)
            output_tokens = int(record.get("tokens_out") or 0)
            tool_calls = int(record.get("tool_calls") or 0)
        except (TypeError, ValueError, OverflowError):
            # 半写/带外写入的 JSONL 行字段类型可能非法：跳过该行，绝不 500。
            continue
        latency = record.get("latency_ms")
        if isinstance(latency, bool) or not isinstance(latency, (int, float)):
            latency = None
        model = str(record.get("model") or "unknown")
        calls.append(
            {
                "ts": record.get("ts"),
                "model": model,
                "input_tokens": input_tokens,
                "output_tokens": output_tokens,
                "total_tokens": input_tokens + output_tokens,
                "cost_usd": round(float(_estimate_cost(model, input_tokens, output_tokens)), 6),
                "latency_ms": latency,
                "request_id": record.get("request_id"),
                "tool_calls": tool_calls,
                "prompt_hash": record.get("prompt_hash"),
                "error": mask_report_field(record.get("error")) if record.get("error") else None,
                "span_id": record.get("span_id"),
                "parent_span_id": record.get("parent_span_id"),
                "span_type": record.get("span_type"),
            }
        )
        span_records.append(record)
    truncated = len(calls) > limit
    # 超限时保留最近 limit 条（final synthesis 等尾段调用比最早的调用更值得看）。
    return calls[-limit:], truncated, span_records[-limit:]


def _sanitize_spans(nodes: list[Any]) -> list[dict[str, Any]]:
    """span 树脱敏投影：字段白名单 + error 走统一掩码，children 递归。"""
    sanitized: list[dict[str, Any]] = []
    for node in nodes:
        if not isinstance(node, dict):
            continue
        projected = {
            key: node.get(key)
            for key in (
                "span_id",
                "parent_span_id",
                "span_type",
                "ts",
                "model",
                "tokens_in",
                "tokens_out",
                "latency_ms",
                "tool_calls",
                "request_id",
                "prompt_hash",
                "prompt_id",
                "prompt_version",
                "prompt_label",
                "experiment_id",
            )
        }
        projected["error"] = mask_report_field(node.get("error")) if node.get("error") else None
        projected["children"] = _sanitize_spans(node.get("children") or [])
        sanitized.append(projected)
    return sanitized


def _sanitize_timeline(timeline: dict[str, Any]) -> dict[str, Any]:
    """结构化时间线脱敏：步骤只保留结构化元数据；query/goal/plan/findings/
    decisions/failures/result_summary 等可能含正文的字段一律不返回。"""
    raw_steps = timeline.get("steps")
    steps: list[dict[str, Any]] = []
    for step in raw_steps if isinstance(raw_steps, list) else []:
        if not isinstance(step, dict):
            continue
        steps.append(
            {
                "step_id": step.get("step_id"),
                "description": (
                    mask_report_field(step.get("description")) if step.get("description") else None
                ),
                "tool_used": step.get("tool_used"),
                "status": step.get("status"),
                "duration_ms": step.get("duration_ms"),
                "tokens_used": step.get("tokens_used"),
                "started_at": step.get("started_at"),
                "finished_at": step.get("finished_at"),
                "error": (mask_report_field(step.get("error")) if step.get("error") else None),
            }
        )
    return {
        "task_id": timeline.get("task_id"),
        "steps": steps,
        "steps_completed": timeline.get("steps_completed", len(steps)),
        "duration_ms": timeline.get("duration_ms"),
        "total_tokens": timeline.get("total_tokens"),
    }


async def _load_scoped_run(db: AsyncSession, org_id: int, task_id: str) -> AgentTask:
    """跨组织/不存在统一 404（不泄露任务归属）——不加载 query/snapshot 大字段。"""
    task = (
        await db.execute(
            select(AgentTask)
            .where(AgentTask.id == task_id, AgentTask.organization_id == org_id)
            .options(defer(AgentTask.context_snapshot), defer(AgentTask.query))
        )
    ).scalar_one_or_none()
    if task is None:
        raise NotFoundError("任务不存在")
    return task


@router.get(
    "/{org_id}/agent-runs",
    response_model=dict,
    summary="组织级 Agent Run 列表（Trace 与成本控制台）",
    description=(
        "批次五十：组织管理员分页查询本组织 Agent run，可按创建时间范围、状态、"
        "主模型、错误类型、task_id、会话过滤。默认每页 20、上限 50（超出按 50 "
        "收敛）。只返回 run 元数据与 token/成本聚合，不返回 query/回答正文。"
        "权限：目标组织管理员 + VIEW_ORGANIZATION；跨组织非成员统一 404。"
    ),
    dependencies=[
        Depends(_ensure_org_visible_or_404),
        Depends(
            permission_required([PermissionType.VIEW_ORGANIZATION], organization_id_param="org_id")
        ),
    ],
)
async def list_agent_runs(
    org_id: int,
    page: int = Query(1, ge=1, le=10_000, description="页码（从 1 开始；上限 10000）"),
    page_size: int = Query(
        AGENT_RUN_DEFAULT_PAGE_SIZE,
        ge=1,
        description="每页条数（默认 20，上限 50）",
    ),
    created_after: datetime | None = Query(None, description="创建时间下界（含）"),
    created_before: datetime | None = Query(None, description="创建时间上界（含）"),
    status: TaskStatus | None = Query(None, description="任务状态"),
    primary_model: str | None = Query(None, max_length=100, description="主模型精确过滤"),
    error_type: str | None = Query(None, max_length=50, description="错误类型精确过滤"),
    task_id: str | None = Query(None, max_length=64, description="task_id 精确过滤"),
    session_id: str | None = Query(None, max_length=36, description="会话 ID 精确过滤"),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    await require_org_admin(db, current_user, org_id)
    page_size = max(1, min(page_size, AGENT_RUN_MAX_PAGE_SIZE))
    conditions = _agent_run_conditions(
        org_id,
        created_after=created_after,
        created_before=created_before,
        status=status,
        primary_model=primary_model,
        error_type=error_type,
        task_id=task_id,
        session_id=session_id,
    )
    total = int(
        (await db.execute(select(func.count(AgentTask.id)).where(*conditions))).scalar_one() or 0
    )
    rows = (
        await db.execute(
            select(*_AGENT_RUN_COLUMNS)
            .where(*conditions)
            .order_by(desc(AgentTask.created_at), desc(AgentTask.id))
            .offset((page - 1) * page_size)
            .limit(page_size)
        )
    ).all()
    runs = [_agent_run_item(row) for row in rows]
    return {
        "success": True,
        "data": {
            "runs": runs,
            "total": total,
            "page": page,
            "page_size": page_size,
            "has_more": page * page_size < total,
        },
    }


@router.get(
    "/{org_id}/agent-runs/export",
    summary="导出组织级 Agent Run 列表 CSV（有界 ≤10000 行）",
    description=(
        "批次五十：与列表接口同过滤条件导出 CSV；最多 10000 行（禁止全表导出）。"
        "表头固定且不含 query/回答/密钥；导出动作写审计 agent_trace_export。"
    ),
    dependencies=[
        Depends(_ensure_org_visible_or_404),
        Depends(
            permission_required([PermissionType.VIEW_ORGANIZATION], organization_id_param="org_id")
        ),
    ],
)
async def export_agent_runs(
    org_id: int,
    created_after: datetime | None = Query(None),
    created_before: datetime | None = Query(None),
    status: TaskStatus | None = Query(None),
    primary_model: str | None = Query(None, max_length=100),
    error_type: str | None = Query(None, max_length=50),
    task_id: str | None = Query(None, max_length=64),
    session_id: str | None = Query(None, max_length=36),
    limit: int = Query(AGENT_RUN_EXPORT_MAX_ROWS, ge=1, description="最多导出行数（上限 10000）"),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    await require_org_admin(db, current_user, org_id)
    max_rows = min(limit, AGENT_RUN_EXPORT_MAX_ROWS)
    conditions = _agent_run_conditions(
        org_id,
        created_after=created_after,
        created_before=created_before,
        status=status,
        primary_model=primary_model,
        error_type=error_type,
        task_id=task_id,
        session_id=session_id,
    )
    rows = (
        await db.execute(
            select(*_AGENT_RUN_COLUMNS)
            .where(*conditions)
            .order_by(desc(AgentTask.created_at), desc(AgentTask.id))
            .limit(max_rows)
        )
    ).all()
    csv_rows = [
        (
            row.id,
            _status_value(row.status),
            row.total_tokens,
            row.cost_usd,
            row.primary_model,
            row.completed_steps,
            row.total_steps,
            _iso(row.created_at),
            _iso(row.completed_at),
            row.last_error_type,
        )
        for row in rows
    ]
    await audit_service.log_activity(
        user_id=current_user.id,
        action=AGENT_TRACE_EXPORT_ACTION,
        target_type="agent_run_list",
        target_id=str(org_id),
        detail=json.dumps({"rows": len(csv_rows), "bounded_limit": max_rows}),
    )
    filename = f"agent-runs-{org_id}-{datetime.now(UTC).strftime('%Y%m%d')}.csv"
    return _csv_response(_AGENT_RUN_CSV_HEADER, csv_rows, filename)


@router.get(
    "/{org_id}/agent-runs/{task_id}/trace",
    response_model=dict,
    summary="单次 Agent Run 的 Trace（时间线 + 调用级 token/成本 + 错误摘要）",
    description=(
        "批次五十：run 元数据 + 结构化步骤时间线（复用 ReplayEngine.format_timeline，"
        "脱敏后不返回 query/findings/decisions/result_summary）+ 按模型 token/成本 "
        "聚合 + LLM 调用级元数据（llm_call_log JSONL 可用时含 latency/request_id/"
        "span 层级；不可用时空列表优雅降级）+ 错误摘要。不返回 prompt/回答正文。"
        "权限：目标组织管理员 + VIEW_ORGANIZATION；跨组织非成员统一 404。"
    ),
    dependencies=[
        Depends(_ensure_org_visible_or_404),
        Depends(
            permission_required([PermissionType.VIEW_ORGANIZATION], organization_id_param="org_id")
        ),
    ],
)
async def get_agent_run_trace(
    org_id: int,
    task_id: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    await require_org_admin(db, current_user, org_id)
    task = await _load_scoped_run(db, org_id, task_id)

    timeline: dict[str, Any] | None = None
    try:
        replay_ctx = await _replay_engine.load(task_id, exact=True)
    except Exception:  # noqa: BLE001 — 回放后端故障按无回放降级
        replay_ctx = None
    if isinstance(replay_ctx, dict):
        try:
            timeline = _sanitize_timeline(_replay_engine.format_timeline(replay_ctx))
        except Exception:  # noqa: BLE001 — 畸形回放载荷按无回放降级
            timeline = None

    by_model = await _load_run_usage(db, task_id, org_id)
    if by_model:
        total_tokens: int | None = sum(item["total_tokens"] for item in by_model)
        total_cost: float | None = round(sum(float(item["cost_usd"]) for item in by_model), 6)
    else:
        # 无成本记录时退回 run 行上的聚合；历史行两列均为 NULL 时如实为 None，
        # 绝不把"未知成本"伪造成 $0。
        total_tokens = task.total_tokens
        total_cost = task.cost_usd
    if by_model:
        primary_model: str | None = sorted(
            by_model, key=lambda item: (-int(item["total_tokens"]), str(item["model"]))
        )[0]["model"]
    else:
        primary_model = task.primary_model

    calls, calls_truncated, call_records = await asyncio.to_thread(
        _read_run_llm_calls, task_id, AGENT_RUN_TRACE_MAX_CALLS
    )
    spans: list[dict[str, Any]] | None = None
    if call_records:
        try:
            spans = _sanitize_spans(build_trace_tree(call_records))
        except Exception:  # noqa: BLE001 — span 层级是可选增强
            spans = None

    error_summary = None
    if task.last_error_type or task.last_error:
        error_summary = {
            "error_type": task.last_error_type,
            "message": mask_report_field(task.last_error) if task.last_error else None,
        }

    # 批次七十四：子代理树 + 子任务成本汇总。结果摘要可能含答案内容，
    # trace 端点按既有口径不返回（只返回角色/状态/上下文模式/成本/耗时）。
    subagent_rows = await subagent_rows_for_parent(db, org_id, task_id)
    subagent_projections = []
    for row in subagent_rows:
        item = project_subagent_row(row)
        item.pop("summary", None)
        subagent_projections.append(item)
    subagents = strip_subagent_summaries(project_subagent_tree(subagent_rows))

    return {
        "success": True,
        "data": {
            "run": _agent_run_item(task),
            "timeline": timeline,
            "has_replay": timeline is not None,
            "usage": {
                "total_tokens": total_tokens,
                "cost_usd": total_cost,
                "primary_model": primary_model,
                "by_model": by_model,
            },
            "llm_calls": calls,
            "llm_calls_source": "llm_call_log" if calls else "none",
            "llm_calls_truncated": calls_truncated,
            "spans": spans,
            "error_summary": error_summary,
            "subagents": subagents,
            "subagent_flat": subagent_projections,
            "subagent_usage": aggregate_subagent_rows(subagent_rows),
        },
    }


@router.get(
    "/{org_id}/agent-runs/{task_id}/trace/export",
    summary="导出单次 Agent Run 调用明细 CSV（有界 ≤10000 行）",
    description=(
        "批次五十：调用级明细 CSV（llm_call_log 可用时为逐调用行；否则退回按模型"
        "聚合行）。最多 10000 行；表头固定、不返回 prompt/回答/密钥；导出动作写"
        "审计 agent_trace_export。权限：目标组织管理员 + VIEW_ORGANIZATION；"
        "跨组织非成员统一 404。"
    ),
    dependencies=[
        Depends(_ensure_org_visible_or_404),
        Depends(
            permission_required([PermissionType.VIEW_ORGANIZATION], organization_id_param="org_id")
        ),
    ],
)
async def export_agent_run_trace(
    org_id: int,
    task_id: str,
    limit: int = Query(AGENT_RUN_EXPORT_MAX_ROWS, ge=1, description="最多导出行数（上限 10000）"),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    await require_org_admin(db, current_user, org_id)
    await _load_scoped_run(db, org_id, task_id)
    max_rows = min(limit, AGENT_RUN_EXPORT_MAX_ROWS)

    calls, _truncated, _records = await asyncio.to_thread(_read_run_llm_calls, task_id, max_rows)
    csv_rows: list[tuple[Any, ...]] = [
        (
            call.get("ts"),
            call.get("model"),
            call.get("input_tokens"),
            call.get("output_tokens"),
            call.get("total_tokens"),
            call.get("cost_usd"),
            call.get("latency_ms"),
            call.get("request_id"),
            call.get("tool_calls"),
            call.get("error"),
        )
        for call in calls
    ]
    if not csv_rows:
        by_model = await _load_run_usage(db, task_id, org_id)
        csv_rows = [
            (
                item.get("last_at"),
                item.get("model"),
                item.get("input_tokens"),
                item.get("output_tokens"),
                item.get("total_tokens"),
                item.get("cost_usd"),
                None,
                None,
                None,
                None,
            )
            for item in by_model
        ]
    csv_rows = csv_rows[:max_rows]
    await audit_service.log_activity(
        user_id=current_user.id,
        action=AGENT_TRACE_EXPORT_ACTION,
        target_type="agent_task",
        target_id=str(task_id),
        detail=json.dumps({"rows": len(csv_rows), "bounded_limit": max_rows}),
    )
    filename = f"agent-trace-{_safe_task_token(task_id)}.csv"
    return _csv_response(_AGENT_TRACE_CSV_HEADER, csv_rows, filename)


# ── 多 Agent 编排：团队模板 + 持久子任务（批次七十四）──────────────────────
# 路径：/api/v1/organizations/{org_id}/agent-team-templates[/{id}]
#       /api/v1/organizations/{org_id}/agent-runs/{task_id}/subagents[/recover]
# 权限：组织管理员 + per-org VIEW_ORGANIZATION；跨组织统一 404。
# API Key：读 chat:read、写 chat:write（缺失 scope → 403，全局 default-deny）。
# 数据边界：trace 不返回子任务 task 原文/结果摘要；本组端点只返回角色/状态/
# context_mode/tokens/cost/latency 与脱敏错误。


class AgentTeamRolePayload(BaseModel):
    name: str = Field(min_length=1, max_length=64)
    instructions: str = Field(default="", max_length=8000)
    allowed_tools: list[str] = Field(default_factory=list, max_length=32)
    model: str | None = Field(default=None, max_length=100)
    context_mode: Literal["isolated", "summary", "shared"] = "isolated"


class AgentTeamTemplateCreate(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    description: str | None = Field(default=None, max_length=500)
    roles: list[AgentTeamRolePayload] = Field(min_length=1, max_length=16)


class AgentTeamTemplateUpdate(BaseModel):
    name: str | None = Field(default=None, max_length=100)
    description: str | None = Field(default=None, max_length=500)
    roles: list[AgentTeamRolePayload] | None = Field(default=None, max_length=16)


class SubagentTaskPayload(BaseModel):
    id: str = Field(min_length=1, max_length=64)
    task: str = Field(min_length=1, max_length=4000)
    role: str | None = Field(default=None, max_length=64)
    depends_on: list[str] = Field(default_factory=list, max_length=32)
    budget_tokens: int | None = Field(default=None, ge=1)


class SubagentPlanPayload(BaseModel):
    roles: list[AgentTeamRolePayload] = Field(default_factory=list, max_length=16)
    tasks: list[SubagentTaskPayload] = Field(default_factory=list, max_length=32)
    template_id: int | None = Field(default=None, ge=1)
    context: str = Field(default="", max_length=8000)
    failure_policy: Literal["continue", "fail"] = "continue"
    budget_tokens: int = Field(default=0, ge=0)


class SubagentRecoverPayload(BaseModel):
    budget_tokens: int = Field(default=0, ge=0)
    failure_policy: Literal["continue", "fail"] = "continue"


def _subagent_public_item(item: dict[str, Any], *, include_summary: bool) -> dict[str, Any]:
    projected = dict(item)
    if not include_summary:
        projected.pop("summary", None)
    projected.pop("task", None)
    return projected


def _children_usage(items: list[dict[str, Any]]) -> dict[str, Any]:
    """执行响应内的子任务成本汇总（不依赖请求 session 的旧事务快照）。"""
    total_tokens = 0
    total_cost = 0.0
    statuses: dict[str, int] = {}
    by_role: dict[str, dict[str, Any]] = {}
    for item in items:
        status = str(item.get("status") or "unknown")
        statuses[status] = statuses.get(status, 0) + 1
        tokens = int(item.get("total_tokens") or 0)
        cost = float(item.get("cost_usd") or 0.0)
        total_tokens += tokens
        total_cost += cost
        role = str(item.get("role") or "default")
        bucket = by_role.setdefault(role, {"role": role, "runs": 0, "tokens": 0, "cost_usd": 0.0})
        bucket["runs"] += 1
        bucket["tokens"] += tokens
        bucket["cost_usd"] = round(float(bucket["cost_usd"]) + cost, 6)
    return {
        "total_tokens": total_tokens,
        "cost_usd": round(total_cost, 6),
        "runs": len(items),
        "statuses": statuses,
        "by_role": sorted(by_role.values(), key=lambda entry: entry["role"]),
    }


async def _session_factory_for(db: AsyncSession):
    """从请求 session 派生独立 session 工厂（编排行使用短会话，不跨 LLM 调用）。"""
    from sqlalchemy.ext.asyncio import async_sessionmaker

    bind = getattr(db, "bind", None)
    if bind is None:  # pragma: no cover - 正常 AsyncSession 必有 bind
        from app.core import database as db_module

        return db_module.AsyncSessionLocal
    return async_sessionmaker(bind, expire_on_commit=False)


async def _orchestrator_for_run(
    db: AsyncSession,
    org_id: int,
    task_id: str,
    payload: SubagentPlanPayload | SubagentRecoverPayload | None,
    *,
    failure_policy: str,
    budget_tokens: int,
) -> MultiAgentOrchestrator:
    from app.dependencies import get_rag_pipeline

    client = get_rag_pipeline().openai_client
    if client is None:
        raise ServiceUnavailableError("LLM 客户端未配置，无法启动多 Agent 子任务")
    factory = await _session_factory_for(db)
    # 评审 F1：API 启动/恢复的子任务同样必须继承组织工具白名单；否则角色
    # 工具集只与子代理 universe 取交集，会绕过组织策略放大权限。
    try:
        parent_tool_whitelist = await organization_settings_service.get_tool_whitelist(db, org_id)
    except Exception:  # noqa: BLE001 — 与 AgentService 同口径：策略读取失败 fail-open
        logger.warning("组织工具白名单读取失败（子任务按未设置处理）")
        parent_tool_whitelist = None

    async def _cancel_check() -> bool:
        # 评审 F2：live cancel 只写 Redis 协作取消旗，DB 状态要在 run 收敛后
        # 才变 CANCELLED；两者必须都查，否则活跃父 run 的取消传不到子任务。
        try:
            from app.agent import checkpoint

            if await checkpoint.is_cancel_requested(task_id):
                return True
        except Exception:  # noqa: BLE001 — 取消通道抖动按 DB 状态继续判断
            logger.warning("取消旗读取失败（按 DB 状态继续判断）")
        status = (
            await db.execute(
                select(AgentTask.status).where(
                    AgentTask.id == task_id, AgentTask.organization_id == org_id
                )
            )
        ).scalar_one_or_none()
        # 释放只读事务：SQLite 下长读事务会阻塞编排写连接。
        await db.rollback()
        return status == TaskStatus.CANCELLED

    return MultiAgentOrchestrator(
        parent_run_id=task_id,
        organization_id=org_id,
        user_id=None,  # 由端点调用方在 orchestrator 创建后显式设置
        client=client,
        session_factory=factory,
        parent_tool_whitelist=parent_tool_whitelist,
        budget_tokens=budget_tokens,
        failure_policy=failure_policy,
        cancel_check=_cancel_check,
        parent_context=getattr(payload, "context", "") or "",
        audit_enabled=True,
    )


async def _subagents_response(db: AsyncSession, org_id: int, task_id: str) -> dict[str, Any]:
    rows = await subagent_rows_for_parent(db, org_id, task_id)
    return {
        "subagents": strip_subagent_summaries(project_subagent_tree(rows)),
        "flat": [
            _subagent_public_item(project_subagent_row(row), include_summary=False) for row in rows
        ],
        "usage": aggregate_subagent_rows(rows),
    }


@router.get(
    "/{org_id}/agent-team-templates",
    response_model=dict,
    summary="组织级团队模板列表（多 Agent 角色定义）",
    description=(
        "批次七十四：列出本组织团队模板（角色 name/instructions/allowed_tools/"
        "model/context_mode）。组织管理员 + VIEW_ORGANIZATION；跨组织 404；"
        "API Key 需 chat:read。"
    ),
    dependencies=[
        Depends(_ensure_org_visible_or_404),
        Depends(require_scope("chat:read")),
    ],
)
async def list_agent_team_templates(
    org_id: int,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    await require_org_admin(db, current_user, org_id)
    return {"success": True, "data": {"templates": await list_templates(db, org_id)}}


@router.post(
    "/{org_id}/agent-team-templates",
    response_model=dict,
    summary="创建组织级团队模板",
    description=(
        "批次七十四：创建团队模板。角色工具白名单会在执行时与子代理安全工具集"
        "及父运行组织白名单取交集（模板本身不授予任何权限）。组织管理员 + "
        "VIEW_ORGANIZATION；跨组织 404；API Key 需 chat:write；同名 409。"
    ),
    dependencies=[
        Depends(_ensure_org_visible_or_404),
        Depends(require_scope("chat:write")),
    ],
)
async def create_agent_team_template(
    org_id: int,
    body: AgentTeamTemplateCreate,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    await require_org_admin(db, current_user, org_id)
    item = await create_template(db, org_id, current_user.id, body.model_dump())
    await audit_service.log_activity(
        user_id=current_user.id,
        action="agent_team_template_created",
        target_type="agent_team_template",
        target_id=str(item["id"]),
        detail=json.dumps({"organization_id": org_id, "roles": len(item["roles"])}),
    )
    return {"success": True, "data": {"template": item}}


@router.get(
    "/{org_id}/agent-team-templates/{template_id}",
    response_model=dict,
    summary="团队模板详情",
    description="批次七十四：组织管理员 + VIEW_ORGANIZATION；跨组织/不存在统一 404。",
    dependencies=[
        Depends(_ensure_org_visible_or_404),
        Depends(require_scope("chat:read")),
    ],
)
async def get_agent_team_template(
    org_id: int,
    template_id: int,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    await require_org_admin(db, current_user, org_id)
    from app.services.multi_agent_service import template_item

    row = await get_template(db, org_id, template_id)
    return {"success": True, "data": {"template": template_item(row)}}


@router.put(
    "/{org_id}/agent-team-templates/{template_id}",
    response_model=dict,
    summary="更新团队模板",
    description=(
        "批次七十四：部分更新（未提供字段保持原值）。组织管理员 + "
        "VIEW_ORGANIZATION；跨组织/不存在 404；同名 409；API Key 需 chat:write。"
    ),
    dependencies=[
        Depends(_ensure_org_visible_or_404),
        Depends(require_scope("chat:write")),
    ],
)
async def update_agent_team_template(
    org_id: int,
    template_id: int,
    body: AgentTeamTemplateUpdate,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    await require_org_admin(db, current_user, org_id)
    item = await update_template(db, org_id, template_id, body.model_dump(exclude_unset=True))
    await audit_service.log_activity(
        user_id=current_user.id,
        action="agent_team_template_updated",
        target_type="agent_team_template",
        target_id=str(template_id),
        detail=json.dumps({"organization_id": org_id, "roles": len(item["roles"])}),
    )
    return {"success": True, "data": {"template": item}}


@router.delete(
    "/{org_id}/agent-team-templates/{template_id}",
    response_model=dict,
    summary="删除团队模板",
    description=(
        "批次七十四：删除本组织模板；跨组织/不存在统一 404；"
        "组织管理员 + VIEW_ORGANIZATION；API Key 需 chat:write。"
    ),
    dependencies=[
        Depends(_ensure_org_visible_or_404),
        Depends(require_scope("chat:write")),
    ],
)
async def delete_agent_team_template(
    org_id: int,
    template_id: int,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    await require_org_admin(db, current_user, org_id)
    await delete_template(db, org_id, template_id)
    await audit_service.log_activity(
        user_id=current_user.id,
        action="agent_team_template_deleted",
        target_type="agent_team_template",
        target_id=str(template_id),
        detail=json.dumps({"organization_id": org_id}),
    )
    return {"success": True, "data": {"deleted": True}}


@router.get(
    "/{org_id}/agent-runs/{task_id}/subagents",
    response_model=dict,
    summary="父 run 的子代理树（角色/状态/上下文模式/成本）",
    description=(
        "批次七十四：返回子任务树（roots.children）+ 扁平列表 + 按角色/模型汇总。"
        "不返回子任务 task 原文与结果摘要。组织管理员 + VIEW_ORGANIZATION；"
        "跨组织/不存在统一 404；API Key 需 chat:read。"
    ),
    dependencies=[
        Depends(_ensure_org_visible_or_404),
        Depends(require_scope("chat:read")),
    ],
)
async def list_agent_subagent_runs(
    org_id: int,
    task_id: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    await require_org_admin(db, current_user, org_id)
    await _load_scoped_run(db, org_id, task_id)
    return {"success": True, "data": await _subagents_response(db, org_id, task_id)}


@router.post(
    "/{org_id}/agent-runs/{task_id}/subagents",
    response_model=dict,
    summary="为父 run 启动多 Agent DAG（角色 + 依赖 + 持久子任务）",
    description=(
        "批次七十四：按 roles/plan 执行子任务 DAG（无依赖并行、依赖等待；深度 ≤4、"
        "扇出 ≤8）；completed 子任务在重放时复用、不重复副作用。入口先做组织月度"
        "配额与父 run 共享 token 预算预检：预算已用尽 → 429 "
        "SUBAGENT_BUDGET_EXCEEDED（detail.used/budget）。failure_policy=fail 且子任务"
        "失败 → 409 SUBAGENT_FAILED；父 run 已取消 → 409 SUBAGENT_CANCELLED。"
        "组织管理员 + VIEW_ORGANIZATION；跨组织 404；API Key 需 chat:write。"
    ),
    dependencies=[
        Depends(_ensure_org_visible_or_404),
        Depends(require_scope("chat:write")),
    ],
)
async def start_agent_subagents(
    org_id: int,
    task_id: str,
    body: SubagentPlanPayload,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    await require_org_admin(db, current_user, org_id)
    await _load_scoped_run(db, org_id, task_id)
    await organization_settings_service.ensure_monthly_quota(
        db, org_id, user=current_user, request=request
    )
    existing_rows = await subagent_rows_for_parent(db, org_id, task_id)
    used_tokens = sum(int(row.tokens_in or 0) + int(row.tokens_out or 0) for row in existing_rows)
    if body.budget_tokens > 0 and used_tokens >= body.budget_tokens:
        raise SubagentBudgetExceededError(
            detail={"used": used_tokens, "budget": body.budget_tokens}
        )
    if body.template_id is not None:
        template = await get_template(db, org_id, body.template_id)
        roles = template_roles(template)
    else:
        try:
            roles = parse_roles([role.model_dump() for role in body.roles])
        except MultiAgentValidationError as exc:
            raise ValidationError(str(exc)) from exc
    if not roles:
        raise ValidationError("roles 不能为空（或提供 template_id）")
    if not body.tasks:
        raise ValidationError("tasks 不能为空")
    try:
        nodes = parse_task_nodes([task.model_dump() for task in body.tasks])
        plan = build_plan(nodes)
        validate_role_references(plan, roles)
    except MultiAgentValidationError as exc:
        raise ValidationError(str(exc)) from exc
    orchestrator = await _orchestrator_for_run(
        db,
        org_id,
        task_id,
        body,
        failure_policy=body.failure_policy,
        budget_tokens=body.budget_tokens,
    )
    if current_user is not None:
        orchestrator.user_id = int(current_user.id)
    # 释放请求 session 的只读事务：编排使用独立短会话执行/落库（SQLite 下
    # 长读事务会阻塞写；MySQL 下也避免跨 LLM 调用持有事务）。
    await db.commit()
    try:
        result = await orchestrator.run(plan, roles)
    except MultiAgentBudgetExceededError as exc:
        raise SubagentBudgetExceededError(detail={"used": exc.used, "budget": exc.budget}) from exc
    except MultiAgentCancelledError as exc:
        raise SubagentCancelledError() from exc
    except MultiAgentChildFailedError as exc:
        raise SubagentFailedError(
            detail={"failed": exc.failed, "failure_policy": body.failure_policy}
        ) from exc
    except MultiAgentValidationError as exc:
        raise ValidationError(str(exc)) from exc
    children = [_subagent_public_item(item, include_summary=False) for item in result.children]
    return {
        "success": True,
        "data": {
            "parent_run_id": task_id,
            "outcome": result.outcome,
            "children": children,
            "usage": _children_usage(children),
            "budget_exhausted": result.budget_exhausted,
            "budget_tokens": body.budget_tokens,
            "failure_policy": body.failure_policy,
            "depth": result.depth,
            "fanout": result.fanout,
            "failures": result.failures,
        },
    }


@router.post(
    "/{org_id}/agent-runs/{task_id}/subagents/recover",
    response_model=dict,
    summary="崩溃恢复：重跑 pending/running 子任务，已完成子任务不重复执行",
    description=(
        "批次七十四：从 agent_subagent_runs 的 role_json/depends_on_json 快照重建"
        "DAG；completed 行直接复用（不重复副作用），pending/running 行重新执行。"
        "批次八十起启动即持久化完整计划的全部节点（含从未领取的 pending 行），"
        "恢复不会丢失节点；批次八十前创建、缺少未领取节点行的旧运行无法补造。"
        "组织管理员 + VIEW_ORGANIZATION；跨组织 404；API Key 需 chat:write。"
    ),
    dependencies=[
        Depends(_ensure_org_visible_or_404),
        Depends(require_scope("chat:write")),
    ],
)
async def recover_agent_subagents(
    org_id: int,
    task_id: str,
    request: Request,
    body: SubagentRecoverPayload | None = None,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    await require_org_admin(db, current_user, org_id)
    await _load_scoped_run(db, org_id, task_id)
    rows = await subagent_rows_for_parent(db, org_id, task_id)
    if not rows:
        raise NotFoundError("没有可恢复的子任务")
    if body is None:
        body = SubagentRecoverPayload()
    nodes, roles = build_plan_from_rows(rows)
    try:
        plan = build_plan(nodes)
        validate_role_references(plan, roles)
    except MultiAgentValidationError as exc:
        raise ValidationError(str(exc)) from exc
    await organization_settings_service.ensure_monthly_quota(
        db, org_id, user=current_user, request=request
    )
    orchestrator = await _orchestrator_for_run(
        db,
        org_id,
        task_id,
        body,
        failure_policy=body.failure_policy,
        budget_tokens=body.budget_tokens,
    )
    orchestrator.user_id = int(current_user.id)
    await db.commit()
    try:
        result = await orchestrator.run(plan, roles)
    except MultiAgentBudgetExceededError as exc:
        raise SubagentBudgetExceededError(detail={"used": exc.used, "budget": exc.budget}) from exc
    except MultiAgentCancelledError as exc:
        raise SubagentCancelledError() from exc
    except MultiAgentChildFailedError as exc:
        raise SubagentFailedError(
            detail={"failed": exc.failed, "failure_policy": body.failure_policy}
        ) from exc
    children = [_subagent_public_item(item, include_summary=False) for item in result.children]
    return {
        "success": True,
        "data": {
            "parent_run_id": task_id,
            "outcome": result.outcome,
            "children": children,
            "usage": _children_usage(children),
            "budget_exhausted": result.budget_exhausted,
        },
    }


# ── 统一审批收件箱（批次五十六）─────────────────────────────────────────────
# 路径：/api/v1/organizations/{org_id}/approvals[/counts|/{approval_id}]
#
# 真源是批次五十三的 durable HITL 状态机（agent_tasks.context_snapshot），本组
# 端点只做**只读投影**：列表/详情/计数；决策仍复用 POST
# /api/v1/agent/tasks/{task_id}/approval（批量五十六仅放宽"组织管理员可应答
# 本组织他人审批"的授权，不复制记账/CAS 逻辑）。
#
# 可见性：平台管理员，或组织管理员 + VIEW_ORGANIZATION → 全组织；其余成员
# 只看自己发起的审批。跨组织/不存在统一 404；组织绑定 API Key 不得漂移。

ApprovalStatusQuery = Literal[
    "pending", "approved", "rejected", "decided", "expired", "cancelled", "all"
]


@router.get(
    "/{org_id}/approvals",
    response_model=dict,
    summary="组织级统一审批收件箱（只读列表）",
    description=(
        "批次五十六：跨会话/跨 Run 的 HITL 审批列表。默认 pending；支持 "
        "pending/approved/rejected/decided/expired/cancelled/all 过滤、分页"
        "（默认 50、上限 200；页码 offset 有界，深层翻页用 next_cursor）、"
        "task/session/tool/requester/时间过滤，按审批创建时间倒序。返回脱敏/"
        "截断的参数摘要（绝不含完整参数/密钥/query/回答/prompt）。组织管理员 "
        "+ VIEW_ORGANIZATION 可见全组织；普通成员只看自己的审批；跨组织/不存在"
        "统一 404。"
    ),
    dependencies=[
        Depends(_ensure_org_visible_or_404),
        Depends(require_scope("chat:read")),
    ],
)
async def list_organization_approvals(
    org_id: int,
    status: ApprovalStatusQuery = Query("pending", description="审批状态过滤"),
    page: int = Query(1, ge=1, le=10_000, description="页码（从 1 开始）"),
    page_size: int = Query(
        APPROVAL_DEFAULT_PAGE_SIZE,
        ge=1,
        description="每页条数（默认 50，上限 200，超出收敛）",
    ),
    cursor: str | None = Query(
        None,
        max_length=512,
        description="键集游标（上一页 next_cursor）；提供后忽略 page 偏移",
    ),
    task_id: str | None = Query(None, max_length=64, description="task_id 精确过滤"),
    session_id: str | None = Query(None, max_length=36, description="会话 ID 精确过滤"),
    tool_name: str | None = Query(None, max_length=128, description="工具名精确过滤"),
    requester_id: int | None = Query(None, ge=1, description="请求人过滤（普通成员只能看本人）"),
    created_after: datetime | None = Query(None, description="审批创建时间下界（含）"),
    created_before: datetime | None = Query(None, description="审批创建时间上界（含）"),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    after = _naive_utc(created_after)
    before = _naive_utc(created_before)
    if after is not None and before is not None and after > before:
        raise ValidationError("时间范围无效：created_after 不能晚于 created_before")
    org_wide = await is_org_approval_supervisor(db, current_user, org_id)
    scope = resolve_scope(current_user, org_id, org_wide=org_wide)
    try:
        data = await list_approvals(
            db,
            scope,
            actor_id=current_user.id,
            status_filter=status,
            page=page,
            page_size=min(page_size, APPROVAL_MAX_PAGE_SIZE),
            tool_name=tool_name,
            requester_id=requester_id,
            task_id=task_id,
            session_id=session_id,
            created_after=after,
            created_before=before,
            cursor=cursor,
        )
    except ValueError as exc:
        raise ValidationError(str(exc)) from exc
    return {"success": True, "data": data}


@router.get(
    "/{org_id}/approvals/counts",
    response_model=dict,
    summary="组织级审批角标计数（轻量轮询）",
    description=(
        "批次五十六：返回同一可见范围内的 pending_count（未过期、可操作）、"
        "pending_total（含过期残留）与 expired_count。供前端菜单角标有界频率"
        "轮询；普通成员只统计自己的审批，组织管理员统计全组织。跨组织 404。"
    ),
    dependencies=[
        Depends(_ensure_org_visible_or_404),
        Depends(require_scope("chat:read")),
    ],
)
async def get_organization_approval_counts(
    org_id: int,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    org_wide = await is_org_approval_supervisor(db, current_user, org_id)
    scope = resolve_scope(current_user, org_id, org_wide=org_wide)
    pending_total, pending_count = await pending_counts(db, scope)
    return {
        "success": True,
        "data": {
            "pending_count": pending_count,
            "pending_total": pending_total,
            "expired_count": max(0, pending_total - pending_count),
            "scope": "organization" if org_wide else "self",
        },
    }


@router.get(
    "/{org_id}/approvals/{approval_id}",
    response_model=dict,
    summary="组织级审批详情（只读、脱敏）",
    description=(
        "批次五十六：approval_id 形如 <task_id>:<args_hash>。返回与列表同形的"
        "脱敏摘要与关联 run 元数据；跨组织/不存在/无权查看统一 404（不泄露"
        "归属）。不返回 query/回答/prompt/完整参数。"
    ),
    dependencies=[
        Depends(_ensure_org_visible_or_404),
        Depends(require_scope("chat:read")),
    ],
)
async def get_organization_approval_detail(
    org_id: int,
    approval_id: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    org_wide = await is_org_approval_supervisor(db, current_user, org_id)
    scope = resolve_scope(current_user, org_id, org_wide=org_wide)
    item = await get_approval(db, scope, approval_id, actor_id=current_user.id)
    if item is None:
        raise NotFoundError("审批不存在或无权访问")
    return {"success": True, "data": item}


# ── 批次六十八：组织邀请（管理员）────────────────────────────────────────


class InvitationCreateRequest(BaseModel):
    email: EmailStr
    role: str = Field(default="member", max_length=20)

    @field_validator("email")
    @classmethod
    def validate_email_length(cls, v: EmailStr) -> EmailStr:
        if len(str(v)) > 100:
            raise ValueError("邮箱长度不能超过100位")
        return v


def _invitation_item(row) -> dict[str, Any]:
    return {
        "id": row.id,
        "email": row.email,
        "role": row.role,
        "status": invitation_status(row),
        "expires_at": row.expires_at.isoformat() if row.expires_at else None,
        "accepted_at": row.accepted_at.isoformat() if row.accepted_at else None,
        "revoked_at": row.revoked_at.isoformat() if row.revoked_at else None,
        "created_at": row.created_at.isoformat() if row.created_at else None,
    }


@router.post(
    "/{org_id}/invitations",
    response_model=dict,
    summary="邀请成员加入组织（管理员；重复邀请幂等重发）",
    dependencies=[Depends(_ensure_org_visible_or_404)],
)
async def create_organization_invitation(
    org_id: int,
    body: InvitationCreateRequest,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    await require_org_admin(db, current_user, org_id)
    await identity_rate_limit.enforce(
        "org_invite",
        str(org_id),
        limit=int(getattr(settings, "INVITATION_MAX_PER_HOUR", 30)),
        window_seconds=3600,
    )
    organization = (
        await db.execute(select(Organization).where(Organization.id == org_id))
    ).scalar_one_or_none()
    if organization is None:
        raise NotFoundError("组织不存在")
    row, raw_token, is_resend = await invitation_service.create_or_resend(
        db,
        organization_id=org_id,
        email=str(body.email),
        role=body.role,
        created_by=current_user.id,
    )
    await db.commit()

    locale = await email_service.user_locale(db, current_user.id)
    action_url = f"{email_service.frontend_base_url()}/accept-invitation?token={raw_token}"
    role_label = email_service.ROLE_LABELS[row.role][locale]
    outbox = await email_service.send_email(
        db,
        organization_id=org_id,
        recipient=row.email,
        template="org_invitation",
        locale=locale,
        context={
            "inviter_name": current_user.full_name or current_user.username,
            "org_name": organization.name,
            "role_label": role_label,
            "action_url": action_url,
            "expires_days": max(1, int(getattr(settings, "INVITATION_TTL_DAYS", 7))),
        },
    )
    await audit_service.log_activity(
        user_id=current_user.id,
        action="org_invitation_resent" if is_resend else "org_invitation_created",
        target_type="organization",
        target_id=str(org_id),
        detail=f"邀请 invitation_id={row.id}（role={row.role}；邮箱与令牌不写入审计）",
        request=request,
    )
    return {
        "success": True,
        "message": "邀请已重发" if is_resend else "邀请已发送",
        "data": {**_invitation_item(row), "email_queued": outbox is not None},
    }


@router.get(
    "/{org_id}/invitations",
    response_model=dict,
    summary="组织邀请列表（管理员）",
    dependencies=[Depends(_ensure_org_visible_or_404)],
)
async def list_organization_invitations(
    org_id: int,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    await require_org_admin(db, current_user, org_id)
    rows = await invitation_service.list_for_org(db, org_id)
    return {"success": True, "data": {"items": [_invitation_item(row) for row in rows]}}


@router.delete(
    "/{org_id}/invitations/{invitation_id}",
    response_model=dict,
    summary="撤销组织邀请（管理员）",
    dependencies=[Depends(_ensure_org_visible_or_404)],
)
async def revoke_organization_invitation(
    org_id: int,
    invitation_id: int,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    await require_org_admin(db, current_user, org_id)
    row = await invitation_service.revoke(db, org_id, invitation_id)
    await db.commit()
    await audit_service.log_activity(
        user_id=current_user.id,
        action="org_invitation_revoked",
        target_type="organization",
        target_id=str(org_id),
        detail=f"撤销邀请 invitation_id={row.id}",
        request=request,
    )
    return {"success": True, "message": "邀请已撤销", "data": _invitation_item(row)}

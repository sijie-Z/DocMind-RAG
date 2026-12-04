"""
DocMind 文档问答与合同核验平台 - 组织管理端点
"""

from typing import Any

from fastapi import APIRouter, Depends, Query
from sqlalchemy import and_, delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1.endpoints.knowledge_sources import require_connector_enabled
from app.api.v1.endpoints.notifications import create_notification
from app.core.config import settings
from app.core.database import get_db
from app.core.security import (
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
    ValidationError,
)
from app.models.organization import Organization, user_organization
from app.models.rbac import PermissionType, user_organization_role_association
from app.models.user import User
from app.schemas.knowledge_source import ConnectorHealthOverviewResponse
from app.schemas.organization import OrganizationCreate, OrganizationUpdate
from app.scim import groups as scim_groups
from app.services.audit_service import audit_service
from app.services.connector_service import connector_service
from app.services.organization_service import organization_service
from app.services.permission_service import permission_service
from app.services.public_kb_analytics_service import get_series
from app.services.public_kb_service import PUBLICATION_INVALID, get_publication

router = APIRouter()


def _ensure_org_membership(current_user: User, org_id: int) -> None:
    """S1 安全加固：非超管必须属于目标组织，否则抛出 403。

    W0-1（ADR-001 D3）：权限依赖按 per-org 角色判定（权限只在该组织内成立），
    成员资格仍需在这里显式校验，二者缺一不可。
    """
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

    return {"success": True, "message": "成员已移除"}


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

"""SCIM Groups → 组织角色同步（批次二十六）。

映射来源是组织现有 SSO 配置的 ``group_role_mapping``（JSON：组名 →
``org_admin``/``user``），复用 ``sso_service.parse_group_role_mapping`` 的
解析与 fail-closed 语义，不引入第二套映射格式。

口径：

- **映射缺失/为空**：只同步组成员关系，**不改任何角色**。
- **映射非空**：每个受影响用户的组织角色 = 其所有 SCIM 组中映射到的最高
  角色；没有任何组命中时显式降为 ``user``。
- 角色写入唯一权威是 ``permission_service.set_org_admin``；``users.role``
  仅同步为展示标签（``admin``/``user``），绝不写 ``is_superuser``。
- 保护：组织 owner、平台超管、最后一名 active 组织管理员不会被降权；
  跳过该用户、继续同步其余用户，并把跳过计数交给调用方写审计。
"""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.time_utils import utcnow
from app.models.organization import Organization
from app.models.rbac import (
    ORG_ADMIN_ROLE_NAME,
    Role,
    user_organization_role_association,
)
from app.models.scim import OrganizationScimGroup, OrganizationScimGroupMember
from app.models.sso import (
    SSO_ROLE_ORG_ADMIN,
    SSO_ROLE_USER,
    OrganizationSsoConfig,
)
from app.models.user import User
from app.services import sso_service
from app.services.permission_service import permission_service


@dataclass
class RoleSyncResult:
    """一次角色同步的可审计计数（绝不含组名/邮箱/令牌）。"""

    mapping_enabled: bool = False
    affected: int = 0
    changed: int = 0
    skipped_owner: int = 0
    skipped_last_admin: int = 0
    skipped_superuser: int = 0

    @property
    def skipped(self) -> int:
        return self.skipped_owner + self.skipped_last_admin + self.skipped_superuser


async def load_group_role_mapping(db: AsyncSession, organization_id: int) -> dict[str, str]:
    """读取组织 SSO 映射；无配置/空/损坏一律空映射（= 不改角色）。"""
    raw = (
        await db.execute(
            select(OrganizationSsoConfig.group_role_mapping).where(
                OrganizationSsoConfig.organization_id == organization_id
            )
        )
    ).scalar_one_or_none()
    return sso_service.parse_group_role_mapping(raw)


def target_role_for_groups(group_names: list[str], mapping: dict[str, str]) -> str:
    """命中多个组时取最高角色；未命中显式 ``user``。"""
    target = SSO_ROLE_USER
    for group_name in group_names:
        if mapping.get(group_name) == SSO_ROLE_ORG_ADMIN:
            target = SSO_ROLE_ORG_ADMIN
    return target


async def _current_org_role(db: AsyncSession, user_id: int, organization_id: int) -> str:
    stmt = (
        select(user_organization_role_association.c.user_id)
        .join(Role, Role.id == user_organization_role_association.c.role_id)
        .where(
            user_organization_role_association.c.user_id == user_id,
            user_organization_role_association.c.organization_id == organization_id,
            Role.name == ORG_ADMIN_ROLE_NAME,
        )
    )
    return SSO_ROLE_ORG_ADMIN if (await db.execute(stmt)).first() is not None else SSO_ROLE_USER


async def _other_active_admin_count(db: AsyncSession, organization_id: int, user_id: int) -> int:
    """除该用户外，组织内仍有多少名 active OrgAdmin。"""
    stmt = (
        select(func.count())
        .select_from(user_organization_role_association)
        .join(User, User.id == user_organization_role_association.c.user_id)
        .join(Role, Role.id == user_organization_role_association.c.role_id)
        .where(
            user_organization_role_association.c.organization_id == organization_id,
            Role.name == ORG_ADMIN_ROLE_NAME,
            User.is_active.is_(True),
            User.id != user_id,
        )
    )
    return int((await db.execute(stmt)).scalar() or 0)


async def _group_names_by_user(
    db: AsyncSession, organization_id: int, user_ids: list[int]
) -> dict[int, list[str]]:
    if not user_ids:
        return {}
    result = await db.execute(
        select(
            OrganizationScimGroupMember.user_id,
            OrganizationScimGroup.display_name,
        )
        .join(
            OrganizationScimGroup,
            OrganizationScimGroup.id == OrganizationScimGroupMember.group_id,
        )
        .where(
            OrganizationScimGroupMember.user_id.in_(user_ids),
            OrganizationScimGroup.organization_id == organization_id,
        )
    )
    grouped: dict[int, list[str]] = {}
    for user_id, display_name in result.all():
        grouped.setdefault(int(user_id), []).append(display_name)
    return grouped


async def sync_roles_for_users(
    db: AsyncSession,
    organization: Organization,
    user_ids: list[int],
    mapping: dict[str, str] | None = None,
) -> RoleSyncResult:
    """按当前 SCIM 组成员关系重算受影响用户角色（只 flush，不 commit）。"""
    result = RoleSyncResult()
    ids = sorted({int(user_id) for user_id in user_ids})
    if not ids:
        return result
    if mapping is None:
        mapping = await load_group_role_mapping(db, organization.id)
    if not mapping:
        # 无映射：只同步组成员关系，不改角色（批次计划明确边界）。
        return result
    result.mapping_enabled = True

    # 并发组变更按组织串行化：锁住 organizations 行直到本请求事务提交，
    # 把「检查是否最后管理员 → 降权」串行化，避免两个并发请求各自看到
    # 对方仍是管理员而双双降权。SQLite 会忽略 FOR UPDATE（测试仍走顺序语义）。
    await db.execute(
        select(Organization.id).where(Organization.id == organization.id).with_for_update()
    )

    users = (await db.execute(select(User).where(User.id.in_(ids)))).scalars().all()
    groups_by_user = await _group_names_by_user(db, organization.id, ids)

    for user in users:
        if user.organization_id != organization.id:
            # 已调离组织的用户不由本组织组同步改写角色。
            continue
        result.affected += 1
        current_role = await _current_org_role(db, user.id, organization.id)
        target_role = target_role_for_groups(groups_by_user.get(user.id, []), mapping)
        if target_role == current_role:
            continue
        if bool(getattr(user, "is_superuser", False)):
            # 平台超管不受组同步影响（不降也不升），绝不写 is_superuser。
            result.skipped_superuser += 1
            continue
        if target_role == SSO_ROLE_USER:
            if organization.owner_id == user.id:
                result.skipped_owner += 1
                continue
            if current_role == SSO_ROLE_ORG_ADMIN and bool(user.is_active):
                if await _other_active_admin_count(db, organization.id, user.id) == 0:
                    result.skipped_last_admin += 1
                    continue

        await permission_service.set_org_admin(
            db,
            user.id,
            organization.id,
            enabled=(target_role == SSO_ROLE_ORG_ADMIN),
        )
        # users.role 只是展示标签；鉴权只认 OrgAdmin 关联。
        user.role = "admin" if target_role == SSO_ROLE_ORG_ADMIN else "user"
        user.updated_at = utcnow()
        result.changed += 1

    await db.flush()
    return result

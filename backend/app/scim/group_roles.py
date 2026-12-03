"""SCIM Groups → 组织角色同步（批次二十六 / 三十七）。

映射来源按优先级解析（批次三十七）：

1. 组织级 SCIM 设置 ``organization_scim_settings.group_role_mapping``（非空时）；
2. 回退到组织 SSO 配置的 ``group_role_mapping``（批次二十六行为）；
3. 都为空/不存在 → 只同步成员关系，**不改任何角色**。

两种来源都是同一 JSON 口径（组名 → ``org_admin``/``user``），复用
``sso_service.parse_group_role_mapping`` 的解析与 fail-closed 语义，不引入
第二套映射格式。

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

from sqlalchemy import select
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
from app.services import scim_settings_service, sso_service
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
    """按优先级读取映射：SCIM 设置 > SSO 配置 > 空（= 不改角色）。

    SCIM 设置行不存在、映射为空或 JSON 损坏时回退到 SSO 映射；SSO 侧同样
    损坏/为空则返回空映射。读取不取锁，不改变既有锁顺序（组织行 → 组成员 →
    角色关联 → 用户行）。
    """
    settings = await scim_settings_service.get_settings(db, organization_id)
    if settings is not None:
        scim_mapping = sso_service.parse_group_role_mapping(settings.group_role_mapping)
        if scim_mapping:
            return scim_mapping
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


def _org_lock_stmt(organization_id: int):
    """组织行锁（必须第一个取）：同时带出当前 owner_id。"""
    return (
        select(Organization.id, Organization.owner_id)
        .where(Organization.id == organization_id)
        .with_for_update()
    )


async def lock_organization_for_group_sync(db: AsyncSession, organization_id: int) -> None:
    """在写组/成员之前先取组织行锁（Groups 写端点的固定第一把锁）。

    组→角色同步必须在同一事务里先锁组织、再读成员/关联/用户；如果等成员行
    写完才在 sync 内取组织锁，会与组织成员转移路径（成员→关联→用户）形成
    反向锁序。所有 Groups 写端点统一在入口调用本函数；sync 内再次取同一行锁
    是同事务重入，不额外阻塞。
    """
    await db.execute(_org_lock_stmt(organization_id))


def _group_names_stmt(organization_id: int, user_ids: list[int]):
    """受影响用户的组成员读（锁定读，MySQL RR 下读到最新已提交版本）。"""
    return (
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
        .with_for_update()
    )


def _org_admin_rows_stmt(organization_id: int, role_id: int):
    """组织内全部 OrgAdmin 关联行（锁定读；不 JOIN User/Role 以免扩大锁范围）。"""
    return (
        select(user_organization_role_association.c.user_id)
        .where(
            user_organization_role_association.c.organization_id == organization_id,
            user_organization_role_association.c.role_id == role_id,
        )
        .with_for_update()
    )


def _users_for_sync_stmt(user_ids: list[int]):
    """角色决策所需的用户行（锁定读；is_active / primary org 必须是最新值）。"""
    return select(User).where(User.id.in_(user_ids)).with_for_update()


async def _locked_org_admin_ids(db: AsyncSession, organization_id: int) -> set[int]:
    """锁定并返回组织内 OrgAdmin 关联的 user id 集合（current read）。"""
    role_id = (
        await db.execute(select(Role.id).where(Role.name == ORG_ADMIN_ROLE_NAME))
    ).scalar_one_or_none()
    if role_id is None:
        return set()
    rows = await db.execute(_org_admin_rows_stmt(organization_id, int(role_id)))
    return {int(user_id) for user_id in rows.scalars().all()}


async def _group_names_by_user(
    db: AsyncSession, organization_id: int, user_ids: list[int]
) -> dict[int, list[str]]:
    if not user_ids:
        return {}
    result = await db.execute(_group_names_stmt(organization_id, user_ids))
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

    # 并发组变更按组织串行化。注意 MySQL 默认 REPEATABLE READ：拿到组织行锁后
    # 普通 SELECT 仍会复用事务快照，不能看到前一个提交者刚改的成员/角色。因此
    # 下面所有角色决策读取都必须用锁定读（current read），并保持固定顺序：
    # 组织行 → 组成员行 → 角色关联行 → 用户行，避免与组织成员转移路径的
    # 成员清理（成员 → 关联 → 用户）形成反向锁序而死锁。
    # SQLite 忽略 FOR UPDATE，单测只能覆盖顺序语义；RR 并发语义由 MySQL 集成
    # 环境验证（见 connector_service 先例）。
    org_row = (await db.execute(_org_lock_stmt(organization.id))).first()
    locked_owner_id = (
        int(org_row.owner_id)
        if org_row is not None and org_row.owner_id is not None
        else organization.owner_id
    )
    groups_by_user = await _group_names_by_user(db, organization.id, ids)
    admin_ids = await _locked_org_admin_ids(db, organization.id)
    lookup_ids = sorted(set(ids) | admin_ids)
    users = (await db.execute(_users_for_sync_stmt(lookup_ids))).scalars().all()
    users_by_id = {int(user.id): user for user in users}
    active_admin_ids = {
        user_id
        for user_id in admin_ids
        if user_id in users_by_id and bool(users_by_id[user_id].is_active)
    }

    for user_id in ids:
        user = users_by_id.get(user_id)
        if user is None or user.organization_id != organization.id:
            # 已调离组织的用户不由本组织组同步改写角色。
            continue
        result.affected += 1
        current_role = SSO_ROLE_ORG_ADMIN if user_id in admin_ids else SSO_ROLE_USER
        target_role = target_role_for_groups(groups_by_user.get(user_id, []), mapping)
        if target_role == current_role:
            continue
        if bool(getattr(user, "is_superuser", False)):
            # 平台超管不受组同步影响（不降也不升），绝不写 is_superuser。
            result.skipped_superuser += 1
            continue
        if target_role == SSO_ROLE_USER:
            if locked_owner_id == user.id:
                result.skipped_owner += 1
                continue
            if current_role == SSO_ROLE_ORG_ADMIN and bool(user.is_active):
                if not (active_admin_ids - {user_id}):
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
        if target_role == SSO_ROLE_ORG_ADMIN:
            if bool(user.is_active):
                active_admin_ids.add(user_id)
        else:
            active_admin_ids.discard(user_id)

    await db.flush()
    return result

"""组织级 SCIM 设置服务（批次三十七）。

SCIM Groups 的组→角色映射独立于 SSO：没有配置 SSO 的组织也能为 SCIM 组
配置角色。映射的解析/校验复用 ``sso_service`` 的 JSON 口径（组名 →
``org_admin``/``user``），不引入第二种格式：

- 写入口：``serialize_group_role_mapping`` 再校验一次（角色闭集、键长度/
  数量上限），空对象/``None`` 一律落 NULL（= 不启用 SCIM 映射）；
- 读取口径（由 ``app.scim.group_roles.load_group_role_mapping`` 实现优先级）：
  SCIM 设置非空映射 > SSO 配置映射 > 无映射（只同步成员、不改角色）。

本模块不持有令牌/秘密，也不做授权判定（API 层负责组织管理员 +
UPDATE_ORGANIZATION + 跨组织 404）。
"""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.time_utils import utcnow
from app.models.scim import OrganizationScimSettings
from app.services import sso_service


def settings_select(organization_id: int, *, for_update: bool = False):
    """设置行读取语句；``for_update=True`` 生成 MySQL current read（FOR UPDATE）。

    MySQL 默认 REPEATABLE READ：并发首建冲突后的普通 SELECT 仍复用事务快照，
    看不到赢家刚提交的行；解锁读（FOR UPDATE）才能看到最新已提交版本。
    """
    stmt = select(OrganizationScimSettings).where(
        OrganizationScimSettings.organization_id == organization_id
    )
    return stmt.with_for_update() if for_update else stmt


async def get_settings(db: AsyncSession, organization_id: int) -> OrganizationScimSettings | None:
    """读取组织 SCIM 设置；从未配置返回 ``None``（不抛 404）。"""
    return (await db.execute(settings_select(organization_id))).scalar_one_or_none()


async def get_settings_for_update(
    db: AsyncSession, organization_id: int
) -> OrganizationScimSettings | None:
    """解锁读（current read）：并发首建冲突后读取赢家已提交的行。"""
    return (
        await db.execute(settings_select(organization_id, for_update=True))
    ).scalar_one_or_none()


async def upsert_settings(
    db: AsyncSession,
    organization_id: int,
    mapping: dict[str, str] | None,
    *,
    updated_by: int,
) -> OrganizationScimSettings:
    """创建/更新设置；``mapping`` 经 SSO 同一口径校验后序列化。

    ``None``/空对象 → 存 NULL（映射禁用）。并发首建用 savepoint 兜底：唯一键
    冲突后必须用 ``FOR UPDATE`` 解锁读回读赢家行（普通 SELECT 在 MySQL RR 下
    仍看旧快照，会误判 None 并把 IntegrityError 冒泡成 500），随后改为更新。
    """
    serialized = sso_service.serialize_group_role_mapping(mapping)
    now = utcnow()
    row = await get_settings(db, organization_id)
    if row is None:
        try:
            async with db.begin_nested():
                row = OrganizationScimSettings(
                    organization_id=organization_id,
                    group_role_mapping=serialized,
                    updated_by=updated_by,
                    updated_at=now,
                )
                db.add(row)
                await db.flush()
        except IntegrityError:
            # current read：看到并发赢家已提交的行，绝不重复插入/丢写。
            row = await get_settings_for_update(db, organization_id)
            if row is None:  # pragma: no cover - 唯一键冲突后行必然存在
                raise
            row.group_role_mapping = serialized
            row.updated_by = updated_by
            row.updated_at = now
            await db.flush()
        return row

    row.group_role_mapping = serialized
    row.updated_by = updated_by
    row.updated_at = now
    await db.flush()
    return row

"""SCIM 2.0 组供应（批次二十六）：迁移 058。

本迁移**只**新增本批对象，幂等、单 head、MySQL 安全 downgrade：

- ``organization_scim_groups``：``(organization_id, display_name)`` 唯一、
  ``(organization_id, external_id)`` 唯一（MySQL 唯一索引允许多个 NULL）；
  ``organization_id`` 外键 ``ON DELETE CASCADE``；索引
  ``(organization_id, updated_at)``。displayName 是 SSO
  ``group_role_mapping`` 的映射键。
- ``organization_scim_group_members``：``(group_id, user_id)`` 唯一；
  ``group_id`` / ``user_id`` 外键均 ``ON DELETE CASCADE``；索引
  ``(user_id)``（重算某用户角色时的主查询路径）。

幂等 / 半应用（与 057 先例一致）：

- MySQL DDL 非事务。upgrade 按表实际存在性建表，并在建表后补齐可能因
  ``CREATE TABLE`` 与 ``CREATE INDEX`` 之间崩溃而缺失的非唯一索引；
- downgrade 只在对象存在时删除本批两表，绝不触碰其它表/列/索引。
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "058_scim_groups"
down_revision = "057_scim_provisioning"
branch_labels = None
depends_on = None

GROUPS = "organization_scim_groups"
MEMBERS = "organization_scim_group_members"

_GROUP_INDEXES = (
    ("ix_organization_scim_groups_org_updated", ("organization_id", "updated_at")),
)
_MEMBER_INDEXES = (("ix_organization_scim_group_members_user", ("user_id",)),)


def _tables() -> set[str]:
    return set(sa.inspect(op.get_bind()).get_table_names())


def _ensure_indexes(table: str, indexes: tuple[tuple[str, tuple[str, ...]], ...]) -> None:
    """补齐缺失的非唯一索引（幂等；列不全时跳过，避免半应用表误建索引）。"""
    inspector = sa.inspect(op.get_bind())
    existing = {index["name"] for index in inspector.get_indexes(table)}
    columns = {column["name"] for column in inspector.get_columns(table)}
    for name, index_columns in indexes:
        if name in existing:
            continue
        if all(column in columns for column in index_columns):
            op.create_index(name, table, list(index_columns))


def upgrade() -> None:
    tables = _tables()

    if GROUPS not in tables:
        op.create_table(
            GROUPS,
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
            sa.Column(
                "organization_id",
                sa.Integer(),
                sa.ForeignKey("organizations.id", ondelete="CASCADE"),
                nullable=False,
                comment="所属组织（SCIM 的租户边界）",
            ),
            sa.Column(
                "display_name",
                sa.String(length=255),
                nullable=False,
                comment="组名（SSO group_role_mapping 的键）",
            ),
            sa.Column(
                "external_id",
                sa.String(length=255),
                nullable=True,
                comment="IdP 侧稳定标识（组织内唯一）",
            ),
            sa.Column(
                "created_at",
                sa.DateTime(),
                nullable=False,
                server_default=sa.func.now(),
            ),
            sa.Column(
                "updated_at",
                sa.DateTime(),
                nullable=False,
                server_default=sa.func.now(),
            ),
            sa.UniqueConstraint(
                "organization_id",
                "display_name",
                name="uq_organization_scim_groups_org_display",
            ),
            sa.UniqueConstraint(
                "organization_id",
                "external_id",
                name="uq_organization_scim_groups_org_external",
            ),
        )
    _ensure_indexes(GROUPS, _GROUP_INDEXES)

    tables = _tables()
    if MEMBERS not in tables:
        op.create_table(
            MEMBERS,
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
            sa.Column(
                "group_id",
                sa.Integer(),
                sa.ForeignKey("organization_scim_groups.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column(
                "user_id",
                sa.Integer(),
                sa.ForeignKey("users.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.UniqueConstraint(
                "group_id",
                "user_id",
                name="uq_organization_scim_group_members_group_user",
            ),
        )
    _ensure_indexes(MEMBERS, _MEMBER_INDEXES)


def downgrade() -> None:
    tables = _tables()
    if MEMBERS in tables:
        op.drop_table(MEMBERS)
    if GROUPS in tables:
        op.drop_table(GROUPS)

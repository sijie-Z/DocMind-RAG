"""组织级 SCIM 设置（批次三十七）：迁移 063。

本迁移**只**创建 ``organization_scim_settings`` 一张表，幂等、单 head、MySQL
安全 downgrade（只删本表）：

- ``organization_id``：主键 + 唯一 FK → ``organizations.id`` ON DELETE CASCADE，
  每个组织至多一行；
- ``group_role_mapping``：TEXT NULL，JSON object（SCIM 组 displayName →
  ``org_admin``/``user``）；NULL 表示不启用 SCIM 映射（回退 SSO 映射）；
- ``updated_by``：FK → ``users.id`` ON DELETE SET NULL，最后更新者；
- ``updated_at``：DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP。

幂等 / 半应用：MySQL DDL 非事务，upgrade 先按表实际存在性判断，只建缺失表；
downgrade 同样只删本表，绝不触碰其它表/列。表创建本身在 MySQL 上是原子的，
无需逐列补齐。
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "063_scim_settings"
down_revision = "062_connector_s3"
branch_labels = None
depends_on = None

TABLE = "organization_scim_settings"


def _tables() -> set[str]:
    return set(sa.inspect(op.get_bind()).get_table_names())


def upgrade() -> None:
    if TABLE in _tables():
        return
    op.create_table(
        TABLE,
        sa.Column(
            "organization_id",
            sa.Integer(),
            sa.ForeignKey("organizations.id", ondelete="CASCADE"),
            primary_key=True,
            autoincrement=False,  # FK 主键由调用方提供；显式关闭 AUTO_INCREMENT
            comment="所属组织（同时也是唯一约束；删除组织时级联清理）",
        ),
        sa.Column(
            "group_role_mapping",
            sa.Text(),
            nullable=True,
            comment="JSON object：SCIM 组 displayName -> org_admin/user（NULL=不启用 SCIM 映射）",
        ),
        sa.Column(
            "updated_by",
            sa.Integer(),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
            comment="最后更新者（用户删除时置 NULL；不参与授权）",
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(),
            nullable=False,
            server_default=sa.func.now(),
            comment="最后更新时间（UTC）",
        ),
    )


def downgrade() -> None:
    if TABLE not in _tables():
        return
    op.drop_table(TABLE)

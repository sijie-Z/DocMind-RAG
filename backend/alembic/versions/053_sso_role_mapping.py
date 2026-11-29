"""企业 SSO 二阶段（批次二十一）：角色映射与 RP-initiated logout 配置。

在 ``organization_sso_configs`` 追加三列（不回填、不改写既有行）：

- ``role_claim``：从 ID token 读取 group/role 的 claim 名，默认 ``groups``；
- ``group_role_mapping``：JSON object，IdP group -> ``org_admin`` / ``user``；
  NULL/空对象 = 不启用映射（保持批次十九的 JIT 最小权限行为）；
- ``logout_enabled``：是否在本地登出后跳转 IdP ``end_session_endpoint``。

设计口径（与 047/048/051 先例一致）：

- DDL 带 ``server_default``：存量配置必须能立即被旧代码/新代码一致读取；
- MySQL DDL 非事务：upgrade/downgrade 均按列实际存在性幂等执行；
- downgrade 只删除本迁移追加的三列，不触碰 051 既有列/索引/约束。
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "053_sso_role_mapping"
down_revision = "052_knowledge_sources"
branch_labels = None
depends_on = None

TABLE = "organization_sso_configs"

# 顺序即 downgrade 的逆序删除顺序。
_COLUMNS = (
    (
        "role_claim",
        lambda: sa.Column(
            "role_claim",
            sa.String(length=64),
            nullable=False,
            server_default=sa.text("'groups'"),
            comment="ID token 中承载 IdP group/role 的 claim 名",
        ),
    ),
    (
        "group_role_mapping",
        lambda: sa.Column(
            "group_role_mapping",
            sa.Text(),
            nullable=True,
            comment="JSON object：IdP group -> org_admin/user（NULL=不启用）",
        ),
    ),
    (
        "logout_enabled",
        lambda: sa.Column(
            "logout_enabled",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("0"),
            comment="本地登出后是否跳转 IdP RP-initiated logout",
        ),
    ),
)


def _columns() -> set[str]:
    return {column["name"] for column in sa.inspect(op.get_bind()).get_columns(TABLE)}


def upgrade() -> None:
    existing = _columns()
    for name, factory in _COLUMNS:
        if name not in existing:
            op.add_column(TABLE, factory())


def downgrade() -> None:
    existing = _columns()
    for name, _factory in reversed(_COLUMNS):
        if name in existing:
            op.drop_column(TABLE, name)

"""组织预算阈值 / 告警 / 成本硬停（批次六十一）：迁移 076。

变更（全部幂等）：

- ``organization_settings`` 新增四列：
  * ``monthly_cost_quota_usd``：月度成本配额（USD，NULL=不限额）；
  * ``budget_warning_thresholds``：告警阈值百分比 JSON 数组（NULL=[80,100]）；
  * ``budget_alert_enabled``：告警开关（NULL/True=启用）；
  * ``budget_alert_recipients``：接收人 user id JSON 数组（NULL/空=组织管理员）。
- 新表 ``budget_alerts``：组织月度阈值告警；唯一约束
  ``(organization_id, period, threshold, kind)`` 是去重真源；只存用量/配额
  聚合快照，不含 prompt 或任何内容。
- ``token_usage_records`` 新增复合索引 ``(organization_id, created_at)``：
  月度组织聚合的索引查询路径（20k 行 P95 目标）。

downgrade 只回收本迁移新增的对象，不删除任何既有行。SQLite 用 batch 模式
重建表以保留既有数据；up/down 均可重放。
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "076_org_budget_alerts"
down_revision = "075_skill_drafts_scripts"
branch_labels = None
depends_on = None

SETTINGS = "organization_settings"
ALERTS = "budget_alerts"
TOKEN_USAGE = "token_usage_records"
USAGE_INDEX = "ix_token_usage_records_org_created"
ALERTS_ORG_INDEX = "ix_budget_alerts_organization_id"
ALERTS_DEDUPE = "uq_budget_alerts_dedupe"

SETTINGS_COLUMNS: dict[str, sa.Column] = {
    "monthly_cost_quota_usd": sa.Column(
        "monthly_cost_quota_usd",
        sa.Numeric(18, 6),
        nullable=True,
        comment="月度成本配额（USD）；NULL=不限额",
    ),
    "budget_warning_thresholds": sa.Column(
        "budget_warning_thresholds",
        sa.JSON(),
        nullable=True,
        comment="预算告警阈值百分比数组；NULL=[80,100]",
    ),
    "budget_alert_enabled": sa.Column(
        "budget_alert_enabled",
        sa.Boolean(),
        nullable=True,
        comment="预算告警开关；NULL/True=启用",
    ),
    "budget_alert_recipients": sa.Column(
        "budget_alert_recipients",
        sa.JSON(),
        nullable=True,
        comment="告警接收人 user id 数组；NULL/空=组织管理员",
    ),
}

ALERT_COLUMNS: list[sa.Column] = [
    sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True, nullable=False),
    sa.Column(
        "organization_id",
        sa.Integer(),
        sa.ForeignKey("organizations.id", ondelete="CASCADE"),
        nullable=False,
        comment="所属组织（租户根）",
    ),
    sa.Column("period", sa.String(length=7), nullable=False, comment="月度周期 YYYY-MM（UTC）"),
    sa.Column("threshold", sa.Integer(), nullable=False, comment="告警阈值（配额百分比，1-100）"),
    sa.Column("kind", sa.String(length=8), nullable=False, comment="配额类型：token / cost"),
    sa.Column(
        "status", sa.String(length=16), nullable=False, server_default="created", comment="告警状态"
    ),
    sa.Column(
        "used_value",
        sa.Numeric(20, 6),
        nullable=True,
        comment="触发时聚合用量快照（token 数或 USD）",
    ),
    sa.Column(
        "quota_value",
        sa.Numeric(20, 6),
        nullable=True,
        comment="触发时配额快照（token 数或 USD）",
    ),
    sa.Column(
        "created_at",
        sa.DateTime(timezone=True),
        nullable=False,
        server_default=sa.func.now(),
        comment="创建时间",
    ),
    sa.UniqueConstraint("organization_id", "period", "threshold", "kind", name=ALERTS_DEDUPE),
]


def _tables() -> set[str]:
    return set(sa.inspect(op.get_bind()).get_table_names())


def _columns(table: str) -> set[str]:
    return {column["name"] for column in sa.inspect(op.get_bind()).get_columns(table)}


def _index_names(table: str) -> set[str]:
    try:
        return {index["name"] for index in sa.inspect(op.get_bind()).get_indexes(table)}
    except Exception:  # pragma: no cover — 方言不支持 introspection
        return set()


def _unique_names(table: str) -> set[str]:
    try:
        return {
            constraint["name"]
            for constraint in sa.inspect(op.get_bind()).get_unique_constraints(table)
            if constraint.get("name")
        }
    except Exception:  # pragma: no cover — 方言不支持 introspection
        return set()


def _ensure_column(table: str, column: sa.Column) -> None:
    if table in _tables() and column.name not in _columns(table):
        op.add_column(table, column)


def upgrade() -> None:
    for column in SETTINGS_COLUMNS.values():
        _ensure_column(SETTINGS, column)

    if ALERTS not in _tables():
        op.create_table(ALERTS, *ALERT_COLUMNS)
    if ALERTS_ORG_INDEX not in _index_names(ALERTS):
        op.create_index(ALERTS_ORG_INDEX, ALERTS, ["organization_id"])

    if TOKEN_USAGE in _tables() and USAGE_INDEX not in _index_names(TOKEN_USAGE):
        op.create_index(USAGE_INDEX, TOKEN_USAGE, ["organization_id", "created_at"])


def downgrade() -> None:
    tables = _tables()

    if TOKEN_USAGE in tables and USAGE_INDEX in _index_names(TOKEN_USAGE):
        op.drop_index(USAGE_INDEX, table_name=TOKEN_USAGE)

    if ALERTS in tables:
        if ALERTS_ORG_INDEX in _index_names(ALERTS):
            op.drop_index(ALERTS_ORG_INDEX, table_name=ALERTS)
        op.drop_table(ALERTS)

    if SETTINGS in tables:
        existing = _columns(SETTINGS)
        with op.batch_alter_table(SETTINGS) as batch:
            for name in SETTINGS_COLUMNS:
                if name in existing:
                    batch.drop_column(name)

"""连接器同步失败告警（批次二十七）：迁移 059。

本迁移**只**给 ``knowledge_sources`` 增加本批两列，幂等、单 head、MySQL 安全
downgrade：

- ``alert_on_failure BOOLEAN NOT NULL DEFAULT 1``：每个数据源的失败告警开关
  （默认开；关闭后该源的失败同步不再通知组织管理员）。
- ``last_alert_at DATETIME NULL``：最近一次失败告警时间（naive UTC）。告警前
  用条件 UPDATE 抢占该列作为冷却窗口与并发去重判据。

幂等 / 半应用：MySQL DDL 非事务，upgrade 先按列实际存在性判断，只补缺失列；
downgrade 同样只删本批两列，绝不触碰 ``knowledge_sources`` 的其它列/索引。
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "059_connector_sync_alerts"
down_revision = "058_scim_groups"
branch_labels = None
depends_on = None

TABLE = "knowledge_sources"
ALERT_ON_FAILURE = "alert_on_failure"
LAST_ALERT_AT = "last_alert_at"


def _tables() -> set[str]:
    return set(sa.inspect(op.get_bind()).get_table_names())


def _columns() -> set[str]:
    return {column["name"] for column in sa.inspect(op.get_bind()).get_columns(TABLE)}


def upgrade() -> None:
    if TABLE not in _tables():
        return

    columns = _columns()
    if ALERT_ON_FAILURE not in columns:
        op.add_column(
            TABLE,
            sa.Column(
                ALERT_ON_FAILURE,
                sa.Boolean(),
                nullable=False,
                server_default=sa.text("1"),
                comment="同步失败时是否通知组织管理员（批次二十七）",
            ),
        )

    columns = _columns()
    if LAST_ALERT_AT not in columns:
        op.add_column(
            TABLE,
            sa.Column(
                LAST_ALERT_AT,
                sa.DateTime(),
                nullable=True,
                comment="最近一次失败告警时间（naive UTC；冷却判断）",
            ),
        )


def downgrade() -> None:
    if TABLE not in _tables():
        return

    columns = _columns()
    if LAST_ALERT_AT in columns:
        op.drop_column(TABLE, LAST_ALERT_AT)

    columns = _columns()
    if ALERT_ON_FAILURE in columns:
        op.drop_column(TABLE, ALERT_ON_FAILURE)

"""公开知识库访问/聊天分析（批次四十六）：迁移 065。

本迁移**只**创建一张聚合日统计表 ``kb_publication_daily_stats``：

- ``publication_id``：FK -> ``kb_publication.id``，``ON DELETE CASCADE``
  （发布是唯一生命周期主体；发布删除后统计随之清理，不阻塞删除路径）；
- ``day``：UTC 自然日（``DATE``）。与 ``publication_id`` 组成复合主键，
  同一发布同一天只有一行，写入走原子 upsert，不需要额外唯一约束；
- ``views`` / ``chat_requests`` / ``chat_messages``：``INT NOT NULL DEFAULT 0``；
  ``tokens``：``BIGINT NOT NULL DEFAULT 0``（公开聊天按实际 usage 累加，单日
  可能超过 INT 上限，故用 BIGINT）；
- ``day`` 单列索引：支撑 90 天保留清理与按日扫描。

隐私口径：表结构只存聚合计数，没有 IP / User-Agent / 访客标识 / query /
回答 / token 明文列——本迁移刻意不提供任何明细表。

幂等 / 半应用：MySQL DDL 非事务，upgrade 按表实际存在性判断；downgrade 只删
本迁移创建的表，绝不触碰 ``kb_publication`` 或其它表。
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "065_public_kb_analytics"
down_revision = "064_outbound_webhooks"
branch_labels = None
depends_on = None

TABLE = "kb_publication_daily_stats"


def _tables() -> set[str]:
    return set(sa.inspect(op.get_bind()).get_table_names())


def upgrade() -> None:
    if TABLE in _tables():
        return
    op.create_table(
        TABLE,
        sa.Column(
            "publication_id",
            sa.String(length=36),
            sa.ForeignKey("kb_publication.id", ondelete="CASCADE"),
            nullable=False,
            comment="所属发布 id（发布删除时级联清理）",
        ),
        sa.Column(
            "day",
            sa.Date(),
            nullable=False,
            comment="UTC 自然日（DATE；跨日边界固定为 UTC 00:00）",
        ),
        sa.Column(
            "views",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("0"),
            comment="成功的公开元数据读取次数（含 iframe/嵌入加载）",
        ),
        sa.Column(
            "chat_requests",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("0"),
            comment="成功的公开聊天请求次数（失败/限流/预算拒绝不计）",
        ),
        sa.Column(
            "chat_messages",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("0"),
            comment="成功问答交换的消息条数（访客 1 + 回答 1）",
        ),
        sa.Column(
            "tokens",
            sa.BigInteger(),
            nullable=False,
            server_default=sa.text("0"),
            comment="成功聊天实际消耗的 token（input + output）",
        ),
        sa.PrimaryKeyConstraint("publication_id", "day", name="pk_kb_publication_daily_stats"),
        sa.Index("ix_kb_publication_daily_stats_day", "day"),
    )


def downgrade() -> None:
    if TABLE in _tables():
        op.drop_table(TABLE)

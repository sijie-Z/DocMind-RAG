"""连接器运营加固（批次二十二）：同步锁与 item 重试计数。

在 ``knowledge_sources`` 追加三列（不回填、不改写既有行）：

- ``sync_lock_token``：一次 claim 的唯一令牌（成功 claim 时写入，释放时清空）；
- ``sync_lock_until``：锁到期时间（naive UTC；过期后允许其它进程重新 claim，
  覆盖进程崩溃来不及释放的场景）；
- ``last_sync_started_at``：最近一次同步开始时间（naive UTC，可观测）。

在 ``knowledge_source_items`` 追加 ``retry_count``（连续失败次数；成功归零），
并把 052 建表的 ``normalized_url`` VARCHAR(700) 扩宽到 2048，与
``CONNECTOR_MAX_URL_LENGTH`` 的默认值统一（URL 不再在 701 字符处被意外拒绝）。

设计口径（与 047/048/051/052/053 先例一致）：

- ``retry_count`` 带 ``server_default 0``：存量行升级后立即满足 NOT NULL；
- MySQL DDL 非事务：upgrade/downgrade 均按列实际存在性幂等执行；
- 列宽扩宽仅在 MySQL 执行（SQLite 不强制 VARCHAR 长度，跳过以免整表重建）；
  downgrade 仅在存量数据全部 <=700 时收窄，否则保留 2048（避免 Data too long）；
- downgrade 只删除本迁移追加的列/恢复本迁移变更的列宽，不触碰 052 既有列/索引/约束。
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "054_connector_ops"
down_revision = "053_sso_role_mapping"
branch_labels = None
depends_on = None

SOURCES = "knowledge_sources"
ITEMS = "knowledge_source_items"

# 表 -> 列（工厂），downgrade 逆序删除。
_COLUMNS = (
    (
        SOURCES,
        "sync_lock_token",
        lambda: sa.Column(
            "sync_lock_token",
            sa.String(length=64),
            nullable=True,
            comment="同步锁令牌（NULL=未锁定；原子 claim 写入）",
        ),
    ),
    (
        SOURCES,
        "sync_lock_until",
        lambda: sa.Column(
            "sync_lock_until",
            sa.DateTime(),
            nullable=True,
            comment="同步锁到期时间（naive UTC；过期可重新领取）",
        ),
    ),
    (
        SOURCES,
        "last_sync_started_at",
        lambda: sa.Column(
            "last_sync_started_at",
            sa.DateTime(),
            nullable=True,
            comment="最近一次同步开始时间（naive UTC）",
        ),
    ),
    (
        ITEMS,
        "retry_count",
        lambda: sa.Column(
            "retry_count",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("0"),
            comment="连续失败次数（成功归零）",
        ),
    ),
)


def _columns(table: str) -> set[str]:
    inspector = sa.inspect(op.get_bind())
    if table not in set(inspector.get_table_names()):
        return set()
    return {column["name"] for column in inspector.get_columns(table)}


def _type_length(table: str, column: str) -> int | None:
    inspector = sa.inspect(op.get_bind())
    if table not in set(inspector.get_table_names()):
        return None
    for existing in inspector.get_columns(table):
        if existing["name"] == column:
            return getattr(existing["type"], "length", None)
    return None


def upgrade() -> None:
    for table, name, factory in _COLUMNS:
        if name not in _columns(table):
            op.add_column(table, factory())
    # 052 建表时 normalized_url 是 VARCHAR(700)；与 2048 的配置上限统一。
    if op.get_bind().dialect.name == "mysql" and _type_length(ITEMS, "normalized_url") == 700:
        op.alter_column(
            ITEMS,
            "normalized_url",
            type_=sa.String(length=2048),
            existing_type=sa.String(length=700),
            existing_nullable=False,
        )


def downgrade() -> None:
    # 列宽回退：只有存量数据全部 <=700 时才收窄，避免 Data too long；
    # 否则保留 2048（宁可少回退一列宽，也不破坏数据）。
    if op.get_bind().dialect.name == "mysql" and _type_length(ITEMS, "normalized_url") == 2048:
        max_len = (
            op.get_bind()
            .execute(sa.text(f"SELECT COALESCE(MAX(CHAR_LENGTH(normalized_url)), 0) FROM {ITEMS}"))
            .scalar()
        )
        if int(max_len or 0) <= 700:
            op.alter_column(
                ITEMS,
                "normalized_url",
                type_=sa.String(length=700),
                existing_type=sa.String(length=2048),
                existing_nullable=False,
            )
    for table, name, _factory in reversed(_COLUMNS):
        if name in _columns(table):
            op.drop_column(table, name)

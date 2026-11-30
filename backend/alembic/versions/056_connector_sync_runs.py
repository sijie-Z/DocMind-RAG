"""连接器同步运行历史（批次二十四）：``knowledge_source_sync_runs`` 新表。

每个连接器数据源每次同步运行一行（含跳过与异常中断的终态），用于排障与
「上一次成功是什么时候 / 这次为什么失败 / 裁剪了几条 / 手动还是定时」。
本迁移**只建新表**，不改写 ``knowledge_sources`` / ``knowledge_source_items``
的任何列、索引或存量数据。

列/索引口径：

- ``source_id`` / ``organization_id`` 双外键 ``ON DELETE CASCADE``：组织/数据源
  删除时运行记录一并清理；``organization_id`` 是租户冗余键，供组织级查询。
- ``trigger`` VARCHAR(20) NOT NULL DEFAULT 'scheduled'：闭集 scheduled/manual
  （MySQL 保留字，SQLAlchemy 会按方言自动引用）。
- ``status`` VARCHAR(20) NOT NULL DEFAULT 'running'：闭集
  running/success/partial/failed/skipped。
- ``started_at`` / ``finished_at``：naive UTC；进行中行 ``finished_at`` 为 NULL。
- 计数列 ``ok`` / ``unchanged`` / ``failed`` / ``pruned`` 非空默认 0。
- ``error_code`` VARCHAR(64)：首个错误码或 skip 原因；
  ``error_summary`` VARCHAR(500)：错误码汇总（不含 URL/正文）。
- 索引 ``(source_id, started_at)``：单源倒序分页；``(organization_id, started_at)``：
  组织级查询/清理。

幂等 / MySQL 安全 downgrade（与 052/055 先例一致）：

- MySQL DDL 非事务：upgrade 按表实际存在性探测，表已存在则跳过建表；但 Alembic
  会把 ``create_table`` 内联索引拆成独立的 ``CREATE INDEX`` 语句——若进程在
  CREATE TABLE 与 CREATE INDEX 之间崩溃，表会永久缺索引。因此 upgrade 在建表
  （或表已存在）后都会检查两个索引，缺哪个补哪个（幂等；列不全时跳过以免误建）；
- downgrade 只在表存在时 ``drop_table``（索引随表删除；MySQL 不逐条 drop_index，
  避免 1553），不存在则跳过；绝不触碰其它表/列/索引。
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "056_connector_sync_runs"
down_revision = "055_connector_sitemap"
branch_labels = None
depends_on = None

RUNS = "knowledge_source_sync_runs"
SOURCES = "knowledge_sources"
ORGANIZATIONS = "organizations"

# 索引名 -> 列（与 create_table 内联定义保持一致）。
_RUN_INDEXES = (
    ("ix_knowledge_source_sync_runs_source_started", ("source_id", "started_at")),
    ("ix_knowledge_source_sync_runs_org_started", ("organization_id", "started_at")),
)


def _tables() -> set[str]:
    return set(sa.inspect(op.get_bind()).get_table_names())


def _ensure_indexes() -> None:
    """补齐缺失索引（幂等）：Alembic 会把 create_table 内联索引拆成独立 DDL。

    - 表已存在但缺索引（CREATE TABLE 与 CREATE INDEX 之间崩溃）时重建；
    - 列不全的半应用表跳过对应索引，避免 create_index 因缺列失败。
    """
    inspector = sa.inspect(op.get_bind())
    existing = {index["name"] for index in inspector.get_indexes(RUNS)}
    columns = {column["name"] for column in inspector.get_columns(RUNS)}
    for name, index_columns in _RUN_INDEXES:
        if name in existing:
            continue
        if all(column in columns for column in index_columns):
            op.create_index(name, RUNS, list(index_columns))


def upgrade() -> None:
    if RUNS in _tables():
        # 半应用/重复执行：表已存在，但仍需补齐可能缺失的索引。
        _ensure_indexes()
        return
    op.create_table(
        RUNS,
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("source_id", sa.String(length=36), nullable=False),
        sa.Column("organization_id", sa.Integer(), nullable=False),
        sa.Column(
            "trigger",
            sa.String(length=20),
            nullable=False,
            server_default="scheduled",
            comment="触发方式：scheduled/manual",
        ),
        sa.Column(
            "status",
            sa.String(length=20),
            nullable=False,
            server_default="running",
            comment="运行状态：running/success/partial/failed/skipped",
        ),
        sa.Column("started_at", sa.DateTime(), nullable=False, comment="开始时间（naive UTC）"),
        sa.Column("finished_at", sa.DateTime(), nullable=True, comment="结束时间（naive UTC）"),
        sa.Column(
            "ok", sa.Integer(), nullable=False, server_default=sa.text("0"), comment="成功计数"
        ),
        sa.Column(
            "unchanged",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("0"),
            comment="未变化计数",
        ),
        sa.Column(
            "failed",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("0"),
            comment="失败计数",
        ),
        sa.Column(
            "pruned",
            sa.Integer(),
            nullable=False,
            server_default=sa.text("0"),
            comment="下线（裁剪）计数",
        ),
        sa.Column(
            "error_code",
            sa.String(length=64),
            nullable=True,
            comment="首个错误码或 skip 原因",
        ),
        sa.Column(
            "error_summary",
            sa.String(length=500),
            nullable=True,
            comment="错误码汇总（不含 URL/正文）",
        ),
        sa.Column(
            "created_at",
            sa.DateTime(),
            nullable=False,
            server_default=sa.func.now(),
            comment="创建时间",
        ),
        sa.ForeignKeyConstraint(
            ["source_id"],
            [f"{SOURCES}.id"],
            name="fk_knowledge_source_sync_runs_source",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id"],
            [f"{ORGANIZATIONS}.id"],
            name="fk_knowledge_source_sync_runs_organization",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.Index("ix_knowledge_source_sync_runs_source_started", "source_id", "started_at"),
        sa.Index("ix_knowledge_source_sync_runs_org_started", "organization_id", "started_at"),
        comment="连接器数据源同步运行历史（每次运行一行）",
    )
    _ensure_indexes()


def downgrade() -> None:
    # 只删本迁移创建的表（索引随表删除），表不存在则跳过。
    if RUNS in _tables():
        op.drop_table(RUNS)

"""工作流执行深度（批次七十一）：迁移 081（单 head 080→081，全部幂等）。

新增/变更：

- ``workflow_executions``：``checkpoint_json``（调度快照）、``resume_token``
  （一次性恢复令牌）、``checkpoint_version``（快照格式版本）、
  ``parent_execution_id``（子流程执行关联，软引用）；执行状态新增
  paused/cancelled/rejected/timed_out（列类型不变）。
- ``workflow_node_runs``：单次节点运行记录；``(execution_id, node_id,
  attempt)`` 唯一——恢复/重试时重复插入被数据库拒绝，配合节点结果复用
  构成副作用幂等防线。
- 索引：执行状态列表、恢复令牌、父执行、节点运行按执行/状态查询。

所有 DDL 先 inspect；downgrade 只回收本迁移新增的对象，不触碰既有行。
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "081_workflow_execution_depth"
down_revision = "080_batch68_identity"
branch_labels = None
depends_on = None

EXECUTIONS = "workflow_executions"
NODE_RUNS = "workflow_node_runs"

EXECUTION_COLUMNS: tuple[sa.Column, ...] = (
    sa.Column("checkpoint_json", sa.JSON(), nullable=True, comment="调度检查点快照"),
    sa.Column(
        "resume_token",
        sa.String(128),
        nullable=True,
        comment="暂停恢复令牌（一次性；恢复后清空）",
    ),
    sa.Column(
        "checkpoint_version",
        sa.Integer(),
        nullable=True,
        comment="检查点格式版本",
    ),
    sa.Column(
        "parent_execution_id",
        sa.Integer(),
        nullable=True,
        comment="父执行 id（子流程执行关联；软引用）",
    ),
)

EXECUTION_INDEXES: tuple[tuple[str, list[str], bool], ...] = (
    ("ix_workflow_executions_status_created", ["status", "created_at", "id"], False),
    ("ix_workflow_executions_resume_token", ["resume_token"], False),
)


def _tables() -> set[str]:
    return set(sa.inspect(op.get_bind()).get_table_names())


def _columns(table: str) -> set[str]:
    try:
        return {column["name"] for column in sa.inspect(op.get_bind()).get_columns(table)}
    except Exception:  # pragma: no cover — 方言不支持 introspection
        return set()


def _index_names(table: str) -> set[str]:
    try:
        return {index["name"] for index in sa.inspect(op.get_bind()).get_indexes(table)}
    except Exception:  # pragma: no cover — 方言不支持 introspection
        return set()


def _create_node_runs_table(tables: set[str]) -> None:
    if NODE_RUNS in tables:
        return
    op.create_table(
        NODE_RUNS,
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True, nullable=False),
        sa.Column(
            "execution_id",
            sa.Integer(),
            sa.ForeignKey(f"{EXECUTIONS}.id"),
            nullable=False,
            comment="所属执行",
        ),
        sa.Column(
            "workflow_id", sa.Integer(), nullable=True, comment="工作流 id（冗余键，软引用）"
        ),
        sa.Column("node_id", sa.String(100), nullable=False, comment="节点 id"),
        sa.Column("node_type", sa.String(50), nullable=False, comment="节点类型"),
        sa.Column("attempt", sa.Integer(), nullable=False, comment="尝试序号（从 1 开始）"),
        sa.Column("status", sa.String(20), nullable=False, comment="running, completed, failed"),
        sa.Column("idempotency_key", sa.String(128), nullable=True, comment="副作用幂等键（预留）"),
        sa.Column("output_json", sa.JSON(), nullable=True, comment="节点输出快照"),
        sa.Column(
            "state_updates_json",
            sa.JSON(),
            nullable=True,
            comment="节点返回的 state 增量（恢复回放用）",
        ),
        sa.Column("error_message", sa.Text(), nullable=True, comment="错误信息"),
        sa.Column("started_at", sa.DateTime(), nullable=True, comment="开始时间"),
        sa.Column("completed_at", sa.DateTime(), nullable=True, comment="完成时间"),
        sa.Column("duration_ms", sa.Integer(), nullable=True, comment="耗时（毫秒）"),
        sa.Column("created_at", sa.DateTime(), nullable=False, comment="创建时间"),
        sa.UniqueConstraint(
            "execution_id",
            "node_id",
            "attempt",
            name="uq_workflow_node_runs_execution_node_attempt",
        ),
    )


def upgrade() -> None:
    tables = _tables()
    if EXECUTIONS in tables:
        existing = _columns(EXECUTIONS)
        for column in EXECUTION_COLUMNS:
            if column.name not in existing:
                op.add_column(EXECUTIONS, column)
        for name, columns, unique in EXECUTION_INDEXES:
            if name not in _index_names(EXECUTIONS):
                op.create_index(name, EXECUTIONS, list(columns), unique=unique)

    tables = _tables()
    _create_node_runs_table(tables)
    if NODE_RUNS in _tables():
        existing_indexes = _index_names(NODE_RUNS)
        for name, columns in (
            ("ix_workflow_node_runs_execution_status", ["execution_id", "status"]),
            ("ix_workflow_node_runs_execution_node", ["execution_id", "node_id"]),
        ):
            if name not in existing_indexes:
                op.create_index(name, NODE_RUNS, list(columns), unique=False)


def downgrade() -> None:
    # 先删子表（其外键引用 workflow_executions），再删执行记录新增列/索引。
    if NODE_RUNS in _tables():
        op.drop_table(NODE_RUNS)
    if EXECUTIONS in _tables():
        for name, *_rest in EXECUTION_INDEXES:
            if name in _index_names(EXECUTIONS):
                op.drop_index(name, table_name=EXECUTIONS)
        existing = _columns(EXECUTIONS)
        for column in reversed(EXECUTION_COLUMNS):
            if column.name in existing:
                op.drop_column(EXECUTIONS, column.name)

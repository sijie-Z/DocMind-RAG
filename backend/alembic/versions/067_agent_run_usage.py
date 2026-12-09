"""Agent run 成本聚合列 + 组织查询索引（批次五十）：迁移 067。

本迁移只给 ``agent_tasks`` 增加四个可空列，并创建三个组织维度的复合索引：

- ``total_tokens`` / ``cost_usd`` / ``primary_model`` / ``usage_by_model``：
  run 终态或人工暂停时由 ``token_usage_records`` 汇总写入；历史行保持 NULL
  （**不做回填**，前端如实显示「—」，绝不伪造历史成本）。
- ``ix_agent_tasks_org_created``（``organization_id, created_at, id``）：
  组织级 run 列表按时间排序 / 时间范围过滤（末尾 id 是分页 tiebreak，
  整条 ORDER BY 可走索引扫描）；
- ``ix_agent_tasks_org_status_created``（``organization_id, status, created_at,
  id``）：带状态过滤的列表查询；
- ``ix_agent_tasks_org_model_created``（``organization_id, primary_model,
  created_at, id``）：按模型过滤的列表查询。

与批次四十九的 ``ix_agent_tasks_user_org_created``（``user_id, organization_id,
created_at``）最左前缀不同（本迁移全部以 organization_id 打头），不重复。

MySQL DDL 不支持事务回滚（隐式提交），upgrade / downgrade 都按表上**实际
存在的列/索引名**判断（``sa.inspect(...)``），重复执行安全；downgrade 只删除
本迁移创建的对象，绝不触碰其它列/索引。
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "067_agent_run_usage"
down_revision = "066_perf_composite_indexes"
branch_labels = None
depends_on = None

# (列名, 类型) —— 全部可空；历史行不回填。
COLUMNS: tuple[tuple[str, sa.types.TypeEngine], ...] = (
    ("total_tokens", sa.Integer()),
    ("cost_usd", sa.Float()),
    ("primary_model", sa.String(length=100)),
    ("usage_by_model", sa.JSON()),
)

# (索引名, 列顺序) —— 末尾 id 是分页 tiebreak：列表固定 ORDER BY created_at
# DESC, id DESC，索引包含 id 才能整段走索引扫描（避免 MySQL filesort / SQLite
# 临时 B-tree）。
INDEXES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("ix_agent_tasks_org_created", ("organization_id", "created_at", "id")),
    (
        "ix_agent_tasks_org_status_created",
        ("organization_id", "status", "created_at", "id"),
    ),
    (
        "ix_agent_tasks_org_model_created",
        ("organization_id", "primary_model", "created_at", "id"),
    ),
)

TABLE = "agent_tasks"


def _existing_columns() -> set[str]:
    return {column["name"] for column in sa.inspect(op.get_bind()).get_columns(TABLE)}


def _existing_index_names() -> set[str]:
    return {index["name"] for index in sa.inspect(op.get_bind()).get_indexes(TABLE)}


def upgrade() -> None:
    existing_columns = _existing_columns()
    for name, column_type in COLUMNS:
        if name in existing_columns:
            continue
        op.add_column(TABLE, sa.Column(name, column_type, nullable=True))

    existing_indexes = _existing_index_names()
    for name, columns in INDEXES:
        if name in existing_indexes:
            continue
        op.create_index(name, TABLE, list(columns))


def downgrade() -> None:
    existing_indexes = _existing_index_names()
    for name, _columns in INDEXES:
        if name not in existing_indexes:
            continue
        op.drop_index(name, table_name=TABLE)

    existing_columns = _existing_columns()
    for name, _column_type in reversed(COLUMNS):
        if name not in existing_columns:
            continue
        op.drop_column(TABLE, name)

"""批次六十七性能索引：迁移 078（单 head 077→078，全部幂等）。

final_performance_audit.md 实测缺口与修复：

- ``prompt_experiments``：列表/计数按 ``(org, created_at DESC, id DESC)`` 稳定
  分页（100 experiments 也要 temp B-tree tiebreak），状态过滤按
  ``(org, status, created_at, id)``，创建人过滤按 ``(org, created_by, created_at)``；
- ``prompt_variant_runs``：详情/对比按变体取用例结果，20k runs 时 org 索引
  53.9ms vs 变体复合索引 4.0ms（13.4×），补 ``(variant_id, case_index, case_id)``；
- ``workspace_files``：列表过滤 ``(org, session, status)`` 后按 path 排序，
  补 ``(org, session, status, path)`` 消除 filesort；
- ``org_skill``：列表过滤 ``(org, status)`` 并按 updated_at 排序，补
  ``(org, status, updated_at)``；
- ``agent_tasks``：迁移 066/067 的复合索引此前未在 ORM 模型声明（测试
  create_all 库没有生产索引布局）。模型侧已补声明；这里再幂等确保存在，
  兼容手工/带外建库。该组索引归 066/067 所有，本迁移的 downgrade 不删除。

所有 ``create_index`` 都先 inspect 表/索引名，可重复执行；downgrade 只回收
本迁移新增的 6 个索引，不触碰既有表/行/索引。
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "078_batch67_perf_indexes"
down_revision = "077_prompt_playground"
branch_labels = None
depends_on = None

EXPERIMENTS = "prompt_experiments"
RUNS = "prompt_variant_runs"
WORKSPACE_FILES = "workspace_files"
ORG_SKILL = "org_skill"
AGENT_TASKS = "agent_tasks"

# 本迁移新建（downgrade 时回收）。
NEW_INDEXES: tuple[tuple[str, str, list[str]], ...] = (
    (
        EXPERIMENTS,
        "ix_prompt_experiments_org_created_id",
        ["organization_id", "created_at", "id"],
    ),
    (
        EXPERIMENTS,
        "ix_prompt_experiments_org_status_created_id",
        ["organization_id", "status", "created_at", "id"],
    ),
    (
        EXPERIMENTS,
        "ix_prompt_experiments_org_creator_created",
        ["organization_id", "created_by", "created_at"],
    ),
    (
        RUNS,
        "ix_prompt_variant_runs_variant_case_order",
        ["variant_id", "case_index", "case_id"],
    ),
    (
        WORKSPACE_FILES,
        "ix_workspace_files_org_session_status_path",
        ["organization_id", "session_id", "status", "path"],
    ),
    (
        ORG_SKILL,
        "ix_org_skill_org_status_updated",
        ["organization_id", "status", "updated_at"],
    ),
)

# 066/067 已拥有；模型批次六十七补声明，这里只幂等确保（downgrade 不删除）。
PREEXISTING_INDEXES: tuple[tuple[str, str, list[str]], ...] = (
    (
        AGENT_TASKS,
        "ix_agent_tasks_user_org_created",
        ["user_id", "organization_id", "created_at"],
    ),
    (
        AGENT_TASKS,
        "ix_agent_tasks_org_created",
        ["organization_id", "created_at", "id"],
    ),
    (
        AGENT_TASKS,
        "ix_agent_tasks_org_status_created",
        ["organization_id", "status", "created_at", "id"],
    ),
    (
        AGENT_TASKS,
        "ix_agent_tasks_org_model_created",
        ["organization_id", "primary_model", "created_at", "id"],
    ),
)


def _tables() -> set[str]:
    return set(sa.inspect(op.get_bind()).get_table_names())


def _index_names(table: str) -> set[str]:
    try:
        return {index["name"] for index in sa.inspect(op.get_bind()).get_indexes(table)}
    except Exception:  # pragma: no cover — 方言不支持 introspection
        return set()


def _ensure_index(table: str, name: str, columns: list[str], tables: set[str]) -> None:
    if table in tables and name not in _index_names(table):
        op.create_index(name, table, list(columns))


def upgrade() -> None:
    tables = _tables()
    for table, name, columns in NEW_INDEXES + PREEXISTING_INDEXES:
        _ensure_index(table, name, columns, tables)


def downgrade() -> None:
    tables = _tables()
    for table, name, _columns in reversed(NEW_INDEXES):
        if table in tables and name in _index_names(table):
            op.drop_index(name, table_name=table)

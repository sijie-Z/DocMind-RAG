"""多 Agent 编排深度（批次七十四）：持久子任务 + 团队模板。

新增 2 张表：

- ``agent_subagent_runs``：父 run 与子任务执行行。``(parent_run_id,
  child_task_id)`` 唯一——已完成子任务在父 run 恢复/重放时不再执行（副作用
  幂等边界）；``child_run_id`` 独立 trace/用量归因。``role_json`` /
  ``depends_on_json`` 保存执行快照，崩溃恢复无需重新规划。
- ``agent_team_templates``：组织级团队模板（角色定义 JSON），
  ``(organization_id, name)`` 唯一。

DDL 全部先 introspect 再创建；downgrade 只删除本迁移新增的表（子表先删），
重复 upgrade/downgrade 均安全。时间列是 naive UTC，无 server default；状态/
模式列默认值只在 ORM/调用侧，保证 Alembic 与 ``create_all`` 的列级 parity。
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "084_multi_agent_orchestration"
down_revision = "083_eval_platform"
branch_labels = None
depends_on = None

SUBAGENT_RUNS = "agent_subagent_runs"
TEAM_TEMPLATES = "agent_team_templates"

SUBAGENT_INDEXES: tuple[tuple[str, list[str]], ...] = (
    ("ix_agent_subagent_runs_parent_status", ["parent_run_id", "status"]),
    ("ix_agent_subagent_runs_org_created", ["organization_id", "created_at"]),
    ("ix_agent_subagent_runs_child_run", ["child_run_id"]),
)
TEMPLATE_INDEXES: tuple[tuple[str, list[str]], ...] = (
    ("ix_agent_team_templates_org_created", ["organization_id", "created_at"]),
)


def _tables() -> set[str]:
    return set(sa.inspect(op.get_bind()).get_table_names())


def _index_names(table: str) -> set[str]:
    try:
        return {index["name"] for index in sa.inspect(op.get_bind()).get_indexes(table)}
    except Exception:  # pragma: no cover - 方言不支持 introspection
        return set()


def _ensure_indexes(table: str, specs: tuple[tuple[str, list[str]], ...]) -> None:
    existing = _index_names(table)
    for name, columns in specs:
        if name not in existing:
            op.create_index(name, table, columns)


def _create_subagent_runs_table(tables: set[str]) -> None:
    if SUBAGENT_RUNS in tables:
        return
    op.create_table(
        SUBAGENT_RUNS,
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True, nullable=False),
        sa.Column(
            "organization_id",
            sa.Integer(),
            sa.ForeignKey("organizations.id"),
            nullable=False,
            comment="所属组织（必填；跨组织不可见）",
        ),
        sa.Column(
            "parent_run_id",
            sa.String(64),
            nullable=False,
            comment="父 AgentTask.id（软引用；父子 trace 关联键）",
        ),
        sa.Column(
            "child_task_id",
            sa.String(64),
            nullable=False,
            comment="计划内子任务节点 id；(parent_run_id, child_task_id) 唯一",
        ),
        sa.Column(
            "child_run_id",
            sa.String(36),
            nullable=False,
            comment="本次子执行 id（独立 trace/用量归因）",
        ),
        sa.Column("role", sa.String(64), nullable=True, comment="角色名；NULL=默认子代理"),
        sa.Column(
            "role_json", sa.JSON(), nullable=True, comment="角色定义快照（恢复用；不含密钥）"
        ),
        sa.Column(
            "task", sa.Text(), nullable=False, comment="子任务描述（仅执行/恢复用，trace 不返回）"
        ),
        sa.Column(
            "status",
            sa.String(20),
            nullable=False,
            comment="pending/running/completed/failed/cancelled/skipped",
        ),
        sa.Column(
            "context_mode",
            sa.String(20),
            nullable=False,
            comment="isolated/summary/shared",
        ),
        sa.Column("depth", sa.Integer(), nullable=False, comment="DAG 层级（根=1）"),
        sa.Column(
            "depends_on_json", sa.JSON(), nullable=True, comment="依赖节点 id 列表（恢复/展示用）"
        ),
        sa.Column("model", sa.String(100), nullable=True, comment="子执行模型"),
        sa.Column("budget_tokens", sa.Integer(), nullable=True, comment="本子任务 token 预算"),
        sa.Column("tokens_in", sa.Integer(), nullable=True, comment="输入 tokens"),
        sa.Column("tokens_out", sa.Integer(), nullable=True, comment="输出 tokens"),
        sa.Column("cost_usd", sa.Float(), nullable=True, comment="成本（USD）"),
        sa.Column("latency_ms", sa.Integer(), nullable=True, comment="耗时（ms）"),
        sa.Column(
            "result_summary",
            sa.Text(),
            nullable=True,
            comment="完成结果摘要（恢复时复用，不重跑已完成子任务）",
        ),
        sa.Column("error_type", sa.String(50), nullable=True, comment="失败/跳过类别"),
        sa.Column("error_message", sa.Text(), nullable=True, comment="脱敏错误信息"),
        sa.Column(
            "lease_owner",
            sa.String(64),
            nullable=True,
            comment="执行者标识（CAS 租约）",
        ),
        sa.Column(
            "lease_expires_at",
            sa.DateTime(),
            nullable=True,
            comment="租约到期时间（naive UTC）",
        ),
        sa.Column("started_at", sa.DateTime(), nullable=True),
        sa.Column("finished_at", sa.DateTime(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.UniqueConstraint(
            "parent_run_id",
            "child_task_id",
            name="uq_agent_subagent_runs_parent_child",
        ),
    )


def _create_team_templates_table(tables: set[str]) -> None:
    if TEAM_TEMPLATES in tables:
        return
    op.create_table(
        TEAM_TEMPLATES,
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True, nullable=False),
        sa.Column(
            "organization_id",
            sa.Integer(),
            sa.ForeignKey("organizations.id"),
            nullable=False,
            comment="所属组织（必填）",
        ),
        sa.Column("name", sa.String(100), nullable=False, comment="模板名称；同组织唯一"),
        sa.Column("description", sa.Text(), nullable=True, comment="描述"),
        sa.Column("roles_json", sa.JSON(), nullable=False, comment="角色定义数组（白名单字段）"),
        sa.Column(
            "created_by",
            sa.Integer(),
            sa.ForeignKey("users.id"),
            nullable=True,
            comment="创建者",
        ),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.UniqueConstraint("organization_id", "name", name="uq_agent_team_templates_org_name"),
    )


def upgrade() -> None:
    tables = _tables()
    _create_subagent_runs_table(tables)
    tables = _tables()
    _create_team_templates_table(tables)
    _ensure_indexes(SUBAGENT_RUNS, SUBAGENT_INDEXES)
    _ensure_indexes(TEAM_TEMPLATES, TEMPLATE_INDEXES)


def downgrade() -> None:
    tables = _tables()
    if SUBAGENT_RUNS in tables:
        op.drop_table(SUBAGENT_RUNS)
    if TEAM_TEMPLATES in tables:
        op.drop_table(TEAM_TEMPLATES)

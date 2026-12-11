"""Prompt Playground（批次六十三）：迁移 077。

新增三张表（全部幂等，单 head 076→077）：

- ``prompt_experiments``：实验头 + 固化用例快照（``dataset_json`` /
  ``dataset_hash`` / ``dataset_case_count``）+ 状态机
  （draft/running/completed/archived）；索引 ``(organization_id, created_at)``
  与 ``(organization_id, status)``。
- ``prompt_variants``：不可变提示词/模型变体快照；唯一
  ``(experiment_id, name)``，``experiment_id`` 索引。
- ``prompt_variant_runs``：变体 × 用例运行行；唯一
  ``(variant_id, case_id)``，索引 ``(variant_id, status)`` 与
  ``(organization_id, created_at)``。

downgrade 只回收本迁移新增的表，不触碰任何既有表/行；up/down 均可重放。
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "077_prompt_playground"
down_revision = "076_org_budget_alerts"
branch_labels = None
depends_on = None

EXPERIMENTS = "prompt_experiments"
VARIANTS = "prompt_variants"
RUNS = "prompt_variant_runs"
PROMOTIONS = "prompt_experiment_promotions"

EXP_ORG_CREATED_INDEX = "ix_prompt_experiments_org_created"
EXP_ORG_STATUS_INDEX = "ix_prompt_experiments_org_status"
VARIANTS_EXPERIMENT_INDEX = "ix_prompt_variants_experiment"
RUNS_VARIANT_STATUS_INDEX = "ix_prompt_variant_runs_variant_status"
RUNS_ORG_CREATED_INDEX = "ix_prompt_variant_runs_org_created"
PROMOTIONS_ORG_INDEX = "ix_prompt_experiment_promotions_org"


def _tables() -> set[str]:
    return set(sa.inspect(op.get_bind()).get_table_names())


def _index_names(table: str) -> set[str]:
    try:
        return {index["name"] for index in sa.inspect(op.get_bind()).get_indexes(table)}
    except Exception:  # pragma: no cover — 方言不支持 introspection
        return set()


def _ensure_index(table: str, name: str, columns: list[str]) -> None:
    if table in _tables() and name not in _index_names(table):
        op.create_index(name, table, columns)


def upgrade() -> None:
    tables = _tables()
    if EXPERIMENTS not in tables:
        op.create_table(
            EXPERIMENTS,
            sa.Column("id", sa.String(length=36), primary_key=True, nullable=False),
            sa.Column(
                "organization_id",
                sa.Integer(),
                sa.ForeignKey("organizations.id", ondelete="CASCADE"),
                nullable=False,
                comment="所属组织（租户隔离键）",
            ),
            sa.Column("name", sa.String(length=100), nullable=False, comment="实验名称"),
            sa.Column("description", sa.String(length=500), nullable=True, comment="实验说明"),
            sa.Column(
                "dataset_json",
                sa.JSON(),
                nullable=False,
                comment="创建时固化的用例快照（含 kind/cases）",
            ),
            sa.Column(
                "dataset_hash",
                sa.String(length=64),
                nullable=False,
                comment="用例快照的稳定内容哈希",
            ),
            sa.Column(
                "dataset_case_count",
                sa.Integer(),
                nullable=False,
                comment="用例条数（有界）",
            ),
            sa.Column(
                "status",
                sa.String(length=16),
                nullable=False,
                comment="draft/running/completed/archived",
            ),
            sa.Column(
                "created_by",
                sa.Integer(),
                sa.ForeignKey("users.id"),
                nullable=False,
                comment="创建人",
            ),
            sa.Column(
                "created_at",
                sa.DateTime(timezone=True),
                server_default=sa.func.now(),
                nullable=False,
                comment="创建时间",
            ),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=True, comment="更新时间"),
            sa.Column(
                "started_at",
                sa.DateTime(timezone=True),
                nullable=True,
                comment="最近一次运行开始时间",
            ),
            sa.Column(
                "completed_at",
                sa.DateTime(timezone=True),
                nullable=True,
                comment="最近一次运行完成时间",
            ),
            sa.Column("archived_at", sa.DateTime(timezone=True), nullable=True, comment="归档时间"),
            sa.Column(
                "archived_by",
                sa.Integer(),
                sa.ForeignKey("users.id"),
                nullable=True,
                comment="归档人",
            ),
            sa.Column(
                "run_owner",
                sa.String(length=128),
                nullable=True,
                comment="运行持有者标识（主机/进程）",
            ),
            sa.Column(
                "run_token",
                sa.String(length=36),
                nullable=True,
                comment="运行租约 token（条件认领生成）",
            ),
            sa.Column(
                "heartbeat_at",
                sa.DateTime(timezone=True),
                nullable=True,
                comment="运行心跳时间（启动对账据此判断租约是否超龄）",
            ),
        )
    _ensure_index(EXPERIMENTS, EXP_ORG_CREATED_INDEX, ["organization_id", "created_at"])
    _ensure_index(EXPERIMENTS, EXP_ORG_STATUS_INDEX, ["organization_id", "status"])

    if VARIANTS not in _tables():
        op.create_table(
            VARIANTS,
            sa.Column("id", sa.String(length=36), primary_key=True, nullable=False),
            sa.Column(
                "experiment_id",
                sa.String(length=36),
                sa.ForeignKey("prompt_experiments.id", ondelete="CASCADE"),
                nullable=False,
                comment="所属实验",
            ),
            sa.Column(
                "organization_id",
                sa.Integer(),
                sa.ForeignKey("organizations.id", ondelete="CASCADE"),
                nullable=False,
                comment="所属组织（与实验冗余）",
            ),
            sa.Column("name", sa.String(length=100), nullable=False, comment="变体名称"),
            sa.Column("prompt_text", sa.Text(), nullable=False, comment="提示词正文快照"),
            sa.Column(
                "prompt_template_id",
                sa.Integer(),
                sa.ForeignKey("prompt_templates.id", ondelete="SET NULL"),
                nullable=True,
                comment="来源提示词模板 id（可空=内联）",
            ),
            sa.Column(
                "prompt_template_version",
                sa.Integer(),
                nullable=True,
                comment="来源模板版本号快照",
            ),
            sa.Column(
                "prompt_template_scope",
                sa.String(length=16),
                nullable=True,
                comment="来源模板层级快照：system/organization/personal/inline",
            ),
            sa.Column("model", sa.String(length=128), nullable=False, comment="模型名"),
            sa.Column("params", sa.JSON(), nullable=False, comment="调用参数快照"),
            sa.Column(
                "created_by",
                sa.Integer(),
                sa.ForeignKey("users.id"),
                nullable=False,
                comment="创建人",
            ),
            sa.Column(
                "created_at",
                sa.DateTime(timezone=True),
                server_default=sa.func.now(),
                nullable=False,
                comment="创建时间",
            ),
            sa.UniqueConstraint("experiment_id", "name", name="uq_prompt_variants_experiment_name"),
        )
    _ensure_index(VARIANTS, VARIANTS_EXPERIMENT_INDEX, ["experiment_id"])

    if RUNS not in _tables():
        op.create_table(
            RUNS,
            sa.Column("id", sa.String(length=36), primary_key=True, nullable=False),
            sa.Column(
                "organization_id",
                sa.Integer(),
                sa.ForeignKey("organizations.id", ondelete="CASCADE"),
                nullable=False,
                comment="所属组织（租户隔离键）",
            ),
            sa.Column(
                "variant_id",
                sa.String(length=36),
                sa.ForeignKey("prompt_variants.id", ondelete="CASCADE"),
                nullable=False,
                comment="所属变体",
            ),
            sa.Column("case_id", sa.String(length=64), nullable=False, comment="用例 id（快照内）"),
            sa.Column("case_index", sa.Integer(), nullable=False, comment="用例快照内顺序"),
            sa.Column(
                "status", sa.String(length=16), nullable=False, comment="running/completed/failed"
            ),
            sa.Column("answer", sa.Text(), nullable=True, comment="模型答案"),
            sa.Column("citations", sa.JSON(), nullable=True, comment="答案引用身份列表"),
            sa.Column("latency_ms", sa.Integer(), nullable=True, comment="调用延迟（毫秒）"),
            sa.Column("tokens_in", sa.Integer(), nullable=True, comment="输入 token 数"),
            sa.Column("tokens_out", sa.Integer(), nullable=True, comment="输出 token 数"),
            sa.Column("cost_usd", sa.Numeric(18, 6), nullable=True, comment="估算成本（USD）"),
            sa.Column(
                "score_json",
                sa.JSON(),
                nullable=True,
                comment="评分：clause_hit / auto 指标 / manual 1–5",
            ),
            sa.Column("error_code", sa.String(length=64), nullable=True, comment="失败机器码"),
            sa.Column(
                "created_at",
                sa.DateTime(timezone=True),
                server_default=sa.func.now(),
                nullable=False,
                comment="创建时间",
            ),
            sa.Column(
                "completed_at",
                sa.DateTime(timezone=True),
                nullable=True,
                comment="完成时间",
            ),
            sa.UniqueConstraint(
                "variant_id", "case_id", name="uq_prompt_variant_runs_variant_case"
            ),
        )
    _ensure_index(RUNS, RUNS_VARIANT_STATUS_INDEX, ["variant_id", "status"])
    _ensure_index(RUNS, RUNS_ORG_CREATED_INDEX, ["organization_id", "created_at"])

    if PROMOTIONS not in _tables():
        op.create_table(
            PROMOTIONS,
            sa.Column("id", sa.String(length=36), primary_key=True, nullable=False),
            sa.Column(
                "organization_id",
                sa.Integer(),
                sa.ForeignKey("organizations.id", ondelete="CASCADE"),
                nullable=False,
                comment="所属组织（租户隔离键）",
            ),
            sa.Column(
                "experiment_id",
                sa.String(length=36),
                sa.ForeignKey("prompt_experiments.id", ondelete="CASCADE"),
                nullable=False,
                comment="实验 id",
            ),
            sa.Column(
                "variant_id",
                sa.String(length=36),
                sa.ForeignKey("prompt_variants.id", ondelete="CASCADE"),
                nullable=False,
                comment="变体 id",
            ),
            sa.Column(
                "template_id",
                sa.Integer(),
                sa.ForeignKey("prompt_templates.id", ondelete="SET NULL"),
                nullable=True,
                comment="提升后的模板 id",
            ),
            sa.Column("version", sa.Integer(), nullable=False, comment="提升后的模板版本号"),
            sa.Column(
                "created_new_template",
                sa.Boolean(),
                nullable=False,
                comment="是否新建了组织模板",
            ),
            sa.Column(
                "created_by",
                sa.Integer(),
                sa.ForeignKey("users.id"),
                nullable=False,
                comment="提升人",
            ),
            sa.Column(
                "created_at",
                sa.DateTime(timezone=True),
                server_default=sa.func.now(),
                nullable=False,
                comment="创建时间",
            ),
            sa.UniqueConstraint(
                "experiment_id",
                "variant_id",
                name="uq_prompt_experiment_promotions_exp_variant",
            ),
        )
    _ensure_index(PROMOTIONS, PROMOTIONS_ORG_INDEX, ["organization_id"])


def downgrade() -> None:
    tables = _tables()
    # 先删子表再删父表；SQLite 的 FK 开关与 MySQL 的约束顺序都满足。
    if PROMOTIONS in tables:
        op.drop_table(PROMOTIONS)
    if RUNS in tables:
        op.drop_table(RUNS)
    if VARIANTS in _tables():
        op.drop_table(VARIANTS)
    if EXPERIMENTS in _tables():
        op.drop_table(EXPERIMENTS)

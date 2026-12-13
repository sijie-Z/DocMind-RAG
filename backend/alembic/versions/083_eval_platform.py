"""通用评测平台（批次七十三）：数据集 / 标注队列 / 在线采样 / A-B 实验。

新增 7 张表：

- ``eval_datasets``：组织/个人作用域数据集，``(organization_id, owner_key, name)``
  唯一（owner_key=org 或创建者 user id）；
- ``eval_dataset_cases``：用例，``(dataset_id, case_key)`` 唯一；
- ``eval_annotations``：标注队列项，``(dataset_id, case_id)`` 唯一；认领不是
  数据库唯一约束（并发认领由条件 UPDATE ``annotator_id IS NULL`` 保证）；
- ``eval_online_samples``：脱敏后的在线样本，``(organization_id, payload_hash)``
  唯一去重；
- ``eval_experiments`` / ``eval_experiment_runs``：A/B 实验与逐
  ``(experiment_id, case_id, variant)`` 运行行唯一；
- ``eval_sampling_settings``：组织级采样开关/比例/条件/上限/保留期，org 唯一。

DDL 全部先 introspect 再创建；downgrade 只删除本迁移新增的表（子表先删），
重复 upgrade/downgrade 均安全。时间列是 naive UTC，无 server default；布尔/
状态列默认值只在 ORM 侧，保证 Alembic 与 ``create_all`` 的列级 parity。
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "083_eval_platform"
down_revision = "082_workflow_triggers"
branch_labels = None
depends_on = None

DATASETS = "eval_datasets"
CASES = "eval_dataset_cases"
ANNOTATIONS = "eval_annotations"
SAMPLES = "eval_online_samples"
SAMPLING_SETTINGS = "eval_sampling_settings"
EXPERIMENTS = "eval_experiments"
EXPERIMENT_RUNS = "eval_experiment_runs"

DATASET_INDEXES: tuple[tuple[str, list[str]], ...] = (
    ("ix_eval_datasets_org_scope_created", ["organization_id", "scope", "created_at"]),
)
CASE_INDEXES: tuple[tuple[str, list[str]], ...] = (
    ("ix_eval_dataset_cases_dataset_created", ["dataset_id", "created_at"]),
    ("ix_eval_dataset_cases_dataset_source", ["dataset_id", "source"]),
)
ANNOTATION_INDEXES: tuple[tuple[str, list[str]], ...] = (
    ("ix_eval_annotations_org_status_id", ["organization_id", "status", "id"]),
    ("ix_eval_annotations_annotator_status", ["annotator_id", "status"]),
)
SAMPLE_INDEXES: tuple[tuple[str, list[str]], ...] = (
    (
        "ix_eval_online_samples_org_status_captured",
        ["organization_id", "status", "captured_at"],
    ),
)
EXPERIMENT_INDEXES: tuple[tuple[str, list[str]], ...] = (
    ("ix_eval_experiments_org_created", ["organization_id", "created_at"]),
    ("ix_eval_experiments_dataset_created", ["dataset_id", "created_at"]),
)
EXPERIMENT_RUN_INDEXES: tuple[tuple[str, list[str]], ...] = (
    (
        "ix_eval_experiment_runs_experiment_variant_status",
        ["experiment_id", "variant", "status"],
    ),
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


def _create_datasets_table(tables: set[str]) -> None:
    if DATASETS in tables:
        return
    op.create_table(
        DATASETS,
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True, nullable=False),
        sa.Column(
            "organization_id",
            sa.Integer(),
            sa.ForeignKey("organizations.id"),
            nullable=False,
            comment="所属组织（必填）",
        ),
        sa.Column("name", sa.String(200), nullable=False, comment="数据集名称；同作用域唯一"),
        sa.Column("description", sa.Text(), nullable=True, comment="描述"),
        sa.Column("scope", sa.String(20), nullable=False, comment="scope: org/personal"),
        sa.Column(
            "owner_key",
            sa.String(40),
            nullable=False,
            comment="唯一性作用域键：org 或创建者 user id（个人数据集）",
        ),
        sa.Column(
            "created_by",
            sa.Integer(),
            sa.ForeignKey("users.id"),
            nullable=False,
            comment="创建者",
        ),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.UniqueConstraint(
            "organization_id", "owner_key", "name", name="uq_eval_datasets_org_owner_name"
        ),
    )


def _create_cases_table(tables: set[str]) -> None:
    if CASES in tables:
        return
    op.create_table(
        CASES,
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True, nullable=False),
        sa.Column(
            "dataset_id",
            sa.Integer(),
            sa.ForeignKey(DATASETS + ".id"),
            nullable=False,
            comment="所属数据集",
        ),
        sa.Column("case_key", sa.String(200), nullable=False, comment="数据集内唯一用例键"),
        sa.Column("input", sa.Text(), nullable=False, comment="用例输入"),
        sa.Column("expected_output", sa.Text(), nullable=True, comment="期望输出/金标（可为空）"),
        sa.Column("context_json", sa.JSON(), nullable=True, comment="参考上下文 JSON（可为空）"),
        sa.Column("metadata_json", sa.JSON(), nullable=True, comment="附加元数据 JSON（可为空）"),
        sa.Column("tags", sa.JSON(), nullable=True, comment="标签 JSON 数组"),
        sa.Column(
            "source",
            sa.String(20),
            nullable=False,
            comment="来源: golden/custom/online/badcase",
        ),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.UniqueConstraint("dataset_id", "case_key", name="uq_eval_dataset_cases_dataset_key"),
    )


def _create_annotations_table(tables: set[str]) -> None:
    if ANNOTATIONS in tables:
        return
    op.create_table(
        ANNOTATIONS,
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True, nullable=False),
        sa.Column(
            "organization_id",
            sa.Integer(),
            sa.ForeignKey("organizations.id"),
            nullable=False,
            comment="所属组织（必填）",
        ),
        sa.Column(
            "dataset_id",
            sa.Integer(),
            sa.ForeignKey(DATASETS + ".id"),
            nullable=False,
            comment="所属数据集",
        ),
        sa.Column(
            "case_id",
            sa.Integer(),
            sa.ForeignKey(CASES + ".id"),
            nullable=False,
            comment="数据集用例",
        ),
        sa.Column("run_id", sa.Integer(), nullable=True, comment="关联实验运行 id（软引用，可空）"),
        sa.Column(
            "sample_id", sa.Integer(), nullable=True, comment="关联在线样本 id（软引用，可空）"
        ),
        sa.Column(
            "annotator_id",
            sa.Integer(),
            sa.ForeignKey("users.id"),
            nullable=True,
            comment="认领/标注人；NULL=待认领",
        ),
        sa.Column("label", sa.String(100), nullable=True, comment="标注标签"),
        sa.Column("score", sa.Integer(), nullable=True, comment="人工分数（1-5）"),
        sa.Column("notes", sa.Text(), nullable=True, comment="标注备注"),
        sa.Column("status", sa.String(20), nullable=False, comment="pending/done/skip"),
        sa.Column("claimed_at", sa.DateTime(), nullable=True, comment="认领时间"),
        sa.Column("completed_at", sa.DateTime(), nullable=True, comment="完成/跳过时间"),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.UniqueConstraint("dataset_id", "case_id", name="uq_eval_annotations_dataset_case"),
    )


def _create_samples_table(tables: set[str]) -> None:
    if SAMPLES in tables:
        return
    op.create_table(
        SAMPLES,
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True, nullable=False),
        sa.Column(
            "organization_id",
            sa.Integer(),
            sa.ForeignKey("organizations.id"),
            nullable=False,
            comment="所属组织（必填）",
        ),
        sa.Column(
            "source",
            sa.String(20),
            nullable=False,
            comment="来源: run/chat/agent/workflow",
        ),
        sa.Column("source_ref", sa.String(100), nullable=True, comment="来源引用（运行/会话 id）"),
        sa.Column("sample_rate", sa.Float(), nullable=False, comment="采样比例 0-1"),
        sa.Column(
            "payload_hash",
            sa.String(64),
            nullable=False,
            comment="原始 payload 归一化 SHA-256（仅去重）",
        ),
        sa.Column(
            "payload_json",
            sa.JSON(),
            nullable=True,
            comment="脱敏后的 payload；绝不含原文密钥/PII",
        ),
        sa.Column(
            "redaction_count",
            sa.Integer(),
            nullable=False,
            comment="脱敏替换计数",
        ),
        sa.Column("status", sa.String(20), nullable=False, comment="pending/labeled/discarded"),
        sa.Column(
            "dataset_case_id",
            sa.Integer(),
            nullable=True,
            comment="推进后关联的数据集用例 id（软引用）",
        ),
        sa.Column(
            "annotation_id",
            sa.Integer(),
            nullable=True,
            comment="推进后关联的标注队列项 id（软引用）",
        ),
        sa.Column("captured_at", sa.DateTime(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.UniqueConstraint(
            "organization_id", "payload_hash", name="uq_eval_online_samples_org_hash"
        ),
    )


def _create_sampling_settings_table(tables: set[str]) -> None:
    if SAMPLING_SETTINGS in tables:
        return
    op.create_table(
        SAMPLING_SETTINGS,
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True, nullable=False),
        sa.Column(
            "organization_id",
            sa.Integer(),
            sa.ForeignKey("organizations.id"),
            nullable=False,
            comment="所属组织（必填）",
        ),
        sa.Column("enabled", sa.Boolean(), nullable=False, comment="采样开关；默认关闭"),
        sa.Column("sample_rate", sa.Float(), nullable=False, comment="采样比例 0-1"),
        sa.Column(
            "condition_json",
            sa.JSON(),
            nullable=True,
            comment="条件: {sources:[], min_chars, max_chars}",
        ),
        sa.Column("max_per_day", sa.Integer(), nullable=False, comment="每日最多采集条数"),
        sa.Column(
            "retention_days",
            sa.Integer(),
            nullable=False,
            comment="保留天数；过期样本标记 discarded",
        ),
        sa.Column("source", sa.String(20), nullable=False, comment="限定来源；any=全部"),
        sa.Column(
            "target_dataset_id",
            sa.Integer(),
            nullable=True,
            comment="默认推进目标数据集 id（软引用）",
        ),
        sa.Column(
            "updated_by",
            sa.Integer(),
            sa.ForeignKey("users.id"),
            nullable=True,
            comment="最后修改人",
        ),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.UniqueConstraint("organization_id", name="uq_eval_sampling_settings_org"),
    )


def _create_experiments_table(tables: set[str]) -> None:
    if EXPERIMENTS in tables:
        return
    op.create_table(
        EXPERIMENTS,
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True, nullable=False),
        sa.Column(
            "organization_id",
            sa.Integer(),
            sa.ForeignKey("organizations.id"),
            nullable=False,
            comment="所属组织（必填）",
        ),
        sa.Column(
            "dataset_id",
            sa.Integer(),
            sa.ForeignKey(DATASETS + ".id"),
            nullable=False,
            comment="评估数据集",
        ),
        sa.Column("name", sa.String(200), nullable=False, comment="实验名称"),
        sa.Column("config_a_json", sa.JSON(), nullable=False, comment="配置 A"),
        sa.Column("config_b_json", sa.JSON(), nullable=False, comment="配置 B"),
        sa.Column(
            "status",
            sa.String(20),
            nullable=False,
            comment="draft/running/completed/failed",
        ),
        sa.Column(
            "comparison_json",
            sa.JSON(),
            nullable=True,
            comment="最近一次对比聚合（无统计显著性承诺）",
        ),
        sa.Column("error_code", sa.String(50), nullable=True, comment="失败/预算终止错误码"),
        sa.Column(
            "created_by",
            sa.Integer(),
            sa.ForeignKey("users.id"),
            nullable=False,
            comment="创建者",
        ),
        sa.Column("started_at", sa.DateTime(), nullable=True, comment="开始时间"),
        sa.Column("finished_at", sa.DateTime(), nullable=True, comment="结束时间"),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
    )


def _create_experiment_runs_table(tables: set[str]) -> None:
    if EXPERIMENT_RUNS in tables:
        return
    op.create_table(
        EXPERIMENT_RUNS,
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True, nullable=False),
        sa.Column(
            "experiment_id",
            sa.Integer(),
            sa.ForeignKey(EXPERIMENTS + ".id"),
            nullable=False,
            comment="所属实验",
        ),
        sa.Column(
            "case_id",
            sa.Integer(),
            sa.ForeignKey(CASES + ".id"),
            nullable=False,
            comment="数据集用例",
        ),
        sa.Column("variant", sa.String(1), nullable=False, comment="变体: a/b"),
        sa.Column(
            "status",
            sa.String(20),
            nullable=False,
            comment="completed/failed/budget_exceeded",
        ),
        sa.Column("output", sa.Text(), nullable=True, comment="模型输出"),
        sa.Column(
            "metrics_json",
            sa.JSON(),
            nullable=True,
            comment="逐条指标（exact_match/contains_expected 等）",
        ),
        sa.Column("cost_usd", sa.Float(), nullable=True, comment="成本（USD）"),
        sa.Column("latency_ms", sa.Integer(), nullable=True, comment="延迟（ms）"),
        sa.Column("tokens_in", sa.Integer(), nullable=True, comment="输入 tokens"),
        sa.Column("tokens_out", sa.Integer(), nullable=True, comment="输出 tokens"),
        sa.Column("error_code", sa.String(50), nullable=True, comment="失败错误码"),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.UniqueConstraint(
            "experiment_id",
            "case_id",
            "variant",
            name="uq_eval_experiment_runs_experiment_case_variant",
        ),
    )


def upgrade() -> None:
    tables = _tables()
    _create_datasets_table(tables)
    tables = _tables()
    _create_cases_table(tables)
    tables = _tables()
    _create_annotations_table(tables)
    tables = _tables()
    _create_samples_table(tables)
    tables = _tables()
    _create_sampling_settings_table(tables)
    tables = _tables()
    _create_experiments_table(tables)
    tables = _tables()
    _create_experiment_runs_table(tables)

    _ensure_indexes(DATASETS, DATASET_INDEXES)
    _ensure_indexes(CASES, CASE_INDEXES)
    _ensure_indexes(ANNOTATIONS, ANNOTATION_INDEXES)
    _ensure_indexes(SAMPLES, SAMPLE_INDEXES)
    _ensure_indexes(EXPERIMENTS, EXPERIMENT_INDEXES)
    _ensure_indexes(EXPERIMENT_RUNS, EXPERIMENT_RUN_INDEXES)


def downgrade() -> None:
    tables = _tables()
    for table in (EXPERIMENT_RUNS, EXPERIMENTS, ANNOTATIONS, CASES):
        if table in tables:
            op.drop_table(table)
    for table in (SAMPLES, SAMPLING_SETTINGS, DATASETS):
        if table in tables:
            op.drop_table(table)

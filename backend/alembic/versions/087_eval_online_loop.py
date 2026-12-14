"""在线评测闭环（批次八十三）：迁移 087（单 head 086→087，全部幂等）。

新增：

- ``eval_online_samples`` 自动评委与幂等列：
  ``run_ref``（同一组织内唯一；NULL 可多行，兼容既有 admin 采样）、
  ``judged_score`` / ``score_json`` / ``judge_status`` / ``judge_annotator`` /
  ``judge_model`` / ``judge_cost_usd`` / ``judge_error`` / ``judged_at``。
- ``eval_sampling_settings`` 回归告警配置列（全部可空；NULL=关闭/默认）：
  ``regression_alert_enabled`` / ``regression_metric`` / ``regression_threshold`` /
  ``regression_min_samples`` / ``regression_window_hours`` / ``regression_baseline_hours``。
- 新表 ``eval_regression_alerts``：回归告警去重与聚合指标（
  ``(organization_id, dedupe_key)`` 唯一）。行内不含任何样本正文。
- ``token_usage_records.user_id`` 放宽为可空：系统级用量（公开 KB 自动评委）
  只归属组织、不归属任何个人用户（连带评审修复）。
- 索引：``ix_eval_online_samples_org_source_captured``、
  ``ix_eval_online_samples_org_judge_status``、
  ``ix_eval_regression_alerts_org_created`` 与唯一索引
  ``uq_eval_online_samples_org_run_ref``。

DDL 全部先 inspect 再执行；downgrade 只回收本迁移新增的对象，保留既有行。
时间列 naive UTC，默认值只在 ORM 侧（与 083 口径一致）。
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "087_eval_online_loop"
down_revision = "086_identity_reliability"
branch_labels = None
depends_on = None

SAMPLES = "eval_online_samples"
SETTINGS = "eval_sampling_settings"
ALERTS = "eval_regression_alerts"
USAGE = "token_usage_records"

SAMPLE_COLUMNS: tuple[sa.Column, ...] = (
    sa.Column(
        "run_ref",
        sa.String(150),
        nullable=True,
        comment="批次八十三：运行/消息唯一引用（生产采样幂等；NULL 不受唯一约束）",
    ),
    sa.Column(
        "judged_score",
        sa.Float(),
        nullable=True,
        comment="自动评委综合分（0-1）；失败/跳过为 NULL",
    ),
    sa.Column(
        "score_json",
        sa.JSON(),
        nullable=True,
        comment="自动评委逐维分数 JSON（faithfulness/relevancy/context_precision）",
    ),
    sa.Column(
        "judge_status",
        sa.String(20),
        nullable=True,
        comment="自动评委状态: judged/failed/skipped_budget；NULL=未评",
    ),
    sa.Column(
        "judge_annotator",
        sa.String(20),
        nullable=True,
        comment="评委来源: auto（人工评分在 EvalAnnotation）",
    ),
    sa.Column("judge_model", sa.String(128), nullable=True, comment="评委模型"),
    sa.Column("judge_cost_usd", sa.Float(), nullable=True, comment="评委调用成本（USD）"),
    sa.Column(
        "judge_error",
        sa.String(64),
        nullable=True,
        comment="评委失败/跳过错误码（不含正文）",
    ),
    sa.Column("judged_at", sa.DateTime(), nullable=True, comment="评委完成/失败/跳过时间"),
)

SETTINGS_COLUMNS: tuple[sa.Column, ...] = (
    sa.Column(
        "regression_alert_enabled",
        sa.Boolean(),
        nullable=True,
        comment="回归告警开关；NULL/False=关闭",
    ),
    sa.Column(
        "regression_metric",
        sa.String(30),
        nullable=True,
        comment="回归指标: auto_score/manual_score/completion_rate；NULL=auto_score",
    ),
    sa.Column(
        "regression_threshold",
        sa.Float(),
        nullable=True,
        comment="相对基线允许下降比例 0-1；NULL=0.1",
    ),
    sa.Column(
        "regression_min_samples",
        sa.Integer(),
        nullable=True,
        comment="触发告警所需最少样本数；NULL=5",
    ),
    sa.Column(
        "regression_window_hours",
        sa.Integer(),
        nullable=True,
        comment="新窗口小时数；NULL=24",
    ),
    sa.Column(
        "regression_baseline_hours",
        sa.Integer(),
        nullable=True,
        comment="基线窗口小时数；NULL=168",
    ),
)

SAMPLE_INDEXES: tuple[tuple[str, list[str], bool], ...] = (
    ("uq_eval_online_samples_org_run_ref", ["organization_id", "run_ref"], True),
    (
        "ix_eval_online_samples_org_source_captured",
        ["organization_id", "source", "captured_at"],
        False,
    ),
    ("ix_eval_online_samples_org_judge_status", ["organization_id", "judge_status"], False),
)
ALERT_INDEXES: tuple[tuple[str, list[str]], ...] = (
    ("ix_eval_regression_alerts_org_created", ["organization_id", "created_at"]),
)


def _tables() -> set[str]:
    return set(sa.inspect(op.get_bind()).get_table_names())


def _columns(table: str) -> set[str]:
    try:
        return {column["name"] for column in sa.inspect(op.get_bind()).get_columns(table)}
    except Exception:  # pragma: no cover - 方言不支持 introspection
        return set()


def _index_names(table: str) -> set[str]:
    try:
        return {index["name"] for index in sa.inspect(op.get_bind()).get_indexes(table)}
    except Exception:  # pragma: no cover - 方言不支持 introspection
        return set()


def _add_columns(table: str, columns: tuple[sa.Column, ...]) -> None:
    if table not in _tables():
        return
    existing = _columns(table)
    for column in columns:
        if column.name not in existing:
            op.add_column(table, column)


def _create_alerts_table(tables: set[str]) -> None:
    if ALERTS in tables:
        return
    op.create_table(
        ALERTS,
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True, nullable=False),
        sa.Column(
            "organization_id",
            sa.Integer(),
            sa.ForeignKey("organizations.id"),
            nullable=False,
            comment="所属组织（必填）",
        ),
        sa.Column("metric", sa.String(30), nullable=False, comment="回归指标"),
        sa.Column("source", sa.String(20), nullable=True, comment="来源过滤"),
        sa.Column("dataset_id", sa.Integer(), nullable=True, comment="数据集过滤（软引用）"),
        sa.Column("window_start", sa.DateTime(), nullable=False, comment="新窗口起点"),
        sa.Column("window_end", sa.DateTime(), nullable=False, comment="新窗口终点"),
        sa.Column("baseline_start", sa.DateTime(), nullable=False, comment="基线窗口起点"),
        sa.Column("baseline_end", sa.DateTime(), nullable=False, comment="基线窗口终点"),
        sa.Column("current_value", sa.Float(), nullable=True, comment="新窗口指标"),
        sa.Column("baseline_value", sa.Float(), nullable=True, comment="基线指标"),
        sa.Column("drop_ratio", sa.Float(), nullable=True, comment="相对下降比例"),
        sa.Column("threshold", sa.Float(), nullable=False, comment="触发阈值"),
        sa.Column("sample_count", sa.Integer(), nullable=False),
        sa.Column("baseline_count", sa.Integer(), nullable=False),
        sa.Column("dedupe_key", sa.String(128), nullable=False, comment="去重键"),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.UniqueConstraint(
            "organization_id", "dedupe_key", name="uq_eval_regression_alerts_org_dedupe"
        ),
    )


def _usage_user_nullable() -> bool | None:
    if USAGE not in _tables():
        return None
    for column in sa.inspect(op.get_bind()).get_columns(USAGE):
        if column["name"] == "user_id":
            return bool(column["nullable"])
    return None


def _ensure_usage_user_nullable() -> None:
    """系统级用量只归属组织：token_usage_records.user_id 放宽为可空（幂等）。"""
    nullable = _usage_user_nullable()
    if nullable is None or nullable:
        return
    if op.get_bind().dialect.name == "sqlite":
        with op.batch_alter_table(USAGE) as batch_op:
            batch_op.alter_column("user_id", existing_type=sa.Integer(), nullable=True)
    else:
        op.alter_column(USAGE, "user_id", existing_type=sa.Integer(), nullable=True)


def _restore_usage_user_not_null() -> None:
    """downgrade：仅在不存在 NULL 归属行时恢复 NOT NULL（数据安全优先）。"""
    nullable = _usage_user_nullable()
    if nullable is None or not nullable:
        return
    null_count = int(
        op.get_bind()
        .execute(sa.text(f"SELECT COUNT(*) FROM {USAGE} WHERE user_id IS NULL"))
        .scalar()
        or 0
    )
    if null_count:
        return
    if op.get_bind().dialect.name == "sqlite":
        with op.batch_alter_table(USAGE) as batch_op:
            batch_op.alter_column("user_id", existing_type=sa.Integer(), nullable=False)
    else:
        op.alter_column(USAGE, "user_id", existing_type=sa.Integer(), nullable=False)


def upgrade() -> None:
    _add_columns(SAMPLES, SAMPLE_COLUMNS)
    _add_columns(SETTINGS, SETTINGS_COLUMNS)
    _create_alerts_table(_tables())
    _ensure_usage_user_nullable()

    if SAMPLES in _tables():
        existing = _index_names(SAMPLES)
        for name, columns, unique in SAMPLE_INDEXES:
            if name not in existing:
                op.create_index(name, SAMPLES, columns, unique=unique)
    if ALERTS in _tables():
        existing = _index_names(ALERTS)
        for name, columns in ALERT_INDEXES:
            if name not in existing:
                op.create_index(name, ALERTS, columns)


def downgrade() -> None:
    _restore_usage_user_not_null()
    if ALERTS in _tables():
        existing = _index_names(ALERTS)
        for name, _columns_spec in reversed(ALERT_INDEXES):
            if name in existing:
                op.drop_index(name, table_name=ALERTS)
        op.drop_table(ALERTS)

    if SAMPLES in _tables():
        existing = _index_names(SAMPLES)
        for name, _columns_spec, _unique in reversed(SAMPLE_INDEXES):
            if name in existing:
                op.drop_index(name, table_name=SAMPLES)
    for table, columns in ((SETTINGS, SETTINGS_COLUMNS), (SAMPLES, SAMPLE_COLUMNS)):
        if table not in _tables():
            continue
        existing = _columns(table)
        for column in reversed(columns):
            if column.name in existing:
                op.drop_column(table, column.name)

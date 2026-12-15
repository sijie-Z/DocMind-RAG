"""通用评测平台模型（批次七十三，迁移 083）。

六张核心表 + 一张组织级采样设定表：

- ``eval_datasets``：数据集（组织可见 / 个人私有），名称在作用域内唯一；
- ``eval_dataset_cases``：数据集用例，``(dataset_id, case_key)`` 唯一；
- ``eval_annotations``：人工标注队列项，``(dataset_id, case_id)`` 唯一，
  认领用条件 UPDATE（``annotator_id IS NULL``）保证并发不重复；
- ``eval_online_samples``：在线采样（只存脱敏后的 payload，``(org, hash)``
  唯一去重）；
- ``eval_experiments`` / ``eval_experiment_runs``：A/B 实验与逐
  ``(experiment, case, variant)`` 运行行，唯一约束保证幂等续跑；
- ``eval_sampling_settings``：组织级采样开关/比例/条件/上限/保留期/回归告警设定；
- ``eval_regression_alerts``（批次八十三 / 迁移 087）：回归告警去重与聚合指标。

约定（与批次七十二迁移 082 一致）：时间是 naive UTC，默认值只在 ORM 侧；
状态/来源用 ``String`` + 模块常量，不用数据库 enum；所有租户表必带
``organization_id``。
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import (
    JSON,
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base
from app.core.time_utils import utcnow

DATASET_SCOPES = ("org", "personal")
CASE_SOURCES = ("golden", "custom", "online", "badcase")
ANNOTATION_STATUSES = ("pending", "done", "skip")
SAMPLE_SOURCES = ("run", "chat", "agent", "workflow", "public_kb")
SAMPLE_STATUSES = ("pending", "labeled", "discarded")
# 批次八十三：在线样本自动评委状态与来源（人工评分仍在 EvalAnnotation.score，二者并存互不覆盖）。
JUDGE_STATUSES = ("judged", "failed", "skipped_budget")
JUDGE_ANNOTATORS = ("auto",)
REGRESSION_METRICS = ("auto_score", "manual_score", "completion_rate")
EXPERIMENT_STATUSES = ("draft", "running", "completed", "failed")
EXPERIMENT_VARIANTS = ("a", "b")
EXPERIMENT_RUN_STATUSES = ("completed", "failed", "budget_exceeded")


class EvalDataset(Base):
    """评测数据集。``scope=org`` 全组织可见；``personal`` 仅创建者可见。"""

    __tablename__ = "eval_datasets"
    __table_args__ = (
        UniqueConstraint(
            "organization_id", "owner_key", "name", name="uq_eval_datasets_org_owner_name"
        ),
        Index("ix_eval_datasets_org_scope_created", "organization_id", "scope", "created_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    organization_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("organizations.id"), nullable=False, comment="所属组织（必填）"
    )
    name: Mapped[str] = mapped_column(
        String(200), nullable=False, comment="数据集名称；同作用域唯一"
    )
    description: Mapped[str | None] = mapped_column(Text, nullable=True, comment="描述")
    scope: Mapped[str] = mapped_column(
        String(20), nullable=False, default="org", comment="scope: org/personal"
    )
    owner_key: Mapped[str] = mapped_column(
        String(40),
        nullable=False,
        default="org",
        comment="唯一性作用域键：org 或创建者 user id（个人数据集）",
    )
    created_by: Mapped[int] = mapped_column(
        Integer, ForeignKey("users.id"), nullable=False, comment="创建者"
    )
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, default=utcnow, onupdate=utcnow
    )


class EvalDatasetCase(Base):
    """数据集用例。``case_key`` 在数据集内唯一，导入按 key 幂等去重。"""

    __tablename__ = "eval_dataset_cases"
    __table_args__ = (
        UniqueConstraint("dataset_id", "case_key", name="uq_eval_dataset_cases_dataset_key"),
        Index("ix_eval_dataset_cases_dataset_created", "dataset_id", "created_at"),
        Index("ix_eval_dataset_cases_dataset_source", "dataset_id", "source"),
        # 批次七十七：keyset 分页（按 id）与默认排序的无 filesort 索引。
        Index("ix_eval_dataset_cases_dataset_id_id", "dataset_id", "id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    dataset_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("eval_datasets.id"), nullable=False, comment="所属数据集"
    )
    case_key: Mapped[str] = mapped_column(String(200), nullable=False, comment="数据集内唯一用例键")
    input_text: Mapped[str] = mapped_column("input", Text, nullable=False, comment="用例输入")
    expected_output: Mapped[str | None] = mapped_column(
        Text, nullable=True, comment="期望输出/金标（可为空）"
    )
    context_json: Mapped[Any | None] = mapped_column(
        JSON, nullable=True, comment="参考上下文 JSON（可为空）"
    )
    metadata_json: Mapped[Any | None] = mapped_column(
        JSON, nullable=True, comment="附加元数据 JSON（可为空）"
    )
    tags: Mapped[Any | None] = mapped_column(JSON, nullable=True, comment="标签 JSON 数组")
    source: Mapped[str] = mapped_column(
        String(20),
        nullable=False,
        default="custom",
        comment="来源: golden/custom/online/badcase",
    )
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)


class EvalAnnotation(Base):
    """人工标注队列项：一个数据集用例至多一条，认领是幂等条件更新。"""

    __tablename__ = "eval_annotations"
    __table_args__ = (
        UniqueConstraint("dataset_id", "case_id", name="uq_eval_annotations_dataset_case"),
        Index("ix_eval_annotations_org_status_id", "organization_id", "status", "id"),
        Index("ix_eval_annotations_annotator_status", "annotator_id", "status"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    organization_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("organizations.id"), nullable=False, comment="所属组织（必填）"
    )
    dataset_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("eval_datasets.id"), nullable=False, comment="所属数据集"
    )
    case_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("eval_dataset_cases.id"), nullable=False, comment="数据集用例"
    )
    run_id: Mapped[int | None] = mapped_column(
        Integer, nullable=True, comment="关联实验运行 id（软引用，可空）"
    )
    sample_id: Mapped[int | None] = mapped_column(
        Integer, nullable=True, comment="关联在线样本 id（软引用，可空）"
    )
    annotator_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("users.id"), nullable=True, comment="认领/标注人；NULL=待认领"
    )
    label: Mapped[str | None] = mapped_column(String(100), nullable=True, comment="标注标签")
    score: Mapped[int | None] = mapped_column(Integer, nullable=True, comment="人工分数（1-5）")
    notes: Mapped[str | None] = mapped_column(Text, nullable=True, comment="标注备注")
    status: Mapped[str] = mapped_column(
        String(20), nullable=False, default="pending", comment="pending/done/skip"
    )
    claimed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, comment="认领时间")
    completed_at: Mapped[datetime | None] = mapped_column(
        DateTime, nullable=True, comment="完成/跳过时间"
    )
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, default=utcnow, onupdate=utcnow
    )


class EvalOnlineSample(Base):
    """在线采样：只持久化脱敏后的 payload；原文哈希仅用于去重。"""

    __tablename__ = "eval_online_samples"
    __table_args__ = (
        UniqueConstraint("organization_id", "payload_hash", name="uq_eval_online_samples_org_hash"),
        # 批次八十三：同一运行/消息只采样一次（生产 hook 幂等）；NULL 可多行（admin 采样）。
        UniqueConstraint("organization_id", "run_ref", name="uq_eval_online_samples_org_run_ref"),
        Index(
            "ix_eval_online_samples_org_status_captured",
            "organization_id",
            "status",
            "captured_at",
        ),
        # 批次七十七：无状态过滤的样本列表/保留清理按 (org, captured_at, id)
        # 排序；仅状态路径能命中上面的 (org,status,captured_at)。
        Index(
            "ix_eval_online_samples_org_captured_id",
            "organization_id",
            "captured_at",
            "id",
        ),
        # 批次八十三：看板按来源 + 时间窗口聚合 / 按评委状态聚合。
        Index(
            "ix_eval_online_samples_org_source_captured",
            "organization_id",
            "source",
            "captured_at",
        ),
        Index(
            "ix_eval_online_samples_org_judge_status",
            "organization_id",
            "judge_status",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    organization_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("organizations.id"), nullable=False, comment="所属组织（必填）"
    )
    source: Mapped[str] = mapped_column(
        String(20), nullable=False, default="run", comment="来源: run/chat/agent/workflow/public_kb"
    )
    source_ref: Mapped[str | None] = mapped_column(
        String(100), nullable=True, comment="来源引用（运行/会话 id）"
    )
    run_ref: Mapped[str | None] = mapped_column(
        String(150),
        nullable=True,
        comment="批次八十三：运行/消息唯一引用（生产采样幂等；NULL 不受唯一约束）",
    )
    sample_rate: Mapped[float] = mapped_column(Float, nullable=False, comment="采样比例 0-1")
    payload_hash: Mapped[str] = mapped_column(
        String(64), nullable=False, comment="原始 payload 归一化 SHA-256（仅去重）"
    )
    payload_json: Mapped[Any | None] = mapped_column(
        JSON, nullable=True, comment="脱敏后的 payload；绝不含原文密钥/PII"
    )
    redaction_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, comment="脱敏替换计数"
    )
    status: Mapped[str] = mapped_column(
        String(20), nullable=False, default="pending", comment="pending/labeled/discarded"
    )
    dataset_case_id: Mapped[int | None] = mapped_column(
        Integer, nullable=True, comment="推进后关联的数据集用例 id（软引用）"
    )
    annotation_id: Mapped[int | None] = mapped_column(
        Integer, nullable=True, comment="推进后关联的标注队列项 id（软引用）"
    )
    # 批次八十三：自动评委结果（与人工标注分并存；失败/跳过时 judged_score 保持 NULL，
    # 绝不伪造 0 分）。score_json 只存逐维数值与版本，不存评委理由/正文。
    judged_score: Mapped[float | None] = mapped_column(
        Float, nullable=True, comment="自动评委综合分（0-1）；失败/跳过为 NULL"
    )
    score_json: Mapped[Any | None] = mapped_column(
        JSON,
        nullable=True,
        comment="自动评委逐维分数 JSON（faithfulness/relevancy/context_precision）",
    )
    judge_status: Mapped[str | None] = mapped_column(
        String(20), nullable=True, comment="自动评委状态: judged/failed/skipped_budget；NULL=未评"
    )
    judge_annotator: Mapped[str | None] = mapped_column(
        String(20), nullable=True, comment="评委来源: auto（人工评分在 EvalAnnotation）"
    )
    judge_model: Mapped[str | None] = mapped_column(String(128), nullable=True, comment="评委模型")
    judge_cost_usd: Mapped[float | None] = mapped_column(
        Float, nullable=True, comment="评委调用成本（USD）"
    )
    judge_error: Mapped[str | None] = mapped_column(
        String(64), nullable=True, comment="评委失败/跳过错误码（不含正文）"
    )
    judged_at: Mapped[datetime | None] = mapped_column(
        DateTime, nullable=True, comment="评委完成/失败/跳过时间"
    )
    captured_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)


class EvalSamplingSettings(Base):
    """组织级在线采样设定（每个组织至多一行）。"""

    __tablename__ = "eval_sampling_settings"
    __table_args__ = (UniqueConstraint("organization_id", name="uq_eval_sampling_settings_org"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    organization_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("organizations.id"), nullable=False, comment="所属组织（必填）"
    )
    enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, comment="采样开关；默认关闭"
    )
    sample_rate: Mapped[float] = mapped_column(
        Float, nullable=False, default=0.0, comment="采样比例 0-1"
    )
    condition_json: Mapped[Any | None] = mapped_column(
        JSON, nullable=True, comment="条件: {sources:[], min_chars, max_chars}"
    )
    max_per_day: Mapped[int] = mapped_column(
        Integer, nullable=False, default=200, comment="每日最多采集条数"
    )
    retention_days: Mapped[int] = mapped_column(
        Integer, nullable=False, default=30, comment="保留天数；过期样本标记 discarded"
    )
    source: Mapped[str] = mapped_column(
        String(20), nullable=False, default="any", comment="限定来源；any=全部"
    )
    target_dataset_id: Mapped[int | None] = mapped_column(
        Integer, nullable=True, comment="默认推进目标数据集 id（软引用）"
    )
    updated_by: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("users.id"), nullable=True, comment="最后修改人"
    )
    # 批次八十三：回归告警设定（全部可空；NULL 表示关闭/默认，见
    # eval_online_loop_service 默认值）。默认关闭，需显式开启。
    regression_alert_enabled: Mapped[bool | None] = mapped_column(
        Boolean, nullable=True, comment="回归告警开关；NULL/False=关闭"
    )
    regression_metric: Mapped[str | None] = mapped_column(
        String(30),
        nullable=True,
        comment="回归指标: auto_score/manual_score/completion_rate；NULL=auto_score",
    )
    regression_threshold: Mapped[float | None] = mapped_column(
        Float, nullable=True, comment="相对基线允许下降比例 0-1；NULL=0.1"
    )
    regression_min_samples: Mapped[int | None] = mapped_column(
        Integer, nullable=True, comment="触发告警所需最少样本数；NULL=5"
    )
    regression_window_hours: Mapped[int | None] = mapped_column(
        Integer, nullable=True, comment="新窗口小时数；NULL=24"
    )
    regression_baseline_hours: Mapped[int | None] = mapped_column(
        Integer, nullable=True, comment="基线窗口小时数；NULL=168"
    )
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, default=utcnow, onupdate=utcnow
    )


class EvalRegressionAlert(Base):
    """批次八十三：线上评测回归告警（每个 org+去重键至多一条）。

    去重键 = sha256(org|metric|window_start|source|dataset_id)，同一时间桶
    重复检查只产生一条告警/通知/outbox。行内只存聚合指标，不含任何样本正文。
    """

    __tablename__ = "eval_regression_alerts"
    __table_args__ = (
        UniqueConstraint(
            "organization_id", "dedupe_key", name="uq_eval_regression_alerts_org_dedupe"
        ),
        Index("ix_eval_regression_alerts_org_created", "organization_id", "created_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    organization_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("organizations.id"), nullable=False, comment="所属组织（必填）"
    )
    metric: Mapped[str] = mapped_column(String(30), nullable=False, comment="回归指标")
    source: Mapped[str | None] = mapped_column(String(20), nullable=True, comment="来源过滤")
    dataset_id: Mapped[int | None] = mapped_column(
        Integer, nullable=True, comment="数据集过滤（软引用）"
    )
    window_start: Mapped[datetime] = mapped_column(DateTime, nullable=False, comment="新窗口起点")
    window_end: Mapped[datetime] = mapped_column(DateTime, nullable=False, comment="新窗口终点")
    baseline_start: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, comment="基线窗口起点"
    )
    baseline_end: Mapped[datetime] = mapped_column(DateTime, nullable=False, comment="基线窗口终点")
    current_value: Mapped[float | None] = mapped_column(Float, nullable=True, comment="新窗口指标")
    baseline_value: Mapped[float | None] = mapped_column(Float, nullable=True, comment="基线指标")
    drop_ratio: Mapped[float | None] = mapped_column(Float, nullable=True, comment="相对下降比例")
    threshold: Mapped[float] = mapped_column(Float, nullable=False, comment="触发阈值")
    sample_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    baseline_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    dedupe_key: Mapped[str] = mapped_column(String(128), nullable=False, comment="去重键")
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="created")
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)


class EvalExperiment(Base):
    """A/B 实验：同一数据集、两个配置，各自记录逐用例运行行。"""

    __tablename__ = "eval_experiments"
    __table_args__ = (
        Index("ix_eval_experiments_org_created", "organization_id", "created_at"),
        Index("ix_eval_experiments_dataset_created", "dataset_id", "created_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    organization_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("organizations.id"), nullable=False, comment="所属组织（必填）"
    )
    dataset_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("eval_datasets.id"), nullable=False, comment="评估数据集"
    )
    name: Mapped[str] = mapped_column(String(200), nullable=False, comment="实验名称")
    config_a_json: Mapped[Any] = mapped_column(JSON, nullable=False, comment="配置 A")
    config_b_json: Mapped[Any] = mapped_column(JSON, nullable=False, comment="配置 B")
    status: Mapped[str] = mapped_column(
        String(20), nullable=False, default="draft", comment="draft/running/completed/failed"
    )
    comparison_json: Mapped[Any | None] = mapped_column(
        JSON, nullable=True, comment="最近一次对比聚合（无统计显著性承诺）"
    )
    error_code: Mapped[str | None] = mapped_column(
        String(50), nullable=True, comment="失败/预算终止错误码"
    )
    created_by: Mapped[int] = mapped_column(
        Integer, ForeignKey("users.id"), nullable=False, comment="创建者"
    )
    started_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, comment="开始时间")
    finished_at: Mapped[datetime | None] = mapped_column(
        DateTime, nullable=True, comment="结束时间"
    )
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, default=utcnow, onupdate=utcnow
    )


class EvalExperimentRun(Base):
    """实验逐 (case, variant) 运行行；唯一约束保证幂等续跑不重复。"""

    __tablename__ = "eval_experiment_runs"
    __table_args__ = (
        UniqueConstraint(
            "experiment_id",
            "case_id",
            "variant",
            name="uq_eval_experiment_runs_experiment_case_variant",
        ),
        Index(
            "ix_eval_experiment_runs_experiment_variant_status",
            "experiment_id",
            "variant",
            "status",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    experiment_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("eval_experiments.id"), nullable=False, comment="所属实验"
    )
    case_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("eval_dataset_cases.id"), nullable=False, comment="数据集用例"
    )
    variant: Mapped[str] = mapped_column(String(1), nullable=False, comment="变体: a/b")
    status: Mapped[str] = mapped_column(
        String(20),
        nullable=False,
        default="completed",
        comment="completed/failed/budget_exceeded",
    )
    output: Mapped[str | None] = mapped_column(Text, nullable=True, comment="模型输出")
    metrics_json: Mapped[Any | None] = mapped_column(
        JSON, nullable=True, comment="逐条指标（exact_match/contains_expected 等）"
    )
    cost_usd: Mapped[float | None] = mapped_column(Float, nullable=True, comment="成本（USD）")
    latency_ms: Mapped[int | None] = mapped_column(Integer, nullable=True, comment="延迟（ms）")
    tokens_in: Mapped[int | None] = mapped_column(Integer, nullable=True, comment="输入 tokens")
    tokens_out: Mapped[int | None] = mapped_column(Integer, nullable=True, comment="输出 tokens")
    error_code: Mapped[str | None] = mapped_column(String(50), nullable=True, comment="失败错误码")
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=utcnow)

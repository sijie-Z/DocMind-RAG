"""Prompt Playground：提示词/模型对比实验（批次六十三，迁移 077）。

产品语义：把「改 prompt / 换模型靠感觉」变成可对比、可评测、可回滚的实验。

数据模型（四张表）：

- ``prompt_experiments``：一次实验的头。``dataset_json`` 是创建时固化的
  用例快照（golden 80 / 组织保存的检索评测用例 / 自定义用例），运行期间
  不再读取源表——源用例被改写/删除不影响已开始的实验。状态机：
  ``draft → running → completed``；``archived`` 是只读终态（可再归档但不可
  运行/提升）。运行是**进程内后台任务 + DB 真源**：实验状态与逐条运行行
  先落库，进程崩溃后管理员的 ``reset`` 把遗留 running 行如实标成 failed
  （``INTERRUPTED``），再次运行只补跑 missing/failed 组合。
- ``prompt_variants``：实验内的变体，**不可变快照**。``prompt_text`` 是
  创建时解析出的完整提示词正文（来自 PromptTemplate 版本或内联输入），
  ``prompt_template_id`` / ``prompt_template_version`` 只用于追溯来源；
  之后模板被编辑也不影响实验。变体不可更新、不可删除。
- ``prompt_variant_runs``：唯一的可写运行行，``(variant_id, case_id)``
  唯一。保存答案/引用/延迟/tokens/成本/评分/错误码。``score_json`` 承载
  自动指标（clause_hit、LLM 评委三维）与人工 1–5 分；答案与用量字段在
  重试用例失败组合时会被新一次执行覆盖，但已完成（completed）行不会被
  再次调度。

租户与权限：所有查询带 ``organization_id``，跨组织一律 404。写操作
（创建/运行/评分/提升/归档/reset）在 API 层要求组织管理员；组织成员只读。

隐私边界：prompt 正文与答案只存 DB，不写日志；CSV 导出只含结构化指标，
不含 prompt/答案/密钥；审计只记 org/user/实验/变体/模板/版本与计数。
"""

from datetime import datetime
from typing import Any

from sqlalchemy import (
    JSON,
    Boolean,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.sql import func

from app.core.database import Base

EXPERIMENT_STATUSES = ("draft", "running", "completed", "archived")
"""实验状态：archived 只读终态；running 由条件 UPDATE 单一写者声明。"""

VARIANT_RUN_STATUSES = ("running", "completed", "failed")
"""逐条运行状态。失败行保留机器码，绝不把「没测/调用失败」写成 0 分。"""

RUN_ERROR_CODES = {
    "LLM_NOT_CONFIGURED": "LLM 未配置（请求前错误，实际不产生运行行）",
    "LLM_TIMEOUT": "单次模型调用超时",
    "LLM_ERROR": "模型调用失败（固定机器码，不记录上游原文）",
    "EMPTY_ANSWER": "模型返回空答案",
    "ORG_TOKEN_QUOTA_EXCEEDED": "组织 token 月度配额已用尽",
    "ORG_COST_QUOTA_EXCEEDED": "组织成本月度配额已用尽",
    "BUDGET_EXCEEDED": "预算闸门终止后的未执行条目",
    "INTERRUPTED": "进程中断后由 reset 对账标记",
}


class PromptExperiment(Base):
    """一次提示词实验（组织内可见；跨组织 404）。"""

    __tablename__ = "prompt_experiments"
    __table_args__ = (
        Index("ix_prompt_experiments_org_created", "organization_id", "created_at"),
        Index("ix_prompt_experiments_org_status", "organization_id", "status"),
        # 批次六十七：列表/计数按 (org, created_at DESC, id DESC) 稳定分页，
        # 状态过滤按 (org, status, created_at, id)，创建人过滤按
        # (org, created_by, created_at)。尾列 id 是分页 tiebreak。
        Index(
            "ix_prompt_experiments_org_created_id",
            "organization_id",
            "created_at",
            "id",
        ),
        Index(
            "ix_prompt_experiments_org_status_created_id",
            "organization_id",
            "status",
            "created_at",
            "id",
        ),
        Index(
            "ix_prompt_experiments_org_creator_created",
            "organization_id",
            "created_by",
            "created_at",
        ),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    organization_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("organizations.id", ondelete="CASCADE"),
        nullable=False,
        comment="所属组织（租户隔离键）",
    )
    name: Mapped[str] = mapped_column(String(100), nullable=False, comment="实验名称")
    description: Mapped[str | None] = mapped_column(String(500), comment="实验说明")
    dataset_json: Mapped[Any] = mapped_column(
        JSON, nullable=False, comment="创建时固化的用例快照（含 kind/cases）"
    )
    dataset_hash: Mapped[str] = mapped_column(
        String(64), nullable=False, comment="用例快照的稳定内容哈希"
    )
    dataset_case_count: Mapped[int] = mapped_column(
        Integer, nullable=False, comment="用例条数（有界）"
    )
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, default="draft", comment="draft/running/completed/archived"
    )
    created_by: Mapped[int] = mapped_column(
        Integer, ForeignKey("users.id"), nullable=False, comment="创建人"
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False, comment="创建时间"
    )
    updated_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), onupdate=func.now(), comment="更新时间"
    )
    started_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), comment="最近一次运行开始时间"
    )
    completed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), comment="最近一次运行完成时间"
    )
    archived_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), comment="归档时间（只读终态）"
    )
    archived_by: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("users.id"), comment="归档人"
    )
    # 批次六十三评审修复：运行租约（多副本/崩溃对账的唯一所有权凭据）。
    # run_token 在条件认领时生成；执行任务持有该 token，终局写入必须匹配；
    # reset / 超龄对账会把 token 置空（旧执行者随即失去写权）。heartbeat_at
    # 由执行任务周期性续期，启动对账只回收心跳超龄的实验，绝不误杀其它副本
    # 正在运行的实验。
    run_owner: Mapped[str | None] = mapped_column(
        String(128), comment="运行持有者标识（主机/进程）"
    )
    run_token: Mapped[str | None] = mapped_column(
        String(36), comment="运行租约 token（条件认领生成；终局写入必须匹配）"
    )
    heartbeat_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), comment="运行心跳时间（启动对账据此判断租约是否超龄）"
    )


class PromptVariant(Base):
    """实验内的提示词/模型变体（不可变快照）。

    创建实验时一次性写入 2–5 个变体；没有更新/删除端点。``prompt_text``
    是解析后的完整正文，``prompt_template_id`` / ``prompt_template_version``
    仅记录来源（可为空 = 内联提示词）。
    """

    __tablename__ = "prompt_variants"
    __table_args__ = (
        UniqueConstraint("experiment_id", "name", name="uq_prompt_variants_experiment_name"),
        Index("ix_prompt_variants_experiment", "experiment_id"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    experiment_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("prompt_experiments.id", ondelete="CASCADE"),
        nullable=False,
        comment="所属实验",
    )
    organization_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("organizations.id", ondelete="CASCADE"),
        nullable=False,
        comment="所属组织（与实验冗余，供跨组织防护与删除保护）",
    )
    name: Mapped[str] = mapped_column(String(100), nullable=False, comment="变体名称")
    prompt_text: Mapped[str] = mapped_column(Text, nullable=False, comment="提示词正文快照")
    prompt_template_id: Mapped[int | None] = mapped_column(
        Integer,
        ForeignKey("prompt_templates.id", ondelete="SET NULL"),
        comment="来源提示词模板 id（可空=内联）",
    )
    prompt_template_version: Mapped[int | None] = mapped_column(
        Integer, comment="来源模板版本号快照"
    )
    prompt_template_scope: Mapped[str | None] = mapped_column(
        String(16),
        comment="来源模板层级快照：system/organization/personal/inline（个人模板正文仅创建者可见）",
    )
    model: Mapped[str] = mapped_column(String(128), nullable=False, comment="模型名")
    params: Mapped[Any] = mapped_column(
        JSON, nullable=False, comment="调用参数快照（temperature/top_p/max_tokens）"
    )
    created_by: Mapped[int] = mapped_column(
        Integer, ForeignKey("users.id"), nullable=False, comment="创建人"
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False, comment="创建时间"
    )


class PromptVariantRun(Base):
    """变体 × 用例的一次运行结果。

    ``(variant_id, case_id)`` 唯一：失败重试覆盖同一行；已完成行不会再次
    调度。``score_json`` 形如::

        {"clause_hit": {"hit": true, "gold": ["第3条"], "matched": ["第3条"]},
         "auto": {"faithfulness": 0.9, ..., "judge_model": "...", "at": "..."},
         "manual": {"score": 4, "by": 7, "at": "...", "note": "..."}}
    """

    __tablename__ = "prompt_variant_runs"
    __table_args__ = (
        UniqueConstraint("variant_id", "case_id", name="uq_prompt_variant_runs_variant_case"),
        Index("ix_prompt_variant_runs_variant_status", "variant_id", "status"),
        Index("ix_prompt_variant_runs_org_created", "organization_id", "created_at"),
        # 批次六十七：详情/对比按变体取全部用例结果并按快照内顺序展示；
        # (variant_id, case_index, case_id) 让该查询走覆盖顺序而非 org 索引。
        Index(
            "ix_prompt_variant_runs_variant_case_order",
            "variant_id",
            "case_index",
            "case_id",
        ),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    organization_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("organizations.id", ondelete="CASCADE"),
        nullable=False,
        comment="所属组织（租户隔离键）",
    )
    variant_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("prompt_variants.id", ondelete="CASCADE"),
        nullable=False,
        comment="所属变体",
    )
    case_id: Mapped[str] = mapped_column(String(64), nullable=False, comment="用例 id（快照内）")
    case_index: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, comment="用例快照内顺序（展示排序）"
    )
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, default="running", comment="running/completed/failed"
    )
    answer: Mapped[str | None] = mapped_column(Text, comment="模型答案（仅组织内授权用户可见）")
    citations: Mapped[Any | None] = mapped_column(
        JSON, comment="答案引用的上下文身份列表（不含正文）"
    )
    latency_ms: Mapped[int | None] = mapped_column(Integer, comment="调用延迟（毫秒）")
    tokens_in: Mapped[int | None] = mapped_column(Integer, comment="输入 token 数")
    tokens_out: Mapped[int | None] = mapped_column(Integer, comment="输出 token 数")
    cost_usd: Mapped[Any | None] = mapped_column(Numeric(18, 6), comment="估算成本（USD）")
    score_json: Mapped[Any | None] = mapped_column(
        JSON, comment="评分：clause_hit / auto 指标 / manual 1–5"
    )
    error_code: Mapped[str | None] = mapped_column(
        String(64), comment="失败机器码（completed 为 NULL）"
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False, comment="创建时间"
    )
    completed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), comment="完成时间（成功与失败都记录）"
    )


class PromptExperimentPromotion(Base):
    """变体提升幂等台账（每个 experiment+variant 至多一次）。

    并发提升的最终去重真源：唯一 ``(experiment_id, variant_id)`` 让第二个
    事务在 INSERT 时失败并回读已提交的台账，而不是再追加一个同 marker 的
    版本行（旧实现会在重试时 ``MultipleResultsFound`` 500）。
    """

    __tablename__ = "prompt_experiment_promotions"
    __table_args__ = (
        UniqueConstraint(
            "experiment_id",
            "variant_id",
            name="uq_prompt_experiment_promotions_exp_variant",
        ),
        Index("ix_prompt_experiment_promotions_org", "organization_id"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    organization_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("organizations.id", ondelete="CASCADE"),
        nullable=False,
        comment="所属组织（租户隔离键）",
    )
    experiment_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("prompt_experiments.id", ondelete="CASCADE"),
        nullable=False,
        comment="实验 id",
    )
    variant_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("prompt_variants.id", ondelete="CASCADE"),
        nullable=False,
        comment="变体 id",
    )
    template_id: Mapped[int | None] = mapped_column(
        Integer,
        ForeignKey("prompt_templates.id", ondelete="SET NULL"),
        comment="提升后的模板 id（模板删除后置空，台账保留）",
    )
    version: Mapped[int] = mapped_column(Integer, nullable=False, comment="提升后的模板版本号")
    created_new_template: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, comment="是否新建了组织模板"
    )
    created_by: Mapped[int] = mapped_column(
        Integer, ForeignKey("users.id"), nullable=False, comment="提升人"
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False, comment="创建时间"
    )

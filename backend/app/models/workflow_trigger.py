"""工作流原生触发器（批次七十二）：定时（cron）与签名 Webhook。

设计要点：

- **触发器归属组织**：``organization_id`` 必填，且必须与所属工作流一致。
  跨组织访问在 API 层一律 404（不泄露存在性），运行期再次校验（数据被
  直接改写时 fail-closed）。
- **Webhook 凭据**：明文 ``token``/``secret`` 只在创建/轮换响应中出现一次。
  ``webhook_token_hash`` 是 token 的 SHA-256（唯一索引，用于 O(1) 查找，
  库里没有明文）；``secret_hash`` 是 secret 的 SHA-256（用于「是否泄露」的
  审计与轮换比对）；HMAC 校验必须在服务端持有原始 secret，因此另存
  ``secret_encrypted``（Fernet，密钥由 ``SECRET_KEY`` 域分离派生）。库内
  不存在 secret 明文。
- **运行记录去重**：``(trigger_id, scheduled_for)`` 唯一——同一调度时刻
  只允许一行运行记录，这是「同一 scheduled_for 只执行一次」的数据库级
  防线；Webhook 用 ``(trigger_id, replay_key)`` 唯一拒绝签名重放。
- **固定版本或 latest**：``workflow_version_id`` 非空 = 固定快照；空 =
  触发时按已发布 → 当前草稿解析（与手动执行同口径）。
- 时间口径：库内一律 naive UTC（MySQL DATETIME 无时区）；``timezone`` 只
  影响 cron 表达式的墙钟解释。
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import (
    JSON,
    Boolean,
    DateTime,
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

TRIGGER_TYPES = ("schedule", "webhook")
TRIGGER_RUN_STATUSES = (
    "running",
    "success",
    "failed",
    "paused",
    "skipped",
    "quota_exceeded",
)


class WorkflowTrigger(Base):
    """工作流触发器：一条定时日程或一个签名 Webhook 入口。"""

    __tablename__ = "workflow_triggers"
    __table_args__ = (
        UniqueConstraint("webhook_token_hash", name="uq_workflow_triggers_token_hash"),
        Index("ix_workflow_triggers_enabled_next_run", "enabled", "next_run_at"),
        Index("ix_workflow_triggers_workflow", "workflow_id"),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    organization_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("organizations.id"), nullable=False, comment="所属组织（必填）"
    )
    workflow_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("workflows.id"), nullable=False, comment="所属工作流"
    )
    workflow_version_id: Mapped[int | None] = mapped_column(
        Integer,
        nullable=True,
        comment="固定版本快照（软引用 workflow_versions.id）；NULL = 触发时解析 latest",
    )
    trigger_type: Mapped[str] = mapped_column(
        "type", String(20), nullable=False, comment="schedule | webhook"
    )
    cron: Mapped[str | None] = mapped_column(
        String(100), nullable=True, comment="5 字段 cron（schedule 必填）"
    )
    timezone: Mapped[str] = mapped_column(
        String(64), default="UTC", nullable=False, comment="IANA 时区名（只影响 cron 解释）"
    )
    webhook_token_hash: Mapped[str | None] = mapped_column(
        String(64), nullable=True, comment="Webhook token 的 SHA-256（唯一，无明文）"
    )
    webhook_token_hint: Mapped[str | None] = mapped_column(
        String(16), nullable=True, comment="token 前 8 位展示提示（不足以通过认证）"
    )
    secret_hash: Mapped[str | None] = mapped_column(
        String(64), nullable=True, comment="HMAC secret 的 SHA-256（泄露审计/轮换比对）"
    )
    secret_encrypted: Mapped[str | None] = mapped_column(
        Text, nullable=True, comment="HMAC secret 的 Fernet 密文（校验用；无明文）"
    )
    input_mapping_json: Mapped[Any | None] = mapped_column(
        JSON, nullable=True, comment="Webhook JSON → workflow input 的映射（见服务层）"
    )
    enabled: Mapped[bool] = mapped_column(
        Boolean, default=True, nullable=False, comment="False=暂停/Auto-disable"
    )
    next_run_at: Mapped[datetime | None] = mapped_column(
        DateTime, nullable=True, comment="下一次调度时刻（UTC）；NULL=不再调度"
    )
    last_run_at: Mapped[datetime | None] = mapped_column(
        DateTime, nullable=True, comment="最近一次真实触发时刻（UTC）"
    )
    last_status: Mapped[str | None] = mapped_column(
        String(20), nullable=True, comment="最近一次运行/自动停用状态"
    )
    created_by: Mapped[int] = mapped_column(
        Integer, ForeignKey("users.id"), nullable=False, comment="创建者（运行归属）"
    )
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=utcnow, onupdate=utcnow, nullable=False
    )

    @property
    def is_schedule(self) -> bool:
        return self.trigger_type == "schedule"

    @property
    def is_webhook(self) -> bool:
        return self.trigger_type == "webhook"

    def __repr__(self) -> str:  # pragma: no cover - 调试展示
        return (
            f"<WorkflowTrigger id={self.id} type={self.trigger_type} "
            f"workflow_id={self.workflow_id} enabled={self.enabled}>"
        )


class WorkflowSchedulerLease(Base):
    """调度器 leader 租约（批次七十七）。

    单行表（``name`` 主键）：多副本部署下，同一时刻只有一个副本持有租约并
    执行扫描/领取；租约到期（进程崩溃/重启）后其它副本以条件 UPDATE 接管。
    该租约只用于减少重复扫描/对账，**不是**执行去重防线——``(trigger_id,
    scheduled_for)`` 唯一约束仍是「同一时刻只执行一次」的最终保证。
    """

    __tablename__ = "workflow_scheduler_leases"

    name: Mapped[str] = mapped_column(
        String(64), primary_key=True, comment="租约名（固定行，如 workflow_trigger_scheduler）"
    )
    owner: Mapped[str | None] = mapped_column(String(128), nullable=True, comment="持有者实例 id")
    expires_at: Mapped[datetime | None] = mapped_column(
        DateTime, nullable=True, comment="租约到期时刻（UTC naive）；NULL=可接管"
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=utcnow, onupdate=utcnow, nullable=False
    )


class WorkflowTriggerRun(Base):
    """触发器的一次运行记录。

    ``scheduled_for``（schedule）或 ``replay_key``（webhook）由唯一约束承担
    原子去重/防重放；重试次数记录在同一行的 ``attempts`` 上（同一 scheduled
    时刻只允许一行，重试不新建 scheduled_for）。
    """

    __tablename__ = "workflow_trigger_runs"
    __table_args__ = (
        UniqueConstraint(
            "trigger_id", "scheduled_for", name="uq_workflow_trigger_runs_trigger_scheduled"
        ),
        UniqueConstraint(
            "trigger_id", "replay_key", name="uq_workflow_trigger_runs_trigger_replay"
        ),
        Index("ix_workflow_trigger_runs_trigger_created", "trigger_id", "created_at"),
        Index("ix_workflow_trigger_runs_status", "status"),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    trigger_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("workflow_triggers.id"), nullable=False, comment="所属触发器"
    )
    execution_id: Mapped[int | None] = mapped_column(
        Integer, nullable=True, comment="工作流执行 id（软引用 workflow_executions.id）"
    )
    status: Mapped[str] = mapped_column(
        String(20), nullable=False, default="running", comment="running/success/failed/..."
    )
    scheduled_for: Mapped[datetime | None] = mapped_column(
        DateTime, nullable=True, comment="调度时刻（schedule 专用；唯一去重键）"
    )
    replay_key: Mapped[str | None] = mapped_column(
        String(128), nullable=True, comment="Webhook 请求指纹（防重放；唯一）"
    )
    attempts: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, comment="执行尝试次数（含重试）"
    )
    is_test: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, comment="测试触发（明确标记，不污染 last_status）"
    )
    error: Mapped[str | None] = mapped_column(Text, nullable=True, comment="失败原因摘要")
    started_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)

    def __repr__(self) -> str:  # pragma: no cover - 调试展示
        return (
            f"<WorkflowTriggerRun id={self.id} trigger_id={self.trigger_id} "
            f"status={self.status} scheduled_for={self.scheduled_for}>"
        )

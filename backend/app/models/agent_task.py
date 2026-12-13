"""Agent Task — persistent task lifecycle checkpoint model.

Design contract (§3 in agent-reliability-design.md).
Replaces ephemeral ExecutionContext with a DB-checkpoint so a run
can be paused / recovered / resumed across process restarts.

This is Phase 1 (data model only).  The executor does NOT use it yet.
"""

from __future__ import annotations

import enum
import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    DateTime,
    Enum,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.dialects import mysql
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.sql import func

from app.core.database import Base

# Webhook 投递的渲染 prompt 上限 1 MiB（与 chat_messages.content 同一原因，评审
# blocker B2 的 checkpoint 侧）：MySQL TEXT 64 KiB 会让 create_task fail-open
# 丢 checkpoint；MEDIUMTEXT = 16 MiB。SQLite 保持 TEXT。
_QUERY_TEXT = Text().with_variant(mysql.MEDIUMTEXT(), "mysql")


class TaskStatus(enum.Enum):
    """Lifecycle states (§3.1 + §13.5-13.6 + HITL + 计划审批).

    pending               — queued, not yet started
    running               — active coroutine
    waiting_tool          — a tool is executing (potentially long)
    waiting_approval      — 审批门挂起：执行器停在"待执行工具"之前，等人类
                            批准/拒绝/改指令（POST /tasks/{id}/approval）
    waiting_plan_approval — 计划审批挂起：planner 已产出计划，等人类批准/
                            编辑步骤后批准/拒绝（plan_approval_mode=always）
    waiting_human         — blocked on human response（legacy 态：无写入者）
    failed                — terminal: unrecoverable (can retry)
    completed             — terminal: succeeded
    abandoned             — terminal: user explicitly gave up（legacy 态：无写入者）
    cancelled             — terminal: 经 cancel 协议协作式取消（诚实终态：不伪装完成）
    rejected              — terminal: 计划被人类拒绝且重规划机会已用尽（诚实终态：
                            不是失败、不是取消——是"我看过，不要这个计划"）
    paused                — 历史会话 fork 克隆任务状态（issue #476 产物；issue #499
                            起新克隆任务直接落 PENDING，本状态保留给存量数据与
                            "非运行中的可恢复起点"语义）。
    """

    PENDING = "pending"
    RUNNING = "running"
    WAITING_TOOL = "waiting_tool"
    WAITING_APPROVAL = "waiting_approval"
    WAITING_PLAN_APPROVAL = "waiting_plan_approval"
    WAITING_HUMAN = "waiting_human"
    FAILED = "failed"
    COMPLETED = "completed"
    ABANDONED = "abandoned"
    CANCELLED = "cancelled"
    REJECTED = "rejected"
    PAUSED = "paused"


# ── Valid transitions ──────────────────────────────────────────────────
_TRANSITIONS: dict[TaskStatus, set[TaskStatus]] = {
    TaskStatus.PENDING: {TaskStatus.RUNNING, TaskStatus.ABANDONED, TaskStatus.CANCELLED},
    TaskStatus.RUNNING: {
        TaskStatus.WAITING_TOOL,
        TaskStatus.WAITING_HUMAN,
        TaskStatus.WAITING_APPROVAL,
        TaskStatus.WAITING_PLAN_APPROVAL,
        TaskStatus.FAILED,
        TaskStatus.COMPLETED,
        TaskStatus.ABANDONED,
        TaskStatus.CANCELLED,
    },
    TaskStatus.WAITING_TOOL: {
        TaskStatus.RUNNING,
        TaskStatus.FAILED,
        TaskStatus.ABANDONED,
        TaskStatus.CANCELLED,
    },
    # HITL 审批等待（approval.py）：人类应答 → 回 RUNNING 续跑；取消 → 终态。
    TaskStatus.WAITING_APPROVAL: {TaskStatus.RUNNING, TaskStatus.FAILED, TaskStatus.CANCELLED},
    # 计划审批等待（plan approval）：approve/edit → 回 RUNNING 执行；
    # reject 且重规划额度用尽 → REJECTED 终态；取消 → CANCELLED；错误 → FAILED。
    TaskStatus.WAITING_PLAN_APPROVAL: {
        TaskStatus.RUNNING,
        TaskStatus.FAILED,
        TaskStatus.CANCELLED,
        TaskStatus.REJECTED,
    },
    TaskStatus.WAITING_HUMAN: {
        TaskStatus.RUNNING,
        TaskStatus.ABANDONED,
        TaskStatus.FAILED,
        TaskStatus.CANCELLED,
    },
    # terminal states
    # FAILED 还有 CANCELLED 边：失败任务上滞留的取消旗在下一次 resume 前被
    # 观察时如实收敛（用户已放弃，不复活）——见 checkpoint.begin_resume。
    TaskStatus.FAILED: {TaskStatus.RUNNING, TaskStatus.CANCELLED},
    TaskStatus.COMPLETED: set(),
    TaskStatus.ABANDONED: set(),
    TaskStatus.CANCELLED: set(),
    TaskStatus.REJECTED: set(),
    # fork 克隆任务（issue #476）：resume 边 → RUNNING；用户放弃/取消 → 终态。
    # 刻意不提供 RUNNING→PAUSED：PAUSED 只作为克隆起点存在，不是运行中暂停。
    TaskStatus.PAUSED: {
        TaskStatus.RUNNING,
        TaskStatus.ABANDONED,
        TaskStatus.CANCELLED,
    },
}


def can_transition(from_: TaskStatus, to: TaskStatus) -> bool:
    """Validate state transition."""
    return to in _TRANSITIONS.get(from_, set())


class AgentTaskApprovalDecision(Base):
    """审批决定账本的规范化投影（批次七十七）。

    真源仍是任务快照里的 ``run.approval_decisions``（append-only，恢复/回放
    依赖）。本表是**可重建的读模型**：审批收件箱的列表/计数/排序直接查索引，
    不再对每个请求做两次 ``JSON_TABLE``/``json_each`` 展开。

    - ``(task_id, args_hash)`` 唯一：同一动作重复记账只保留最新决定；
    - ``sort_epoch`` 是审批请求时间（缺失时退决定时间/任务创建时间）的 epoch
      秒，与收件箱游标键 `(sort_epoch, task_id, args_hash)` 完全一致；
    - ``organization_id``/``user_id``/``session_id`` 冗余自任务，用于单表
      组织/本人作用域过滤；运行状态仍 join ``agent_tasks`` 取当前值。
    """

    __tablename__ = "agent_task_approval_decisions"
    __table_args__ = (
        UniqueConstraint("task_id", "args_hash", name="uq_agent_task_approval_decisions_task_hash"),
        Index(
            "ix_agent_task_approval_decisions_org_sort",
            "organization_id",
            "sort_epoch",
            "task_id",
            "args_hash",
        ),
        Index(
            "ix_agent_task_approval_decisions_org_user_sort",
            "organization_id",
            "user_id",
            "sort_epoch",
            "task_id",
            "args_hash",
        ),
        Index(
            "ix_agent_task_approval_decisions_org_decision_sort",
            "organization_id",
            "decision",
            "sort_epoch",
            "task_id",
            "args_hash",
        ),
        Index("ix_agent_task_approval_decisions_task", "task_id"),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    organization_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("organizations.id"), nullable=False
    )
    user_id: Mapped[int] = mapped_column(Integer, ForeignKey("users.id"), nullable=False)
    session_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    task_id: Mapped[str] = mapped_column(String(36), ForeignKey("agent_tasks.id"), nullable=False)
    args_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    tool_name: Mapped[str] = mapped_column(String(128), nullable=False, default="")
    decision: Mapped[str] = mapped_column(String(16), nullable=False)
    requested_at_epoch: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    sort_epoch: Mapped[int] = mapped_column(BigInteger, nullable=False)
    decided_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    decided_by: Mapped[int | None] = mapped_column(Integer, nullable=True)
    risk_level: Mapped[str | None] = mapped_column(String(16), nullable=True)
    reason_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    args_summary: Mapped[Any | None] = mapped_column(JSON, nullable=True)
    args_redacted: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    expires_at_epoch: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False
    )


class AgentTask(Base):
    """Per-run agent task with checkpoint snapshot.

    One AgentTask row = one user agent request.  The context_snapshot
    column carries the full ExecutionContext.to_dict() at checkpoint
    boundaries, enabling resume from the last saved point.
    """

    __tablename__ = "agent_tasks"
    # 批次六十七：把迁移 066/067 建出的复合索引声明回 ORM 模型。此前它们只
    # 存在于迁移里，``Base.metadata.create_all`` 的测试库从未得到生产索引
    # 布局（审批收件箱的 org+status+created_at 分页依赖该布局）。索引名/列序
    # 必须与迁移 066/067 完全一致，迁移 078 会幂等确保它们存在。
    __table_args__ = (
        Index(
            "ix_agent_tasks_user_org_created",
            "user_id",
            "organization_id",
            "created_at",
        ),
        Index(
            "ix_agent_tasks_org_created",
            "organization_id",
            "created_at",
            "id",
        ),
        Index(
            "ix_agent_tasks_org_status_created",
            "organization_id",
            "status",
            "created_at",
            "id",
        ),
        Index(
            "ix_agent_tasks_org_model_created",
            "organization_id",
            "primary_model",
            "created_at",
            "id",
        ),
        # 批次七十七：审批收件箱的 pending 排序/过期/去重键（由 checkpoint
        # 写入路径维护，迁移 085 从 JSON 快照回填）。列可空：无 pending 的
        # 任务保持 NULL，历史行在迁移前也保持 NULL（读路径按可见性回落 JSON）。
        Index(
            "ix_agent_tasks_org_approval_sort",
            "organization_id",
            "approval_sort_epoch",
            "id",
        ),
        Index(
            "ix_agent_tasks_org_status_approval_sort",
            "organization_id",
            "status",
            "approval_sort_epoch",
            "approval_expires_epoch",
        ),
    )

    # ── Identity ──
    id: Mapped[str] = mapped_column(
        String(36),
        primary_key=True,
        default=lambda: uuid.uuid4().hex[:12],
    )
    user_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("users.id"),
        index=True,
    )
    organization_id: Mapped[int | None] = mapped_column(
        Integer,
        ForeignKey("organizations.id"),
        index=True,
    )
    # issue #476：run 所属的聊天会话（fork 的“运行中任务”判定与 checkpoint 克隆
    # 都按它关联）。可空——历史任务行早于该列，无法可靠回填（仅信封里有 session_id）。
    session_id: Mapped[str | None] = mapped_column(
        String(36),
        index=True,
        comment="聊天会话ID（fork/运行中判定用；历史行可为空）",
    )

    # ── Lifecycle ──
    status: Mapped[TaskStatus] = mapped_column(
        Enum(TaskStatus),
        default=TaskStatus.PENDING,
        index=True,
    )

    # ── Task content ──
    query: Mapped[str] = mapped_column(_QUERY_TEXT, comment="Original user query")
    plan_id: Mapped[str | None] = mapped_column(
        String(36),
        index=True,
        comment="Planner's Plan ID (Redis key ref)",
    )
    current_step_id: Mapped[str | None] = mapped_column(
        String(36),
        comment="Which PlanStep is being / was last executed",
    )

    # ── Checkpoint snapshot ──
    context_snapshot: Mapped[Any | None] = mapped_column(
        JSON,
        comment="ExecutionContext.to_dict() at last checkpoint",
    )
    # 批次七十七：审批收件箱的规范化 pending 键（checkpoint 写入时维护）。
    # 仅在快照含 ``run.pending_approval.args_hash`` 时非空；决定落库后清空。
    # BigInteger：MySQL FLOAT 只有 ~6 位有效数字，无法精确表示 10 位 epoch
    # 秒（游标会向上取整到小时级，翻页重复/丢行）。整数秒 + (task_id,
    # args_hash) 排序尾键保证稳定分页。
    approval_sort_epoch: Mapped[int | None] = mapped_column(
        BigInteger,
        nullable=True,
        comment="pending 排序键（requested_at epoch 秒；缺失回退任务创建时间）",
    )
    approval_expires_epoch: Mapped[int | None] = mapped_column(
        BigInteger, nullable=True, comment="pending 过期时间 epoch 秒（NULL=无限等待）"
    )
    approval_args_hash: Mapped[str | None] = mapped_column(
        String(64), nullable=True, comment="pending 动作参数指纹（收件箱去重键）"
    )

    # ── Progress ──
    completed_steps: Mapped[int] = mapped_column(Integer, default=0)
    total_steps: Mapped[int | None] = mapped_column(Integer)
    progress: Mapped[float] = mapped_column(Float, default=0.0)

    # ── Usage aggregate（批次五十）──
    # run 终态/暂停时由 token_usage_records 按 task_id 汇总写入；历史行保持
    # NULL（不回填），前端如实显示「—」。usage_by_model 形状：
    # {model: {"input_tokens": int, "output_tokens": int, "cost_usd": float}}。
    total_tokens: Mapped[int | None] = mapped_column(
        Integer, nullable=True, comment="run 级 token 汇总（历史行为 NULL）"
    )
    cost_usd: Mapped[float | None] = mapped_column(
        Float, nullable=True, comment="run 级成本汇总（USD，历史行为 NULL）"
    )
    primary_model: Mapped[str | None] = mapped_column(
        String(100), nullable=True, comment="token 用量最高的模型（历史行为 NULL）"
    )
    usage_by_model: Mapped[Any | None] = mapped_column(
        JSON, nullable=True, comment="按模型拆分的 token/成本汇总（历史行为 NULL）"
    )

    # ── Error context ──
    last_error: Mapped[str | None] = mapped_column(Text)
    last_error_type: Mapped[str | None] = mapped_column(String(50))

    # ── Retry ──
    retry_count: Mapped[int] = mapped_column(Integer, default=0)

    # ── Timestamps ──
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
    )
    updated_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        onupdate=func.now(),
    )
    completed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
    )
    expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        index=True,
        comment="When this task expires and can be cleaned up",
    )

    # ── State helpers ──

    @property
    def is_terminal(self) -> bool:
        return self.status in (
            TaskStatus.COMPLETED,
            TaskStatus.ABANDONED,
            TaskStatus.CANCELLED,
            TaskStatus.REJECTED,
        )

    @property
    def is_recoverable(self) -> bool:
        """Can this task be resumed?"""
        return self.status in (
            TaskStatus.RUNNING,
            TaskStatus.WAITING_TOOL,
            TaskStatus.WAITING_APPROVAL,
            TaskStatus.WAITING_PLAN_APPROVAL,
            TaskStatus.WAITING_HUMAN,
            TaskStatus.FAILED,
            TaskStatus.PAUSED,
        )

    def transition(self, to: TaskStatus) -> None:
        """Move to a new state, validating legality first."""
        if not can_transition(self.status, to):
            raise ValueError(f"Invalid transition: {self.status.value} → {to.value}")
        self.status = to
        if to in (
            TaskStatus.COMPLETED,
            TaskStatus.ABANDONED,
            TaskStatus.CANCELLED,
            TaskStatus.REJECTED,
        ):
            self.completed_at = datetime.utcnow()

    def __repr__(self) -> str:
        return (
            f"<AgentTask id={self.id!r} status={self.status.value!r} "
            f"steps={self.completed_steps}/{self.total_steps}>"
        )

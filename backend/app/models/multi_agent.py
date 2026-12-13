"""Multi-agent orchestration models（批次七十四）。

- ``agent_subagent_runs``：父子 run 关联与持久子任务行。``(parent_run_id,
  child_task_id)`` 唯一——完成过的子任务不会在父 run 恢复/重放时再次执行
  （副作用幂等边界）；``child_run_id`` 是每次子执行独立 trace/用量归因 id。
- ``agent_team_templates``：组织级团队模板（角色定义 JSON），``(organization_id,
  name)`` 唯一。

状态列是字符串闭集（与迁移 084 的列级 parity 一致，默认值只在 ORM/调用侧）；
时间列是 naive UTC。``role_json`` / ``depends_on_json`` 保存执行快照，崩溃后
无需重新向 LLM 要计划即可恢复（见 ``app.agent.multi_agent``）。
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import (
    JSON,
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

SUBAGENT_RUN_STATUSES = (
    "pending",
    "running",
    "completed",
    "failed",
    "cancelled",
    "skipped",
)
SUBAGENT_CONTEXT_MODES = ("isolated", "summary", "shared")
SUBAGENT_FAILURE_POLICIES = ("continue", "fail")

#: 终态：completed 的行绝不重跑；其余终态在显式重试/恢复时允许重新执行。
SUBAGENT_TERMINAL_STATUSES = ("completed", "failed", "cancelled", "skipped")


class AgentSubagentRun(Base):
    """一次子代理执行（durable child task）。"""

    __tablename__ = "agent_subagent_runs"
    __table_args__ = (
        UniqueConstraint(
            "parent_run_id",
            "child_task_id",
            name="uq_agent_subagent_runs_parent_child",
        ),
        Index("ix_agent_subagent_runs_parent_status", "parent_run_id", "status"),
        Index("ix_agent_subagent_runs_org_created", "organization_id", "created_at"),
        Index("ix_agent_subagent_runs_child_run", "child_run_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True, nullable=False)
    organization_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("organizations.id"),
        nullable=False,
        comment="所属组织（必填；跨组织不可见）",
    )
    parent_run_id: Mapped[str] = mapped_column(
        String(64),
        nullable=False,
        comment="父 AgentTask.id（软引用；父子 trace 关联键）",
    )
    child_task_id: Mapped[str] = mapped_column(
        String(64),
        nullable=False,
        comment="计划内子任务节点 id；(parent_run_id, child_task_id) 唯一",
    )
    child_run_id: Mapped[str] = mapped_column(
        String(36),
        nullable=False,
        comment="本次子执行 id（独立 trace/用量归因）",
    )
    role: Mapped[str | None] = mapped_column(
        String(64), nullable=True, comment="角色名；NULL=默认子代理"
    )
    role_json: Mapped[Any | None] = mapped_column(
        JSON, nullable=True, comment="角色定义快照（恢复用；不含密钥）"
    )
    task: Mapped[str] = mapped_column(
        Text, nullable=False, comment="子任务描述（仅执行/恢复用，trace 不返回）"
    )
    status: Mapped[str] = mapped_column(
        String(20), nullable=False, comment="pending/running/completed/failed/cancelled/skipped"
    )
    context_mode: Mapped[str] = mapped_column(
        String(20), nullable=False, comment="isolated/summary/shared"
    )
    depth: Mapped[int] = mapped_column(Integer, nullable=False, comment="DAG 层级（根=1）")
    depends_on_json: Mapped[Any | None] = mapped_column(
        JSON, nullable=True, comment="依赖节点 id 列表（恢复/展示用）"
    )
    model: Mapped[str | None] = mapped_column(String(100), nullable=True, comment="子执行模型")
    budget_tokens: Mapped[int | None] = mapped_column(
        Integer, nullable=True, comment="本子任务 token 预算（空=共享父预算）"
    )
    tokens_in: Mapped[int | None] = mapped_column(Integer, nullable=True, comment="输入 tokens")
    tokens_out: Mapped[int | None] = mapped_column(Integer, nullable=True, comment="输出 tokens")
    cost_usd: Mapped[float | None] = mapped_column(Float, nullable=True, comment="成本（USD）")
    latency_ms: Mapped[int | None] = mapped_column(Integer, nullable=True, comment="耗时（ms）")
    result_summary: Mapped[str | None] = mapped_column(
        Text, nullable=True, comment="完成结果摘要（恢复时复用，不重跑已完成子任务）"
    )
    error_type: Mapped[str | None] = mapped_column(
        String(50), nullable=True, comment="失败/跳过类别"
    )
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True, comment="脱敏错误信息")
    # 批次七十四评审 F4：子任务领取租约（CAS 防重复执行）。lease_expires_at
    # 为空/已过期 = 可被恢复领取；活跃租约 = 其他执行者拥有，恢复必须跳过。
    lease_owner: Mapped[str | None] = mapped_column(
        String(64), nullable=True, comment="执行者标识（CAS 租约）"
    )
    lease_expires_at: Mapped[datetime | None] = mapped_column(
        DateTime, nullable=True, comment="租约到期时间（naive UTC）"
    )
    started_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)


class AgentTeamTemplate(Base):
    """组织级团队模板：一组角色定义（name/instructions/allowed_tools/model/context_mode）。"""

    __tablename__ = "agent_team_templates"
    __table_args__ = (
        UniqueConstraint("organization_id", "name", name="uq_agent_team_templates_org_name"),
        Index("ix_agent_team_templates_org_created", "organization_id", "created_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True, nullable=False)
    organization_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("organizations.id"),
        nullable=False,
        comment="所属组织（必填）",
    )
    name: Mapped[str] = mapped_column(String(100), nullable=False, comment="模板名称；同组织唯一")
    description: Mapped[str | None] = mapped_column(Text, nullable=True, comment="描述")
    roles_json: Mapped[Any] = mapped_column(
        JSON, nullable=False, comment="角色定义数组（规范化后的白名单字段）"
    )
    created_by: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("users.id"), nullable=True, comment="创建者"
    )
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)

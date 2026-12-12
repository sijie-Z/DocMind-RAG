"""
Agent 工作流数据库模型
"""

from datetime import datetime
from typing import Any, Optional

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
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.database import Base
from app.core.time_utils import utcnow


class Workflow(Base):
    """工作流定义"""

    __tablename__ = "workflows"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(100), comment="工作流名称")
    description: Mapped[str | None] = mapped_column(Text, comment="工作流描述")
    flow_data: Mapped[Any | None] = mapped_column(JSON, comment="工作流节点和边配置")
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, comment="是否启用")
    # 租户边界（A2 P0）：工作流按组织隔离；NULL = 迁移前的历史遗留行，
    # 由 010 迁移按 created_by 的用户组织回填，回填前对所有租户不可见。
    organization_id: Mapped[int | None] = mapped_column(
        Integer,
        ForeignKey("organizations.id"),
        index=True,
        comment="所属组织",
    )
    created_by: Mapped[int | None] = mapped_column(Integer, ForeignKey("users.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, onupdate=utcnow)
    # 批次五十一：当前草稿版本 / 已发布版本指针。这里是**软引用**（不建数据库
    # 外键）：workflow_versions.workflow_id 已外键引用 workflows，反向再加外键
    # 会形成循环（MySQL 删除/级联路径复杂）。归属由应用层校验：版本必须属于
    # 同一 workflow / organization。
    current_version_id: Mapped[int | None] = mapped_column(
        Integer, comment="当前草稿版本 workflow_versions.id（软引用）"
    )
    published_version_id: Mapped[int | None] = mapped_column(
        Integer, comment="已发布版本 workflow_versions.id（软引用）"
    )

    executions: Mapped[list["WorkflowExecution"]] = relationship(
        "WorkflowExecution", back_populates="workflow", lazy="dynamic"
    )


class WorkflowVersion(Base):
    """工作流不可变版本快照（批次五十一）。

    每次保存生成一行；``flow_data`` / ``name`` / ``description`` 写入后永不
    改写。``published_at`` 只记录首次发布时刻。``(workflow_id, version_number)``
    唯一约束同时承担并发保存的序列化（冲突由端点转 409）。
    """

    __tablename__ = "workflow_versions"
    __table_args__ = (
        UniqueConstraint(
            "workflow_id", "version_number", name="uq_workflow_versions_workflow_number"
        ),
        Index(
            "ix_workflow_versions_org_workflow_version",
            "organization_id",
            "workflow_id",
            "version_number",
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    workflow_id: Mapped[int] = mapped_column(Integer, ForeignKey("workflows.id"))
    organization_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("organizations.id"), comment="所属组织（冗余键，供组织级查询）"
    )
    version_number: Mapped[int] = mapped_column(Integer, comment="工作流内递增版本号（从 1 开始）")
    flow_data: Mapped[Any | None] = mapped_column(JSON, comment="不可变流程快照")
    name: Mapped[str] = mapped_column(String(100), comment="版本创建时的工作流名称快照")
    description: Mapped[str | None] = mapped_column(Text, comment="版本创建时的工作流描述快照")
    created_by: Mapped[int | None] = mapped_column(Integer, ForeignKey("users.id"))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    published_at: Mapped[datetime | None] = mapped_column(
        DateTime, comment="首次发布时间；从未发布为 NULL"
    )


class WorkflowExecution(Base):
    """工作流执行记录"""

    __tablename__ = "workflow_executions"
    __table_args__ = (
        Index("ix_workflow_executions_workflow_created", "workflow_id", "created_at", "id"),
        Index("ix_workflow_executions_status_created", "status", "created_at", "id"),
        Index("ix_workflow_executions_resume_token", "resume_token"),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    workflow_id: Mapped[int] = mapped_column(Integer, ForeignKey("workflows.id"))
    # 批次五十一：执行绑定的版本与归属。历史执行保持 NULL（「未知版本」），
    # 绝不按当前草稿回填猜测。三列均为**软引用**（迁移 068 只加可空列，不建
    # DB 外键）：避免 create_all / alembic 两种建库路径的 FK 漂移，也避免
    # MySQL 降级删列被外键阻塞（1553）；归属由应用层校验。
    workflow_version_id: Mapped[int | None] = mapped_column(
        Integer, comment="执行所使用的版本快照（软引用 workflow_versions.id）"
    )
    organization_id: Mapped[int | None] = mapped_column(
        Integer, comment="执行时所属组织（软引用 organizations.id）"
    )
    executed_by: Mapped[int | None] = mapped_column(
        Integer, comment="执行发起人（软引用 users.id）"
    )
    status: Mapped[str] = mapped_column(
        String(20),
        default="pending",
        comment=(
            "执行状态: pending, running, paused, completed, failed, cancelled, rejected, timed_out"
        ),
    )
    input_data: Mapped[Any | None] = mapped_column(JSON, comment="输入数据")
    output_data: Mapped[Any | None] = mapped_column(JSON, comment="输出结果")
    node_results: Mapped[Any | None] = mapped_column(JSON, comment="各节点执行结果")
    error_message: Mapped[str | None] = mapped_column(Text, comment="错误信息")
    started_at: Mapped[datetime | None] = mapped_column(DateTime, comment="开始时间")
    completed_at: Mapped[datetime | None] = mapped_column(DateTime, comment="完成时间")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    # 批次七十一：HITL / 检查点 / 崩溃恢复。checkpoint_json 保存调度快照
    # （当前状态、节点结果、边状态、待审批节点），resume_token 是一次性
    # 恢复令牌；checkpoint_version 预留快照格式演进。全部可空：历史行零回填。
    checkpoint_json: Mapped[Any | None] = mapped_column(JSON, comment="调度检查点快照")
    resume_token: Mapped[str | None] = mapped_column(
        String(128), comment="暂停恢复令牌（一次性；恢复后清空）"
    )
    checkpoint_version: Mapped[int | None] = mapped_column(
        Integer, default=0, comment="检查点格式版本"
    )
    parent_execution_id: Mapped[int | None] = mapped_column(
        Integer, comment="父执行 id（子流程执行关联；软引用）"
    )

    workflow: Mapped[Optional["Workflow"]] = relationship("Workflow", back_populates="executions")


class WorkflowNodeRun(Base):
    """单次节点运行记录（批次七十一）。

    ``(execution_id, node_id, attempt)`` 唯一：恢复/重试时重复插入被数据库
    拒绝，配合「已完成节点结果复用」构成副作用幂等防线（side-effect guard）。
    ``state_updates_json`` 保存节点返回的增量，恢复时可精确回放，不重跑节点。
    """

    __tablename__ = "workflow_node_runs"
    __table_args__ = (
        UniqueConstraint(
            "execution_id",
            "node_id",
            "attempt",
            name="uq_workflow_node_runs_execution_node_attempt",
        ),
        Index("ix_workflow_node_runs_execution_status", "execution_id", "status"),
        Index("ix_workflow_node_runs_execution_node", "execution_id", "node_id"),
    )

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    execution_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("workflow_executions.id"), comment="所属执行"
    )
    workflow_id: Mapped[int | None] = mapped_column(Integer, comment="工作流 id（冗余键，软引用）")
    node_id: Mapped[str] = mapped_column(String(100), comment="节点 id")
    node_type: Mapped[str] = mapped_column(String(50), comment="节点类型")
    attempt: Mapped[int] = mapped_column(Integer, default=1, comment="尝试序号（从 1 开始）")
    status: Mapped[str] = mapped_column(
        String(20), default="running", comment="running, completed, failed"
    )
    idempotency_key: Mapped[str | None] = mapped_column(String(128), comment="副作用幂等键（预留）")
    output_json: Mapped[Any | None] = mapped_column(JSON, comment="节点输出快照")
    state_updates_json: Mapped[Any | None] = mapped_column(
        JSON, comment="节点返回的 state 增量（恢复回放用）"
    )
    error_message: Mapped[str | None] = mapped_column(Text, comment="错误信息")
    started_at: Mapped[datetime | None] = mapped_column(DateTime, comment="开始时间")
    completed_at: Mapped[datetime | None] = mapped_column(DateTime, comment="完成时间")
    duration_ms: Mapped[int | None] = mapped_column(Integer, comment="耗时（毫秒）")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class NodeDefinition(Base):
    """节点定义"""

    __tablename__ = "node_definitions"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    node_type: Mapped[str] = mapped_column(String(50), unique=True, comment="节点类型标识")
    name: Mapped[str] = mapped_column(String(100), comment="节点显示名称")
    category: Mapped[str] = mapped_column(
        String(50), default="llm", comment="节点分类: llm, tool, io, logic"
    )
    description: Mapped[str | None] = mapped_column(Text, comment="节点描述")
    default_config: Mapped[Any | None] = mapped_column(JSON, comment="默认配置")
    input_schema: Mapped[Any | None] = mapped_column(JSON, comment="输入参数定义")
    output_schema: Mapped[Any | None] = mapped_column(JSON, comment="输出参数定义")
    icon: Mapped[str | None] = mapped_column(String(50), comment="图标名称")
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)

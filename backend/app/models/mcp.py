"""出站 MCP 生命周期数据模型（批次五十五，迁移 070）。

三张表：

- ``mcp_server_configs``：server 定义。``organization_id`` 为空 = 平台全局；
  非空 = 组织私有。``(scope_key, name)`` 唯一——``scope_key`` 是
  ``COALESCE(organization_id, 0)`` 的生成列（MySQL/SQLite 都支持），否则
  MySQL 的 UNIQUE 允许多个 NULL，全局同名 server 会重复。
  ``headers_encrypted`` / ``env_encrypted`` 只存 Fernet 密文（复用
  ``WEBHOOK_ENCRYPTION_KEY``），API/日志/审计永不含明文。
- ``mcp_org_enablements``：组织对（全局）server 的收窄策略：
  ``enabled`` 只能把平台已启用的 server 再关小；``tool_allowlist`` 非空时
  只暴露名单内工具。组织永远不能扩大平台禁用面。
- ``mcp_outbound_audit``：每次出站 ``tools/call`` 一行：server/tool/status/
  latency/error_code，**不含参数、返回值、headers/env、密钥或错误正文**。
  ``server_id`` 为 SET NULL，server 删除后审计仍保留（``server_name`` 冗余）。

状态语义：DB 是配置真源；运行态（连接/注册工具/last_error）在每进程
``MCPManager`` 内存中，重启后由启动加载重建。
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import (
    Boolean,
    Computed,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.sql import func

from app.core.database import Base

# 生成列表达式：组织 NULL 归一为 0（organizations.id 从 1 开始）。
SCOPE_KEY_EXPRESSION = "COALESCE(organization_id, 0)"

VALID_TRANSPORTS = ("stdio", "http", "sse")


class MCPServerConfig(Base):
    """一个出站 MCP server 定义（平台全局或组织私有）。"""

    __tablename__ = "mcp_server_configs"
    __table_args__ = (
        UniqueConstraint("scope_key", "name", name="uq_mcp_server_configs_scope_name"),
        Index("ix_mcp_server_configs_org_enabled", "organization_id", "enabled"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    organization_id: Mapped[int | None] = mapped_column(
        Integer,
        ForeignKey("organizations.id", ondelete="CASCADE"),
        nullable=True,
        comment="所属组织；NULL = 平台全局（组织删除级联清理私有 server）",
    )
    scope_key: Mapped[int] = mapped_column(
        Integer,
        # VIRTUAL 而非 STORED：MySQL 禁止“作为 STORED 生成列基列的外键”使用
        # ON DELETE CASCADE（错误 1215）；VIRTUAL 列可建唯一索引且允许级联。
        Computed(SCOPE_KEY_EXPRESSION, persisted=False),
        nullable=False,
        comment="生成列：COALESCE(organization_id, 0)，用于 NULL 安全的唯一约束",
    )
    name: Mapped[str] = mapped_column(
        String(100), nullable=False, comment="server 名（同 scope 内唯一）"
    )
    transport: Mapped[str] = mapped_column(
        String(16), nullable=False, default="http", server_default="http", comment="stdio/http/sse"
    )
    url: Mapped[str | None] = mapped_column(
        String(2048), nullable=True, comment="http/sse 端点（https 默认，http 仅开发开关）"
    )
    command: Mapped[str | None] = mapped_column(String(255), nullable=True, comment="stdio 命令")
    args: Mapped[str | None] = mapped_column(Text, nullable=True, comment="stdio 参数 JSON 数组")
    cwd: Mapped[str | None] = mapped_column(String(1024), nullable=True, comment="stdio 工作目录")
    headers_encrypted: Mapped[str | None] = mapped_column(
        Text, nullable=True, comment="HTTP headers JSON 的 Fernet 密文（明文永不落库）"
    )
    env_encrypted: Mapped[str | None] = mapped_column(
        Text, nullable=True, comment="stdio env JSON 的 Fernet 密文（明文永不落库）"
    )
    description: Mapped[str] = mapped_column(
        String(500), nullable=False, default="", server_default="", comment="展示说明"
    )
    enabled: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default="0",
        comment="平台/组织是否启用（组织策略只能在此基础上收窄）",
    )
    allow_private_network: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default="0",
        comment="SSRF 私网豁免（仅平台管理员可设；默认否）",
    )
    verify_tls: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=True,
        server_default="1",
        comment="TLS 证书校验（默认开；开发开关门下才可关）",
    )
    timeout: Mapped[int] = mapped_column(
        Integer, nullable=False, default=30, server_default="30", comment="单次请求超时秒"
    )
    rate_limit: Mapped[int] = mapped_column(
        Integer, nullable=False, default=10, server_default="10", comment="每工具 QPS 上限"
    )
    created_by: Mapped[int | None] = mapped_column(
        Integer,
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
        comment="创建者（用户删除置 NULL）",
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now(), comment="创建时间（UTC）"
    )
    updated_at: Mapped[datetime | None] = mapped_column(
        DateTime, nullable=True, onupdate=func.now(), comment="最后更新时间（UTC）"
    )


class MCPOrgEnablement(Base):
    """组织对全局 MCP server 的收窄策略（组织私有 server 不需要本表）。"""

    __tablename__ = "mcp_org_enablements"
    __table_args__ = (
        UniqueConstraint("organization_id", "server_id", name="uq_mcp_org_enablements_org_server"),
        Index("ix_mcp_org_enablements_server", "server_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    organization_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("organizations.id", ondelete="CASCADE"),
        nullable=False,
        comment="组织（删除级联清理策略）",
    )
    server_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("mcp_server_configs.id", ondelete="CASCADE"),
        nullable=False,
        comment="目标 server（删除级联清理策略）",
    )
    enabled: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=True,
        server_default="1",
        comment="组织是否启用（不能覆盖平台禁用）",
    )
    tool_allowlist: Mapped[str | None] = mapped_column(
        Text,
        nullable=True,
        comment="工具名 JSON 数组；NULL = 全部（只能收窄，不能扩大平台禁用面）",
    )
    updated_by: Mapped[int | None] = mapped_column(
        Integer,
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
        comment="最后更新者（用户删除置 NULL）",
    )
    updated_at: Mapped[datetime | None] = mapped_column(
        DateTime, nullable=True, onupdate=func.now(), comment="最后更新时间（UTC）"
    )


class MCPConfigMeta(Base):
    """MCP 配置生命周期元数据（如旧 JSON 一次性导入标记）。"""

    __tablename__ = "mcp_config_meta"

    key: Mapped[str] = mapped_column(String(100), primary_key=True)
    value: Mapped[str | None] = mapped_column(Text, nullable=True, comment="元数据值")
    updated_at: Mapped[datetime | None] = mapped_column(
        DateTime, nullable=True, onupdate=func.now(), comment="最后更新时间（UTC）"
    )


class MCPOutboundAudit(Base):
    """出站 MCP 调用审计（有界保留；绝不含参数/结果/密钥/错误正文）。"""

    __tablename__ = "mcp_outbound_audit"
    __table_args__ = (
        Index("ix_mcp_outbound_audit_org_created", "organization_id", "created_at"),
        Index("ix_mcp_outbound_audit_server_created", "server_id", "created_at"),
        Index("ix_mcp_outbound_audit_created", "created_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    organization_id: Mapped[int | None] = mapped_column(
        Integer,
        nullable=True,
        comment="调用上下文组织；NULL = 平台上下文/未知（只有平台管理员可查）",
    )
    server_id: Mapped[int | None] = mapped_column(
        Integer,
        ForeignKey("mcp_server_configs.id", ondelete="SET NULL"),
        nullable=True,
        comment="server id（删除后 SET NULL，审计保留）",
    )
    server_name: Mapped[str | None] = mapped_column(
        String(100), nullable=True, comment="冗余 server 名（server 删除后仍可读）"
    )
    tool_name: Mapped[str] = mapped_column(String(200), nullable=False, comment="MCP 工具名")
    status: Mapped[str] = mapped_column(
        String(20), nullable=False, comment="success/error/timeout/unreachable/validation_error"
    )
    latency_ms: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0", comment="调用耗时毫秒"
    )
    error_code: Mapped[str | None] = mapped_column(
        String(64), nullable=True, comment="稳定错误码（不含错误正文）"
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now(), comment="创建时间（UTC）"
    )

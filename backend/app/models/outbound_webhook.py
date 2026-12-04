"""组织级出站 Webhook 数据模型（批次四十）。

两张表（迁移 064）：

- ``outbound_webhook_endpoints``：组织级出站端点。``url`` 入库前经 SSRF
  安全校验（http/https、无 userinfo、DNS 解析结果非私网/环回/链路本地/
  元数据，除非显式 ``OUTBOUND_WEBHOOK_ALLOW_PRIVATE=true``）；``secret_encrypted``
  只存 Fernet 密文，明文只在创建/轮换响应出现一次。
- ``outbound_webhook_deliveries``：可靠投递 outbox。连接器同步失败或文档处理
  终态失败后，为每个启用且订阅对应事件的端点写一行 ``pending``；后台 poll
  循环领取、签名发送、按 1m/5m 退避重试，3 次后 ``terminal``。
  投递与业务链路解耦：入队失败只记日志，绝不阻塞告警/同步/文档处理。

状态机::

    pending  ──领取──▶ 发送 ──2xx──▶ succeeded（终态）
       │                 │
       │                 ├─429/5xx/网络─▶ failed（next_attempt_at 到点重试）
       │                 └─其它 4xx/3xx/禁用─▶ terminal（终态，不再重试）
       └─端点被禁用/删除前未被领取：领取时检测到禁用 → terminal

``attempts`` 同时充当无 token 租约的 fencing 代数：领取时 +1 并把
``next_attempt_at`` 推到租约到期；发送写回带 ``attempts == 领取值`` 条件，
超时重领后的旧 worker 写不进去（result 丢弃，最多一次重复投递）。
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import (
    Boolean,
    DateTime,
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

# MySQL TEXT 只有 64 KiB：有界事件 JSON 通常很小，但仍用 MEDIUMTEXT 与入站
# webhook 的 payload 口径一致，避免未来字段扩充时静默 DataError。
_PAYLOAD_TEXT = Text().with_variant(mysql.MEDIUMTEXT(), "mysql")


class OutboundWebhookDeliveryStatus:
    """投递状态闭集（String 列；避免 MySQL ENUM 的 downgrade/扩展成本）。"""

    PENDING = "pending"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    TERMINAL = "terminal"

    ALL = (PENDING, SUCCEEDED, FAILED, TERMINAL)


class OutboundWebhookEndpoint(Base):
    __tablename__ = "outbound_webhook_endpoints"
    __table_args__ = (
        UniqueConstraint("org_id", "name", name="uq_outbound_webhook_endpoints_org_name"),
        Index("ix_outbound_webhook_endpoints_org_enabled", "org_id", "enabled"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    org_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("organizations.id", ondelete="CASCADE"),
        nullable=False,
        comment="所属组织（删除组织时级联清理）",
    )
    name: Mapped[str] = mapped_column(String(100), nullable=False, comment="端点名称（组织内唯一）")
    url: Mapped[str] = mapped_column(String(2048), nullable=False, comment="投递 URL（http/https）")
    secret_encrypted: Mapped[str] = mapped_column(
        Text,
        nullable=False,
        comment="HMAC secret 的 Fernet 密文（复用 WEBHOOK_ENCRYPTION_KEY）",
    )
    events: Mapped[str] = mapped_column(
        Text,
        nullable=False,
        comment=(
            "订阅事件 JSON 数组（闭集："
            '["connector.sync_failed","document.processing_failed"]）'
        ),
    )
    enabled: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=True,
        server_default="0",
        comment="是否启用（禁用端点不入队/不投递）",
    )
    created_by: Mapped[int | None] = mapped_column(
        Integer,
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
        comment="创建者（用户删除时置 NULL）",
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now(), comment="创建时间（UTC）"
    )
    updated_at: Mapped[datetime | None] = mapped_column(
        DateTime, nullable=True, onupdate=func.now(), comment="最后更新时间（UTC）"
    )


class OutboundWebhookDelivery(Base):
    __tablename__ = "outbound_webhook_deliveries"
    __table_args__ = (
        Index(
            "ix_outbound_webhook_deliveries_status_next_attempt",
            "status",
            "next_attempt_at",
        ),
        Index(
            "ix_outbound_webhook_deliveries_endpoint_created",
            "endpoint_id",
            "created_at",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    endpoint_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("outbound_webhook_endpoints.id", ondelete="CASCADE"),
        nullable=False,
        comment="目标端点（删除端点时级联清理投递）",
    )
    org_id: Mapped[int] = mapped_column(
        Integer, nullable=False, comment="组织ID（冗余，便于按组织查询）"
    )
    event_type: Mapped[str] = mapped_column(String(64), nullable=False, comment="事件类型（闭集）")
    payload: Mapped[str] = mapped_column(
        _PAYLOAD_TEXT,
        nullable=False,
        comment="有界事件 JSON 文本（不含 URL/正文/令牌/错误原文）",
    )
    status: Mapped[str] = mapped_column(
        String(20),
        nullable=False,
        default=OutboundWebhookDeliveryStatus.PENDING,
        server_default=OutboundWebhookDeliveryStatus.PENDING,
        comment="pending/succeeded/failed/terminal",
    )
    attempts: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
        server_default="0",
        comment="已开始的发送尝试次数（含首次）",
    )
    next_attempt_at: Mapped[datetime | None] = mapped_column(
        DateTime, nullable=True, comment="下次尝试时间（pending/failed 的到点判据）"
    )
    last_response_code: Mapped[int | None] = mapped_column(
        Integer, nullable=True, comment="最近一次 HTTP 状态码"
    )
    last_error: Mapped[str | None] = mapped_column(
        String(500), nullable=True, comment="最近一次失败的安全摘要（脱敏、限长）"
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now(), comment="创建时间（UTC）"
    )
    updated_at: Mapped[datetime | None] = mapped_column(
        DateTime, nullable=True, onupdate=func.now(), comment="最后更新时间（UTC）"
    )

    def event_dict(self) -> dict[str, Any] | None:
        """解析 payload（损坏返回 None；调用方按 terminal 处理）。"""
        import json

        try:
            data = json.loads(self.payload)
        except (TypeError, ValueError):
            return None
        return data if isinstance(data, dict) else None

"""IM 网关数据模型（批次五十七，迁移 071）。

三张表：

- ``im_channel_configs``：组织级 IM 渠道。provider ∈ {feishu, dingtalk, slack}；
  app secret / signing secret / verification token 只存 Fernet 密文（独立
  ``IM_ENCRYPTION_KEY``），管理 API 只回掩码与 configured 布尔值。
- ``im_channel_bindings``：外部身份 → DocMind 身份/会话策略映射。
  唯一键 ``(channel_id, external_tenant_id, external_chat_id, external_user_id)``；
  ``docmind_user_id`` 可空（显式“未映射”状态：事件不跑 Agent、只回绑定引导）。
  ``session_mode`` ∈ {per_user, per_chat}。
- ``im_inbound_events``：入站事件持久化 outbox + 状态机。
  幂等键 ``(channel_id, event_id)`` 由 DB 唯一约束最终仲裁；原始 body 只存
  Fernet 密文（``payload_encrypted``，处理后清空），绝不落正文明文；最终回复
  正文同样只存密文，发送成功后清空。同一行同时承载“处理阶段”和“回复阶段”
  两个串行阶段（``status`` 单调推进；``processing_token``/``lease_version``
  是跨 worker 的租约 fencing 列）。

状态机（``IMInboundStatus``）::

    received ──claim──▶ processing ──agent 成功──▶ replying ──send 2xx──▶ succeeded
        │                    │                        │
        │                    └─agent 失败/超限──▶ failed（终态）
        │                                             └─send 重试耗尽──▶ failed（终态）
        └─不支持的事件类型──▶ ignored（终态，不回复）

处理租约超时（``processing_started_at`` 超过 ``IM_PROCESSING_LEASE_SECONDS``）
可被重新领取；领取时轮换 ``processing_token`` 并 ``lease_version += 1``，
旧 worker 的写回带 token 条件自然失效（单写者不变量）。回复阶段同理：发送
前把 ``status=replying`` 并领取（token 轮换），发送结果带 token 写回。

与任务书 §数据 的差异（有意为之）：任务书只要求 ``status/payload_hash`` 等
最小列；没有 ``payload_encrypted`` 就无法在请求结束之后异步处理事件（入站
ack 必须 202 快速返回）。这是 outbox 语义的必要补充，且正文只存密文、终态
清空，满足“payload 不存正文（或加密+TTL）”。回复 outbox 字段（reply_*）同理
——回复是入站事件的 1:1 副作用，复用同一行而不是新建第四张表/Kafka topic。
"""

from __future__ import annotations

import uuid
from datetime import datetime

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

# MySQL TEXT 只有 64 KiB；入站 body 上限默认 1 MiB，回复正文也可能较长。
_PAYLOAD_TEXT = Text().with_variant(mysql.MEDIUMTEXT(), "mysql")


def _uuid_str() -> str:
    return str(uuid.uuid4())


class IMProvider:
    """provider 闭集（String 列；避免 MySQL ENUM 的 downgrade/扩展成本）。"""

    FEISHU = "feishu"
    DINGTALK = "dingtalk"
    SLACK = "slack"
    ALL = (FEISHU, DINGTALK, SLACK)


class IMSessionMode:
    """会话映射方式。

    per_user — 每个 (tenant, chat, user) 一个会话（默认；会话归属真实映射用户）。
    per_chat — 每个 (tenant, chat) 一个共享会话，归属渠道服务账号（channel.created_by），
               Agent 运行仍以映射用户身份执行工具 ACL。
    """

    PER_USER = "per_user"
    PER_CHAT = "per_chat"
    ALL = (PER_USER, PER_CHAT)


class IMBindingStatus:
    """事件处理时解析出的绑定状态（审计/引导回复的依据）。"""

    MAPPED = "mapped"
    UNMAPPED = "unmapped"  # 绑定行存在但 docmind_user_id 为空
    NO_BINDING = "no_binding"  # 完全没有绑定行
    IGNORED = "ignored"  # 事件类型不处理（如 bot 自己的消息）


class IMInboundStatus:
    """入站事件状态机（String 列）。"""

    RECEIVED = "received"
    PROCESSING = "processing"
    REPLYING = "replying"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    IGNORED = "ignored"

    ALL = (RECEIVED, PROCESSING, REPLYING, SUCCEEDED, FAILED, IGNORED)
    TERMINAL = (SUCCEEDED, FAILED, IGNORED)


class IMReplyKind:
    """回复语义（审计与前台展示；正文不入库明文）。"""

    ANSWER = "answer"
    APPROVAL = "approval"
    GUIDANCE = "guidance"
    ERROR = "error"
    TEST = "test"


class IMChannelConfig(Base):
    __tablename__ = "im_channel_configs"
    __table_args__ = (
        UniqueConstraint(
            "organization_id", "provider", "name", name="uq_im_channel_configs_org_provider_name"
        ),
        Index("ix_im_channel_configs_org_enabled", "organization_id", "enabled"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid_str)
    organization_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("organizations.id", ondelete="CASCADE"),
        nullable=False,
        comment="所属组织（删除组织级联清理渠道）",
    )
    provider: Mapped[str] = mapped_column(
        String(16), nullable=False, comment="feishu/dingtalk/slack"
    )
    name: Mapped[str] = mapped_column(String(100), nullable=False, comment="渠道名（组织内唯一）")
    # app_id / client_id：飞书 App ID、钉钉 Client ID(SuiteKey)、Slack Client ID。
    app_id: Mapped[str] = mapped_column(
        String(255), nullable=False, server_default="", comment="provider 应用 ID"
    )
    # 飞书 App Secret / 钉钉 AppSecret / Slack Bot Token（xoxb-）。只存 Fernet 密文。
    app_secret_encrypted: Mapped[str] = mapped_column(
        Text, nullable=False, comment="app secret 的 Fernet 密文（写后掩码）"
    )
    # 飞书 Encrypt Key / Slack Signing Secret / 钉钉可选第二签名密钥。
    signing_secret_encrypted: Mapped[str | None] = mapped_column(
        Text, nullable=True, comment="signing/encrypt secret 的 Fernet 密文"
    )
    # 飞书 Verification Token / Slack legacy verification token；钉钉留空。
    verification_token_encrypted: Mapped[str | None] = mapped_column(
        Text, nullable=True, comment="verification token 的 Fernet 密文"
    )
    enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default="0", comment="是否启用"
    )
    created_by: Mapped[int | None] = mapped_column(
        Integer,
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
        comment="创建者（组织服务账号；per_chat 会话归属）",
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now(), comment="创建时间（UTC）"
    )
    updated_at: Mapped[datetime | None] = mapped_column(
        DateTime, nullable=True, onupdate=func.now(), comment="最后更新时间（UTC）"
    )


class IMChannelBinding(Base):
    __tablename__ = "im_channel_bindings"
    __table_args__ = (
        UniqueConstraint(
            "channel_id",
            "external_tenant_id",
            "external_chat_id",
            "external_user_id",
            name="uq_im_channel_bindings_external_identity",
        ),
        Index("ix_im_channel_bindings_org", "organization_id"),
        Index("ix_im_channel_bindings_channel", "channel_id"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid_str)
    organization_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("organizations.id", ondelete="CASCADE"),
        nullable=False,
        comment="组织ID（必须与 channel.organization_id 一致）",
    )
    channel_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("im_channel_configs.id", ondelete="CASCADE"),
        nullable=False,
        comment="渠道ID",
    )
    external_tenant_id: Mapped[str] = mapped_column(
        String(128),
        nullable=False,
        server_default="",
        comment="外部租户（飞书 tenant_key/Slack team）",
    )
    external_chat_id: Mapped[str] = mapped_column(
        String(128), nullable=False, comment="外部会话（chat_id/channel/conversationId）"
    )
    external_user_id: Mapped[str] = mapped_column(
        String(128), nullable=False, comment="外部用户（open_id/user_id/Slack user）"
    )
    docmind_user_id: Mapped[int | None] = mapped_column(
        Integer,
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
        comment="映射的 DocMind 用户；NULL = 未映射（只回绑定引导，不跑 Agent）",
    )
    default_agent_id: Mapped[str | None] = mapped_column(
        String(36), nullable=True, comment="默认 Agent ID（预留；NULL = 默认 Agent）"
    )
    session_mode: Mapped[str] = mapped_column(
        String(16),
        nullable=False,
        default=IMSessionMode.PER_USER,
        server_default=IMSessionMode.PER_USER,
        comment="per_user/per_chat",
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now(), comment="创建时间（UTC）"
    )


class IMInboundEvent(Base):
    __tablename__ = "im_inbound_events"
    __table_args__ = (
        # DB 唯一约束是幂等最终仲裁（Redis SET NX 只是快路径）。
        UniqueConstraint("channel_id", "event_id", name="uq_im_inbound_events_channel_event"),
        Index("ix_im_inbound_events_status_next_attempt", "status", "reply_next_attempt_at"),
        Index("ix_im_inbound_events_status_processing", "status", "processing_started_at"),
        Index("ix_im_inbound_events_org_received", "organization_id", "received_at"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid_str)
    channel_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("im_channel_configs.id", ondelete="CASCADE"),
        nullable=False,
        comment="渠道ID",
    )
    organization_id: Mapped[int] = mapped_column(
        Integer, nullable=False, comment="组织ID（冗余，便于隔离查询）"
    )
    provider: Mapped[str] = mapped_column(String(16), nullable=False, comment="provider")
    event_id: Mapped[str] = mapped_column(
        String(200), nullable=False, comment="provider 事件ID（幂等键）"
    )
    event_type: Mapped[str] = mapped_column(
        String(64), nullable=False, server_default="", comment="provider 事件类型"
    )
    status: Mapped[str] = mapped_column(
        String(20),
        nullable=False,
        default=IMInboundStatus.RECEIVED,
        server_default=IMInboundStatus.RECEIVED,
        comment="received/processing/replying/succeeded/failed/ignored",
    )
    payload_hash: Mapped[str] = mapped_column(
        String(64), nullable=False, server_default="", comment="原始 body sha256"
    )
    # 原始 body（明文 JSON）的 Fernet 密文；处理完成后置 NULL（TTL 语义：
    # 行进入终态即清空）。绝不落正文明文。
    payload_encrypted: Mapped[str | None] = mapped_column(
        _PAYLOAD_TEXT, nullable=True, comment="原始 body 的 Fernet 密文（处理后清空）"
    )
    external_tenant_id: Mapped[str] = mapped_column(
        String(128), nullable=False, server_default="", comment="外部租户ID（解析结果）"
    )
    external_chat_id: Mapped[str] = mapped_column(
        String(128), nullable=False, server_default="", comment="外部会话ID（解析结果）"
    )
    external_user_id: Mapped[str] = mapped_column(
        String(128), nullable=False, server_default="", comment="外部用户ID（解析结果）"
    )
    binding_status: Mapped[str] = mapped_column(
        String(16),
        nullable=False,
        server_default="",
        comment="mapped/unmapped/no_binding/ignored",
    )
    reply_kind: Mapped[str | None] = mapped_column(
        String(16), nullable=True, comment="answer/approval/guidance/error"
    )
    # 最终回复正文的 Fernet 密文；发送成功后清空。
    reply_text_encrypted: Mapped[str | None] = mapped_column(
        _PAYLOAD_TEXT, nullable=True, comment="最终回复正文的 Fernet 密文（成功发送后清空）"
    )
    reply_idempotency_key: Mapped[str | None] = mapped_column(
        String(128), nullable=True, comment="provider 侧幂等 token（如飞书 uuid）"
    )
    reply_attempts: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0", comment="回复发送已尝试次数"
    )
    reply_error: Mapped[str | None] = mapped_column(
        String(500), nullable=True, comment="最后发送错误（脱敏、限长）"
    )
    reply_next_attempt_at: Mapped[datetime | None] = mapped_column(
        DateTime, nullable=True, comment="下次发送重试时间；NULL + failed = 终态"
    )
    last_error_code: Mapped[str | None] = mapped_column(
        String(64), nullable=True, comment="稳定错误码（不含正文/密钥）"
    )
    attempts: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0", comment="处理已尝试次数"
    )
    # 租约 fencing：每次领取轮换 token 并 lease_version+1；写回带 token 条件。
    processing_token: Mapped[str | None] = mapped_column(
        String(36), nullable=True, comment="当前租约 token（处理/发送共用，每次领取轮换）"
    )
    lease_version: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0", comment="租约代数（每次领取+1）"
    )
    processing_started_at: Mapped[datetime | None] = mapped_column(
        DateTime, nullable=True, comment="租约起点（超时后可重领）"
    )
    received_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now(), comment="受理时间（UTC）"
    )
    processed_at: Mapped[datetime | None] = mapped_column(
        DateTime, nullable=True, comment="Agent 处理完成时间"
    )
    reply_sent_at: Mapped[datetime | None] = mapped_column(
        DateTime, nullable=True, comment="回复发送成功时间"
    )
    updated_at: Mapped[datetime | None] = mapped_column(
        DateTime, nullable=True, onupdate=func.now(), comment="最后更新时间（UTC）"
    )

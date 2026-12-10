"""IM 网关（飞书/钉钉/Slack）：迁移 071。

创建三张表（幂等、单 head、MySQL 安全 downgrade）：

- ``im_channel_configs``：组织级 IM 渠道；app/signing/verification 三类密钥
  只存 Fernet 密文。唯一 ``(organization_id, provider, name)``。
- ``im_channel_bindings``：外部 tenant/chat/user → DocMind 用户映射；
  唯一 ``(channel_id, external_tenant_id, external_chat_id, external_user_id)``。
- ``im_inbound_events``：入站事件 outbox + 状态机；``(channel_id, event_id)``
  唯一是幂等最终仲裁；payload/回复正文只存 Fernet 密文，终态清空。

MySQL DDL 非事务：upgrade 逐表判断存在性，索引缺失单独补建；downgrade 只删
本迁移创建的三张表（先事件、再绑定、最后渠道），绝不触碰其它表。
"""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects import mysql

from alembic import op

revision = "071_im_gateway"
down_revision = "070_mcp_lifecycle"
branch_labels = None
depends_on = None

CONFIGS = "im_channel_configs"
BINDINGS = "im_channel_bindings"
EVENTS = "im_inbound_events"

CONFIG_INDEXES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("ix_im_channel_configs_org_enabled", ("organization_id", "enabled")),
)
BINDING_INDEXES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("ix_im_channel_bindings_org", ("organization_id",)),
    ("ix_im_channel_bindings_channel", ("channel_id",)),
)
EVENT_INDEXES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("ix_im_inbound_events_status_next_attempt", ("status", "reply_next_attempt_at")),
    ("ix_im_inbound_events_status_processing", ("status", "processing_started_at")),
    ("ix_im_inbound_events_org_received", ("organization_id", "received_at")),
)


def _tables() -> set[str]:
    return set(sa.inspect(op.get_bind()).get_table_names())


def _columns(table: str) -> set[str]:
    return {column["name"] for column in sa.inspect(op.get_bind()).get_columns(table)}


def _index_names(table: str) -> set[str]:
    return {index["name"] for index in sa.inspect(op.get_bind()).get_indexes(table)}


def _ensure_indexes(table: str, indexes: tuple[tuple[str, tuple[str, ...]], ...]) -> None:
    """补齐缺失索引（幂等）：CREATE TABLE 与 CREATE INDEX 之间崩溃可重放。"""
    existing = _index_names(table)
    columns = _columns(table)
    for name, index_columns in indexes:
        if name in existing:
            continue
        if all(column in columns for column in index_columns):
            op.create_index(name, table, list(index_columns))


def upgrade() -> None:
    existing_tables = _tables()

    if CONFIGS not in existing_tables:
        op.create_table(
            CONFIGS,
            sa.Column("id", sa.String(length=36), primary_key=True),
            sa.Column(
                "organization_id",
                sa.Integer(),
                sa.ForeignKey("organizations.id", ondelete="CASCADE"),
                nullable=False,
                comment="所属组织（删除组织级联清理渠道）",
            ),
            sa.Column(
                "provider", sa.String(length=16), nullable=False, comment="feishu/dingtalk/slack"
            ),
            sa.Column(
                "name", sa.String(length=100), nullable=False, comment="渠道名（组织内唯一）"
            ),
            sa.Column(
                "app_id",
                sa.String(length=255),
                nullable=False,
                server_default="",
                comment="provider 应用 ID",
            ),
            sa.Column(
                "app_secret_encrypted",
                sa.Text(),
                nullable=False,
                comment="app secret 的 Fernet 密文（写后掩码）",
            ),
            sa.Column(
                "signing_secret_encrypted",
                sa.Text(),
                nullable=True,
                comment="signing/encrypt secret 的 Fernet 密文",
            ),
            sa.Column(
                "verification_token_encrypted",
                sa.Text(),
                nullable=True,
                comment="verification token 的 Fernet 密文",
            ),
            sa.Column(
                "enabled",
                sa.Boolean(),
                nullable=False,
                server_default=sa.text("0"),
                comment="是否启用",
            ),
            sa.Column(
                "created_by",
                sa.Integer(),
                sa.ForeignKey("users.id", ondelete="SET NULL"),
                nullable=True,
                comment="创建者（组织服务账号；per_chat 会话归属）",
            ),
            sa.Column(
                "created_at",
                sa.DateTime(),
                nullable=False,
                server_default=sa.func.now(),
                comment="创建时间（UTC）",
            ),
            sa.Column("updated_at", sa.DateTime(), nullable=True, comment="最后更新时间（UTC）"),
            sa.UniqueConstraint(
                "organization_id",
                "provider",
                "name",
                name="uq_im_channel_configs_org_provider_name",
            ),
        )
    _ensure_indexes(CONFIGS, CONFIG_INDEXES)

    if BINDINGS not in existing_tables:
        op.create_table(
            BINDINGS,
            sa.Column("id", sa.String(length=36), primary_key=True),
            sa.Column(
                "organization_id",
                sa.Integer(),
                sa.ForeignKey("organizations.id", ondelete="CASCADE"),
                nullable=False,
                comment="组织ID（必须与 channel.organization_id 一致）",
            ),
            sa.Column(
                "channel_id",
                sa.String(length=36),
                sa.ForeignKey(f"{CONFIGS}.id", ondelete="CASCADE"),
                nullable=False,
                comment="渠道ID",
            ),
            sa.Column(
                "external_tenant_id",
                sa.String(length=128),
                nullable=False,
                server_default="",
                comment="外部租户（飞书 tenant_key/Slack team）",
            ),
            sa.Column(
                "external_chat_id",
                sa.String(length=128),
                nullable=False,
                comment="外部会话（chat_id/channel/conversationId）",
            ),
            sa.Column(
                "external_user_id",
                sa.String(length=128),
                nullable=False,
                comment="外部用户（open_id/user_id/Slack user）",
            ),
            sa.Column(
                "docmind_user_id",
                sa.Integer(),
                sa.ForeignKey("users.id", ondelete="SET NULL"),
                nullable=True,
                comment="映射的 DocMind 用户；NULL = 未映射（只回绑定引导）",
            ),
            sa.Column(
                "default_agent_id",
                sa.String(length=36),
                nullable=True,
                comment="默认 Agent ID（预留；NULL = 默认 Agent）",
            ),
            sa.Column(
                "session_mode",
                sa.String(length=16),
                nullable=False,
                server_default="per_user",
                comment="per_user/per_chat",
            ),
            sa.Column(
                "created_at",
                sa.DateTime(),
                nullable=False,
                server_default=sa.func.now(),
                comment="创建时间（UTC）",
            ),
            sa.UniqueConstraint(
                "channel_id",
                "external_tenant_id",
                "external_chat_id",
                "external_user_id",
                name="uq_im_channel_bindings_external_identity",
            ),
        )
    _ensure_indexes(BINDINGS, BINDING_INDEXES)

    if EVENTS not in existing_tables:
        op.create_table(
            EVENTS,
            sa.Column("id", sa.String(length=36), primary_key=True),
            sa.Column(
                "channel_id",
                sa.String(length=36),
                sa.ForeignKey(f"{CONFIGS}.id", ondelete="CASCADE"),
                nullable=False,
                comment="渠道ID",
            ),
            sa.Column(
                "organization_id",
                sa.Integer(),
                nullable=False,
                comment="组织ID（冗余，便于隔离查询）",
            ),
            sa.Column("provider", sa.String(length=16), nullable=False, comment="provider"),
            sa.Column(
                "event_id",
                sa.String(length=200),
                nullable=False,
                comment="provider 事件ID（幂等键）",
            ),
            sa.Column(
                "event_type",
                sa.String(length=64),
                nullable=False,
                server_default="",
                comment="provider 事件类型",
            ),
            sa.Column(
                "status",
                sa.String(length=20),
                nullable=False,
                server_default="received",
                comment="received/processing/replying/succeeded/failed/ignored",
            ),
            sa.Column(
                "payload_hash",
                sa.String(length=64),
                nullable=False,
                server_default="",
                comment="原始 body sha256",
            ),
            sa.Column(
                "payload_encrypted",
                sa.Text().with_variant(mysql.MEDIUMTEXT(), "mysql"),
                nullable=True,
                comment="原始 body 的 Fernet 密文（处理后清空）",
            ),
            sa.Column(
                "external_tenant_id",
                sa.String(length=128),
                nullable=False,
                server_default="",
                comment="外部租户ID（解析结果）",
            ),
            sa.Column(
                "external_chat_id",
                sa.String(length=128),
                nullable=False,
                server_default="",
                comment="外部会话ID（解析结果）",
            ),
            sa.Column(
                "external_user_id",
                sa.String(length=128),
                nullable=False,
                server_default="",
                comment="外部用户ID（解析结果）",
            ),
            sa.Column(
                "binding_status",
                sa.String(length=16),
                nullable=False,
                server_default="",
                comment="mapped/unmapped/no_binding/ignored",
            ),
            sa.Column(
                "reply_kind",
                sa.String(length=16),
                nullable=True,
                comment="answer/approval/guidance/error",
            ),
            sa.Column(
                "reply_text_encrypted",
                sa.Text().with_variant(mysql.MEDIUMTEXT(), "mysql"),
                nullable=True,
                comment="最终回复正文的 Fernet 密文（发送成功后清空）",
            ),
            sa.Column(
                "reply_idempotency_key",
                sa.String(length=128),
                nullable=True,
                comment="provider 侧幂等 token（如飞书 uuid）",
            ),
            sa.Column(
                "reply_attempts",
                sa.Integer(),
                nullable=False,
                server_default="0",
                comment="回复发送已尝试次数",
            ),
            sa.Column(
                "reply_error",
                sa.String(length=500),
                nullable=True,
                comment="最后发送错误（脱敏、限长）",
            ),
            sa.Column(
                "reply_next_attempt_at",
                sa.DateTime(),
                nullable=True,
                comment="下次发送重试时间；NULL + failed = 终态",
            ),
            sa.Column(
                "last_error_code",
                sa.String(length=64),
                nullable=True,
                comment="稳定错误码（不含正文/密钥）",
            ),
            sa.Column(
                "attempts",
                sa.Integer(),
                nullable=False,
                server_default="0",
                comment="处理已尝试次数",
            ),
            sa.Column(
                "processing_token",
                sa.String(length=36),
                nullable=True,
                comment="当前租约 token（处理/发送共用，每次领取轮换）",
            ),
            sa.Column(
                "lease_version",
                sa.Integer(),
                nullable=False,
                server_default="0",
                comment="租约代数（每次领取+1）",
            ),
            sa.Column(
                "processing_started_at",
                sa.DateTime(),
                nullable=True,
                comment="租约起点（超时后可重领）",
            ),
            sa.Column(
                "received_at",
                sa.DateTime(),
                nullable=False,
                server_default=sa.func.now(),
                comment="受理时间（UTC）",
            ),
            sa.Column("processed_at", sa.DateTime(), nullable=True, comment="Agent 处理完成时间"),
            sa.Column("reply_sent_at", sa.DateTime(), nullable=True, comment="回复发送成功时间"),
            sa.Column("updated_at", sa.DateTime(), nullable=True, comment="最后更新时间（UTC）"),
            sa.UniqueConstraint(
                "channel_id", "event_id", name="uq_im_inbound_events_channel_event"
            ),
        )
    _ensure_indexes(EVENTS, EVENT_INDEXES)


def downgrade() -> None:
    tables = _tables()
    if EVENTS in tables:
        op.drop_table(EVENTS)
    if BINDINGS in tables:
        op.drop_table(BINDINGS)
    if CONFIGS in tables:
        op.drop_table(CONFIGS)

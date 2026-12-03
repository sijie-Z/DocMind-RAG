"""组织级出站 Webhook（批次四十）：迁移 064。

本迁移**只**创建两张表，幂等、单 head、MySQL 安全 downgrade（先删投递表、
再删端点表，绝不触碰其它表）：

- ``outbound_webhook_endpoints``：组织级出站端点。URL/name/事件闭集/启停，
  secret 只存 Fernet 密文；``created_by`` 用户删除时 SET NULL；组织删除级联。
  ``(org_id, name)`` 唯一，``(org_id, enabled)`` 索引。
- ``outbound_webhook_deliveries``：可靠投递 outbox。每次连接器同步失败终态为
  每个启用的订阅端点写一行 ``pending``；worker 领取后发送并写回
  succeeded/failed/terminal。payload 用 MEDIUMTEXT（MySQL TEXT 仅 64 KiB，
  有界 JSON 仍可能超过；SQLite 保持 TEXT），``last_error`` 只存脱敏摘要。
  索引 ``(status, next_attempt_at)``（领取）与 ``(endpoint_id, created_at)``
  （按端点查看/清理）。

幂等 / 半应用：MySQL DDL 非事务，upgrade 按表实际存在性逐表判断；downgrade
同样只删本迁移创建的两张表。
"""

from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy.dialects import mysql

from alembic import op

revision = "064_outbound_webhooks"
down_revision = "063_scim_settings"
branch_labels = None
depends_on = None

ENDPOINTS = "outbound_webhook_endpoints"
DELIVERIES = "outbound_webhook_deliveries"

_PAYLOAD_TEXT = sa.Text().with_variant(mysql.MEDIUMTEXT(), "mysql")


def _tables() -> set[str]:
    return set(sa.inspect(op.get_bind()).get_table_names())


def upgrade() -> None:
    if ENDPOINTS not in _tables():
        op.create_table(
            ENDPOINTS,
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
            sa.Column(
                "org_id",
                sa.Integer(),
                sa.ForeignKey("organizations.id", ondelete="CASCADE"),
                nullable=False,
                comment="所属组织（删除组织时级联清理）",
            ),
            sa.Column(
                "name", sa.String(length=100), nullable=False, comment="端点名称（组织内唯一）"
            ),
            sa.Column(
                "url", sa.String(length=2048), nullable=False, comment="投递 URL（http/https）"
            ),
            sa.Column(
                "secret_encrypted",
                sa.Text(),
                nullable=False,
                comment="HMAC secret 的 Fernet 密文（复用 WEBHOOK_ENCRYPTION_KEY）",
            ),
            sa.Column(
                "events",
                sa.Text(),
                nullable=False,
                comment='订阅事件 JSON 数组（本期闭集：["connector.sync_failed"]）',
            ),
            sa.Column(
                "enabled",
                sa.Boolean(),
                nullable=False,
                server_default=sa.text("0"),
                comment="是否启用（禁用端点不入队/不投递）",
            ),
            sa.Column(
                "created_by",
                sa.Integer(),
                sa.ForeignKey("users.id", ondelete="SET NULL"),
                nullable=True,
                comment="创建者（用户删除时置 NULL）",
            ),
            sa.Column(
                "created_at",
                sa.DateTime(),
                nullable=False,
                server_default=sa.func.now(),
                comment="创建时间（UTC）",
            ),
            sa.Column("updated_at", sa.DateTime(), nullable=True, comment="最后更新时间（UTC）"),
            sa.UniqueConstraint("org_id", "name", name="uq_outbound_webhook_endpoints_org_name"),
            sa.Index("ix_outbound_webhook_endpoints_org_enabled", "org_id", "enabled"),
        )

    if DELIVERIES not in _tables():
        op.create_table(
            DELIVERIES,
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
            sa.Column(
                "endpoint_id",
                sa.Integer(),
                sa.ForeignKey(f"{ENDPOINTS}.id", ondelete="CASCADE"),
                nullable=False,
                comment="目标端点（删除端点时级联清理投递）",
            ),
            sa.Column(
                "org_id", sa.Integer(), nullable=False, comment="组织ID（冗余，便于按组织查询）"
            ),
            sa.Column(
                "event_type", sa.String(length=64), nullable=False, comment="事件类型（闭集）"
            ),
            sa.Column(
                "payload",
                _PAYLOAD_TEXT,
                nullable=False,
                comment="有界事件 JSON 文本（不含 URL/正文/令牌/错误原文）",
            ),
            sa.Column(
                "status",
                sa.String(length=20),
                nullable=False,
                server_default="pending",
                comment="pending/succeeded/failed/terminal",
            ),
            sa.Column(
                "attempts",
                sa.Integer(),
                nullable=False,
                server_default=sa.text("0"),
                comment="已开始的发送尝试次数（含首次）",
            ),
            sa.Column(
                "next_attempt_at",
                sa.DateTime(),
                nullable=True,
                comment="下次尝试时间（pending/failed 的到点判据）",
            ),
            sa.Column(
                "last_response_code", sa.Integer(), nullable=True, comment="最近一次 HTTP 状态码"
            ),
            sa.Column(
                "last_error",
                sa.String(length=500),
                nullable=True,
                comment="最近一次失败的安全摘要（脱敏、限长）",
            ),
            sa.Column(
                "created_at",
                sa.DateTime(),
                nullable=False,
                server_default=sa.func.now(),
                comment="创建时间（UTC）",
            ),
            sa.Column("updated_at", sa.DateTime(), nullable=True, comment="最后更新时间（UTC）"),
            sa.Index(
                "ix_outbound_webhook_deliveries_status_next_attempt",
                "status",
                "next_attempt_at",
            ),
            sa.Index(
                "ix_outbound_webhook_deliveries_endpoint_created",
                "endpoint_id",
                "created_at",
            ),
        )


def downgrade() -> None:
    tables = _tables()
    if DELIVERIES in tables:
        op.drop_table(DELIVERIES)
    if ENDPOINTS in tables:
        op.drop_table(ENDPOINTS)

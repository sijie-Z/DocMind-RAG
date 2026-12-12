"""企业身份与通知（批次六十八）：迁移 080（单 head 079→080，全部幂等）。

新增/变更：

- ``user_mfa``：TOTP secret 密文、启用时间、恢复码哈希、最近验证步进。
- ``password_reset_tokens``：令牌哈希、TTL、一次性消费时间。
- ``org_invitations``：组织 + 邮箱唯一；令牌哈希、角色、过期/接受/撤销。
- ``notification_outbox``：邮件 outbox（渠道/收件人/渲染后载荷/状态/重试）。
- ``organization_settings`` 新增 SMTP 列（密码仅存 Fernet 密文）。

所有 DDL 先 inspect；downgrade 只回收本迁移新增的对象，不触碰既有行。
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "080_batch68_identity"
down_revision = "079_citation_integrity"
branch_labels = None
depends_on = None

SETTINGS = "organization_settings"
USERS = "users"

USERS_COLUMNS: tuple[sa.Column, ...] = (
    sa.Column(
        "password_changed_at",
        sa.DateTime(),
        nullable=True,
        comment="密码最近变更时间（naive UTC）；用于拒绝旧 refresh token",
    ),
)

SMTP_COLUMNS: tuple[sa.Column, ...] = (
    sa.Column("smtp_host", sa.String(255), nullable=True, comment="SMTP 主机；NULL=未配置"),
    sa.Column("smtp_port", sa.Integer(), nullable=True, comment="SMTP 端口；NULL=587"),
    sa.Column("smtp_username", sa.String(255), nullable=True, comment="SMTP 用户名"),
    sa.Column(
        "smtp_password_encrypted",
        sa.Text(),
        nullable=True,
        comment="Fernet 加密的 SMTP 密码（明文不入库）",
    ),
    sa.Column("smtp_from_email", sa.String(255), nullable=True, comment="发件邮箱"),
    sa.Column("smtp_from_name", sa.String(100), nullable=True, comment="发件人显示名"),
    sa.Column("smtp_use_tls", sa.Boolean(), nullable=True, comment="是否 TLS；NULL/True=启用"),
)

INDEXES: tuple[tuple[str, str, list[str], bool], ...] = (
    ("user_mfa", "ix_user_mfa_user_id", ["user_id"], False),
    (
        "password_reset_tokens",
        "ix_password_reset_tokens_user_id",
        ["user_id"],
        False,
    ),
    (
        "password_reset_tokens",
        "ix_password_reset_tokens_token_hash",
        ["token_hash"],
        True,
    ),
    (
        "password_reset_tokens",
        "ix_password_reset_tokens_expires_at",
        ["expires_at"],
        False,
    ),
    ("org_invitations", "ix_org_invitations_organization_id", ["organization_id"], False),
    ("org_invitations", "ix_org_invitations_email", ["email"], False),
    ("org_invitations", "ix_org_invitations_token_hash", ["token_hash"], True),
    (
        "notification_outbox",
        "ix_notification_outbox_organization_id",
        ["organization_id"],
        False,
    ),
    ("notification_outbox", "ix_notification_outbox_status", ["status"], False),
    (
        "notification_outbox",
        "ix_notification_outbox_next_retry_at",
        ["next_retry_at"],
        False,
    ),
)


def _tables() -> set[str]:
    return set(sa.inspect(op.get_bind()).get_table_names())


def _columns(table: str) -> set[str]:
    try:
        return {column["name"] for column in sa.inspect(op.get_bind()).get_columns(table)}
    except Exception:  # pragma: no cover — 方言不支持 introspection
        return set()


def _index_names(table: str) -> set[str]:
    try:
        return {index["name"] for index in sa.inspect(op.get_bind()).get_indexes(table)}
    except Exception:  # pragma: no cover — 方言不支持 introspection
        return set()


def _create_tables(tables: set[str]) -> None:
    if "user_mfa" not in tables:
        op.create_table(
            "user_mfa",
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True, nullable=False),
            sa.Column(
                "user_id",
                sa.Integer(),
                sa.ForeignKey("users.id", ondelete="CASCADE"),
                nullable=False,
                comment="用户 id（删除用户时级联清理）",
            ),
            sa.Column(
                "secret_encrypted",
                sa.String(512),
                nullable=False,
                comment="Fernet 加密的 TOTP secret（明文不入库）",
            ),
            sa.Column("enabled_at", sa.DateTime(), nullable=True, comment="启用时间；NULL=待验证"),
            sa.Column("recovery_hashes", sa.JSON(), nullable=True, comment="恢复码 SHA-256 数组"),
            sa.Column(
                "recovery_version",
                sa.Integer(),
                nullable=False,
                server_default=sa.text("0"),
                comment="恢复码数组版本号（CAS）",
            ),
            sa.Column(
                "last_used_step", sa.Integer(), nullable=True, comment="最近验证步进（防重放）"
            ),
            sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
            sa.Column("updated_at", sa.DateTime(), nullable=True),
            sa.UniqueConstraint("user_id", name="uq_user_mfa_user"),
        )
    if "password_reset_tokens" not in tables:
        op.create_table(
            "password_reset_tokens",
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True, nullable=False),
            sa.Column(
                "user_id",
                sa.Integer(),
                sa.ForeignKey("users.id", ondelete="CASCADE"),
                nullable=False,
                comment="目标用户",
            ),
            sa.Column("token_hash", sa.String(64), nullable=False, comment="令牌 SHA-256"),
            sa.Column("expires_at", sa.DateTime(), nullable=False),
            sa.Column("used_at", sa.DateTime(), nullable=True),
            sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        )
    if "org_invitations" not in tables:
        op.create_table(
            "org_invitations",
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True, nullable=False),
            sa.Column(
                "organization_id",
                sa.Integer(),
                sa.ForeignKey("organizations.id", ondelete="CASCADE"),
                nullable=False,
                comment="受邀加入的组织",
            ),
            sa.Column("email", sa.String(100), nullable=False, comment="受邀邮箱"),
            sa.Column("role", sa.String(20), nullable=False, comment="member/admin"),
            sa.Column("token_hash", sa.String(64), nullable=False, comment="邀请 token SHA-256"),
            sa.Column("expires_at", sa.DateTime(), nullable=False),
            sa.Column("accepted_at", sa.DateTime(), nullable=True),
            sa.Column("revoked_at", sa.DateTime(), nullable=True),
            sa.Column(
                "created_by",
                sa.Integer(),
                sa.ForeignKey("users.id", ondelete="SET NULL"),
                nullable=True,
            ),
            sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
            sa.Column("updated_at", sa.DateTime(), nullable=True),
            sa.UniqueConstraint("organization_id", "email", name="uq_org_invitations_org_email"),
        )
    if "notification_outbox" not in tables:
        op.create_table(
            "notification_outbox",
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True, nullable=False),
            sa.Column("channel", sa.String(20), nullable=False, comment="渠道"),
            sa.Column(
                "organization_id",
                sa.Integer(),
                sa.ForeignKey("organizations.id", ondelete="SET NULL"),
                nullable=True,
                comment="组织 SMTP 上下文；NULL=平台默认",
            ),
            sa.Column("recipient", sa.String(320), nullable=False, comment="收件邮箱"),
            sa.Column("payload", sa.JSON(), nullable=False, comment="渲染后的 subject/text/html"),
            sa.Column("status", sa.String(20), nullable=False, comment="状态"),
            sa.Column("attempts", sa.Integer(), nullable=False),
            sa.Column("next_retry_at", sa.DateTime(), nullable=True),
            sa.Column("last_error", sa.String(500), nullable=True, comment="失败原因固定 code"),
            sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
            sa.Column("sent_at", sa.DateTime(), nullable=True),
        )


def upgrade() -> None:
    tables = _tables()
    _create_tables(tables)
    # 迁移内新建的表同样要补齐索引（首次建表时索引名尚未存在）。
    tables = _tables()
    for table, name, columns, unique in INDEXES:
        if table in tables and name not in _index_names(table):
            op.create_index(name, table, list(columns), unique=unique)
    # 兼容「表已存在但尚未含版本列」的重放场景（幂等）。
    if "user_mfa" in tables and "recovery_version" not in _columns("user_mfa"):
        op.add_column(
            "user_mfa",
            sa.Column(
                "recovery_version",
                sa.Integer(),
                nullable=False,
                server_default=sa.text("0"),
                comment="恢复码数组版本号（CAS）",
            ),
        )
    if SETTINGS in tables:
        existing = _columns(SETTINGS)
        for column in SMTP_COLUMNS:
            if column.name not in existing:
                op.add_column(SETTINGS, column)
    if USERS in tables:
        existing = _columns(USERS)
        for column in USERS_COLUMNS:
            if column.name not in existing:
                op.add_column(USERS, column)


def downgrade() -> None:
    tables = _tables()
    if USERS in tables:
        existing = _columns(USERS)
        for column in reversed(USERS_COLUMNS):
            if column.name in existing:
                op.drop_column(USERS, column.name)
    if SETTINGS in tables:
        existing = _columns(SETTINGS)
        for column in reversed(SMTP_COLUMNS):
            if column.name in existing:
                op.drop_column(SETTINGS, column.name)
    for item in reversed(INDEXES):
        table, name = item[0], item[1]
        if table in tables and name in _index_names(table):
            op.drop_index(name, table_name=table)
    for table in ("notification_outbox", "org_invitations", "password_reset_tokens", "user_mfa"):
        if table in _tables():
            op.drop_table(table)

"""身份与通知可靠性（批次七十八）：迁移 086（单 head 085→086，全部幂等）。

新增：

- ``organization_settings.require_mfa``：组织级 MFA 强制开关（NULL/False=不强制）。
  组织管理员通过既有 PUT /settings 写入并审计；关闭只解除强制，不删除任何
  用户 MFA 配置。
- ``organization_settings.email_notify_approval`` / ``email_notify_budget``：
  组织级「审批/预算邮件」开关（NULL/True=允许；in-app 通知不受影响）。
- ``user_settings.email_notify_approval`` / ``email_notify_budget``：
  用户级同名开关（NULL/True=允许）；生效值 = 组织允许 AND 用户允许。
- ``notification_outbox.claimed_until``：后台排空/即时投递的领取租约。
  领取是带条件的原子 UPDATE（pending + 到期 + 无有效租约），多副本不会
  重复投递；进程崩溃后租约到期可重新领取（at-least-once）。
- 复合索引 ``ix_notification_outbox_due(status, next_retry_at, claimed_until)``：
  后台循环按到期顺序领取待发送行，避免全表扫描。

所有 DDL 先 inspect；downgrade 只回收本迁移新增的对象，不触碰既有行。
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "086_identity_reliability"
down_revision = "085_approval_ledger"
branch_labels = None
depends_on = None

SETTINGS = "organization_settings"
USER_SETTINGS = "user_settings"
OUTBOX = "notification_outbox"

SETTINGS_COLUMNS: tuple[sa.Column, ...] = (
    sa.Column(
        "require_mfa",
        sa.Boolean(),
        nullable=True,
        comment="组织是否强制成员启用 MFA；NULL/False=不强制",
    ),
    sa.Column(
        "email_notify_approval",
        sa.Boolean(),
        nullable=True,
        comment="组织是否允许审批邮件；NULL/True=允许（in-app 不受影响）",
    ),
    sa.Column(
        "email_notify_budget",
        sa.Boolean(),
        nullable=True,
        comment="组织是否允许预算邮件；NULL/True=允许（in-app 不受影响）",
    ),
)

USER_SETTINGS_COLUMNS: tuple[sa.Column, ...] = (
    sa.Column(
        "email_notify_approval",
        sa.Boolean(),
        nullable=True,
        comment="用户是否接收审批邮件；NULL/True=接收（in-app 不受影响）",
    ),
    sa.Column(
        "email_notify_budget",
        sa.Boolean(),
        nullable=True,
        comment="用户是否接收预算邮件；NULL/True=接收（in-app 不受影响）",
    ),
)

OUTBOX_COLUMNS: tuple[sa.Column, ...] = (
    sa.Column(
        "claimed_until",
        sa.DateTime(),
        nullable=True,
        comment="领取租约到期时间；NULL=未领取/已释放",
    ),
)

DUE_INDEX = "ix_notification_outbox_due"


def _tables() -> set[str]:
    return set(sa.inspect(op.get_bind()).get_table_names())


def _columns(table: str) -> set[str]:
    try:
        return {column["name"] for column in sa.inspect(op.get_bind()).get_columns(table)}
    except Exception:  # pragma: no cover - 方言不支持 introspection
        return set()


def _index_names(table: str) -> set[str]:
    try:
        return {index["name"] for index in sa.inspect(op.get_bind()).get_indexes(table)}
    except Exception:  # pragma: no cover - 方言不支持 introspection
        return set()


def _add_columns(table: str, columns: tuple[sa.Column, ...]) -> None:
    if table not in _tables():
        return
    existing = _columns(table)
    for column in columns:
        if column.name not in existing:
            op.add_column(table, column)


def upgrade() -> None:
    _add_columns(SETTINGS, SETTINGS_COLUMNS)
    _add_columns(USER_SETTINGS, USER_SETTINGS_COLUMNS)
    _add_columns(OUTBOX, OUTBOX_COLUMNS)
    if OUTBOX in _tables() and DUE_INDEX not in _index_names(OUTBOX):
        op.create_index(
            DUE_INDEX,
            OUTBOX,
            ["status", "next_retry_at", "claimed_until"],
        )


def downgrade() -> None:
    if OUTBOX in _tables() and DUE_INDEX in _index_names(OUTBOX):
        op.drop_index(DUE_INDEX, table_name=OUTBOX)
    for table, columns in (
        (OUTBOX, OUTBOX_COLUMNS),
        (USER_SETTINGS, USER_SETTINGS_COLUMNS),
        (SETTINGS, SETTINGS_COLUMNS),
    ):
        if table not in _tables():
            continue
        existing = _columns(table)
        for column in reversed(columns):
            if column.name in existing:
                op.drop_column(table, column.name)

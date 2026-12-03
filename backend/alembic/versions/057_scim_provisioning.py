"""SCIM 2.0 用户供应（批次二十五）：迁移 057。

本迁移**只**新增本批对象，幂等、单 head、MySQL 安全 downgrade：

- ``organization_scim_tokens``：组织级 SCIM Bearer 令牌；``token_hash``
  VARCHAR(64) 唯一（sha256 hex），``token_prefix`` 仅展示；``organization_id`` /
  ``created_by`` 均 ``ON DELETE CASCADE``；索引
  ``(organization_id, revoked_at)``。
- ``user_scim_links``：``(organization_id, user_id)`` 唯一、
  ``(organization_id, external_id)`` 唯一（MySQL 唯一索引允许多个 NULL）；
  外键均 ``ON DELETE CASCADE``；索引 ``(organization_id, external_id)``。
- ``users.scim_managed`` BOOLEAN NOT NULL DEFAULT 0：标记 SCIM 创建/接管的
  账号，不改写任何既有鉴权路径。

幂等 / 半应用（与 052/055/056 先例一致）：

- MySQL DDL 非事务。upgrade 按表实际存在性建表，并在建表后补齐可能因
  ``CREATE TABLE`` 与 ``CREATE INDEX`` 之间崩溃而缺失的非唯一索引；
- ``users.scim_managed`` 按列存在性追加，并回填 NULL（半应用列）；
- downgrade 只在对象存在时删除本批两表与 ``users.scim_managed`` 列，
  绝不触碰其它表/列/索引。
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "057_scim_provisioning"
down_revision = "056_connector_sync_runs"
branch_labels = None
depends_on = None

TOKENS = "organization_scim_tokens"
LINKS = "user_scim_links"
USERS = "users"

_TOKEN_INDEXES = (("ix_organization_scim_tokens_org_revoked", ("organization_id", "revoked_at")),)
_LINK_INDEXES = (("ix_user_scim_links_org_external", ("organization_id", "external_id")),)


def _tables() -> set[str]:
    return set(sa.inspect(op.get_bind()).get_table_names())


def _columns(table: str) -> set[str]:
    inspector = sa.inspect(op.get_bind())
    if table not in set(inspector.get_table_names()):
        return set()
    return {column["name"] for column in inspector.get_columns(table)}


def _ensure_indexes(table: str, indexes: tuple[tuple[str, tuple[str, ...]], ...]) -> None:
    """补齐缺失的非唯一索引（幂等；列不全时跳过，避免半应用表误建索引）。"""
    inspector = sa.inspect(op.get_bind())
    existing = {index["name"] for index in inspector.get_indexes(table)}
    columns = {column["name"] for column in inspector.get_columns(table)}
    for name, index_columns in indexes:
        if name in existing:
            continue
        if all(column in columns for column in index_columns):
            op.create_index(name, table, list(index_columns))


def upgrade() -> None:
    tables = _tables()

    if TOKENS not in tables:
        op.create_table(
            TOKENS,
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
            sa.Column(
                "organization_id",
                sa.Integer(),
                sa.ForeignKey("organizations.id", ondelete="CASCADE"),
                nullable=False,
                comment="令牌所属组织（SCIM 的租户边界）",
            ),
            sa.Column("name", sa.String(length=100), nullable=False),
            sa.Column(
                "token_hash",
                sa.String(length=64),
                nullable=False,
                comment="sha256(plaintext) hex；明文永不入库",
            ),
            sa.Column("token_prefix", sa.String(length=16), nullable=False),
            sa.Column(
                "created_by",
                sa.Integer(),
                sa.ForeignKey("users.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column(
                "created_at",
                sa.DateTime(),
                nullable=False,
                server_default=sa.func.now(),
            ),
            sa.Column("last_used_at", sa.DateTime(), nullable=True),
            sa.Column("revoked_at", sa.DateTime(), nullable=True),
            sa.UniqueConstraint("token_hash", name="uq_organization_scim_tokens_token_hash"),
        )
    _ensure_indexes(TOKENS, _TOKEN_INDEXES)

    tables = _tables()
    if LINKS not in tables:
        op.create_table(
            LINKS,
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
            sa.Column(
                "organization_id",
                sa.Integer(),
                sa.ForeignKey("organizations.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column(
                "user_id",
                sa.Integer(),
                sa.ForeignKey("users.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column("external_id", sa.String(length=255), nullable=True),
            sa.UniqueConstraint("organization_id", "user_id", name="uq_user_scim_links_org_user"),
            sa.UniqueConstraint(
                "organization_id",
                "external_id",
                name="uq_user_scim_links_org_external",
            ),
        )
    _ensure_indexes(LINKS, _LINK_INDEXES)

    if "scim_managed" not in _columns(USERS):
        op.add_column(
            USERS,
            sa.Column(
                "scim_managed",
                sa.Boolean(),
                nullable=False,
                server_default=sa.text("0"),
                comment="由 SCIM 创建/接管的账号（本批不改变鉴权语义）",
            ),
        )
    # 半应用/历史脏值兜底：确保所有存量行都有确定的 0。
    if "scim_managed" in _columns(USERS):
        op.get_bind().execute(
            sa.text(f"UPDATE {USERS} SET scim_managed = 0 WHERE scim_managed IS NULL")
        )


def downgrade() -> None:
    tables = _tables()
    if LINKS in tables:
        op.drop_table(LINKS)
    if TOKENS in tables:
        op.drop_table(TOKENS)
    if "scim_managed" in _columns(USERS):
        op.drop_column(USERS, "scim_managed")

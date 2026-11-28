"""企业 SSO（OIDC BFF MVP，批次十九）——三张表。

- ``organization_sso_configs``：每组织唯一 IdP 配置；client secret 只存
  Fernet 密文；
- ``organization_sso_domains``：JIT 允许邮箱域名（全局唯一、小写）；
- ``user_sso_identities``：``(config_id, issuer, subject)`` 唯一映射本地用户；
  ``issuer`` 是绑定时的身份边界——原地轮换 issuer/client_id 后旧绑定不再命中。

幂等 / MySQL 安全 downgrade（与 047/048/050 先例一致）：

- MySQL DDL 非事务：upgrade 按表实际存在性逐表探测，半应用状态可重复执行；
- downgrade 只按逆序 drop 本迁移创建的表，不逐条 drop_index（MySQL 1553）；
  表不存在则跳过；
- 组织删除保护由 FK ``ON DELETE CASCADE`` 承担；删除用户同样级联清理身份
  绑定（不留悬空 subject 可被复用的漏洞）。
"""

from __future__ import annotations

import sqlalchemy as sa

from alembic import op

revision = "051_organization_sso"
down_revision = "050_public_kb_chat"
branch_labels = None
depends_on = None

CONFIGS = "organization_sso_configs"
DOMAINS = "organization_sso_domains"
IDENTITIES = "user_sso_identities"


def _tables() -> set[str]:
    return set(sa.inspect(op.get_bind()).get_table_names())


def upgrade() -> None:
    existing = _tables()

    if CONFIGS not in existing:
        op.create_table(
            CONFIGS,
            sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
            sa.Column("organization_id", sa.Integer(), nullable=False),
            sa.Column("issuer", sa.String(length=500), nullable=False),
            sa.Column("client_id", sa.String(length=255), nullable=False),
            sa.Column("secret_ciphertext", sa.Text(), nullable=False),
            sa.Column(
                "enabled",
                sa.Boolean(),
                nullable=False,
                server_default=sa.text("0"),
            ),
            sa.Column(
                "created_at",
                sa.DateTime(),
                nullable=False,
                server_default=sa.text("CURRENT_TIMESTAMP"),
            ),
            sa.Column(
                "updated_at",
                sa.DateTime(),
                nullable=False,
                server_default=sa.text("CURRENT_TIMESTAMP"),
            ),
            sa.ForeignKeyConstraint(
                ["organization_id"],
                ["organizations.id"],
                name="fk_sso_configs_organization",
                ondelete="CASCADE",
            ),
            sa.PrimaryKeyConstraint("id"),
            sa.UniqueConstraint("organization_id", name="uq_organization_sso_configs_org"),
            comment="组织级 OIDC 配置（client secret 仅密文）",
        )
        op.create_index(
            "ix_organization_sso_configs_organization_id",
            CONFIGS,
            ["organization_id"],
            unique=False,
        )

    if DOMAINS not in existing:
        op.create_table(
            DOMAINS,
            sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
            sa.Column("config_id", sa.Integer(), nullable=False),
            sa.Column("domain", sa.String(length=255), nullable=False),
            sa.Column(
                "created_at",
                sa.DateTime(),
                nullable=False,
                server_default=sa.text("CURRENT_TIMESTAMP"),
            ),
            sa.ForeignKeyConstraint(
                ["config_id"],
                [f"{CONFIGS}.id"],
                name="fk_sso_domains_config",
                ondelete="CASCADE",
            ),
            sa.PrimaryKeyConstraint("id"),
            sa.UniqueConstraint("domain", name="uq_organization_sso_domains_domain"),
            comment="JIT 允许的邮箱域名（小写、全局唯一）",
        )
        op.create_index(
            "ix_organization_sso_domains_config_id",
            DOMAINS,
            ["config_id"],
            unique=False,
        )

    if IDENTITIES not in existing:
        op.create_table(
            IDENTITIES,
            sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
            sa.Column("config_id", sa.Integer(), nullable=False),
            sa.Column("issuer", sa.String(length=500), nullable=False),
            sa.Column("user_id", sa.Integer(), nullable=False),
            sa.Column("subject", sa.String(length=255), nullable=False),
            sa.Column(
                "created_at",
                sa.DateTime(),
                nullable=False,
                server_default=sa.text("CURRENT_TIMESTAMP"),
            ),
            sa.ForeignKeyConstraint(
                ["config_id"],
                [f"{CONFIGS}.id"],
                name="fk_sso_identities_config",
                ondelete="CASCADE",
            ),
            sa.ForeignKeyConstraint(
                ["user_id"],
                ["users.id"],
                name="fk_sso_identities_user",
                ondelete="CASCADE",
            ),
            sa.PrimaryKeyConstraint("id"),
            sa.UniqueConstraint(
                "config_id",
                "issuer",
                "subject",
                name="uq_user_sso_identities_config_issuer_subject",
            ),
            comment="IdP 主体到本地用户的绑定（issuer 为身份边界）",
        )
        op.create_index(
            "ix_user_sso_identities_config_id",
            IDENTITIES,
            ["config_id"],
            unique=False,
        )
        op.create_index(
            "ix_user_sso_identities_user_id",
            IDENTITIES,
            ["user_id"],
            unique=False,
        )


def downgrade() -> None:
    # 逆序：先删依赖表，再删被引用的配置表；不存在则跳过（幂等）。
    existing = _tables()
    if IDENTITIES in existing:
        op.drop_table(IDENTITIES)
    if DOMAINS in existing:
        op.drop_table(DOMAINS)
    if CONFIGS in existing:
        op.drop_table(CONFIGS)

"""企业 SSO（OIDC）数据模型（批次十九）。

三张表：

- ``organization_sso_configs``：每个组织最多一个 OIDC IdP 配置。client secret
  只以 Fernet 密文（``secret_ciphertext``）落库——明文永不入库、不出接口、
  不进日志。删除组织时配置随 FK ``ON DELETE CASCADE`` 一并清理。
- ``organization_sso_domains``：允许 JIT 开户的邮箱域名（全局唯一、小写）。
  域名是 JIT 的唯一准入依据，绝不由 IdP 的 group/role claim 决定。
- ``user_sso_identities``：``(config_id, subject)`` 唯一映射到本地用户。一个
  用户可绑定一个 IdP 身份（本批单 IdP MVP 的约束）；邮箱冲突**不自动链接**，
  必须走管理员处理，避免 IdP 侧改邮箱即可接管既有账号。
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import (
    Boolean,
    DateTime,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.database import Base

# 批次二十一：mapping 只允许落到组织成员角色，绝不产生平台超管。
SSO_ROLE_USER = "user"
SSO_ROLE_ORG_ADMIN = "org_admin"
SSO_ROLE_VALUES = frozenset({SSO_ROLE_USER, SSO_ROLE_ORG_ADMIN})


class OrganizationSsoConfig(Base):
    """组织级 OIDC 配置（secret 仅密文）。"""

    __tablename__ = "organization_sso_configs"
    __table_args__ = (UniqueConstraint("organization_id", name="uq_organization_sso_configs_org"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    organization_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("organizations.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
        comment="所属组织（删除组织时级联清理）",
    )
    issuer: Mapped[str] = mapped_column(
        String(500), nullable=False, comment="OIDC issuer（规范化后，HTTPS）"
    )
    client_id: Mapped[str] = mapped_column(String(255), nullable=False, comment="OIDC client_id")
    secret_ciphertext: Mapped[str] = mapped_column(
        Text, nullable=False, comment="Fernet 加密后的 client secret（明文不入库）"
    )
    enabled: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("0"), comment="组织 SSO 开关"
    )
    role_claim: Mapped[str] = mapped_column(
        String(64),
        nullable=False,
        default="groups",
        server_default="groups",
        comment="ID token 中承载 IdP group/role 的 claim 名",
    )
    group_role_mapping: Mapped[str | None] = mapped_column(
        Text,
        nullable=True,
        comment="JSON object：IdP group -> org_admin/user（NULL=不启用映射）",
    )
    logout_enabled: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default=text("0"),
        comment="本地登出后是否跳转 IdP RP-initiated logout",
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now(), onupdate=func.now()
    )

    domains: Mapped[list[OrganizationSsoDomain]] = relationship(
        "OrganizationSsoDomain",
        back_populates="config",
        cascade="all, delete-orphan",
        lazy="selectin",
    )

    def __repr__(self) -> str:  # pragma: no cover - 防御：repr 永不包含密文
        return (
            f"<OrganizationSsoConfig(id={self.id}, organization_id={self.organization_id}, "
            f"enabled={self.enabled})>"
        )


class OrganizationSsoDomain(Base):
    """JIT 允许的邮箱域名（小写、全局唯一）。"""

    __tablename__ = "organization_sso_domains"
    __table_args__ = (UniqueConstraint("domain", name="uq_organization_sso_domains_domain"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    config_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("organization_sso_configs.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    domain: Mapped[str] = mapped_column(
        String(255), nullable=False, comment="允许 JIT 的邮箱域名（小写）"
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now()
    )

    config: Mapped[OrganizationSsoConfig] = relationship(
        "OrganizationSsoConfig", back_populates="domains"
    )


class UserSsoIdentity(Base):
    """IdP 主体到本地用户的绑定（config_id + issuer + subject 唯一）。

    ``issuer`` 是绑定时的 IdP 身份边界：管理员原地轮换 issuer/client_id 后，
    旧 identity 不再命中（新 IdP 无法用旧 sub 冒用既有用户），JIT 会走邮箱
    冲突保护；旧 identity 保留供审计/回滚，不删除。
    """

    __tablename__ = "user_sso_identities"
    __table_args__ = (
        UniqueConstraint(
            "config_id",
            "issuer",
            "subject",
            name="uq_user_sso_identities_config_issuer_subject",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    config_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("organization_sso_configs.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    issuer: Mapped[str] = mapped_column(
        String(500), nullable=False, comment="绑定时规范化 issuer（身份边界）"
    )
    user_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    subject: Mapped[str] = mapped_column(
        String(255), nullable=False, comment="IdP 的 sub claim（原样保存，仅作映射键）"
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now()
    )

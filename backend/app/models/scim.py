"""SCIM 2.0 供应数据模型（批次二十五/二十六）。

用户供应（批次二十五）：

- ``organization_scim_tokens``：组织级 SCIM Bearer 令牌。库中**只存**
  ``sha256(plaintext)`` 的 hex 与一个 12 字符展示前缀；明文只在创建响应中
  返回一次，永不入库、不进日志/审计。删除组织时随 ``ON DELETE CASCADE``
  清理；创建者被删除时令牌一并清理。
- ``user_scim_links``：``(organization_id, user_id)`` 与
  ``(organization_id, external_id)`` 双唯一。``external_id`` 是 IdP 侧稳定
  标识，只在令牌组织内唯一；MySQL 唯一索引允许多个 NULL（未设置外部 ID 的
  用户互不冲突）。

组供应（批次二十六）：

- ``organization_scim_groups``：``(organization_id, display_name)`` 与
  ``(organization_id, external_id)`` 双唯一；displayName 是 SSO
  ``group_role_mapping`` 的映射键，externalId 是 IdP 侧稳定标识。
- ``organization_scim_group_members``：``(group_id, user_id)`` 唯一；只记录
  成员关系，不存角色。角色仍由组织级 OrgAdmin 关联唯一决定。

``users.scim_managed`` 标记账号由 SCIM 创建或接管；**不改变**本地鉴权
语义（禁用依旧走既有 ``is_active`` 校验，不新增会话撤销子系统）。
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import (
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base


class OrganizationScimToken(Base):
    """组织级 SCIM Bearer 令牌（只存 sha256 hex + 展示前缀）。"""

    __tablename__ = "organization_scim_tokens"
    __table_args__ = (
        UniqueConstraint("token_hash", name="uq_organization_scim_tokens_token_hash"),
        Index("ix_organization_scim_tokens_org_revoked", "organization_id", "revoked_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    organization_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("organizations.id", ondelete="CASCADE"),
        nullable=False,
        comment="令牌所属组织（SCIM 的租户边界）",
    )
    name: Mapped[str] = mapped_column(String(100), nullable=False, comment="管理员可读名称")
    token_hash: Mapped[str] = mapped_column(
        String(64), nullable=False, comment="sha256(plaintext) hex；明文永不入库"
    )
    token_prefix: Mapped[str] = mapped_column(
        String(16), nullable=False, comment="展示前缀（非秘密）"
    )
    created_by: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        comment="令牌创建者（SCIM 审计 actor）",
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now()
    )
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    def __repr__(self) -> str:  # pragma: no cover - 防御：repr 永不包含哈希/明文
        return (
            f"<OrganizationScimToken(id={self.id}, organization_id={self.organization_id}, "
            f"name={self.name!r}, revoked={self.revoked_at is not None})>"
        )


class UserScimLink(Base):
    """SCIM 用户与本地用户的组织内绑定（externalId 组织内唯一）。"""

    __tablename__ = "user_scim_links"
    __table_args__ = (
        UniqueConstraint("organization_id", "user_id", name="uq_user_scim_links_org_user"),
        UniqueConstraint(
            "organization_id",
            "external_id",
            name="uq_user_scim_links_org_external",
        ),
        Index("ix_user_scim_links_org_external", "organization_id", "external_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    organization_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("organizations.id", ondelete="CASCADE"),
        nullable=False,
    )
    user_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
    )
    external_id: Mapped[str | None] = mapped_column(
        String(255), nullable=True, comment="IdP 侧稳定标识（组织内唯一）"
    )

    def __repr__(self) -> str:  # pragma: no cover
        return (
            f"<UserScimLink(id={self.id}, organization_id={self.organization_id}, "
            f"user_id={self.user_id}, external_id={self.external_id!r})>"
        )


class OrganizationScimGroup(Base):
    """组织内 SCIM Group（displayName 是 SSO 角色映射键）。"""

    __tablename__ = "organization_scim_groups"
    __table_args__ = (
        UniqueConstraint(
            "organization_id",
            "display_name",
            name="uq_organization_scim_groups_org_display",
        ),
        UniqueConstraint(
            "organization_id",
            "external_id",
            name="uq_organization_scim_groups_org_external",
        ),
        Index(
            "ix_organization_scim_groups_org_updated",
            "organization_id",
            "updated_at",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    organization_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("organizations.id", ondelete="CASCADE"),
        nullable=False,
        comment="所属组织（SCIM 的租户边界）",
    )
    display_name: Mapped[str] = mapped_column(
        String(255),
        nullable=False,
        comment="组名（SSO group_role_mapping 的键；SCIM 校验上限 128）",
    )
    external_id: Mapped[str | None] = mapped_column(
        String(255), nullable=True, comment="IdP 侧稳定标识（组织内唯一）"
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now(), onupdate=func.now()
    )

    def __repr__(self) -> str:  # pragma: no cover
        return (
            f"<OrganizationScimGroup(id={self.id}, organization_id={self.organization_id}, "
            f"display_name={self.display_name!r})>"
        )


class OrganizationScimSettings(Base):
    """组织级 SCIM 设置（批次三十七）：独立的 Group → 角色映射。

    与 SSO 配置解耦：没有配置 SSO 的组织也能为 SCIM Groups 配置角色映射。
    ``group_role_mapping`` 与 SSO 使用同一 JSON 口径（组名 → ``org_admin``/
    ``user``）；NULL/空对象表示不启用 SCIM 映射，SCIM 同步回退到 SSO 映射，
    两者都为空时只同步成员关系、不改角色。

    每组织至多一行（``organization_id`` 同时是主键与 ``ON DELETE CASCADE``
    外键）；``updated_by`` 在用户删除时 ``SET NULL``，仅作审计展示，不参与授权。
    """

    __tablename__ = "organization_scim_settings"

    organization_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("organizations.id", ondelete="CASCADE"),
        primary_key=True,
        autoincrement=False,  # 组织 ID 由调用方提供，绝不自增（与迁移 063 一致）
        comment="所属组织（同时也是唯一约束；删除组织时级联清理）",
    )
    group_role_mapping: Mapped[str | None] = mapped_column(
        Text,
        nullable=True,
        comment="JSON object：SCIM 组 displayName -> org_admin/user（NULL=不启用 SCIM 映射）",
    )
    updated_by: Mapped[int | None] = mapped_column(
        Integer,
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
        comment="最后更新者（用户删除时置 NULL；不参与授权）",
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, nullable=False, server_default=func.now(), onupdate=func.now()
    )

    def __repr__(self) -> str:  # pragma: no cover - 防御：repr 不含映射内容
        return (
            f"<OrganizationScimSettings(organization_id={self.organization_id}, "
            f"mapping_set={self.group_role_mapping is not None})>"
        )


class OrganizationScimGroupMember(Base):
    """SCIM Group 成员关系；只存关系，角色由 OrgAdmin 关联唯一决定。"""

    __tablename__ = "organization_scim_group_members"
    __table_args__ = (
        UniqueConstraint(
            "group_id",
            "user_id",
            name="uq_organization_scim_group_members_group_user",
        ),
        Index("ix_organization_scim_group_members_user", "user_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    group_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("organization_scim_groups.id", ondelete="CASCADE"),
        nullable=False,
    )
    user_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
    )

    def __repr__(self) -> str:  # pragma: no cover
        return (
            f"<OrganizationScimGroupMember(id={self.id}, group_id={self.group_id}, "
            f"user_id={self.user_id})>"
        )

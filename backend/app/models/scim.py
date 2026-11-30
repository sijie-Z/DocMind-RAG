"""SCIM 2.0 用户供应数据模型（批次二十五）。

两张表：

- ``organization_scim_tokens``：组织级 SCIM Bearer 令牌。库中**只存**
  ``sha256(plaintext)`` 的 hex 与一个 12 字符展示前缀；明文只在创建响应中
  返回一次，永不入库、不进日志/审计。删除组织时随 ``ON DELETE CASCADE``
  清理；创建者被删除时令牌一并清理。
- ``user_scim_links``：``(organization_id, user_id)`` 与
  ``(organization_id, external_id)`` 双唯一。``external_id`` 是 IdP 侧稳定
  标识，只在令牌组织内唯一；MySQL 唯一索引允许多个 NULL（未设置外部 ID 的
  用户互不冲突）。

``users.scim_managed`` 标记账号由 SCIM 创建或接管；本批**不改变**本地鉴权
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

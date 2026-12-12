"""组织邀请模型（批次六十八 / 迁移 080）。

- 邀请 token 由 ``secrets.token_urlsafe`` + HMAC 签名组成，库里只存
  token 主体的 SHA-256（``token_hash``），TTL 默认 7 天；
- ``(organization_id, email)`` 唯一：重复邀请走同一行重发（幂等）；
- 接受后 ``accepted_at`` 非空；撤销写 ``revoked_at``；两者都不清行，
  保留管理审计面。
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, Integer, String, UniqueConstraint, func
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base

INVITATION_ROLES = frozenset({"member", "admin"})
INVITATION_STATUSES = frozenset({"pending", "accepted", "revoked", "expired"})


class OrgInvitation(Base):
    """组织邀请（org_id + email 唯一）。"""

    __tablename__ = "org_invitations"
    __table_args__ = (
        UniqueConstraint("organization_id", "email", name="uq_org_invitations_org_email"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    organization_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("organizations.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
        comment="受邀加入的组织",
    )
    email: Mapped[str] = mapped_column(String(100), nullable=False, index=True, comment="受邀邮箱")
    role: Mapped[str] = mapped_column(
        String(20), nullable=False, default="member", comment="member / admin"
    )
    token_hash: Mapped[str] = mapped_column(
        String(64), nullable=False, unique=True, index=True, comment="邀请 token SHA-256"
    )
    expires_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    accepted_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_by: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    updated_at: Mapped[datetime | None] = mapped_column(DateTime, onupdate=func.now())

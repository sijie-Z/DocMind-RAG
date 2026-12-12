"""
DocMind 文档问答与合同核验平台 - 用户模型
"""

from datetime import datetime
from typing import Optional

from sqlalchemy import Boolean, DateTime, ForeignKey, String, Text, text
from sqlalchemy.orm import Mapped, mapped_column, relationship
from sqlalchemy.sql import func

from app.core.database import Base


class User(Base):
    """用户模型"""

    __tablename__ = "users"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    username: Mapped[str] = mapped_column(String(50), unique=True, index=True)
    email: Mapped[str] = mapped_column(String(100), unique=True, index=True)
    hashed_password: Mapped[str] = mapped_column(String(255))
    full_name: Mapped[str | None] = mapped_column(String(100), nullable=True)

    # 组织关联
    organization_id: Mapped[int | None] = mapped_column(
        ForeignKey("organizations.id"), nullable=True
    )

    # 批次六十七 P0：这些关系**绝不**隐式加载。此前 ``lazy="selectin"`` 让每次
    # 加载 User（每个鉴权请求、登录、/auth/me）都顺带执行全文档/会话 SELECT，
    # 20k 文档组织实测把 /auth/me 拖到 4.2s。全部改为 ``lazy="raise"``：任何
    # 未显式加载的访问立即报错，而不是在 async 上下文触发隐式 IO（MissingGreenlet）
    # 或静默拖垮延迟。需要时用显式查询 / ``selectinload`` 加载。
    organization: Mapped[Optional["Organization"]] = relationship(
        "Organization", back_populates="users", foreign_keys=[organization_id], lazy="raise"
    )

    # 用户角色和状态
    role: Mapped[str] = mapped_column(String(20), default="user")
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    is_superuser: Mapped[bool] = mapped_column(Boolean, default=False)
    # 批次二十五：由 SCIM 创建/接管的账号标记。仅作口径与后续 Groups 使用，
    # 本批不参与任何本地鉴权判定（禁用仍走 is_active）。
    scim_managed: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=text("0")
    )

    # 时间戳
    created_at: Mapped[datetime] = mapped_column(DateTime, default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=func.now(), onupdate=func.now())
    last_login_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    # 批次六十八：密码最近变更时间（naive UTC）。refresh 令牌的 iat 早于它即
    # 视为旧凭据拒绝——覆盖没有 session_id 的 refresh token（注册/历史签发），
    # 与「撤销登录会话」一起构成密码重置后的完整吊销面。
    password_changed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    # 用户配置
    avatar_url: Mapped[str | None] = mapped_column(String(500), nullable=True)
    phone: Mapped[str | None] = mapped_column(String(20), nullable=True)
    department: Mapped[str | None] = mapped_column(String(100), nullable=True)
    position: Mapped[str | None] = mapped_column(String(100), nullable=True)
    preferences: Mapped[str | None] = mapped_column(Text, nullable=True)

    # API Key
    api_key: Mapped[str | None] = mapped_column(String(100), unique=True, index=True, nullable=True)

    # 关联关系（批次六十七 P0：禁止隐式加载，见上）
    documents = relationship("Document", back_populates="uploader", lazy="raise")
    chat_sessions = relationship("ChatSession", back_populates="user", lazy="raise")

    # 👇👇👇 关键点：这里也要指定 foreign_keys
    owned_organizations = relationship(
        "Organization",
        back_populates="owner",
        foreign_keys="Organization.owner_id",
        overlaps="owner",  # 消除警告
    )

    organizations = relationship(
        "Organization", secondary="user_organization", back_populates="members", lazy="raise"
    )

    roles_in_organizations = relationship(
        "Role",
        secondary="user_organization_role_association",
        overlaps="user_organization_roles",  # 消除警告
        lazy="raise",
    )

    def __repr__(self):
        return f"<User(id={self.id}, username='{self.username}', email='{self.email}')>"

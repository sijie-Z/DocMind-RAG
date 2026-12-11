"""自助密码重置令牌模型（批次六十八 / 迁移 080）。

- 只存 ``token_hash``（SHA-256），明文 token 仅存在于邮件链接中；
- 一次性：``used_at`` 非空即不可再用（兑换使用条件 UPDATE 原子消费）；
- TTL 由 ``expires_at`` 控制（默认 30 分钟）。
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, Integer, String, func
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base


class PasswordResetToken(Base):
    """密码重置令牌（每行一次性）。"""

    __tablename__ = "password_reset_tokens"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
        comment="目标用户；删除用户时级联清理",
    )
    token_hash: Mapped[str] = mapped_column(
        String(64), nullable=False, unique=True, index=True, comment="令牌 SHA-256（明文不入库）"
    )
    expires_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, index=True)
    used_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())

"""用户 MFA（TOTP）模型（批次六十八 / 迁移 080）。

安全契约：
- ``secret_encrypted`` 只存 Fernet 密文；明文 secret 永不落库、不进日志、
  只在 enroll 响应中返回一次（用于生成二维码，不参与日志/审计）。
- ``recovery_hashes`` 只存恢复码的 SHA-256；恢复码明文只在生成响应中返回
  一次。使用一个即从数组移除（一次性）。
- ``last_used_step`` 记录最近一次成功验证的 TOTP 步进，用于拒绝重放
  （同一/更早窗口的验证码不得再次登录）。
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import (
    JSON,
    DateTime,
    ForeignKey,
    Integer,
    String,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base


class UserMfa(Base):
    """每个用户至多一行 MFA 配置。"""

    __tablename__ = "user_mfa"
    __table_args__ = (UniqueConstraint("user_id", name="uq_user_mfa_user"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
        comment="用户 id（删除用户时级联清理）",
    )
    secret_encrypted: Mapped[str] = mapped_column(
        String(512), nullable=False, comment="Fernet 加密的 TOTP secret（明文不入库）"
    )
    enabled_at: Mapped[datetime | None] = mapped_column(
        DateTime, nullable=True, comment="启用时间；NULL=已生成 secret 但尚未验证启用"
    )
    recovery_hashes: Mapped[list | None] = mapped_column(
        JSON, nullable=True, comment="恢复码 SHA-256 数组（一次性，使用即移除）"
    )
    # 恢复码数组版本号：原子消费用整数 CAS（跨 SQLite/MySQL 一致）。
    # 每次生成/重新生成/消费 +1；绝不用 JSON 列等值做条件（MySQL 下
    # `json_col = '[...]'` 恒 false，会让消费永远失败）。
    recovery_version: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=0,
        server_default=text("0"),
        comment="恢复码数组版本号（CAS）",
    )
    last_used_step: Mapped[int | None] = mapped_column(
        Integer, nullable=True, comment="最近成功验证的 TOTP 步进（防重放）"
    )
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    updated_at: Mapped[datetime | None] = mapped_column(DateTime, onupdate=func.now())

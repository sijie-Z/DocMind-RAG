"""邮件通知 outbox（批次六十八 / 迁移 080）。

投递语义：
- 业务落库与邮件投递解耦：先写 outbox 行（同事务提交），再尝试 SMTP；
- 发送失败不抛出、不回滚业务：``attempts`` +1、``next_retry_at`` 指数退避；
  达到 ``EMAIL_OUTBOX_MAX_ATTEMPTS`` 后状态置 ``failed`` 并停止自动重试；
- ``payload`` 只存渲染后的 subject/text/html 与模板名/语言，**不存** SMTP
  密码、重置 token 原文或任何凭据。
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import JSON, DateTime, ForeignKey, Index, Integer, String, func
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base

OUTBOX_STATUSES = frozenset({"pending", "sent", "failed"})


class NotificationOutbox(Base):
    """待发送/已发送邮件记录。"""

    __tablename__ = "notification_outbox"
    __table_args__ = (
        # 后台排空按 (status, 到期时间, 租约) 领取；复合索引避免全表扫描。
        Index(
            "ix_notification_outbox_due",
            "status",
            "next_retry_at",
            "claimed_until",
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    channel: Mapped[str] = mapped_column(
        String(20), nullable=False, default="email", comment="投递渠道（本批仅 email）"
    )
    organization_id: Mapped[int | None] = mapped_column(
        Integer,
        ForeignKey("organizations.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
        comment="用于解析组织级 SMTP 配置；NULL=平台默认",
    )
    recipient: Mapped[str] = mapped_column(String(320), nullable=False, comment="收件邮箱")
    payload: Mapped[dict] = mapped_column(
        JSON, nullable=False, comment="渲染后的 subject/text/html/template/locale"
    )
    status: Mapped[str] = mapped_column(
        String(20), nullable=False, default="pending", index=True, comment="pending/sent/failed"
    )
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    next_retry_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, index=True)
    # 批次七十八：领取租约。领取成功写入 now + lease；到期前其它副本不会再次
    # 领取同一行。投递完成/失败即释放（NULL）；进程崩溃后租约到期自动可重领。
    claimed_until: Mapped[datetime | None] = mapped_column(
        DateTime, nullable=True, comment="领取租约到期时间；NULL=未领取/已释放"
    )
    last_error: Mapped[str | None] = mapped_column(
        String(500), nullable=True, comment="脱敏后的最近一次失败原因"
    )
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    sent_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

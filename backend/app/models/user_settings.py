"""
DocMind 文档问答与合同核验平台 - 用户设置模型
"""

from datetime import datetime

from sqlalchemy import JSON, Boolean, Column, DateTime, ForeignKey, Integer, String
from sqlalchemy.sql import func

from app.core.database import Base


class UserSettings(Base):
    """用户个性化设置模型"""

    __tablename__ = "user_settings"

    id: int = Column(Integer, primary_key=True, autoincrement=True)
    user_id: int = Column(Integer, ForeignKey("users.id"), unique=True, nullable=False, index=True)
    language: str = Column(String(10), default="zh")
    theme: str = Column(String(20), default="light")
    preferences: dict = Column(JSON, default={})
    # 批次七十八：邮件通知偏好（NULL/True=接收）。只影响邮件；站内通知保留。
    email_notify_approval = Column(Boolean, nullable=True)
    email_notify_budget = Column(Boolean, nullable=True)

    created_at: datetime = Column(DateTime, default=func.now())
    updated_at: datetime = Column(DateTime, default=func.now(), onupdate=func.now())

    def __repr__(self):
        return f"<UserSettings(user_id={self.user_id}, language='{self.language}', theme='{self.theme}')>"

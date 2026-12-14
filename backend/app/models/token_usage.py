"""
Token usage tracking model — per-user LLM cost accounting.
"""

from datetime import datetime

from sqlalchemy import DateTime, Float, ForeignKey, Index, Integer, String
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.sql import func

from app.core.database import Base


class TokenUsageRecord(Base):
    """Token usage record for cost tracking."""

    __tablename__ = "token_usage_records"
    # 迁移 076：组织月度聚合（org + 时间范围）的索引查询路径。
    __table_args__ = (Index("ix_token_usage_records_org_created", "organization_id", "created_at"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    # 批次八十三复审：系统级用量（如公开 KB 自动评委）只归属组织，不归属任何
    # 个人用户；user_id 允许 NULL（迁移 087 放宽 NOT NULL）。
    user_id: Mapped[int | None] = mapped_column(
        Integer,
        ForeignKey("users.id"),
        nullable=True,
        index=True,
        comment="用户ID；NULL=系统/组织归属",
    )
    organization_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("organizations.id"), index=True, comment="组织ID"
    )
    model: Mapped[str] = mapped_column(String(100), comment="模型名称")
    source: Mapped[str] = mapped_column(String(50), comment="来源: rag_chat, agent, tool_call")
    input_tokens: Mapped[int] = mapped_column(Integer, comment="输入Token数")
    output_tokens: Mapped[int] = mapped_column(Integer, comment="输出Token数")
    cost_usd: Mapped[float | None] = mapped_column(Float, comment="估算成本(USD)")
    # 成本归因维度（全部 nullable：旧行保持 NULL，旧调用方无需传参）。
    task_id: Mapped[str | None] = mapped_column(
        String(64), nullable=True, index=True, comment="Agent 任务 ID"
    )
    request_id: Mapped[str | None] = mapped_column(
        String(64), nullable=True, index=True, comment="HTTP 请求 ID（X-Request-ID）"
    )
    feature: Mapped[str | None] = mapped_column(
        String(64),
        nullable=True,
        index=True,
        comment="功能来源: rag_chat, agent, tool_call, public_kb_chat:<pub_id>",
    )
    prompt_version: Mapped[str | None] = mapped_column(
        String(100), nullable=True, comment="提示词版本"
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), index=True, comment="创建时间"
    )

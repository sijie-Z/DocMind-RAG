"""知识库（多库）模型。

一个组织可以拥有多个知识库；文档的 ``knowledge_base_id`` 为 NULL 时保持旧的
「组织内全部文档」语义，不受多库功能影响。知识库本身严格按 organization_id
归属，所有读写都必须先解析调用者的有效组织，再以该组织为过滤条件。
"""

from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, Index, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.sql import func

from app.core.database import Base
from app.rag.chunk_config import (
    DEFAULT_CHUNK_OVERLAP,
    DEFAULT_CHUNK_SIZE,
    DEFAULT_CHUNK_STRATEGY,
    DEFAULT_PARENT_CHUNK_SIZE,
)


class KnowledgeBase(Base):
    """组织内的一个具名知识库（P2：多库隔离的最小实体）。"""

    __tablename__ = "knowledge_bases"
    # 与 033 迁移保持一致：列表/运行按组织与创建时间取序，用同一复合索引覆盖。
    __table_args__ = (Index("ix_knowledge_bases_org_created", "organization_id", "created_at"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, comment="知识库ID")
    organization_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("organizations.id"), comment="所属组织（租户根）"
    )
    name: Mapped[str] = mapped_column(String(200), comment="知识库名称")
    description: Mapped[str | None] = mapped_column(Text, comment="知识库描述")
    # 批次八十四：per-KB 切块配置。默认值保持既有行为（lexical_hash/1200/0/2400）。
    chunk_strategy: Mapped[str] = mapped_column(
        String(20),
        default=DEFAULT_CHUNK_STRATEGY,
        server_default=DEFAULT_CHUNK_STRATEGY,
        nullable=False,
        comment="切块策略: fixed/clause/lexical_hash/qa/parent_child",
    )
    chunk_size: Mapped[int] = mapped_column(
        Integer,
        default=DEFAULT_CHUNK_SIZE,
        server_default=str(DEFAULT_CHUNK_SIZE),
        nullable=False,
        comment="子块/普通块目标字符数",
    )
    chunk_overlap: Mapped[int] = mapped_column(
        Integer,
        default=DEFAULT_CHUNK_OVERLAP,
        server_default=str(DEFAULT_CHUNK_OVERLAP),
        nullable=False,
        comment="相邻块重叠字符数（必须小于 chunk_size）",
    )
    parent_chunk_size: Mapped[int] = mapped_column(
        Integer,
        default=DEFAULT_PARENT_CHUNK_SIZE,
        server_default=str(DEFAULT_PARENT_CHUNK_SIZE),
        nullable=False,
        comment="parent_child 父块目标字符数",
    )
    created_by: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("users.id"), nullable=True, comment="创建者用户ID"
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), comment="创建时间"
    )
    updated_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), onupdate=func.now(), comment="更新时间"
    )

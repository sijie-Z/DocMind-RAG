"""GraphRAG 图谱真源模型（批次五十四，迁移 069）。

设计边界（架构宪章 §1/§3/§10）：

- **MySQL 是真源**；Redis 只作为读缓存（旧 ``rag:graph:{org}`` 键保留 TTL
  兼容，不再承担写入真源职责）。
- 实体按 ``(organization_id, normalized_name, entity_type)`` 唯一：同名不同
  类型**不合并**（例如「星河」可以是 ORGANIZATION 或 PRODUCT）。
- 每条 mention 必须指向真实 ``document_chunks.id`` 且带 ``quote`` 证据；
  ``(entity_id, chunk_id)`` 唯一——同一实体在同一 chunk 只保留一条最佳证据，
  重复摄入/重复抽取不会产生重复行。
- 关系边必须有证据 mention（``evidence_mention_id``）；``(organization_id,
  source_entity_id, target_entity_id, relation_type)`` 唯一防止重复边。
"""

from datetime import datetime

from sqlalchemy import (
    JSON,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base
from app.core.time_utils import utcnow

# 实体类型闭集与 GraphRAGService.entity_types 保持一致；未知类型落 UNKNOWN。
GRAPH_ENTITY_TYPES: tuple[str, ...] = (
    "PERSON",
    "ORGANIZATION",
    "LOCATION",
    "EVENT",
    "CONCEPT",
    "PRODUCT",
    "TECHNOLOGY",
    "UNKNOWN",
)


class GraphEntity(Base):
    """规范化后的实体（组织内唯一键 = 规范化名 + 类型）。"""

    __tablename__ = "graph_entities"
    __table_args__ = (
        UniqueConstraint(
            "organization_id",
            "normalized_name",
            "entity_type",
            name="uq_graph_entities_org_name_type",
        ),
        Index("ix_graph_entities_org_type", "organization_id", "entity_type"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    organization_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("organizations.id"),
        nullable=False,
        comment="所属组织（所有查询必须带 org）",
    )
    canonical_name: Mapped[str] = mapped_column(
        String(255), nullable=False, comment="展示名（取首次/最长出现形式）"
    )
    normalized_name: Mapped[str] = mapped_column(
        String(255), nullable=False, comment="NFKC + casefold + 空白折叠后的链接键"
    )
    entity_type: Mapped[str] = mapped_column(
        String(32), nullable=False, default="UNKNOWN", comment="实体类型（见 GRAPH_ENTITY_TYPES）"
    )
    aliases: Mapped[list | None] = mapped_column(
        JSON, nullable=True, default=list, comment="别名列表（规范化后去重）"
    )
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)


class GraphEntityMention(Base):
    """实体在真实 chunk 中的一次出现（provenance 的最小单位）。"""

    __tablename__ = "graph_entity_mentions"
    __table_args__ = (
        # 同一实体在同一 chunk 只保留一条最佳证据：重复摄入天然幂等。
        UniqueConstraint(
            "entity_id",
            "chunk_id",
            name="uq_graph_entity_mentions_entity_chunk",
        ),
        Index("ix_graph_mentions_org_document", "organization_id", "document_id"),
        Index("ix_graph_mentions_org_chunk", "organization_id", "chunk_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    entity_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("graph_entities.id", ondelete="CASCADE"),
        nullable=False,
        comment="实体 id",
    )
    organization_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("organizations.id"),
        nullable=False,
        comment="所属组织（冗余以便按 org 直接过滤）",
    )
    document_id: Mapped[str] = mapped_column(
        String(36), nullable=False, comment="来源文档 id（软引用 documents.id）"
    )
    chunk_id: Mapped[str] = mapped_column(
        String(36), nullable=False, comment="来源 chunk id（软引用 document_chunks.id）"
    )
    quote: Mapped[str] = mapped_column(
        Text, nullable=False, comment="证据原文片段；必须能在 chunk 原文中回读"
    )
    confidence: Mapped[float] = mapped_column(
        Float, nullable=False, default=0.0, comment="抽取置信度 [0,1]"
    )
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)


class GraphRelation(Base):
    """实体间有证据的关系边。"""

    __tablename__ = "graph_relations"
    __table_args__ = (
        UniqueConstraint(
            "organization_id",
            "source_entity_id",
            "target_entity_id",
            "relation_type",
            name="uq_graph_relations_org_edge",
        ),
        Index("ix_graph_relations_org_source", "organization_id", "source_entity_id"),
        Index("ix_graph_relations_org_target", "organization_id", "target_entity_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    organization_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("organizations.id"),
        nullable=False,
        comment="所属组织",
    )
    source_entity_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("graph_entities.id", ondelete="CASCADE"),
        nullable=False,
        comment="源实体 id",
    )
    target_entity_id: Mapped[int] = mapped_column(
        Integer,
        ForeignKey("graph_entities.id", ondelete="CASCADE"),
        nullable=False,
        comment="目标实体 id",
    )
    relation_type: Mapped[str] = mapped_column(
        String(64), nullable=False, default="RELATED_TO", comment="关系类型"
    )
    weight: Mapped[float] = mapped_column(
        Float, nullable=False, default=1.0, comment="边权 [0,1]，BFS 按此排序"
    )
    evidence_mention_id: Mapped[int | None] = mapped_column(
        Integer,
        ForeignKey("graph_entity_mentions.id", ondelete="SET NULL"),
        nullable=True,
        comment="证据 mention id（写入方始终填；SET NULL 仅用于删除文档重建）",
    )
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)

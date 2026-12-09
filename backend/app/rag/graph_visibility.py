"""Viewer-visible graph entity set（组织 + 文档 ACL + 文档/ chunk 状态）。

图谱检索臂在**链接查询实体之前**必须收窄到该集合：否则即使命中被 ACL 过滤，
debug 的 seeds 仍可能暴露私有文档里的实体名/类型。
"""

from __future__ import annotations

from sqlalchemy import select

from app.models.document import Document, DocumentChunk, DocumentChunkOverride, DocumentStatus
from app.models.graph import GraphEntityMention
from app.rag.graph_chunk_policy import chunk_enabled_condition


async def visible_entity_ids(
    session,
    organization_id: int,
    blocked_document_ids: list[str] | None = None,
) -> set[int]:
    """当前 viewer 至少有一条可见 mention 的实体 id 集合。"""
    stmt = (
        select(GraphEntityMention.entity_id)
        .join(Document, Document.id == GraphEntityMention.document_id)
        .join(DocumentChunk, DocumentChunk.id == GraphEntityMention.chunk_id)
        .outerjoin(
            DocumentChunkOverride,
            DocumentChunkOverride.document_chunk_id == DocumentChunk.id,
        )
        .where(
            GraphEntityMention.organization_id == organization_id,
            Document.organization_id == organization_id,
            Document.is_enabled.is_(True),
            Document.status == DocumentStatus.INDEXED,
            chunk_enabled_condition(),
        )
    )
    blocked = [str(doc_id) for doc_id in (blocked_document_ids or []) if doc_id]
    if blocked:
        stmt = stmt.where(Document.id.notin_(blocked))
    return {int(value) for value in (await session.execute(stmt)).scalars().all()}

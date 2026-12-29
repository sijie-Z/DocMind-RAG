"""Viewer-visible graph entity set（组织 + 文档 ACL + 文档/ chunk 状态）。

图谱检索臂在**链接查询实体之前**必须收窄到该集合：否则即使命中被 ACL 过滤，
debug 的 seeds 仍可能暴露私有文档里的实体名/类型。
"""

from __future__ import annotations

from sqlalchemy import exists, or_, select

from app.models.document import (
    Document,
    DocumentAcl,
    DocumentChunk,
    DocumentChunkOverride,
    DocumentStatus,
    DocumentVisibility,
)
from app.models.graph import GraphEntityMention
from app.rag.graph_chunk_policy import chunk_enabled_condition


def document_visibility_condition(viewer_user_id: int):
    """SQL condition matching documents visible to ``viewer_user_id``."""
    return or_(
        Document.visibility.is_(None),
        Document.visibility != DocumentVisibility.PRIVATE,
        Document.uploaded_by == viewer_user_id,
        exists(
            select(DocumentAcl.id).where(
                DocumentAcl.document_id == Document.id,
                DocumentAcl.subject_type == "user",
                DocumentAcl.subject_id == viewer_user_id,
            )
        ),
    )


async def visible_entity_ids(
    session,
    organization_id: int,
    blocked_document_ids: list[str] | None = None,
    *,
    knowledge_base_id: str | None = None,
    viewer_user_id: int | None = None,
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
    if knowledge_base_id:
        stmt = stmt.where(Document.knowledge_base_id == str(knowledge_base_id))
    if viewer_user_id is not None:
        stmt = stmt.where(document_visibility_condition(viewer_user_id))
    return {int(value) for value in (await session.execute(stmt)).scalars().all()}

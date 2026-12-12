"""Read-path citation state for stale detection.

Stored citations keep the version/hash they were generated with. This service
fetches the *current* chunk rows in one batch so read surfaces (chat history,
share snapshot, branch context, export) can mark ``stale`` when the current
chunk hash/version differs or the quote no longer locates. It never rewrites
the citation to the new text.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.document import Document, DocumentChunk
from app.rag.citation_integrity import (
    chunk_text_sha256,
    mark_stale,
    normalize_stored_citation,
)

MAX_ENRICH_CHUNKS = 500  # 单批 IN(...) 大小；分页处理，绝不截断丢失状态


def _chunk_id_of(source: dict[str, Any]) -> str | None:
    value = source.get("chunk_id", source.get("chunkId"))
    return str(value) if value else None


async def load_current_chunk_state(
    db: AsyncSession, chunk_ids: list[str]
) -> dict[str, dict[str, Any]]:
    """Return ``{chunk_id: {chunk_sha256, document_version, text}}``.

    ``chunk_ids`` may exceed one SQL ``IN`` list: process all unique ids in
    batches. Truncating here would make every citation past the cap look like
    a missing chunk (false ``stale``), silently invalidating valid evidence.
    """
    ids = [chunk_id for chunk_id in dict.fromkeys(chunk_ids) if chunk_id]
    if not ids:
        return {}
    state: dict[str, dict[str, Any]] = {}
    for start in range(0, len(ids), MAX_ENRICH_CHUNKS):
        batch = ids[start : start + MAX_ENRICH_CHUNKS]
        rows = (
            await db.execute(
                select(
                    DocumentChunk.id,
                    DocumentChunk.document_version,
                    DocumentChunk.chunk_sha256,
                    DocumentChunk.chunk_text,
                    DocumentChunk.original_text,
                    Document.version_seq,
                )
                .join(Document, Document.id == DocumentChunk.document_id)
                .where(DocumentChunk.id.in_(batch))
            )
        ).all()
        for row in rows:
            text = row.original_text if row.original_text else row.chunk_text
            # 当前版本以 Document.version_seq 为准：重建后即使旧 chunk 行仍被
            # 保留（v1 行 + 文档 v2），引用也必须按 v2 判定 stale，不能拿
            # chunk 行自带的历史版本骗过比较。
            version = row.version_seq
            if version is None:
                version = row.document_version
            state[str(row.id)] = {
                "chunk_sha256": row.chunk_sha256 or chunk_text_sha256(text),
                "document_version": version,
                "text": text,
            }
    return state


async def enrich_sources_with_current_state(
    db: AsyncSession, sources: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Normalize legacy markers and mark stale against current chunks.

    Sources without a chunk id cannot be checked; they remain explicitly
    ``legacy_unverified`` and are not fabricated as stale.
    """
    normalized = [
        normalize_stored_citation(source) for source in sources if isinstance(source, dict)
    ]
    chunk_ids = [cid for cid in (_chunk_id_of(source) for source in normalized) if cid]
    state = await load_current_chunk_state(db, chunk_ids)
    enriched: list[dict[str, Any]] = []
    for source in normalized:
        chunk_id = _chunk_id_of(source)
        if not chunk_id:
            enriched.append(source)
            continue
        enriched.append(mark_stale(source, current_chunk=state.get(chunk_id)))
    return enriched


async def enrich_message_sources(
    db: AsyncSession, messages: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Enrich every message's ``sources`` list in place (read-only response shaping)."""
    all_sources: list[dict[str, Any]] = []
    for message in messages:
        sources = message.get("sources")
        if isinstance(sources, list):
            all_sources.extend(source for source in sources if isinstance(source, dict))
    if not all_sources:
        return messages
    enriched = await enrich_sources_with_current_state(db, all_sources)
    iterator = iter(enriched)
    for message in messages:
        sources = message.get("sources")
        if isinstance(sources, list):
            message["sources"] = [next(iterator) for source in sources if isinstance(source, dict)]
    return messages

"""Read-path citation state for stale detection.

Stored citations keep the version/hash they were generated with. This service
fetches the *current* chunk rows in one batch so read surfaces (chat history,
share snapshot, branch context, export) can mark ``stale`` when the current
chunk hash/version differs or the quote no longer locates. It never rewrites
the citation to the new text.
"""

from __future__ import annotations

import json
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.prometheus import CITATION_LEGACY_SOURCES
from app.models.document import Document, DocumentChunk
from app.rag.citation_integrity import (
    chunk_text_sha256,
    document_process_fingerprint,
    mark_stale,
    normalize_stored_citation,
)

MAX_ENRICH_CHUNKS = 500  # 单批 IN(...) 大小；分页处理，绝不截断丢失状态


def _chunk_id_of(source: dict[str, Any]) -> str | None:
    value = source.get("chunk_id", source.get("chunkId"))
    return str(value) if value else None


def parse_message_meta(raw: Any) -> dict[str, Any]:
    """Parse persisted message metadata tolerantly.

    Production rows store a JSON string, but legacy/fixture rows may already be
    dicts. Treating a dict as an unparsable string silently dropped every
    stored source card on export/history/share; this helper accepts both and
    never raises.
    """
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
        except (TypeError, ValueError):
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return {}


async def load_current_chunk_state(
    db: AsyncSession,
    chunk_ids: list[str],
    *,
    organization_id: int | None = None,
    viewer_user_id: int | None = None,
) -> dict[str, dict[str, Any]]:
    """Return ``{chunk_id: {chunk_sha256, document_version, text}}``.

    ``organization_id`` adds the tenant predicate used by citation
    verification (批次八十 H03): a retrieval snapshot from another tenant must
    never be able to "verify" itself against a chunk id it does not own.
    Read-path stale enrichment omits it for compatibility with stored
    citations that were already ACL-filtered at write time.

    批次八十复审 additionally requires the current document to be INDEXED +
    enabled and (when ``viewer_user_id`` is given) visible to that viewer:
    organization-visible, uploader, or explicit ``document_acl`` grant.
    A revoked/disabled/private document can no longer verify a citation.

    ``chunk_ids`` may exceed one SQL ``IN`` list: process all unique ids in
    batches. Truncating here would make every citation past the cap look like
    a missing chunk (false ``stale``), silently invalidating valid evidence.
    """
    ids = [chunk_id for chunk_id in dict.fromkeys(chunk_ids) if chunk_id]
    if not ids:
        return {}
    from sqlalchemy import or_

    from app.models.document import (
        DocumentAcl,
        DocumentStatus,
        DocumentVisibility,
    )

    state: dict[str, dict[str, Any]] = {}
    for start in range(0, len(ids), MAX_ENRICH_CHUNKS):
        batch = ids[start : start + MAX_ENRICH_CHUNKS]
        conditions = [
            DocumentChunk.id.in_(batch),
            Document.status == DocumentStatus.INDEXED,
            Document.is_enabled.is_(True),
        ]
        if organization_id is not None:
            conditions.append(Document.organization_id == int(organization_id))
        if viewer_user_id is not None:
            viewer_id = int(viewer_user_id)
            granted = (
                select(DocumentAcl.document_id)
                .where(
                    DocumentAcl.subject_type == "user",
                    DocumentAcl.subject_id == viewer_id,
                )
                .scalar_subquery()
            )
            conditions.append(
                or_(
                    Document.visibility.is_(None),
                    Document.visibility != DocumentVisibility.PRIVATE,
                    Document.uploaded_by == viewer_id,
                    Document.id.in_(granted),
                )
            )
        rows = (
            await db.execute(
                select(
                    DocumentChunk.id,
                    DocumentChunk.document_id,
                    DocumentChunk.document_version,
                    DocumentChunk.chunk_sha256,
                    DocumentChunk.chunk_text,
                    DocumentChunk.original_text,
                    DocumentChunk.chunk_index,
                    DocumentChunk.role,
                    DocumentChunk.parent_id,
                    DocumentChunk.start_pos,
                    DocumentChunk.end_pos,
                    DocumentChunk.section_path,
                    DocumentChunk.anchor_bboxes,
                    Document.version_seq,
                    Document.content_sha256,
                )
                .join(Document, Document.id == DocumentChunk.document_id)
                .where(*conditions)
            )
        ).all()
        from app.services.document_preview import normalize_anchor_bboxes

        for row in rows:
            text = row.original_text if row.original_text else row.chunk_text
            # 当前版本以 Document.version_seq 为准：重建后即使旧 chunk 行仍被
            # 保留（v1 行 + 文档 v2），引用也必须按 v2 判定 stale，不能拿
            # chunk 行自带的历史版本骗过比较。
            version = row.version_seq
            if version is None:
                version = row.document_version
            chunk_hash = row.chunk_sha256 or chunk_text_sha256(text)
            raw_section_path = getattr(row, "section_path", None)
            state[str(row.id)] = {
                "chunk_sha256": chunk_hash,
                "document_id": row.document_id,
                "document_version": version,
                "text": text,
                "original_text": row.original_text,
                "chunk_text": row.chunk_text,
                "document_content_sha256": row.content_sha256,
                "document_process_fingerprint": document_process_fingerprint(
                    version, row.content_sha256
                ),
                # 批次八十四：parent_child 身份/范围（旧行/测试替身缺列时安全回退）。
                "role": getattr(row, "role", None) or "child",
                "parent_id": getattr(row, "parent_id", None),
                "chunk_index": getattr(row, "chunk_index", None),
                "start_pos": getattr(row, "start_pos", None),
                "end_pos": getattr(row, "end_pos", None),
                # Phase 3A：权威 DocIR 章节路径与 PDF 归一化坐标框。
                "section_path": str(raw_section_path)[:500] if raw_section_path else None,
                "anchor_bboxes": normalize_anchor_bboxes(getattr(row, "anchor_bboxes", None)),
            }
    return state


async def enrich_sources_with_current_state(
    db: AsyncSession,
    sources: list[dict[str, Any]],
    *,
    surface: str = "read",
) -> list[dict[str, Any]]:
    """Normalize legacy markers and mark stale against current chunks.

    Sources without a chunk id cannot be checked; they remain explicitly
    ``legacy_unverified`` and are not fabricated as stale. A legacy marker in
    the normalized record is counted in the citation health metric so strict
    rollout can observe how much pre-batch-66 evidence is still in circulation.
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
            CITATION_LEGACY_SOURCES.labels(surface=surface, reason="missing_chunk_id").inc()
            enriched.append(source)
            continue
        provenance = source.get("textProvenance") or source.get("text_provenance")
        if provenance != "parser_original":
            CITATION_LEGACY_SOURCES.labels(surface=surface, reason="legacy_marker").inc()
        enriched.append(mark_stale(source, current_chunk=state.get(chunk_id)))
    return enriched


async def enrich_message_sources(
    db: AsyncSession,
    messages: list[dict[str, Any]],
    *,
    surface: str = "read",
) -> list[dict[str, Any]]:
    """Enrich every message's ``sources`` list in place (read-only response shaping)."""
    all_sources: list[dict[str, Any]] = []
    for message in messages:
        sources = message.get("sources")
        if isinstance(sources, list):
            all_sources.extend(source for source in sources if isinstance(source, dict))
    if not all_sources:
        return messages
    enriched = await enrich_sources_with_current_state(db, all_sources, surface=surface)
    iterator = iter(enriched)
    for message in messages:
        sources = message.get("sources")
        if isinstance(sources, list):
            message["sources"] = [next(iterator) for source in sources if isinstance(source, dict)]
    return messages

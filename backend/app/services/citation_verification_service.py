"""Independent citation verification against the stored parser original.

Generation used to prove a quote by locating it in the very retrieval text that
produced it (a tautology): a drifted/poisoned Elasticsearch snapshot could pass
because it was compared with itself. This service re-reads the authoritative
``document_chunks`` row (parser original + hash + document version + content
fingerprint) and only then lets a citation be marked ``verified``.

Fail-closed contract:

- stored chunk/original unavailable -> strict drops the result, compat demotes
  it to ``legacy_unverified`` (never evidence);
- snapshot hash/version/fingerprint drift -> strict drops, compat demotes;
- a precomputed quote (cache/agent payload) must locate in the stored text.

Counters ``citation_legacy_sources_total`` and
``citation_verification_total`` expose rollout health (see
``docs/reliability/citation-rollout.md``).
"""

from __future__ import annotations

import logging
from typing import Any

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.prometheus import CITATION_LEGACY_SOURCES, CITATION_VERIFICATION_TOTAL
from app.rag.chunk_config import PARENT_CONTEXT_DEFAULT_MAX_CHARS
from app.rag.citation_integrity import (
    chunk_text_sha256,
    locate_quote,
    quote_sha256,
)
from app.rag.source_provenance import (
    LEGACY_UNVERIFIED,
    PARSER_ORIGINAL,
    STRICT,
    normalize_mode,
    provenance_of,
)
from app.services.citation_state_service import load_current_chunk_state

logger = logging.getLogger(__name__)


def _chunk_id_of(source: dict[str, Any]) -> str | None:
    value = source.get("chunk_id") or source.get("chunkId")
    return str(value) if value else None


def _document_id_of(source: dict[str, Any]) -> str | None:
    value = source.get("document_id") or source.get("documentId")
    return str(value) if value else None


def _strip_parent_fields(source: dict[str, Any]) -> dict[str, Any]:
    """Drop snapshot-provided parent/context fields (never trusted from ES)."""
    return {key: value for key, value in source.items() if key not in _PARENT_KEYS}


def _demote_to_legacy(source: dict[str, Any]) -> dict[str, Any]:
    """Keep the row for explicit compat mode, but strip its evidence claim."""
    demoted = _strip_parent_fields(source)
    demoted["text_provenance"] = LEGACY_UNVERIFIED
    demoted["textProvenance"] = LEGACY_UNVERIFIED
    demoted["original_text"] = None
    demoted["verified"] = False
    demoted["stale"] = False
    demoted["live_source_stale"] = False
    demoted["liveSourceStale"] = False
    demoted["citation_verification"] = "source_unavailable"
    return demoted


def _verify_one(
    source: dict[str, Any],
    state: dict[str, Any] | None,
) -> tuple[str, str | None]:
    """Return (outcome, reason) for one parser-original retrieval result."""
    if state is None:
        return "source_unavailable", "source_unavailable"
    stored_text = state.get("original_text")
    if not isinstance(stored_text, str) or not stored_text.strip():
        return "source_unavailable", "source_unavailable"

    stored_hash = state.get("chunk_sha256") or chunk_text_sha256(stored_text)
    if state.get("chunk_sha256") and state["chunk_sha256"] != chunk_text_sha256(stored_text):
        # The DB row itself is inconsistent; never treat it as evidence.
        return "snapshot_drift", "stored_hash_mismatch"

    # 引用自带的 chunk hash 必须与存储原文一致；不一致说明检索快照/引用被
    # 改写。严禁用存储 hash 静默「修复」后继续标记 verified。
    cited_chunk_hash = source.get("chunk_sha256") or source.get("chunkSha256")
    if cited_chunk_hash and cited_chunk_hash != stored_hash:
        return "snapshot_drift", "chunk_sha256_mismatch"

    snapshot_text = source.get("original_text")
    if isinstance(snapshot_text, str) and snapshot_text.strip():
        if chunk_text_sha256(snapshot_text) != stored_hash:
            return "snapshot_drift", "snapshot_hash_changed"

    result_document_id = _document_id_of(source)
    stored_document_id = state.get("document_id")
    if result_document_id and stored_document_id and result_document_id != stored_document_id:
        return "snapshot_drift", "document_id_changed"

    cited_version = source.get("document_version") or source.get("documentVersion")
    stored_version = state.get("document_version")
    if cited_version is not None and stored_version is not None:
        if int(cited_version) != int(stored_version):
            return "snapshot_drift", "document_version_changed"

    cited_fingerprint = source.get("document_process_fingerprint") or source.get(
        "documentProcessFingerprint"
    )
    stored_fingerprint = state.get("document_process_fingerprint")
    if cited_fingerprint and stored_fingerprint and cited_fingerprint != stored_fingerprint:
        return "snapshot_drift", "document_process_fingerprint_changed"

    # Precomputed quotes (cache/agent envelope) must independently locate in the
    # stored original; a quote that only matches its own snapshot is not proof.
    precomputed_quote = source.get("quote")
    if isinstance(precomputed_quote, str) and precomputed_quote.strip():
        if not locate_quote(precomputed_quote, stored_text):
            return "snapshot_drift", "quote_drift"
        cited_quote_hash = source.get("quote_sha256") or source.get("quoteSha256")
        if cited_quote_hash and cited_quote_hash != quote_sha256(precomputed_quote):
            return "snapshot_drift", "quote_hash_mismatch"

    return "verified", None


_PARENT_KEYS = (
    "parent_chunk_id",
    "parent_start_pos",
    "parent_end_pos",
    "parentChunkId",
    "parentStartPos",
    "parentEndPos",
    "context_text",
    "context_source",
    "parent_original_text",
    "parent_truncated",
    "anchor_bboxes",
    "anchorBboxes",
    "section_path",
    "sectionPath",
)


async def _load_parent_chunks(
    session: AsyncSession,
    pending: set[tuple[str, str]],
    *,
    organization_id: int | None,
    viewer_user_id: int | None,
) -> dict[tuple[str, str], dict[str, Any]]:
    """Load authoritative parent rows for verified child hits (fail-closed).

    Every predicate mirrors :func:`load_current_chunk_state`: same tenant,
    INDEXED + enabled document, and the viewer ACL when provided. The row must
    also be role=parent and belong to the *same document* as the child hit, so
    a forged/altered ``parent_id`` can never expand across documents or
    leak a private/disabled document's text.
    """
    parent_ids = sorted({parent_id for parent_id, _doc_id in pending})
    if not parent_ids:
        return {}
    from app.models.document import (
        Document,
        DocumentAcl,
        DocumentChunk,
        DocumentStatus,
        DocumentVisibility,
    )

    conditions = [
        DocumentChunk.id.in_(parent_ids),
        DocumentChunk.role == "parent",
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
        await session.execute(
            select(
                DocumentChunk.id,
                DocumentChunk.document_id,
                DocumentChunk.chunk_text,
                DocumentChunk.original_text,
                DocumentChunk.start_pos,
                DocumentChunk.end_pos,
                DocumentChunk.chunk_index,
            )
            .join(Document, Document.id == DocumentChunk.document_id)
            .where(*conditions)
        )
    ).all()
    found: dict[tuple[str, str], dict[str, Any]] = {}
    for row in rows:
        key = (str(row.id), str(row.document_id))
        if key not in pending:
            continue
        found[key] = {
            "chunk_text": row.chunk_text,
            "original_text": row.original_text,
            "start_pos": row.start_pos,
            "end_pos": row.end_pos,
            "chunk_index": row.chunk_index,
        }
    return found


async def verify_retrieval_results(
    results: list[dict[str, Any]] | None,
    *,
    query: str,
    mode: str | None,
    organization_id: int | None,
    db: AsyncSession | None = None,
    viewer_user_id: int | None = None,
    surface: str = "retrieval",
) -> list[dict[str, Any]]:
    """Re-read stored sources and drop/demote citations that cannot be proven.

    ``organization_id`` is the mandatory tenant scope for the authoritative
    re-read (批次八十 H03). Chunk ids are globally unique strings but the
    lookup must still be tenant-bound: an ES snapshot forged with another
    tenant's chunk id must resolve to nothing and be dropped/demoted instead
    of being verified against foreign text.

    ``viewer_user_id`` applies document status/enabled + ACL checks on the
    authoritative row (批次八十复审): INDEXED only, enabled only, and private
    documents only for their uploader or explicit ``document_acl`` grantee.

    ``query`` is accepted for call-site symmetry with ``build_citation`` (the
    stored gate never trusts retrieval-derived text, so it is not used to
    select the quote); keeping it explicit prevents a future caller from
    assuming verification is query-relative.
    """
    _ = query
    if not results:
        return []
    normalized_mode = normalize_mode(mode)
    strict = normalized_mode == STRICT

    chunk_ids = [
        chunk_id
        for chunk_id in (
            _chunk_id_of(result) for result in results or [] if isinstance(result, dict)
        )
        if chunk_id
    ]

    close_db = False
    session = db
    try:
        if session is None:
            from app.core.database import AsyncSessionLocal

            session = AsyncSessionLocal()
            close_db = True
        try:
            state = await load_current_chunk_state(
                session,
                chunk_ids,
                organization_id=organization_id,
                viewer_user_id=viewer_user_id,
            )
        except Exception:
            # Cannot re-read the authoritative source: never treat retrieval text as
            # verified evidence. Compat keeps an explicitly unverified row.
            logger.exception("citation verification store unavailable (surface=%s)", surface)
            CITATION_VERIFICATION_TOTAL.labels(surface=surface, result="store_unavailable").inc()
            if strict:
                return []
            return [_demote_to_legacy(result) for result in results if isinstance(result, dict)]

        verified_results: list[dict[str, Any]] = []
        # (verified_result_dict, parent_id, child_document_id) — filled only from
        # the authoritative DB child row (never from the ES snapshot).
        pending_parents: list[tuple[dict[str, Any], str, str]] = []
        for result in results:
            if not isinstance(result, dict):
                continue
            provenance = provenance_of(result)
            if provenance != PARSER_ORIGINAL:
                # Compat 保留 legacy 行，但它同样是「仍在流通的 legacy 引用」：
                # 严格迁移口径必须计数，否则兼容窗口会被伪装成 0 legacy。
                CITATION_LEGACY_SOURCES.labels(surface=surface, reason="legacy_marker").inc()
                if strict:
                    continue
                verified_results.append(_strip_parent_fields(result))
                continue

            chunk_id = _chunk_id_of(result)
            document_id = _document_id_of(result)
            document_version = result.get("document_version") or result.get("documentVersion")
            chunk_sha = result.get("chunk_sha256") or result.get("chunkSha256")
            fingerprint = result.get("document_process_fingerprint") or result.get(
                "documentProcessFingerprint"
            )
            if (
                not chunk_id
                or not document_id
                or document_version is None
                or not isinstance(chunk_sha, str)
                or not chunk_sha
                or not isinstance(fingerprint, str)
                or not fingerprint
            ):
                # 批次八十复审：核验必须有完整身份（chunk_id + document_id +
                # document_version + chunk_sha256 + process fingerprint）。缺任一
                # 字段时不得用存储行「补全」后再宣称 verified。
                state_for_result = None
                outcome, reason = "source_unavailable", "missing_identity"
            else:
                state_for_result = state.get(chunk_id)
                outcome, reason = _verify_one(result, state_for_result)
            CITATION_VERIFICATION_TOTAL.labels(surface=surface, result=outcome).inc()
            if outcome != "verified":
                CITATION_LEGACY_SOURCES.labels(
                    surface=surface, reason=reason or "source_unavailable"
                ).inc()
                if strict:
                    continue
                verified_results.append(_demote_to_legacy(result))
                continue

            assert state_for_result is not None
            stored_text = state_for_result["original_text"]
            stored_hash = state_for_result.get("chunk_sha256") or chunk_text_sha256(stored_text)
            stored_version = state_for_result.get("document_version")
            verified_result = dict(result)
            # Replace retrieval-derived evidence with the authoritative stored
            # original; every downstream citation is built from this text.
            verified_result["original_text"] = stored_text
            verified_result["text_provenance"] = PARSER_ORIGINAL
            if not _document_id_of(verified_result):
                verified_result["document_id"] = state_for_result.get("document_id")
            verified_result["chunk_sha256"] = stored_hash
            verified_result["document_version"] = stored_version
            verified_result["document_process_fingerprint"] = state_for_result.get(
                "document_process_fingerprint"
            )
            verified_result["document_content_sha256"] = state_for_result.get(
                "document_content_sha256"
            )
            # Child identity/range comes from the authoritative DB row as well.
            verified_result["role"] = state_for_result.get("role") or "child"
            verified_result["chunk_index"] = state_for_result.get("chunk_index")
            if state_for_result.get("start_pos") is not None:
                verified_result["start_pos"] = state_for_result.get("start_pos")
            if state_for_result.get("end_pos") is not None:
                verified_result["end_pos"] = state_for_result.get("end_pos")
            # Never trust parent/context/bbox fields from the retrieval snapshot.
            for key in _PARENT_KEYS:
                verified_result.pop(key, None)
            from app.services.document_preview import normalize_anchor_bboxes

            auth_section_path = state_for_result.get("section_path")
            if auth_section_path:
                verified_result["section_path"] = str(auth_section_path)[:500]
            auth_bboxes = normalize_anchor_bboxes(state_for_result.get("anchor_bboxes"))
            if auth_bboxes:
                verified_result["anchor_bboxes"] = auth_bboxes
            verified_result["citation_verification"] = "verified"
            verified_results.append(verified_result)

            parent_id = state_for_result.get("parent_id")
            if parent_id and verified_result.get("role") != "parent":
                pending_parents.append(
                    (
                        verified_result,
                        str(parent_id),
                        str(state_for_result.get("document_id") or ""),
                    )
                )

        if pending_parents:
            pairs = {(parent_id, doc_id) for _item, parent_id, doc_id in pending_parents}
            try:
                parents = await _load_parent_chunks(
                    session,
                    pairs,
                    organization_id=organization_id,
                    viewer_user_id=viewer_user_id,
                )
            except Exception:
                # Parent expansion is fail-closed: missing DB/query failure simply
                # leaves child-only context/citations (never leaks/expands blindly).
                logger.warning(
                    "parent chunk expansion unavailable (surface=%s)", surface, exc_info=True
                )
                parents = {}
            max_chars = max(
                1,
                int(
                    getattr(
                        settings,
                        "RAG_PARENT_CONTEXT_MAX_CHARS",
                        PARENT_CONTEXT_DEFAULT_MAX_CHARS,
                    )
                    or PARENT_CONTEXT_DEFAULT_MAX_CHARS
                ),
            )
            for item, parent_id, child_doc_id in pending_parents:
                parent = parents.get((parent_id, child_doc_id))
                if parent is None:
                    continue
                full_text = parent.get("original_text") or parent.get("chunk_text") or ""
                if not isinstance(full_text, str) or not full_text.strip():
                    continue
                bounded = full_text[:max_chars]
                item["parent_chunk_id"] = parent_id
                item["parent_start_pos"] = parent.get("start_pos")
                item["parent_end_pos"] = parent.get("end_pos")
                item["parent_chunk_index"] = parent.get("chunk_index")
                item["parent_original_text"] = bounded
                item["parent_truncated"] = len(full_text) > len(bounded)
                # Prompt context uses the bounded parent text; citation quote/range
                # stays on the verified child original_text.
                item["context_text"] = bounded
                item["context_source"] = "parent_chunk"
        return verified_results
    finally:
        if close_db and session is not None:
            await session.close()


__all__ = ["verify_retrieval_results"]

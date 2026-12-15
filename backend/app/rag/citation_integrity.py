"""Citation integrity primitives shared by chat, search, share and export.

Batch 66 (P0-1 / P11) closes the gap between "a source card exists" and "the
quoted text is provably part of the chunk this retrieval used":

- Every citation carries a stable locator (document id/version, chunk id,
  page/clause, character range), the quote actually used, and fingerprints
  (``quote_sha256`` / ``chunk_sha256``).
- Chunk identity is deterministic:
  ``sha256(document_id + document_version + chunk_index + normalized_text)``.
  Rebuilding unchanged content yields the same ids; changed content yields a
  new document version and therefore new ids.
- A citation is only ``verified`` when it comes from parser-original text and
  the quote can be located in that text. ``legacy_unverified`` citations are
  never evidence in strict mode.
- Read paths can compare a stored citation with the *current* chunk state to
  mark ``stale`` (chunk missing, hash/version changed, quote drifted). Stale
  citations are never silently re-pointed to new text.

The module deliberately has no DB/ES/HTTP imports so it can be reused by the
worker, retrieval, API and tests without import cycles.
"""

from __future__ import annotations

import hashlib
import unicodedata
from typing import Any, Iterable

from app.rag.source_provenance import (
    LEGACY_UNVERIFIED,
    PARSER_ORIGINAL,
    STRICT,
    normalize_mode,
    original_text_of,
)

# Display quote upper bound. Mirrors RAG_SNIPPET_MAX_CHARS default; kept as a
# local constant so the pure module does not depend on Settings.
CITATION_QUOTE_MAX_CHARS = 260

# Version of the citation-processing contract that participates in
# ``document_process_fingerprint``. Bump only when a change to parsing/chunking
# or citation identity semantics means citations produced under the previous
# contract must no longer be accepted as current evidence. Keeping it stable
# lets old and new citations be compared without a DB migration.
CITATION_PROCESS_VERSION = "docmind.citation_process.v1"

# Canonical (snake_case) citation fields. Chat surfaces adapt these to the
# existing camelCase source-card contract; search/public KB/export use them
# directly.
CITATION_FIELDS: tuple[str, ...] = (
    "document_id",
    "document_version",
    "chunk_id",
    "page",
    "clause_no",
    "start_pos",
    "end_pos",
    # 批次八十四：parent_child 命中子块时提供的父块身份/范围（quote/位置仍
    # 指向子块；strict 核验仍针对子块 DB 原文）。
    "parent_chunk_id",
    "parent_start_pos",
    "parent_end_pos",
    "quote",
    "quote_sha256",
    "chunk_sha256",
    "document_process_fingerprint",
    "stale",
    "live_source_stale",
    "verified",
    "text_provenance",
)


def normalize_citation_text(text: str | None) -> str:
    """NFKC + whitespace collapse used for hashing and quote location.

    Whitespace normalization makes a quote survive line-ending / spacing churn
    without changing its semantic characters. ``NFKC`` folds full-width forms
    that OCR/PDF extraction commonly mixes in.
    """
    if not isinstance(text, str) or not text:
        return ""
    normalized = unicodedata.normalize("NFKC", text)
    return " ".join(normalized.split())


def _sha256_hex(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def quote_sha256(text: str | None) -> str:
    """SHA-256 of the normalized quote."""
    return _sha256_hex(normalize_citation_text(text))


def chunk_text_sha256(text: str | None) -> str:
    """SHA-256 of the normalized chunk/evidence text."""
    return _sha256_hex(normalize_citation_text(text))


def deterministic_chunk_id(
    document_id: str,
    document_version: int | None,
    chunk_index: int | str | None,
    text: str | None,
) -> str:
    """Stable chunk id for one content version.

    The deterministic payload is exactly the contract documented in the
    batch-66 taskbook. 32 hex chars fit the existing ``String(36)`` PK column.
    """
    version = int(document_version or 1)
    try:
        index = int(chunk_index if chunk_index is not None else 0)
    except (TypeError, ValueError):
        index = 0
    payload = "\x1f".join(
        [str(document_id or ""), str(version), str(index), normalize_citation_text(text)]
    )
    return _sha256_hex(payload)[:32]


def document_content_sha256(chunk_texts: Iterable[str]) -> str:
    """Fingerprint of the ordered evidence texts that define a document version."""
    hasher = hashlib.sha256()
    for index, text in enumerate(chunk_texts):
        hasher.update(f"{index}:{chunk_text_sha256(text)}".encode())
        hasher.update(b"\x1e")
    return hasher.hexdigest()


def document_process_fingerprint(
    document_version: int | None,
    content_sha256: str | None,
    *,
    process_version: str = CITATION_PROCESS_VERSION,
) -> str | None:
    """Stable content/process version hash carried by every citation.

    Unlike ``document_version`` (a monotonic integer) this binds the citation
    to the *content* fingerprint that produced it and to the citation
    processing contract. A changed content fingerprint, a changed document
    version, or a bumped process contract all produce a different hash, so a
    read path can detect stale citations even when an old chunk row is still
    present. Legacy documents without a content fingerprint yield ``None``
    rather than a fabricated value.
    """
    if not isinstance(content_sha256, str) or not content_sha256:
        return None
    try:
        version = int(document_version or 1)
    except (TypeError, ValueError):
        version = 1
    payload = "\x1f".join([str(process_version), str(version), content_sha256])
    return _sha256_hex(payload)


def next_document_version(
    current_version: int | None,
    current_content_sha256: str | None,
    new_content_sha256: str,
) -> int:
    """Version only advances when normalized content actually changes.

    Legacy documents without a stored fingerprint stay at their current
    sequence (migration default = 1): the first versioned index is the
    document's current state, not a fabricated new version.
    """
    version = int(current_version or 1)
    if current_content_sha256 and current_content_sha256 != new_content_sha256:
        return version + 1
    return version


def extract_quote(
    text: str | None,
    query: str = "",
    *,
    max_chars: int = CITATION_QUOTE_MAX_CHARS,
) -> str:
    """Return a contiguous, normalized quote that is provably inside ``text``.

    The quote is a real substring of the normalized evidence text (never a
    synthesized/ellipsized snippet), so ``locate_quote`` can validate it.
    """
    normalized = normalize_citation_text(text)
    if not normalized:
        return ""
    limit = max(1, int(max_chars))
    if len(normalized) <= limit:
        return normalized
    needle = normalize_citation_text(query).lower()
    if needle:
        index = normalized.lower().find(needle)
        if index >= 0:
            start = max(0, index - limit // 3)
            return normalized[start : start + limit]
    return normalized[:limit]


def locate_quote(quote: str | None, chunk_text: str | None) -> bool:
    """True only when the normalized quote is a contiguous part of the text."""
    normalized_quote = normalize_citation_text(quote)
    if not normalized_quote:
        return False
    return normalized_quote in normalize_citation_text(chunk_text)


def _first_present(source: dict[str, Any], *keys: str) -> Any:
    for key in keys:
        if key in source and source.get(key) is not None:
            return source.get(key)
    return None


def _page_of(source: dict[str, Any]) -> Any:
    return _first_present(source, "page", "page_number", "pageNumber")


def _clause_of(source: dict[str, Any]) -> list[Any]:
    clause = _first_present(source, "clause_no", "clauseNo")
    if isinstance(clause, list):
        return clause
    if clause is None:
        return []
    return [clause]


def _start_end(source: dict[str, Any]) -> tuple[Any, Any]:
    return (
        _first_present(source, "start_pos", "startPos"),
        _first_present(source, "end_pos", "endPos"),
    )


def _citation_payload(
    source: dict[str, Any],
    *,
    quote: str,
    quote_hash: str | None,
    chunk_hash: str | None,
    document_version: Any,
    document_process_fingerprint: str | None,
    provenance: str,
    verified: bool,
    stale: bool,
    live_source_stale: bool = False,
) -> dict[str, Any]:
    start, end = _start_end(source)
    # 批次八十四：parent_child 身份/范围只对 parser_original 证据输出；
    # legacy/compat 快照里的 parent 字段不可信，一律置 None。
    original_provenance = provenance == PARSER_ORIGINAL
    return {
        "document_id": _first_present(source, "document_id", "documentId"),
        "document_version": document_version,
        "chunk_id": _first_present(source, "chunk_id", "chunkId"),
        "page": _page_of(source),
        "clause_no": _clause_of(source),
        "start_pos": start,
        "end_pos": end,
        "parent_chunk_id": (
            _first_present(source, "parent_chunk_id", "parentChunkId")
            if original_provenance
            else None
        ),
        "parent_start_pos": (
            _first_present(source, "parent_start_pos", "parentStartPos")
            if original_provenance
            else None
        ),
        "parent_end_pos": (
            _first_present(source, "parent_end_pos", "parentEndPos")
            if original_provenance
            else None
        ),
        "quote": quote,
        "quote_sha256": quote_hash,
        "chunk_sha256": chunk_hash,
        "document_process_fingerprint": document_process_fingerprint,
        "stale": bool(stale),
        "live_source_stale": bool(live_source_stale),
        "verified": bool(verified),
        "text_provenance": provenance,
    }


def build_citation(
    source: dict[str, Any],
    *,
    query: str = "",
    rank: int | None = None,
    mode: str | None = None,
) -> dict[str, Any] | None:
    """Build a canonical citation from a retrieval result.

    - parser-original evidence: extract a locatable quote, derive/verify the
      hashes and emit a ``verified`` citation;
    - legacy text: only in explicitly selected ``compat`` mode, emitted as
      ``legacy_unverified`` (never evidence);
    - strict mode refuses legacy sources (returns ``None``).
    """
    normalized_mode = normalize_mode(mode)
    original = original_text_of(source)
    if original is not None:
        quote = extract_quote(original, query)
        if not locate_quote(quote, original):
            return None
        # Migration 079 gives every existing document version 1. Legacy ES rows
        # therefore belong to their document's current version.
        document_version = source.get("document_version")
        if document_version is None:
            document_version = 1
        process_fingerprint = _first_present(
            source, "document_process_fingerprint", "documentProcessFingerprint"
        )
        if not process_fingerprint:
            process_fingerprint = document_process_fingerprint(
                document_version,
                _first_present(source, "document_content_sha256", "documentContentSha256"),
            )
        # stale/实时源已变化的输入绝不能产出 verified 引用（纵深防御；读路径
        # 也会在 mark_stale 中再次撤销 verified）。
        stale = bool(
            source.get("stale") or source.get("live_source_stale") or source.get("liveSourceStale")
        )
        return _citation_payload(
            source,
            quote=quote,
            quote_hash=quote_sha256(quote),
            chunk_hash=source.get("chunk_sha256") or chunk_text_sha256(original),
            document_version=document_version,
            document_process_fingerprint=process_fingerprint,
            provenance=PARSER_ORIGINAL,
            verified=not stale,
            stale=stale,
        )

    if normalized_mode == STRICT:
        return None

    fallback = (
        source.get("snippet")
        or source.get("content")
        or source.get("text")
        or source.get("retrieval_text")
        or ""
    )
    quote = extract_quote(fallback, query)
    return _citation_payload(
        source,
        quote=quote,
        quote_hash=quote_sha256(quote) if quote else None,
        chunk_hash=source.get("chunk_sha256"),
        document_version=source.get("document_version") or 1,
        document_process_fingerprint=None,
        provenance=LEGACY_UNVERIFIED,
        verified=False,
        stale=False,
    )


def verify_quote_against_stored_source(
    citation: dict[str, Any],
    stored_text: str | None,
    *,
    stored_chunk_sha256: str | None = None,
    stored_document_version: int | None = None,
    stored_document_process_fingerprint: str | None = None,
) -> dict[str, Any]:
    """Independently verify a citation against the *stored* source text.

    ``build_citation`` extracts a quote from retrieval evidence and can only
    prove the quote locates in that same evidence (a tautology if the evidence
    itself drifted). This function is the independent gate: the caller passes
    the parser original re-read from the document chunk store, and every
    locator/hash in the citation must agree with that stored source.

    Fail closed: missing stored text, missing quote, or a hash/version/
    fingerprint mismatch marks the citation unverified (reason list). The
    function never substitutes the citation's own fields for the stored text.
    """
    citation = normalize_stored_citation(citation)
    reasons: list[str] = []
    text = stored_text if isinstance(stored_text, str) else ""
    if not text.strip():
        reasons.append("source_unavailable")
    provenance = _read(citation, "text_provenance", "textProvenance")
    if provenance != PARSER_ORIGINAL:
        reasons.append("legacy_unverified")
    if not _read(citation, "chunk_id", "chunkId"):
        reasons.append("missing_chunk_id")
    quote = str(citation.get("quote") or "")
    if not quote.strip():
        reasons.append("quote_missing")

    computed_store_hash = chunk_text_sha256(text) if text.strip() else None
    if computed_store_hash and stored_chunk_sha256:
        if stored_chunk_sha256 != computed_store_hash:
            # DB column and DB original text disagree: source is corrupt.
            reasons.append("stored_hash_mismatch")
    cited_chunk_hash = _read(citation, "chunk_sha256", "chunkSha256")
    if computed_store_hash and cited_chunk_hash and cited_chunk_hash != computed_store_hash:
        reasons.append("chunk_hash_mismatch")

    if text.strip() and quote.strip():
        if not locate_quote(quote, text):
            reasons.append("quote_drift")
        quoted_hash = _read(citation, "quote_sha256", "quoteSha256")
        if quoted_hash and quoted_hash != quote_sha256(quote):
            reasons.append("quote_hash_mismatch")

    cited_version = _read(citation, "document_version", "documentVersion")
    if (
        cited_version is not None
        and stored_document_version is not None
        and int(cited_version) != int(stored_document_version)
    ):
        reasons.append("document_version_changed")

    cited_fingerprint = _read(
        citation, "document_process_fingerprint", "documentProcessFingerprint"
    )
    if (
        cited_fingerprint
        and stored_document_process_fingerprint
        and cited_fingerprint != stored_document_process_fingerprint
    ):
        reasons.append("document_process_fingerprint_changed")

    return {
        "verified": not reasons,
        "reasons": reasons,
        "stored_chunk_sha256": computed_store_hash,
    }


def citation_view_snake(citation: dict[str, Any]) -> dict[str, Any]:
    """Canonical DTO projection for /knowledge/search, public KB and export."""
    view = {field: citation.get(field) for field in CITATION_FIELDS}
    view["clause_no"] = list(citation.get("clause_no") or [])
    view["quote"] = citation.get("quote") or ""
    view["document_process_fingerprint"] = citation.get("document_process_fingerprint")
    view["stale"] = bool(citation.get("stale"))
    view["live_source_stale"] = bool(citation.get("live_source_stale"))
    view["verified"] = bool(citation.get("verified"))
    view["text_provenance"] = citation.get("text_provenance") or LEGACY_UNVERIFIED
    return view


def citation_view_camel(citation: dict[str, Any]) -> dict[str, Any]:
    """Chat/share/SSE adaptation (existing source cards are camelCase)."""
    return {
        "documentId": citation.get("document_id"),
        "documentVersion": citation.get("document_version"),
        "chunkId": citation.get("chunk_id"),
        "pageNumber": citation.get("page"),
        "clauseNo": list(citation.get("clause_no") or []),
        "startPos": citation.get("start_pos"),
        "endPos": citation.get("end_pos"),
        "parentChunkId": citation.get("parent_chunk_id"),
        "parentStartPos": citation.get("parent_start_pos"),
        "parentEndPos": citation.get("parent_end_pos"),
        "quote": citation.get("quote") or "",
        "quoteSha256": citation.get("quote_sha256"),
        "chunkSha256": citation.get("chunk_sha256"),
        "documentProcessFingerprint": citation.get("document_process_fingerprint"),
        "stale": bool(citation.get("stale")),
        "liveSourceStale": bool(citation.get("live_source_stale")),
        "verified": bool(citation.get("verified")),
        "textProvenance": citation.get("text_provenance") or LEGACY_UNVERIFIED,
    }


def _read(source: dict[str, Any], snake: str, camel: str) -> Any:
    if snake in source:
        return source.get(snake)
    return source.get(camel)


def normalize_stored_citation(source: dict[str, Any]) -> dict[str, Any]:
    """Backfill the unified DTO for citations persisted before batch 66.

    Such records have no hashes/versions; they are explicitly marked
    ``legacy_unverified`` instead of being presented as verified evidence.
    """
    citation = dict(source)
    quote = _read(citation, "quote", "quote")
    quote_hash = _read(citation, "quote_sha256", "quoteSha256")
    chunk_hash = _read(citation, "chunk_sha256", "chunkSha256")
    document_version = _read(citation, "document_version", "documentVersion")
    legacy = not (quote_hash and chunk_hash and document_version is not None)
    if legacy:
        if "textProvenance" in citation or "text_provenance" not in citation:
            citation["textProvenance"] = LEGACY_UNVERIFIED
        else:
            citation["text_provenance"] = LEGACY_UNVERIFIED
        citation["verified"] = False
    citation.setdefault("stale", False)
    if "quote" not in citation:
        citation["quote"] = quote or ""
    if "quoteSha256" not in citation and quote_hash:
        citation["quoteSha256"] = quote_hash
    if "chunkSha256" not in citation and chunk_hash:
        citation["chunkSha256"] = chunk_hash
    if "documentVersion" not in citation:
        citation["documentVersion"] = document_version
    if "documentProcessFingerprint" not in citation and (
        "document_process_fingerprint" in citation
    ):
        citation["documentProcessFingerprint"] = citation.get("document_process_fingerprint")
    if "liveSourceStale" not in citation and "live_source_stale" in citation:
        citation["liveSourceStale"] = bool(citation.get("live_source_stale"))
    citation.setdefault("documentProcessFingerprint", None)
    citation.setdefault("liveSourceStale", False)
    citation.setdefault("live_source_stale", bool(citation.get("liveSourceStale")))
    for snake, camel in (
        ("parent_chunk_id", "parentChunkId"),
        ("parent_start_pos", "parentStartPos"),
        ("parent_end_pos", "parentEndPos"),
    ):
        value = _read(citation, snake, camel)
        citation.setdefault(snake, value)
        citation.setdefault(camel, value)
    # 批次 79：stale 引用绝不能再冒充 verified=true——历史记录可能带着旧的
    # verified 标记，读路径必须收敛为「已变化，不可作为当前证据」。
    if (
        citation.get("stale")
        or citation.get("liveSourceStale")
        or citation.get("live_source_stale")
    ):
        citation["verified"] = False
    return citation


def citation_hashes(source: dict[str, Any]) -> tuple[str | None, int | None]:
    """Return (chunk_sha256, document_version) from a snake/camel source."""
    chunk_hash = _read(source, "chunk_sha256", "chunkSha256")
    version = _read(source, "document_version", "documentVersion")
    return chunk_hash, version


def mark_stale(
    citation: dict[str, Any],
    *,
    current_chunk: dict[str, Any] | None,
    current_document_version: int | None = None,
) -> dict[str, Any]:
    """Compare a stored/fresh citation with current chunk state.

    ``current_chunk`` keys: ``chunk_sha256``, ``document_version`` and
    ``text`` (optional, for quote drift detection). Missing chunk => stale.
    A citation without identity fields cannot be proven current; it is marked
    legacy but not fabricated as stale (no drift evidence).
    """
    updated = dict(citation)
    reasons: list[str] = []
    if current_chunk is None:
        reasons.append("chunk_missing")
    else:
        cited_chunk_hash, cited_version = citation_hashes(updated)
        live_chunk_hash = current_chunk.get("chunk_sha256")
        live_version = current_chunk.get("document_version", current_document_version)
        if cited_chunk_hash and live_chunk_hash and cited_chunk_hash != live_chunk_hash:
            reasons.append("chunk_hash_changed")
        if (
            cited_version is not None
            and live_version is not None
            and int(cited_version) != int(live_version)
        ):
            reasons.append("document_version_changed")
        cited_fingerprint = _read(
            updated, "document_process_fingerprint", "documentProcessFingerprint"
        )
        live_fingerprint = current_chunk.get("document_process_fingerprint")
        if cited_fingerprint and live_fingerprint and cited_fingerprint != live_fingerprint:
            reasons.append("document_process_fingerprint_changed")
        live_text = current_chunk.get("text")
        quote = updated.get("quote")
        if live_text and quote and not locate_quote(str(quote), str(live_text)):
            reasons.append("quote_drift")
    if reasons:
        updated["stale"] = True
        # 批次 79：stale 同时意味着「实时源已变化」，且必须撤销 verified——
        # 旧实现只置 stale，引用卡仍显示「已验证」，会把漂移文本当当前证据。
        updated["live_source_stale"] = True
        if "liveSourceStale" in updated:
            updated["liveSourceStale"] = True
        updated["stale_reasons"] = reasons
        updated["verified"] = False
    else:
        updated.setdefault("live_source_stale", False)
        if "liveSourceStale" in updated:
            updated["liveSourceStale"] = False
    return updated


def verified_citation(source: dict[str, Any], *, query: str = "", mode: str | None = None) -> bool:
    """True only for citations that may be served as evidence."""
    citation = build_citation(source, query=query, mode=mode)
    return bool(citation and citation.get("verified"))


def has_verified_citation(sources: list[dict[str, Any]]) -> bool:
    """True when at least one source card carries a verifiable citation."""
    return any(bool(source.get("verified")) for source in sources if isinstance(source, dict))


__all__ = [
    "CITATION_FIELDS",
    "CITATION_PROCESS_VERSION",
    "CITATION_QUOTE_MAX_CHARS",
    "build_citation",
    "chunk_text_sha256",
    "citation_hashes",
    "citation_view_camel",
    "citation_view_snake",
    "deterministic_chunk_id",
    "document_content_sha256",
    "document_process_fingerprint",
    "extract_quote",
    "has_verified_citation",
    "locate_quote",
    "mark_stale",
    "next_document_version",
    "normalize_citation_text",
    "normalize_stored_citation",
    "quote_sha256",
    "verified_citation",
    "verify_quote_against_stored_source",
]

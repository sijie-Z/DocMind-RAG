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
    "quote",
    "quote_sha256",
    "chunk_sha256",
    "stale",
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
    provenance: str,
    verified: bool,
    stale: bool,
) -> dict[str, Any]:
    start, end = _start_end(source)
    return {
        "document_id": _first_present(source, "document_id", "documentId"),
        "document_version": document_version,
        "chunk_id": _first_present(source, "chunk_id", "chunkId"),
        "page": _page_of(source),
        "clause_no": _clause_of(source),
        "start_pos": start,
        "end_pos": end,
        "quote": quote,
        "quote_sha256": quote_hash,
        "chunk_sha256": chunk_hash,
        "stale": bool(stale),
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
        document_version = source.get("document_version")
        if document_version is None:
            # Migration 079 gives every existing document version 1. Legacy ES
            # rows therefore belong to their document's current version.
            document_version = 1
        return _citation_payload(
            source,
            quote=quote,
            quote_hash=quote_sha256(quote),
            chunk_hash=source.get("chunk_sha256") or chunk_text_sha256(original),
            document_version=document_version,
            provenance=PARSER_ORIGINAL,
            verified=True,
            stale=False,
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
        provenance=LEGACY_UNVERIFIED,
        verified=False,
        stale=False,
    )


def citation_view_snake(citation: dict[str, Any]) -> dict[str, Any]:
    """Canonical DTO projection for /knowledge/search, public KB and export."""
    view = {field: citation.get(field) for field in CITATION_FIELDS}
    view["clause_no"] = list(citation.get("clause_no") or [])
    view["quote"] = citation.get("quote") or ""
    view["stale"] = bool(citation.get("stale"))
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
        "quote": citation.get("quote") or "",
        "quoteSha256": citation.get("quote_sha256"),
        "chunkSha256": citation.get("chunk_sha256"),
        "stale": bool(citation.get("stale")),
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
        live_text = current_chunk.get("text")
        quote = updated.get("quote")
        if live_text and quote and not locate_quote(str(quote), str(live_text)):
            reasons.append("quote_drift")
    if reasons:
        updated["stale"] = True
        updated["stale_reasons"] = reasons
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
    "CITATION_QUOTE_MAX_CHARS",
    "build_citation",
    "chunk_text_sha256",
    "citation_hashes",
    "citation_view_camel",
    "citation_view_snake",
    "deterministic_chunk_id",
    "document_content_sha256",
    "extract_quote",
    "has_verified_citation",
    "locate_quote",
    "mark_stale",
    "next_document_version",
    "normalize_citation_text",
    "normalize_stored_citation",
    "quote_sha256",
    "verified_citation",
]

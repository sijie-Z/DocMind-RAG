"""Pure claim-level grounding verifier for RAG answers (Phase 3A, ADR-009 D5).

No database, Elasticsearch, Redis, or HTTP imports. Splits an assistant answer
into factual claim sentences, extracts numeric/date/currency anchors and lexical
terms (CJK bigrams + English tokens), and verifies each claim against verified
``parser_original`` sources.
"""

from __future__ import annotations

import re
from typing import Any

from app.rag.source_provenance import PARSER_ORIGINAL

MAX_CLAIMS = 40
MAX_CLAIM_TEXT_CHARS = 240
MAX_ANSWER_CHARS = 24_000
SUPPORTED_OVERLAP_THRESHOLD = 0.45
PARTIAL_OVERLAP_THRESHOLD = 0.25

_CODE_FENCE_RE = re.compile(r"```.*?```|~~~.*?~~~", re.DOTALL)
_HEADING_RE = re.compile(r"^\s*#{1,6}\s+")
_TABLE_SEP_RE = re.compile(r"^\s*\|?[\s:|-]+\|?\s*$")
_HR_RE = re.compile(r"^\s*[-*_]{3,}\s*$")
_LIST_PREFIX_RE = re.compile(r"^\s*(?:[-*+•]|\d+[.)、])\s+")
_SENTENCE_CHUNK_RE = re.compile(r".*?(?:(?:[。！？；!?]+|\.(?=\s|$|\[|\"|\)))(?:\s*\[\d+\])*|$)")
_CITATION_RE = re.compile(r"\[(\d+)\]")
_CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff]+")
_EN_TOKEN_RE = re.compile(r"[a-z0-9]{2,}")

# Ordered from more-specific to less-specific so percentages/dates/amounts are
# captured before bare numbers.
_DATE_RE = re.compile(r"\d{4}[-/年]\d{1,2}[-/月]\d{1,2}日?")
_PERCENT_RE = re.compile(r"\d+(?:\.\d+)?\s*[%％]")
_CURRENCY_RE = re.compile(
    r"(?:[$€¥￥£]\s*\d[\d,]*(?:\.\d+)?|\d[\d,]*(?:\.\d+)?\s*(?:万元|亿元|万|亿)?(?:元|美元|欧元|日元|人民币|USD|EUR|CNY|RMB|JPY))",
    re.IGNORECASE,
)
_NUMBER_RE = re.compile(r"(?<![A-Za-z0-9_.])\d[\d,]*(?:\.\d+)?(?![A-Za-z0-9_%％])")

_BOILERPLATE_SUBSTRINGS = (
    "希望这能帮到您",
    "希望能帮到您",
    "希望能帮到你",
    "如有其他问题",
    "如有疑问",
    "请随时告诉我",
    "以上内容仅供参考",
    "仅供参考",
    "hope this helps",
    "let me know if you have",
    "feel free to ask",
)

_TRIVIAL_EXACT = {
    "好的",
    "好",
    "明白",
    "明白了",
    "收到",
    "谢谢",
    "不客气",
    "没问题",
    "当然",
    "ok",
    "okay",
    "sure",
    "thanks",
    "thank you",
    "got it",
}

_EN_STOPWORDS = frozenset(
    {
        "the",
        "and",
        "for",
        "are",
        "but",
        "not",
        "you",
        "all",
        "can",
        "had",
        "her",
        "was",
        "one",
        "our",
        "out",
        "has",
        "have",
        "will",
        "shall",
        "must",
        "may",
        "should",
        "would",
        "could",
        "with",
        "this",
        "that",
        "from",
        "they",
        "been",
        "into",
        "such",
        "than",
        "then",
        "its",
        "per",
        "via",
        "also",
        "more",
        "most",
        "some",
        "any",
    }
)

_CJK_STOP_SINGLE = frozenset({"的", "了", "和", "与", "或", "是", "在", "为", "对", "及", "等"})


def _strip_citations(text: str) -> str:
    return _CITATION_RE.sub("", text)


def _is_trivial_claim(text: str) -> bool:
    plain = _strip_citations(text).strip(" \t\r\n。！？；.!?,，：:、-—*")
    if not plain:
        return True
    low = plain.lower()
    if low in _TRIVIAL_EXACT:
        return True
    if any(sub in low for sub in _BOILERPLATE_SUBSTRINGS):
        return True
    # Require at least 6 non-whitespace characters after stripping citations/punctuation.
    compact = re.sub(r"\s+", "", plain)
    return len(compact) < 6


def _split_claims_with_flag(answer: str) -> tuple[list[str], bool]:
    raw_answer = answer or ""
    truncated = len(raw_answer) > MAX_ANSWER_CHARS
    bounded = raw_answer[:MAX_ANSWER_CHARS]
    if not bounded.strip():
        return [], False
    without_code = _CODE_FENCE_RE.sub("\n", bounded)
    claims: list[str] = []

    for raw_line in without_code.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if _HEADING_RE.match(line) or _HR_RE.match(line) or _TABLE_SEP_RE.match(line):
            continue
        line = _LIST_PREFIX_RE.sub("", line).strip()
        if not line:
            continue
        for match in _SENTENCE_CHUNK_RE.finditer(line):
            part = match.group(0)
            if not part:
                continue
            candidate = part.strip(" \t\r\n")
            if not candidate or _is_trivial_claim(candidate):
                continue
            if len(claims) >= MAX_CLAIMS:
                truncated = True
                return claims, truncated
            claims.append(candidate)
    return claims, truncated


def split_claims(answer: str) -> list[str]:
    """Split an answer into bounded factual claim sentences."""
    claims, _ = _split_claims_with_flag(answer)
    return [c[:MAX_CLAIM_TEXT_CHARS] for c in claims]


def _normalize_number_str(raw: str) -> str:
    cleaned = raw.replace(",", "").strip()
    if "." in cleaned:
        cleaned = cleaned.rstrip("0").rstrip(".")
    return cleaned or "0"


def _anchor_key(anchor: str) -> str:
    s = re.sub(r"\s+", "", anchor).replace(",", "").replace("％", "%").lower()
    if s.endswith("%"):
        return f"pct:{_normalize_number_str(s[:-1])}"
    if re.fullmatch(r"\d{4}[-/年]\d{1,2}[-/月]\d{1,2}日?", s):
        nums = re.findall(r"\d+", s)
        return f"date:{int(nums[0]):04d}-{int(nums[1]):02d}-{int(nums[2]):02d}"
    return re.sub(r"\d+(?:\.\d+)?", lambda m: _normalize_number_str(m.group(0)), s)


def extract_factual_anchors(text: str) -> set[str]:
    """Extract normalized numeric, percentage, date, and currency anchors."""
    cleaned = _strip_citations(text or "")
    anchors: set[str] = set()
    occupied: list[tuple[int, int]] = []

    def _overlaps(start: int, end: int) -> bool:
        return any(not (end <= s or start >= e) for s, e in occupied)

    for match in _DATE_RE.finditer(cleaned):
        span = match.span()
        if not _overlaps(*span):
            occupied.append(span)
            anchors.add(re.sub(r"\s+", "", match.group(0)))

    for match in _PERCENT_RE.finditer(cleaned):
        span = match.span()
        if not _overlaps(*span):
            occupied.append(span)
            anchors.add(re.sub(r"\s+", "", match.group(0)).replace("％", "%"))

    for match in _CURRENCY_RE.finditer(cleaned):
        span = match.span()
        if not _overlaps(*span):
            occupied.append(span)
            anchors.add(re.sub(r"\s+", "", match.group(0)).replace(",", ""))

    for match in _NUMBER_RE.finditer(cleaned):
        span = match.span()
        if not _overlaps(*span):
            occupied.append(span)
            anchors.add(_normalize_number_str(match.group(0)))

    return anchors


def extract_content_terms(text: str) -> set[str]:
    """Extract CJK bigrams and normalized English content tokens."""
    cleaned = _strip_citations(text or "").lower()
    terms: set[str] = set()

    for token in _EN_TOKEN_RE.findall(cleaned):
        if token not in _EN_STOPWORDS:
            terms.add(token)

    for run in _CJK_RUN_RE.findall(cleaned):
        if len(run) == 1:
            if run not in _CJK_STOP_SINGLE:
                terms.add(run)
            continue
        for i in range(len(run) - 1):
            bg = run[i : i + 2]
            if bg[0] in _CJK_STOP_SINGLE and bg[1] in _CJK_STOP_SINGLE:
                continue
            terms.add(bg)

    return terms


def _is_verified_source(src: dict[str, Any]) -> bool:
    provenance = src.get("textProvenance") or src.get("text_provenance")
    return (
        bool(src.get("verified")) and not bool(src.get("stale")) and provenance == PARSER_ORIGINAL
    )


def _source_text(
    rank: int, src: dict[str, Any], source_texts_by_rank: dict[int, str] | None
) -> str:
    if source_texts_by_rank:
        override = source_texts_by_rank.get(rank)
        if isinstance(override, str) and override.strip():
            return override
    quote = src.get("quote")
    if isinstance(quote, str) and quote.strip():
        return quote
    content = src.get("content")
    if isinstance(content, str):
        return content
    return ""


def _score_against_text(
    claim_terms: set[str],
    claim_anchors: set[str],
    evidence_text: str,
) -> tuple[float, list[str]]:
    evidence_terms = extract_content_terms(evidence_text)
    if not claim_terms:
        overlap = 1.0
    else:
        overlap = round(len(claim_terms & evidence_terms) / len(claim_terms), 4)
    evidence_anchor_keys = {_anchor_key(a) for a in extract_factual_anchors(evidence_text)}
    unmatched = sorted(a for a in claim_anchors if _anchor_key(a) not in evidence_anchor_keys)
    return overlap, unmatched


def verify_answer_claims(
    answer: str,
    sources: list[dict[str, Any]],
    *,
    mode: str = "strict",
    source_texts_by_rank: dict[int, str] | None = None,
) -> dict[str, Any]:
    """Verify each factual claim in ``answer`` against retrieved verified sources."""
    norm_mode = "compat" if str(mode or "").strip().lower() == "compat" else "strict"
    by_rank: dict[int, dict[str, Any]] = {}
    for src in sources or []:
        if not isinstance(src, dict):
            continue
        try:
            rank = int(src.get("rank") or 0)
        except (TypeError, ValueError):
            continue
        if rank >= 1:
            by_rank[rank] = src

    raw_claims, truncated = _split_claims_with_flag(answer)
    if not raw_claims:
        return {
            "status": "no_claims",
            "mode": norm_mode,
            "total_claims": 0,
            "supported_count": 0,
            "partial_count": 0,
            "unsupported_count": 0,
            "truncated": False,
            "claims": [],
        }

    verified_all_ranks = [r for r in sorted(by_rank) if _is_verified_source(by_rank[r])]
    items: list[dict[str, Any]] = []
    supported_count = 0
    partial_count = 0
    unsupported_count = 0

    for idx, raw_text in enumerate(raw_claims, 1):
        display_text = raw_text[:MAX_CLAIM_TEXT_CHARS]
        cited_ranks = sorted({int(m) for m in _CITATION_RE.findall(raw_text)})
        claim_anchors = extract_factual_anchors(raw_text)
        claim_terms = extract_content_terms(raw_text)

        status = "unsupported"
        reason = "missing_citation"
        matched_ranks: list[int] = []
        overlap = 0.0
        unmatched_anchors = sorted(claim_anchors)

        if cited_ranks:
            existing_ranks = [r for r in cited_ranks if r in by_rank]
            if not existing_ranks:
                reason = "invalid_citation"
            else:
                verified_ranks = [r for r in existing_ranks if _is_verified_source(by_rank[r])]
                if not verified_ranks:
                    reason = "unverified_source"
                else:
                    combined_text = "\n".join(
                        _source_text(r, by_rank[r], source_texts_by_rank) for r in verified_ranks
                    )
                    overlap, unmatched_anchors = _score_against_text(
                        claim_terms, claim_anchors, combined_text
                    )
                    matched_ranks = [
                        r
                        for r in verified_ranks
                        if (
                            not claim_terms
                            or bool(
                                claim_terms
                                & extract_content_terms(
                                    _source_text(r, by_rank[r], source_texts_by_rank)
                                )
                            )
                        )
                    ]
                    if unmatched_anchors:
                        status = "unsupported"
                        reason = "numeric_mismatch"
                    elif overlap >= SUPPORTED_OVERLAP_THRESHOLD:
                        status = "supported"
                        reason = "grounded"
                    elif overlap >= PARTIAL_OVERLAP_THRESHOLD:
                        status = "partially_supported"
                        reason = "partial_overlap"
                    else:
                        status = "unsupported"
                        reason = "low_overlap"
        elif norm_mode == "compat" and verified_all_ranks:
            best_rank: int | None = None
            best_overlap = -1.0
            best_unmatched: list[str] = sorted(claim_anchors)
            for r in verified_all_ranks:
                cand_overlap, cand_unmatched = _score_against_text(
                    claim_terms,
                    claim_anchors,
                    _source_text(r, by_rank[r], source_texts_by_rank),
                )
                cand_rank_key = (0 if not cand_unmatched else -1, cand_overlap)
                best_key = (0 if not best_unmatched else -1, best_overlap)
                if best_rank is None or cand_rank_key > best_key:
                    best_rank = r
                    best_overlap = cand_overlap
                    best_unmatched = cand_unmatched
            overlap = max(0.0, best_overlap)
            unmatched_anchors = best_unmatched
            if (
                best_rank is not None
                and not best_unmatched
                and best_overlap >= SUPPORTED_OVERLAP_THRESHOLD
            ):
                status = "partially_supported"
                reason = "uncited_but_matched"
                matched_ranks = [best_rank]
            elif (
                best_rank is not None
                and best_unmatched
                and best_overlap >= PARTIAL_OVERLAP_THRESHOLD
            ):
                status = "unsupported"
                reason = "numeric_mismatch"
            else:
                status = "unsupported"
                reason = "missing_citation"

        if status == "supported":
            supported_count += 1
        elif status == "partially_supported":
            partial_count += 1
        else:
            unsupported_count += 1

        items.append(
            {
                "index": idx,
                "text": display_text,
                "status": status,
                "reason": reason,
                "cited_ranks": cited_ranks,
                "matched_ranks": matched_ranks,
                "overlap": overlap,
                "unmatched_anchors": unmatched_anchors,
            }
        )

    if unsupported_count == 0 and partial_count == 0:
        summary_status = "verified"
    elif supported_count > 0 or partial_count > 0:
        summary_status = "partial"
    else:
        summary_status = "unverified"

    return {
        "status": summary_status,
        "mode": norm_mode,
        "total_claims": len(items),
        "supported_count": supported_count,
        "partial_count": partial_count,
        "unsupported_count": unsupported_count,
        "truncated": truncated,
        "claims": items,
    }

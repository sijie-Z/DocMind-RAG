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
MAX_EVIDENCE_TEXT_CHARS = 8_000
SUPPORTED_OVERLAP_THRESHOLD = 0.45
PARTIAL_OVERLAP_THRESHOLD = 0.25

# Strip both closed and unclosed fenced code blocks.
_CODE_FENCE_RE = re.compile(r"```.*?(?:```|$)|~~~.*?(?:~~~|$)", re.DOTALL)
_HEADING_RE = re.compile(r"^\s*#{1,6}\s+")
# Linear-time markdown table separator check (no overlapping \s quantifiers).
_TABLE_SEP_RE = re.compile(r"^\|?(?::?-{1,}:?(?:\|:?-{1,}:?)*)\|?$")
_HR_RE = re.compile(r"^[-*_]{3,}$")
_LIST_PREFIX_RE = re.compile(r"^\s*(?:[-*+•]|\d+[.)、])\s+")
_SENTENCE_CHUNK_RE = re.compile(r".*?(?:(?:[。！？；!?]+|\.(?=\s|$|\[|\"|\)))(?:\s*\[\d+\])*|$)")
_CITATION_RE = re.compile(r"\[(\d+)\]")
_CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff]+")
_EN_TOKEN_RE = re.compile(r"[a-z0-9]{2,}")

# Ordered from more-specific to less-specific so dates/percentages/amounts are
# captured before bare numbers. Numeric starts are anchored to avoid O(n^2)
# backtracking on long digit strings without a matching suffix.
_DATE_RE = re.compile(r"\d{4}[-/年]\d{1,2}[-/月]\d{1,2}日?")
_NUM_CORE = r"(?:\d[\d,]*(?:\.\d+)?|\.\d+)"
_SIGN = r"(?:(?<![\d%％])[-−])?"
_PERCENT_RE = re.compile(rf"(?<![A-Za-z0-9_.,]){_SIGN}{_NUM_CORE}\s*[%％]")
_CURRENCY_PREFIX_RE = re.compile(
    rf"(?<![A-Za-z0-9_.,])(?:(?<![\d%％])[-−](?:[$€¥￥£]|USD|EUR|CNY|RMB|JPY)\s*|(?:[$€¥￥£]|USD|EUR|CNY|RMB|JPY)\s*[-−]?){_NUM_CORE}(?:\s*(?:万元|亿元|万|亿))?",
    re.IGNORECASE,
)
_CURRENCY_SUFFIX_RE = re.compile(
    rf"(?<![A-Za-z0-9_.,]){_SIGN}{_NUM_CORE}\s*(?:(?:万元|亿元|万|亿)(?:人民币|美元|欧元|日元|元|USD|EUR|CNY|RMB|JPY)?|(?:元人民币|元|美元|欧元|日元|人民币|USD|EUR|CNY|RMB|JPY))",
    re.IGNORECASE,
)
_NUMBER_RE = re.compile(rf"(?<![A-Za-z0-9_.,]){_SIGN}{_NUM_CORE}(?![A-Za-z0-9_%％])")

_CURRENCY_ALIASES: tuple[tuple[str, str], ...] = (
    ("元人民币", "cny"),
    ("人民币", "cny"),
    ("rmb", "cny"),
    ("cny", "cny"),
    ("美元", "usd"),
    ("usd", "usd"),
    ("欧元", "eur"),
    ("eur", "eur"),
    ("日元", "jpy"),
    ("jpy", "jpy"),
    ("元", "cny"),
    ("$", "usd"),
    ("€", "eur"),
    ("¥", "jpy"),
    ("￥", "jpy"),
    ("£", "gbp"),
)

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
        compact_line = line.replace(" ", "")
        if _HEADING_RE.match(line) or _HR_RE.match(line) or _TABLE_SEP_RE.match(compact_line):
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
    cleaned = raw.replace(",", "").replace("−", "-").strip()
    sign = ""
    if cleaned.startswith("-"):
        sign = "-"
        cleaned = cleaned[1:]
    if "." in cleaned:
        int_part, frac_part = cleaned.split(".", 1)
        int_part = int_part.lstrip("0") or "0"
        frac_part = frac_part.rstrip("0")
        body = f"{int_part}.{frac_part}" if frac_part else int_part
    else:
        body = cleaned.lstrip("0") or "0"
    if body == "0":
        return "0"
    return f"{sign}{body}"


def _canonical_currency(s: str) -> str | None:
    sign = ""
    work = s
    if work.startswith("-"):
        sign = "-"
        work = work[1:]
    num_match = re.search(_NUM_CORE, work)
    if not num_match:
        return None
    before = work[: num_match.start()]
    if not sign and before.endswith("-"):
        sign = "-"
        before = before[:-1]
    norm_num = _normalize_number_str(sign + num_match.group(0))
    after = work[num_match.end() :]
    scale = ""
    for sc in ("万", "亿"):
        if sc in after:
            scale = sc
            after = after.replace(sc, "", 1)
            break
    unit_text = (before + after).strip()
    cur_code = ""
    for alias, code in _CURRENCY_ALIASES:
        if unit_text == alias:
            cur_code = code
            break
    if not cur_code:
        if scale and not unit_text:
            return f"{norm_num}{scale}"
        return None
    return f"{cur_code}:{norm_num}{scale}"


def _anchor_key(anchor: str) -> str:
    s = re.sub(r"\s+", "", anchor).replace(",", "").replace("％", "%").replace("−", "-").lower()
    if s.endswith("%"):
        return f"pct:{_normalize_number_str(s[:-1])}"
    if re.fullmatch(r"\d{4}[-/年]\d{1,2}[-/月]\d{1,2}日?", s):
        nums = re.findall(r"\d+", s)
        return f"date:{int(nums[0]):04d}-{int(nums[1]):02d}-{int(nums[2]):02d}"
    cur_key = _canonical_currency(s)
    if cur_key is not None:
        return cur_key
    return re.sub(rf"-?{_NUM_CORE}", lambda m: _normalize_number_str(m.group(0)), s)


def extract_factual_anchors(text: str) -> set[str]:
    """Extract normalized numeric, percentage, date, and currency anchors."""
    cleaned = _strip_citations(text or "")
    anchors: set[str] = set()
    occupied = bytearray(len(cleaned))

    def _record(
        match: re.Match[str], *, normalize_pct: bool = False, bare_num: bool = False
    ) -> None:
        start, end = match.span()
        if occupied.find(1, start, end) != -1:
            return
        occupied[start:end] = b"\x01" * (end - start)
        token = match.group(0).replace("−", "-")
        if bare_num:
            anchors.add(_normalize_number_str(token))
        else:
            compact = re.sub(r"\s+", "", token).replace(",", "")
            if normalize_pct:
                compact = compact.replace("％", "%")
            anchors.add(compact)

    for match in _DATE_RE.finditer(cleaned):
        _record(match)
    for match in _PERCENT_RE.finditer(cleaned):
        _record(match, normalize_pct=True)
    for match in _CURRENCY_PREFIX_RE.finditer(cleaned):
        _record(match)
    for match in _CURRENCY_SUFFIX_RE.finditer(cleaned):
        _record(match)
    for match in _NUMBER_RE.finditer(cleaned):
        _record(match, bare_num=True)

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
            return override[:MAX_EVIDENCE_TEXT_CHARS]
    quote = src.get("quote")
    if isinstance(quote, str) and quote.strip():
        return quote[:MAX_EVIDENCE_TEXT_CHARS]
    content = src.get("content")
    if isinstance(content, str):
        return content[:MAX_EVIDENCE_TEXT_CHARS]
    return ""


def _score_against_precomputed(
    claim_terms: set[str],
    claim_anchors: set[str],
    evidence_terms: set[str],
    evidence_anchor_keys: set[str],
) -> tuple[float, list[str]]:
    if not claim_terms and not claim_anchors:
        overlap = 0.0
    elif not claim_terms:
        overlap = 1.0
    else:
        overlap = round(len(claim_terms & evidence_terms) / len(claim_terms), 4)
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

    # Precompute bounded evidence terms and canonical anchors lazily per verified rank
    # so strict mode skips uncited sources.
    verified_all_ranks = [r for r in sorted(by_rank) if _is_verified_source(by_rank[r])]
    verified_rank_set = set(verified_all_ranks)
    precomputed: dict[int, tuple[set[str], set[str]]] = {}

    def _get_precomputed(rank: int) -> tuple[set[str], set[str]]:
        cached = precomputed.get(rank)
        if cached is not None:
            return cached
        ev_text = _source_text(rank, by_rank[rank], source_texts_by_rank)
        ev_terms = extract_content_terms(ev_text)
        ev_anchor_keys = {_anchor_key(a) for a in extract_factual_anchors(ev_text)}
        pair = (ev_terms, ev_anchor_keys)
        precomputed[rank] = pair
        return pair

    items: list[dict[str, Any]] = []
    supported_count = 0
    partial_count = 0
    unsupported_count = 0

    for idx, raw_text in enumerate(raw_claims, 1):
        # Verify strictly the same bounded text shown to the user.
        display_text = raw_text[:MAX_CLAIM_TEXT_CHARS]
        cited_ranks = sorted({int(m) for m in _CITATION_RE.findall(display_text)})
        claim_anchors = extract_factual_anchors(display_text)
        claim_terms = extract_content_terms(display_text)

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
                verified_ranks = [r for r in existing_ranks if r in verified_rank_set]
                if not verified_ranks:
                    reason = "unverified_source"
                else:
                    combined_terms: set[str] = set()
                    combined_anchor_keys: set[str] = set()
                    for r in verified_ranks:
                        rt, ra = _get_precomputed(r)
                        combined_terms.update(rt)
                        combined_anchor_keys.update(ra)
                    overlap, unmatched_anchors = _score_against_precomputed(
                        claim_terms, claim_anchors, combined_terms, combined_anchor_keys
                    )
                    matched_ranks = [
                        r
                        for r in verified_ranks
                        if (
                            (claim_terms and bool(claim_terms & _get_precomputed(r)[0]))
                            or (
                                not claim_terms
                                and claim_anchors
                                and any(
                                    _anchor_key(a) in _get_precomputed(r)[1] for a in claim_anchors
                                )
                            )
                        )
                    ]
                    if unmatched_anchors:
                        status = "unsupported"
                        reason = "numeric_mismatch"
                    elif not claim_terms and not claim_anchors:
                        status = "unsupported"
                        reason = "low_overlap"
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
                ev_terms, ev_anchor_keys = _get_precomputed(r)
                cand_overlap, cand_unmatched = _score_against_precomputed(
                    claim_terms, claim_anchors, ev_terms, ev_anchor_keys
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
                and (claim_terms or claim_anchors)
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

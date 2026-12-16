"""Deterministic chunk strategies for per-KB chunk configuration (batch 84).

All strategies return ``list[dict]`` in the same shape the document parser
already expects: ``{"text": str, "metadata": {...}}`` where metadata carries
``start_pos`` / ``end_pos`` (exact character offsets in the input text),
``section_title`` (if detectable), ``type`` and — for ``parent_child`` —
``role`` (``parent`` / ``child``) plus ``parent_chunk_index`` on children.

Properties shared by every strategy:

- deterministic: same input + same config => identical chunks/spans/order;
- lossless spans: every chunk maps to a contiguous slice of the source text
  (no synthesized prefixes, so strict citation replay keeps working);
- bounded: no chunk text exceeds ``chunk_size`` (children for ``parent_child``;
  parents are bounded by ``parent_chunk_size``; for ``lexical_hash`` the
  configured ``chunk_size`` is enforced as a hard cap too — the legacy default
  ``1200`` keeps byte-identical output wherever it was already within the cap).

The default strategy ``lexical_hash`` is delegated to the existing
:class:`SemanticChunker` (with the configured ``chunk_size`` mapped to a hard
``chunk_max_chars`` cap), so legacy documents/KBs keep byte-identical chunking
behaviour.
"""

from __future__ import annotations

import re
from typing import Any

from app.rag.chunk_config import ChunkConfig
from app.services.semantic_chunker import (
    PARAGRAPH_SEPARATORS,
    SENTENCE_SEPARATORS,
    SemanticChunker,
    assign_section_titles,
    detect_section_title,
    find_clause_boundaries,
)


def _clean_span(text: str, start: int, end: int) -> tuple[str, int, int] | None:
    """Strip outer whitespace from a source slice while tracking offsets."""
    raw = text[start:end]
    if not raw.strip():
        return None
    lead = len(raw) - len(raw.lstrip())
    trail = len(raw) - len(raw.rstrip())
    piece = raw[lead : len(raw) - trail] if trail else raw[lead:]
    if not piece:
        return None
    new_start = start + lead
    return piece, new_start, new_start + len(piece)


def split_fixed_spans(
    text: str,
    chunk_size: int,
    chunk_overlap: int,
    *,
    base_offset: int = 0,
) -> list[tuple[str, int, int]]:
    """Split ``text`` into slices of at most ``chunk_size`` chars.

    Consecutive chunks overlap by exactly ``chunk_overlap`` characters: the
    next chunk starts at ``cut - chunk_overlap`` so its first ``chunk_overlap``
    characters equal the previous chunk's last ``chunk_overlap`` characters.
    Cut points prefer paragraph > sentence > whitespace boundaries near the end
    of the window (via ``_find_split_point``) but always make progress and
    never exceed ``chunk_size``.
    """
    if not text:
        return []
    size = max(1, int(chunk_size))
    overlap = max(0, min(int(chunk_overlap), size - 1))
    n = len(text)
    if n <= size:
        return [(text, base_offset, base_offset + n)]

    pieces: list[tuple[str, int, int]] = []
    pos = 0
    prev_end: int | None = None
    while pos < n:
        # 跳过纯空白窗口后，下一块可能落在上一已输出块内部但重叠不足
        # chunk_overlap（部分重叠）。吸附到上一块末尾（无缝但不部分重叠），
        # 保证相邻输出块要么精确重叠 overlap 字符、要么不重叠且不回退。
        if prev_end is not None and overlap > 0 and pos < prev_end and pos != prev_end - overlap:
            pos = prev_end
            if pos >= n:
                break
        hard_end = min(n, pos + size)
        if hard_end >= n:
            end = n
        else:
            window = text[pos:hard_end]
            cut = _find_split_point(window, size)
            min_cut = max(overlap + 1, size // 2)
            if cut <= overlap or cut < min_cut or cut > size:
                cut = size
            end = pos + cut
        piece = text[pos:end]
        if piece.strip():
            pieces.append((piece, base_offset + pos, base_offset + end))
            prev_end = end
        if end >= n:
            break
        next_pos = end - overlap
        if next_pos <= pos:
            next_pos = pos + 1
        pos = next_pos
    return pieces


def _find_split_point(text: str, max_length: int) -> int:
    """Local mirror of the semantic chunker's boundary preference (parser-level)."""
    window = text[:max_length]
    for sep in PARAGRAPH_SEPARATORS:
        pos = window.rfind(sep)
        if pos > max_length * 0.4:
            return pos + len(sep)
    for sep in SENTENCE_SEPARATORS:
        pos = window.rfind(sep)
        if pos > max_length * 0.5:
            return pos + len(sep)
    pos = window.rfind(" ")
    if pos > max_length * 0.7:
        return pos + 1
    return max_length


def _chunk_dict(
    text: str,
    *,
    start_pos: int,
    end_pos: int,
    chunk_type: str,
    section_title: str | None = None,
    role: str = "child",
    parent_chunk_index: int | None = None,
) -> dict[str, Any]:
    metadata: dict[str, Any] = {
        "type": chunk_type,
        "start_pos": start_pos,
        "end_pos": end_pos,
        "section_title": section_title,
        "role": role,
    }
    if parent_chunk_index is not None:
        metadata["parent_chunk_index"] = parent_chunk_index
    return {"text": text, "metadata": metadata}


def split_fixed(text: str, config: ChunkConfig) -> list[dict[str, Any]]:
    """Fixed-size chunking with overlap (``config.chunk_overlap < chunk_size``)."""
    if not text or not text.strip():
        return []
    spans = split_fixed_spans(text, config.chunk_size, config.chunk_overlap)
    return [
        _chunk_dict(
            piece,
            start_pos=start,
            end_pos=end,
            chunk_type="fixed_chunk",
            section_title=detect_section_title(piece.strip().split("\n")[0][:80]),
        )
        for piece, start, end in spans
    ]


def split_clause(text: str, config: ChunkConfig) -> list[dict[str, Any]]:
    """Clause-aware partition followed by size/overlap constrained splitting.

    Each clause partition (existing ``find_clause_boundaries`` markers) is kept
    as one chunk when it fits ``chunk_size``; oversized partitions are split
    with the fixed overlap algorithm. Adjacent chunks inside a split partition
    overlap by ``chunk_overlap``; no chunk exceeds ``chunk_size``.
    """
    if not text or not text.strip():
        return []
    boundaries = find_clause_boundaries(text)
    if not boundaries or boundaries[0] != 0:
        boundaries = [0, *boundaries]
    chunks: list[dict[str, Any]] = []
    for idx, start in enumerate(boundaries):
        end = boundaries[idx + 1] if idx + 1 < len(boundaries) else len(text)
        cleaned = _clean_span(text, start, end)
        if cleaned is None:
            continue
        piece, piece_start, piece_end = cleaned
        title = detect_section_title(piece.split("\n")[0][:80])
        if len(piece) <= config.chunk_size:
            chunks.append(
                _chunk_dict(
                    piece,
                    start_pos=piece_start,
                    end_pos=piece_end,
                    chunk_type="clause_chunk",
                    section_title=title,
                )
            )
            continue
        for sub, sub_start, sub_end in split_fixed_spans(
            piece,
            config.chunk_size,
            config.chunk_overlap,
            base_offset=piece_start,
        ):
            chunks.append(
                _chunk_dict(
                    sub,
                    start_pos=sub_start,
                    end_pos=sub_end,
                    chunk_type="clause_chunk",
                    section_title=title,
                )
            )
    return assign_section_titles(chunks)


# ── QA parsing ──────────────────────────────────────────────────────────

_QA_QUESTION_RE = re.compile(
    r"^[ \t]*(?:FAQ|Q(?:uestion)?|问(?:题)?)[ \t]*[0-9０-９]*[ \t]*[:：.．、][ \t]*",
    re.IGNORECASE,
)
_QA_ANSWER_RE = re.compile(
    r"^[ \t]*(?:A(?:nswer)?|答(?:案)?)[ \t]*[0-9０-９]*[ \t]*[:：.．、][ \t]*",
    re.IGNORECASE,
)
_QA_INLINE_BOUNDARY = r"(?:^|(?<=[ \t\r\n;；。，,？?！!]))"
_QA_INLINE_MARKER_RE = re.compile(
    rf"(?P<q>{_QA_INLINE_BOUNDARY}(?:FAQ|Q(?:uestion)?|问(?:题)?)\s*[0-9０-９]*\s*[:：.．、])"
    rf"|(?P<a>{_QA_INLINE_BOUNDARY}(?:A(?:nswer)?|答(?:案)?)\s*[0-9０-９]*\s*[:：.．、])",
    re.IGNORECASE | re.MULTILINE,
)

_FAQ_HEADER_RE = re.compile(
    r"^[ \t]*(?:FAQ|FAQs|常见问题|问答)[ \t]*[0-9０-９]*[ \t]*[:：]?[ \t]*$",
    re.IGNORECASE,
)


def _line_spans(text: str) -> list[tuple[str, int, int]]:
    spans: list[tuple[str, int, int]] = []
    offset = 0
    for raw in text.splitlines(keepends=True):
        content = raw.rstrip("\r\n")
        spans.append((content, offset, offset + len(content)))
        offset += len(raw)
    return spans


def _pair_chunk_dicts(
    text: str,
    start: int,
    end: int,
    config: ChunkConfig,
) -> list[dict[str, Any]]:
    cleaned = _clean_span(text, start, end)
    if cleaned is None:
        return []
    piece, piece_start, piece_end = cleaned
    if len(piece) <= config.chunk_size:
        return [
            _chunk_dict(
                piece,
                start_pos=piece_start,
                end_pos=piece_end,
                chunk_type="qa_pair",
                section_title="FAQ",
            )
        ]
    return [
        _chunk_dict(
            sub,
            start_pos=sub_start,
            end_pos=sub_end,
            chunk_type="qa_pair",
            section_title="FAQ",
        )
        for sub, sub_start, sub_end in split_fixed_spans(
            piece, config.chunk_size, config.chunk_overlap, base_offset=piece_start
        )
    ]


def _prefix_chunks(text: str, end: int, config: ChunkConfig) -> list[dict[str, Any]]:
    """Emit a bounded prefix chunk for non-marker preamble text (e.g. title)."""
    if end <= 0:
        return []
    raw = text[:end]
    meaningful = [
        line for line in raw.splitlines() if line.strip() and not _FAQ_HEADER_RE.match(line)
    ]
    if not meaningful:
        return []
    cleaned = _clean_span(text, 0, end)
    if cleaned is None:
        return []
    piece, p_start, p_end = cleaned
    return [
        _chunk_dict(
            sub,
            start_pos=s,
            end_pos=e,
            chunk_type="qa_prefix",
            section_title=detect_section_title(sub.split("\n")[0][:80]),
        )
        for sub, s, e in split_fixed_spans(
            piece, config.chunk_size, config.chunk_overlap, base_offset=p_start
        )
    ]


def _parse_marked_qa(text: str, config: ChunkConfig) -> list[dict[str, Any]] | None:
    """Parse ``Q:/A:`` and ``问：/答：`` blocks (line-based or compact inline).

    Markers are scanned anywhere a marker token is delimitable (start / line
    start / punctuation / whitespace), so compact single-line forms such as
    ``Q: 问题 A: 答案`` and ``Q1: … A1: … Q2: … A2: …`` split into one chunk per
    question. Returns ``None`` (→ clause fallback) when no Q+A pattern exists.

    批次八十七：单次正则扫描收集 Q/A 标记（旧实现扫描两遍），A 标记与换行
    位置预排序后用单调双指针判定每个 Q 跨度，整体 O(N)（旧实现
    ``any(... for am in a_markers)`` 为 O(Q×A)，1 MB QA 文本约 16 s）；输出
    与旧实现逐字一致。
    """
    q_markers: list[tuple[int, int]] = []
    a_positions: list[int] = []
    for match in _QA_INLINE_MARKER_RE.finditer(text):
        if match.lastgroup == "q":
            q_markers.append((match.start(), match.end()))
        else:
            a_positions.append(match.start())
    if not q_markers or not a_positions:
        return None

    newline_positions: list[int] = []
    nl = text.find("\n")
    while nl != -1:
        newline_positions.append(nl)
        nl = text.find("\n", nl + 1)

    spans: list[tuple[int, int]] = []
    a_count = len(a_positions)
    newline_count = len(newline_positions)
    a_cursor = 0
    nl_cursor = 0
    for idx, (start, q_end) in enumerate(q_markers):
        end = q_markers[idx + 1][0] if idx + 1 < len(q_markers) else len(text)
        while end > start and text[end - 1].isspace():
            end -= 1
        while a_cursor < a_count and a_positions[a_cursor] < start:
            a_cursor += 1
        has_answer_marker = a_cursor < a_count and a_positions[a_cursor] < end
        # 兼容旧行为：Q 之后若还有非空行（无 A: 标记的普通行）也视为已回答。
        while nl_cursor < newline_count and newline_positions[nl_cursor] < q_end:
            nl_cursor += 1
        q_line_end = newline_positions[nl_cursor] if nl_cursor < newline_count else -1
        if has_answer_marker or text[(q_line_end + 1 if q_line_end != -1 else end) : end].strip():
            spans.append((start, end))
    if not spans:
        return None

    chunks = _prefix_chunks(text, spans[0][0], config)
    for pair_start, pair_end in spans:
        chunks.extend(_pair_chunk_dicts(text, pair_start, pair_end, config))
    return chunks


def _parse_faq_block(text: str, config: ChunkConfig) -> list[dict[str, Any]] | None:
    """Parse ``FAQ`` / ``常见问题`` numbered question-answer blocks.

    A question line is a numbered/question line ending with ``?``/``？`` (or
    starting with ``问``); the following non-question lines until the next
    question form its answer. Returns ``None`` when there is no FAQ header or
    fewer than one complete question-answer pair.
    """
    lines = _line_spans(text)
    if not any(_FAQ_HEADER_RE.match(line) for line, _s, _e in lines):
        return None

    def is_question(line: str) -> bool:
        stripped = line.strip()
        if not stripped:
            return False
        if _QA_QUESTION_RE.match(line):
            return True
        return stripped.endswith(("?", "？"))

    pairs: list[tuple[int, int]] = []
    start: int | None = None
    end: int | None = None
    answered = False
    for line, line_start, line_end in lines:
        if _FAQ_HEADER_RE.match(line) and not _QA_QUESTION_RE.match(line):
            continue
        if is_question(line):
            if start is not None and answered and end is not None:
                pairs.append((start, end))
            start = line_start
            end = line_end
            answered = False
            continue
        if start is not None and line.strip():
            # Answer line (may itself start with 答：).
            answered = True
            end = line_end
    if start is not None and answered and end is not None:
        pairs.append((start, end))
    if not pairs:
        return None

    chunks = _prefix_chunks(text, pairs[0][0], config)
    for pair_start, pair_end in pairs:
        chunks.extend(_pair_chunk_dicts(text, pair_start, pair_end, config))
    return chunks


def split_qa(text: str, config: ChunkConfig) -> list[dict[str, Any]]:
    """QA-aware chunking; falls back to clause chunking when no pattern exists."""
    if not text or not text.strip():
        return []
    marked = _parse_marked_qa(text, config)
    if marked is not None:
        return marked
    faq = _parse_faq_block(text, config)
    if faq is not None:
        return faq
    return split_clause(text, config)


def split_parent_child(text: str, config: ChunkConfig) -> list[dict[str, Any]]:
    """Parent/child hierarchical chunking.

    Parents are non-overlapping windows of at most ``parent_chunk_size``; each
    parent is split into children of at most ``chunk_size`` (honouring
    ``chunk_overlap``). Output order is ``parent, children...`` and children
    carry ``parent_chunk_index`` pointing at the parent's position in the
    output list (which equals its persisted ``chunk_index``).
    """
    if not text or not text.strip():
        return []
    parent_size = config.parent_chunk_size
    parent_spans = split_fixed_spans(text, parent_size, 0, base_offset=0)
    chunks: list[dict[str, Any]] = []
    for parent_text, parent_start, parent_end in parent_spans:
        title = detect_section_title(parent_text.strip().split("\n")[0][:80])
        parent_index = len(chunks)
        chunks.append(
            _chunk_dict(
                parent_text,
                start_pos=parent_start,
                end_pos=parent_end,
                chunk_type="parent_child_parent",
                section_title=title,
                role="parent",
            )
        )
        children = split_fixed_spans(
            parent_text,
            config.chunk_size,
            config.chunk_overlap,
            base_offset=parent_start,
        )
        for child_text, child_start, child_end in children:
            chunks.append(
                _chunk_dict(
                    child_text,
                    start_pos=child_start,
                    end_pos=child_end,
                    chunk_type="parent_child_child",
                    section_title=title,
                    role="child",
                    parent_chunk_index=parent_index,
                )
            )
    return chunks


def add_overlap_to_semantic_chunks(
    text: str,
    chunks: list[dict[str, Any]],
    chunk_size: int,
    chunk_overlap: int,
    *,
    page_ranges: list[tuple[int, int, int]] | None = None,
) -> list[dict[str, Any]]:
    """Apply ``chunk_overlap`` to lexical_hash semantic chunks.

    The default ``overlap == 0`` path never calls this helper (legacy output is
    byte-identical). With ``overlap > 0`` the semantic chunk boundaries are
    used as preferred cut points for an overlapping sliding window: each next
    chunk starts at ``end - chunk_overlap`` so consecutive chunks share exactly
    ``chunk_overlap`` characters (and never exceed ``chunk_size``).
    """
    if chunk_overlap <= 0 or not chunks:
        return chunks
    size = max(1, int(chunk_size))
    overlap = max(0, min(int(chunk_overlap), size - 1))
    n = len(text)
    cuts: list[int] = []
    titles: list[tuple[int, int, str | None]] = []
    for ch in chunks:
        meta = ch.get("metadata") or {}
        s, e = meta.get("start_pos"), meta.get("end_pos")
        if isinstance(e, int) and 0 < e < n:
            cuts.append(e)
        if isinstance(s, int) and isinstance(e, int):
            titles.append((s, e, meta.get("section_title")))
    cuts = sorted(set(cuts))
    if not cuts:
        return chunks

    def _title_at(pos: int) -> str | None:
        for s, e, title in titles:
            if s <= pos < e:
                return title
        return None

    def _preferred_cut(pos: int, hard_end: int) -> int:
        min_cut = max(overlap + 1, size // 2)
        eligible = [c for c in cuts if pos + min_cut <= c <= hard_end]
        if eligible:
            return eligible[-1]
        return hard_end

    out: list[dict[str, Any]] = []
    pos = 0
    prev_end: int | None = None
    while pos < n:
        if prev_end is not None and pos < prev_end and pos != prev_end - overlap:
            pos = prev_end
            if pos >= n:
                break
        hard_end = min(n, pos + size)
        if hard_end >= n:
            end = n
        else:
            end = _preferred_cut(pos, hard_end)
            if end - pos > size or end - overlap <= pos:
                end = hard_end
        piece = text[pos:end]
        if piece.strip():
            out.append(
                {
                    "text": piece,
                    "metadata": {
                        "type": "contextual_semantic_split",
                        "start_pos": pos,
                        "end_pos": end,
                        "section_title": _title_at(pos),
                    },
                }
            )
            prev_end = end
        if end >= n:
            break
        next_pos = end - overlap
        if next_pos <= pos:
            next_pos = pos + 1
        pos = next_pos
    if not out:
        return chunks
    return SemanticChunker._assign_page_numbers(out, page_ranges)


def chunk_text_with_config(
    text: str,
    config: ChunkConfig,
    *,
    page_ranges: list[tuple[int, int, int]] | None = None,
) -> list[dict[str, Any]] | None:
    """Synchronously chunk for non-``lexical_hash`` strategies.

    Returns ``None`` for ``lexical_hash`` so the caller can run the existing
    async semantic chunker (preserving the default path unchanged).
    """
    if not text or not text.strip():
        return []
    if config.strategy == "lexical_hash":
        return None
    if config.strategy == "fixed":
        chunks = split_fixed(text, config)
    elif config.strategy == "clause":
        chunks = split_clause(text, config)
    elif config.strategy == "qa":
        chunks = split_qa(text, config)
    elif config.strategy == "parent_child":
        chunks = split_parent_child(text, config)
    else:  # pragma: no cover - validated upstream
        raise ValueError(f"未知 chunk_strategy: {config.strategy!r}")
    return SemanticChunker._assign_page_numbers(chunks, page_ranges)


__all__ = [
    "add_overlap_to_semantic_chunks",
    "chunk_text_with_config",
    "split_clause",
    "split_fixed",
    "split_fixed_spans",
    "split_parent_child",
    "split_qa",
]

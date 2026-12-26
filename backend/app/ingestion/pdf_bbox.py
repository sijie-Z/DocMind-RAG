"""PDF line bounding-box extraction and chunk-to-bbox matching (never fabricates coordinates)."""

from __future__ import annotations

import math
import re
from typing import Any

from app.ingestion.doc_ir import BBox

_WS_RE = re.compile(r"\s+")
_LINE_TOP_TOLERANCE_PT = 3.0
_MAX_MERGE_VERTICAL_GAP = 0.05


def _norm_text(value: str) -> str:
    return _WS_RE.sub("", value or "").lower()


def extract_pdf_page_line_bboxes(
    page: Any,
    *,
    page_number: int,
    width: float,
    height: float,
    max_words: int = 4000,
    max_lines: int = 400,
) -> list[dict[str, Any]]:
    """Extract upright word runs grouped into normalized line bboxes for a PDF page."""
    try:
        w = float(width)
        h = float(height)
    except (TypeError, ValueError):
        return []
    if (
        not math.isfinite(w)
        or not math.isfinite(h)
        or w <= 0.0
        or h <= 0.0
        or max_words <= 0
        or max_lines <= 0
    ):
        return []

    extract_fn = getattr(page, "extract_words", None)
    if not callable(extract_fn):
        return []

    try:
        words = extract_fn(extra_attrs=["upright"])
    except TypeError:
        words = extract_fn()
    except Exception:  # noqa: BLE001 — bbox extraction is best-effort
        return []

    if not words:
        return []

    upright_words: list[dict[str, Any]] = []
    for raw in words[:max_words]:
        if not isinstance(raw, dict):
            continue
        if raw.get("upright", True) is False:
            continue
        text = str(raw.get("text") or "").strip()
        if not text:
            continue
        try:
            x0 = float(raw["x0"])
            x1 = float(raw["x1"])
            top = float(raw["top"])
            bottom = float(raw["bottom"])
        except (KeyError, TypeError, ValueError):
            continue
        if not all(math.isfinite(v) for v in (x0, x1, top, bottom)):
            continue
        if x1 <= x0 or bottom <= top:
            continue
        upright_words.append({"text": text, "x0": x0, "x1": x1, "top": top, "bottom": bottom})

    if not upright_words:
        return []

    upright_words.sort(key=lambda item: (item["top"], item["x0"]))
    groups: list[list[dict[str, Any]]] = []
    for word in upright_words:
        if not groups or abs(word["top"] - groups[-1][0]["top"]) > _LINE_TOP_TOLERANCE_PT:
            groups.append([word])
        else:
            groups[-1].append(word)

    lines: list[dict[str, Any]] = []
    for group in groups[:max_lines]:
        group.sort(key=lambda item: item["x0"])
        line_text = " ".join(item["text"] for item in group).strip()
        if not line_text:
            continue
        bbox = BBox(
            page=page_number,
            x0=min(item["x0"] for item in group) / w,
            y0=min(item["top"] for item in group) / h,
            x1=max(item["x1"] for item in group) / w,
            y1=max(item["bottom"] for item in group) / h,
        )
        entry = bbox.to_dict()
        entry["text"] = line_text
        lines.append(entry)

    return lines


def _merge_contiguous_lines(
    matched_indices: list[int], lines: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    if not matched_indices:
        return []
    merged: list[dict[str, Any]] = []
    run_start = matched_indices[0]
    run_end = matched_indices[0]

    def _flush(start_idx: int, end_idx: int) -> None:
        span = lines[start_idx : end_idx + 1]
        bbox = BBox(
            page=int(span[0]["page"]),
            x0=min(float(item["x0"]) for item in span),
            y0=min(float(item["y0"]) for item in span),
            x1=max(float(item["x1"]) for item in span),
            y1=max(float(item["y1"]) for item in span),
        )
        merged.append(bbox.to_dict())

    for idx in matched_indices[1:]:
        vertical_gap = float(lines[idx]["y0"]) - float(lines[run_end]["y1"])
        if idx == run_end + 1 and vertical_gap <= _MAX_MERGE_VERTICAL_GAP:
            run_end = idx
        else:
            _flush(run_start, run_end)
            run_start = idx
            run_end = idx
    _flush(run_start, run_end)
    return merged


def match_chunk_bboxes(
    chunk_text: str,
    page_line_bboxes: dict[int, list[dict[str, Any]]] | None,
    *,
    page_number: int | None = None,
    max_boxes: int = 8,
) -> list[dict[str, Any]]:
    """Match a chunk's text against extracted PDF line bboxes; returns ``[]`` if unmatched."""
    if not chunk_text or not page_line_bboxes or max_boxes <= 0:
        return []
    norm_chunk = _norm_text(chunk_text)
    if len(norm_chunk) < 2:
        return []

    if page_number is not None:
        candidate_pages = [
            p for p in (int(page_number), int(page_number) + 1) if p in page_line_bboxes
        ]
    else:
        candidate_pages = sorted(page_line_bboxes.keys())

    boxes: list[dict[str, Any]] = []
    for pg in candidate_pages:
        lines = page_line_bboxes.get(pg) or []
        if not lines:
            continue
        matched_indices: list[int] = []
        for idx, line in enumerate(lines):
            norm_line = _norm_text(str(line.get("text") or ""))
            if len(norm_line) < 2:
                continue
            if (
                norm_line == norm_chunk
                or (len(norm_line) >= 4 and norm_line in norm_chunk)
                or (len(norm_chunk) >= 4 and norm_chunk in norm_line)
            ):
                matched_indices.append(idx)
        boxes.extend(_merge_contiguous_lines(matched_indices, lines))
        if len(boxes) >= max_boxes:
            return boxes[:max_boxes]
    return boxes[:max_boxes]

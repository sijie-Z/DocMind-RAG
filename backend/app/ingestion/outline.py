"""Document outline tree builder and offset-to-section-path lookup."""

from __future__ import annotations

import re
from typing import Any

from app.ingestion.doc_ir import OutlineNode

MAX_HEADING_TITLE_CHARS = 120
MAX_SECTION_PATH_CHARS = 500
DEFAULT_MAX_OUTLINE_NODES = 200

_CN_NUM = "0-9０-９〇零一二三四五六七八九十百千两"
_MD_HEADING_RE = re.compile(r"^(#{1,6})[ \t]+(.+?)(?:[ \t]+#*)?$")
_CHAPTER_RE = re.compile(rf"^第[ \t]*[{_CN_NUM}]+[ \t]*[篇编章](?:$|[ \t、：:.\-）)])")
_SECTION_CN_RE = re.compile(rf"^第[ \t]*[{_CN_NUM}]+[ \t]*节(?:$|[ \t、：:.\-）)])")
_CLAUSE_RE = re.compile(
    rf"^第[ \t]*[{_CN_NUM}]+[ \t]*条(?:[ \t]*之[ \t]*[{_CN_NUM}]+(?![{_CN_NUM}]|[ \t]*之|[.．][{_CN_NUM}]))?(?:$|[ \t、：:.\-）)])"
)
_NUMERIC_HEADING_RE = re.compile(r"^(\d+(?:\.\d+){1,3})(?![\d.])(?:[ \t、：:.]+(.+)|$)")


def _truncate_title(raw: str) -> str:
    cleaned = " ".join((raw or "").split())
    if len(cleaned) <= MAX_HEADING_TITLE_CHARS:
        return cleaned
    return cleaned[:MAX_HEADING_TITLE_CHARS].rstrip()


def _truncate_path(parts: list[str]) -> str:
    joined = " / ".join(p for p in parts if p)
    if len(joined) <= MAX_SECTION_PATH_CHARS:
        return joined
    return joined[:MAX_SECTION_PATH_CHARS].rstrip(" /")


def classify_heading(line: str) -> tuple[int, str] | None:
    """Classify a single line as ``(level, title)`` or ``None`` if not a heading."""
    stripped = (line or "").strip()
    if not stripped or len(stripped) > MAX_HEADING_TITLE_CHARS:
        return None

    md = _MD_HEADING_RE.match(stripped)
    if md:
        title = _truncate_title(md.group(2))
        if not title:
            return None
        return len(md.group(1)), title

    if _CHAPTER_RE.match(stripped):
        return 1, _truncate_title(stripped)

    if _SECTION_CN_RE.match(stripped):
        return 2, _truncate_title(stripped)

    if _CLAUSE_RE.match(stripped):
        return 3, _truncate_title(stripped)

    num = _NUMERIC_HEADING_RE.match(stripped)
    if num:
        # Skip numeric prose sentences that have no heading body or end like a full sentence.
        label = num.group(1)
        level = min(4, label.count(".") + 1)
        if level >= 2 and stripped.endswith("。") and len(stripped) > 40:
            return None
        return level, _truncate_title(stripped)

    return None


def _page_at_offset(
    page_ranges: list[tuple[int, int, int]] | None, offset: int | None
) -> int | None:
    if not page_ranges or offset is None:
        return None
    for page_num, start, end in page_ranges:
        if start <= offset < end:
            return page_num
    last_page, _last_start, last_end = page_ranges[-1]
    if offset >= last_end:
        return last_page
    return page_ranges[0][0]


def build_outline_tree(
    text: str,
    *,
    page_ranges: list[tuple[int, int, int]] | None = None,
    max_nodes: int = DEFAULT_MAX_OUTLINE_NODES,
) -> dict[str, Any]:
    """Build a bounded nested JSON outline dict from document text."""
    limit = max(1, int(max_nodes))
    roots: list[OutlineNode] = []
    stack: list[OutlineNode] = []
    flat_nodes: list[OutlineNode] = []
    truncated = False

    if text:
        pos = 0
        for raw_line in text.splitlines(keepends=True):
            line_start = pos
            pos += len(raw_line)
            line_body = raw_line.rstrip("\r\n")
            classified = classify_heading(line_body)
            if classified is None:
                continue
            if len(flat_nodes) >= limit:
                truncated = True
                break
            level, title = classified
            while stack and stack[-1].level >= level:
                stack.pop()
            path_parts = [item.title for item in stack] + [title]
            section_path = _truncate_path(path_parts)
            node = OutlineNode(
                node_id=f"n{len(flat_nodes) + 1}",
                title=title,
                level=level,
                section_path=section_path,
                start_pos=line_start,
                end_pos=None,
                page_start=_page_at_offset(page_ranges, line_start),
                page_end=None,
            )
            if stack:
                stack[-1].children.append(node)
            else:
                roots.append(node)
            stack.append(node)
            flat_nodes.append(node)

        # Backfill end_pos/page_end: each node spans until the next sibling/ancestor heading.
        total_len = len(text)
        for idx, node in enumerate(flat_nodes):
            end_pos = total_len
            for next_node in flat_nodes[idx + 1 :]:
                if next_node.level <= node.level and next_node.start_pos is not None:
                    end_pos = next_node.start_pos
                    break
            node.end_pos = end_pos
            if page_ranges:
                end_probe = max(node.start_pos or 0, end_pos - 1)
                node.page_end = _page_at_offset(page_ranges, end_probe)

    return {
        "schema_version": 1,
        "nodes": [node.to_dict() for node in roots],
        "total_nodes": len(flat_nodes),
        "truncated": truncated,
    }


def _find_deepest_path(nodes: list[dict[str, Any]], offset: int) -> str | None:
    best: str | None = None
    for node in nodes:
        if not isinstance(node, dict):
            continue
        start = node.get("start_pos")
        end = node.get("end_pos")
        if (
            start is None
            or end is None
            or isinstance(start, bool)
            or isinstance(end, bool)
            or not isinstance(start, int)
            or not isinstance(end, int)
        ):
            continue
        if start <= offset < end or (offset == end and start == end):
            best = node.get("section_path") or node.get("title") or best
            children = node.get("children") or []
            if isinstance(children, list) and children:
                deeper = _find_deepest_path(children, offset)
                if deeper:
                    best = deeper
            break
    return best


def section_path_at_offset(outline_json: dict[str, Any] | None, offset: int | None) -> str | None:
    """Return the deepest heading ``section_path`` containing character ``offset``."""
    if (
        not isinstance(outline_json, dict)
        or offset is None
        or isinstance(offset, bool)
        or not isinstance(offset, int)
        or offset < 0
    ):
        return None
    nodes = outline_json.get("nodes")
    if not isinstance(nodes, list) or not nodes:
        return None
    path = _find_deepest_path(nodes, offset)
    if not path:
        return None
    return str(path)[:MAX_SECTION_PATH_CHARS]

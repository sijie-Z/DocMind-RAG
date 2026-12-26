"""Unified Document Intermediate Representation (DocIR) dataclasses."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


def _clamp01(value: float) -> float:
    try:
        num = float(value)
    except (TypeError, ValueError):
        return 0.0
    if num != num:  # NaN
        return 0.0
    if num < 0.0:
        return 0.0
    if num > 1.0:
        return 1.0
    return num


@dataclass
class BBox:
    """Normalized page bounding box in [0.0, 1.0] coordinates (top-left origin)."""

    page: int
    x0: float
    y0: float
    x1: float
    y1: float

    def __post_init__(self) -> None:
        self.page = max(1, int(self.page))
        cx0 = _clamp01(self.x0)
        cx1 = _clamp01(self.x1)
        cy0 = _clamp01(self.y0)
        cy1 = _clamp01(self.y1)
        self.x0 = min(cx0, cx1)
        self.x1 = max(cx0, cx1)
        self.y0 = min(cy0, cy1)
        self.y1 = max(cy0, cy1)

    def to_dict(self) -> dict[str, Any]:
        return {
            "page": self.page,
            "x0": round(self.x0, 4),
            "y0": round(self.y0, 4),
            "x1": round(self.x1, 4),
            "y1": round(self.y1, 4),
        }


@dataclass
class ParsedBlock:
    """A single structured content block produced by document parsing."""

    text: str
    page: int | None = None
    block_type: str = "paragraph"
    bbox: BBox | None = None
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "text": self.text,
            "page": self.page,
            "block_type": self.block_type,
            "bbox": self.bbox.to_dict() if self.bbox is not None else None,
        }
        if self.metadata:
            payload["metadata"] = dict(self.metadata)
        return payload


@dataclass
class OutlineNode:
    """Hierarchical section/clause node in a document outline tree."""

    node_id: str
    title: str
    level: int
    section_path: str
    start_pos: int | None = None
    end_pos: int | None = None
    page_start: int | None = None
    page_end: int | None = None
    children: list[OutlineNode] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "node_id": self.node_id,
            "title": self.title,
            "level": self.level,
            "section_path": self.section_path,
            "start_pos": self.start_pos,
            "end_pos": self.end_pos,
            "page_start": self.page_start,
            "page_end": self.page_end,
            "children": [child.to_dict() for child in self.children],
        }


@dataclass
class DocIR:
    """Versioned intermediate representation wrapping document outline and blocks."""

    schema_version: int = 1
    outline: list[OutlineNode] = field(default_factory=list)
    blocks: list[ParsedBlock] = field(default_factory=list)
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "schema_version": self.schema_version,
            "outline": [node.to_dict() for node in self.outline],
            "blocks": [block.to_dict() for block in self.blocks],
        }
        if self.metadata:
            payload["metadata"] = dict(self.metadata)
        return payload

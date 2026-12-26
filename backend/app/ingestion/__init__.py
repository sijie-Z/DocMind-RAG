"""Unified Document Intermediate Representation (DocIR) package."""

from app.ingestion.doc_ir import BBox, DocIR, OutlineNode, ParsedBlock
from app.ingestion.outline import (
    build_outline_tree,
    classify_heading,
    section_path_at_offset,
)
from app.ingestion.pdf_bbox import extract_pdf_page_line_bboxes, match_chunk_bboxes

__all__ = [
    "BBox",
    "DocIR",
    "OutlineNode",
    "ParsedBlock",
    "build_outline_tree",
    "classify_heading",
    "extract_pdf_page_line_bboxes",
    "match_chunk_bboxes",
    "section_path_at_offset",
]

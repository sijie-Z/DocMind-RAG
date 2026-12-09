"""GraphRAG 检索与展示共用的 chunk 启停 / 人工检索文本口径。

与 ES 侧 ``chunk_override_service._sync_es`` 完全对齐：

- 有 override 行且 ``is_enabled=False`` → chunk 不参与召回/图证据；
- ``is_enabled=True``（或无 override）→ 参与；
- ``apply_to_retrieval=True`` 且 ``override_text`` 非空 → 检索正文用人工文本，
  ``retrieval_text_provenance=manual_override``；parser 原文
  （``original_text`` / ``text_provenance``）保持不变；
- 只关应用（draft）→ 检索正文仍用 ``chunk_text``。

DB 查询必须在 JOIN 到 ``DocumentChunkOverride`` 后应用 ``chunk_enabled_condition``，
不能只看 ES 的 ``is_chunk_enabled``（图臂不经过 ES）。
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import or_

from app.models.document import DocumentChunk, DocumentChunkOverride
from app.rag.source_provenance import MANUAL_OVERRIDE, PARSER_ORIGINAL, provenance_of


def chunk_enabled_condition():
    """SQL 条件：无 override 视为启用；有 override 时以 is_enabled 为准。"""
    return or_(
        DocumentChunkOverride.id.is_(None),
        DocumentChunkOverride.is_enabled.is_(True),
    )


def active_override_text(override: DocumentChunkOverride | None) -> str | None:
    """apply_to_retrieval=true 且文本非空的人工检索文本；否则 None。"""
    if override is None:
        return None
    if not bool(override.is_enabled):
        return None
    if not bool(override.apply_to_retrieval):
        return None
    text = override.override_text
    if isinstance(text, str) and text.strip():
        return text
    return None


def effective_chunk_text(
    chunk: DocumentChunk, override: DocumentChunkOverride | None
) -> tuple[str, str | None]:
    """返回（检索正文, retrieval_text_provenance）。

    与 ES ``content`` / ``chunk_text`` / ``retrieval_text_provenance`` 同口径。
    """
    override_text = active_override_text(override)
    if override_text is not None:
        return override_text, MANUAL_OVERRIDE
    return chunk.chunk_text or "", None


def chunk_original_text(chunk: DocumentChunk) -> str | None:
    """parser 原文只有 provenance 标记证实且非空时才返回。"""
    metadata = chunk.meta_data if isinstance(chunk.meta_data, dict) else {}
    if provenance_of(metadata) == PARSER_ORIGINAL and isinstance(chunk.original_text, str):
        if chunk.original_text.strip():
            return chunk.original_text
    return None


def override_status(override: Any) -> str:
    """调试/测试辅助：none / disabled / active / draft。"""
    if override is None:
        return "none"
    if not bool(override.is_enabled):
        return "disabled"
    if active_override_text(override) is not None:
        return "active"
    if isinstance(override.override_text, str) and override.override_text.strip():
        return "draft"
    return "none"

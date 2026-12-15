"""Per-knowledge-base chunking configuration (batch 84).

Pure-Python module (no DB/ES/numpy imports) shared by the ORM models, API
schemas, services, the document parser and the worker. Every field carries a
closed value domain so invalid persisted/request values are rejected loudly
instead of silently running with a wrong chunker.

Defaults preserve the pre-batch-84 behaviour exactly:

- strategy ``lexical_hash`` = the existing deterministic semantic chunker
  (clause-aware partitions + local hashing-vector breakpoints),
- ``chunk_size`` 1200 = the historical ``chunk_max_chars``,
- ``chunk_overlap`` 0 = no overlap,
- ``parent_chunk_size`` 2400 = the default parent window (only used by the
  ``parent_child`` strategy).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping

CHUNK_STRATEGIES: tuple[str, ...] = (
    "fixed",
    "clause",
    "lexical_hash",
    "qa",
    "parent_child",
)

DEFAULT_CHUNK_STRATEGY = "lexical_hash"
DEFAULT_CHUNK_SIZE = 1200
DEFAULT_CHUNK_OVERLAP = 0
DEFAULT_PARENT_CHUNK_SIZE = 2400

MIN_CHUNK_SIZE = 100
MAX_CHUNK_SIZE = 4000
MIN_PARENT_CHUNK_SIZE = 200
MAX_PARENT_CHUNK_SIZE = 8000

# Hard ceiling for parent expansion at retrieval time (bounded context).
PARENT_CONTEXT_DEFAULT_MAX_CHARS = 8000


@dataclass(frozen=True)
class ChunkConfig:
    """Validated, immutable chunk configuration."""

    strategy: str = DEFAULT_CHUNK_STRATEGY
    chunk_size: int = DEFAULT_CHUNK_SIZE
    chunk_overlap: int = DEFAULT_CHUNK_OVERLAP
    parent_chunk_size: int = DEFAULT_PARENT_CHUNK_SIZE

    def as_dict(self) -> dict[str, Any]:
        return {
            "strategy": self.strategy,
            "chunk_size": self.chunk_size,
            "chunk_overlap": self.chunk_overlap,
            "parent_chunk_size": self.parent_chunk_size,
        }


def _coerce_int(value: Any, name: str) -> int:
    if isinstance(value, bool):
        raise ValueError(f"{name} 必须是整数")
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.strip():
        try:
            return int(value.strip())
        except ValueError:
            raise ValueError(f"{name} 必须是整数") from None
    raise ValueError(f"{name} 必须是整数")


def validate_chunk_config(
    strategy: Any = None,
    chunk_size: Any = None,
    chunk_overlap: Any = None,
    parent_chunk_size: Any = None,
) -> ChunkConfig:
    """Resolve ``None`` fields to defaults and validate the closed domain.

    Raises ``ValueError`` with an actionable message on any violation:
    unknown strategy, out-of-range sizes, ``overlap >= chunk_size``, or a
    ``parent_child`` strategy whose parent window is not larger than the child
    window.
    """
    resolved_strategy = DEFAULT_CHUNK_STRATEGY if strategy is None else strategy
    if not isinstance(resolved_strategy, str) or resolved_strategy not in CHUNK_STRATEGIES:
        allowed = ", ".join(CHUNK_STRATEGIES)
        raise ValueError(f"非法 chunk_strategy: {strategy!r}；允许值为 {allowed}")

    size = _coerce_int(DEFAULT_CHUNK_SIZE if chunk_size is None else chunk_size, "chunk_size")
    if size < MIN_CHUNK_SIZE or size > MAX_CHUNK_SIZE:
        raise ValueError(f"chunk_size 必须在 {MIN_CHUNK_SIZE}–{MAX_CHUNK_SIZE} 之间（当前 {size}）")
    overlap = _coerce_int(
        DEFAULT_CHUNK_OVERLAP if chunk_overlap is None else chunk_overlap, "chunk_overlap"
    )
    if overlap < 0:
        raise ValueError("chunk_overlap 不能为负数")
    if overlap >= size:
        raise ValueError(
            f"chunk_overlap 必须小于 chunk_size（当前 overlap={overlap}, chunk_size={size}）"
        )
    parent_size = _coerce_int(
        DEFAULT_PARENT_CHUNK_SIZE if parent_chunk_size is None else parent_chunk_size,
        "parent_chunk_size",
    )
    if parent_size < MIN_PARENT_CHUNK_SIZE or parent_size > MAX_PARENT_CHUNK_SIZE:
        raise ValueError(
            f"parent_chunk_size 必须在 {MIN_PARENT_CHUNK_SIZE}–{MAX_PARENT_CHUNK_SIZE} "
            f"之间（当前 {parent_size}）"
        )
    if resolved_strategy == "parent_child" and parent_size <= size:
        raise ValueError(
            "parent_child 策略要求 parent_chunk_size 大于 chunk_size"
            f"（当前 parent_chunk_size={parent_size}, chunk_size={size}）"
        )
    return ChunkConfig(
        strategy=resolved_strategy,
        chunk_size=size,
        chunk_overlap=overlap,
        parent_chunk_size=parent_size,
    )


def resolve_chunk_config(source: Any = None) -> ChunkConfig:
    """Build a validated config from a KB row / mapping / ChunkConfig / None.

    Missing attributes or ``None`` values fall back to the historical defaults
    (so legacy KB rows / org-level documents behave exactly as before).
    """
    if source is None:
        return validate_chunk_config()
    if isinstance(source, ChunkConfig):
        return validate_chunk_config(
            source.strategy,
            source.chunk_size,
            source.chunk_overlap,
            source.parent_chunk_size,
        )
    if isinstance(source, Mapping):
        return validate_chunk_config(
            source.get("strategy", source.get("chunk_strategy")),
            source.get("chunk_size"),
            source.get("chunk_overlap"),
            source.get("parent_chunk_size"),
        )
    return validate_chunk_config(
        getattr(source, "chunk_strategy", None),
        getattr(source, "chunk_size", None),
        getattr(source, "chunk_overlap", None),
        getattr(source, "parent_chunk_size", None),
    )


def resolve_kb_chunk_config(kb: Any) -> ChunkConfig:
    """Resolve config from a :class:`KnowledgeBase` ORM row (or ``None``)."""
    if kb is None:
        return validate_chunk_config()
    return resolve_chunk_config(
        {
            "strategy": getattr(kb, "chunk_strategy", None),
            "chunk_size": getattr(kb, "chunk_size", None),
            "chunk_overlap": getattr(kb, "chunk_overlap", None),
            "parent_chunk_size": getattr(kb, "parent_chunk_size", None),
        }
    )


__all__ = [
    "CHUNK_STRATEGIES",
    "ChunkConfig",
    "DEFAULT_CHUNK_OVERLAP",
    "DEFAULT_CHUNK_SIZE",
    "DEFAULT_CHUNK_STRATEGY",
    "DEFAULT_PARENT_CHUNK_SIZE",
    "MAX_CHUNK_SIZE",
    "MAX_PARENT_CHUNK_SIZE",
    "MIN_CHUNK_SIZE",
    "MIN_PARENT_CHUNK_SIZE",
    "PARENT_CONTEXT_DEFAULT_MAX_CHARS",
    "resolve_chunk_config",
    "resolve_kb_chunk_config",
    "validate_chunk_config",
]

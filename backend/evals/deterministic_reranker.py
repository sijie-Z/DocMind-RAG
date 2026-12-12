"""Deterministic cross-encoder adapter for the rerank-enabled CI gate (batch 69).

The default zero-tolerance eval gate calls ``HybridRetriever.retrieve`` directly
and therefore never exercises the reranker. This adapter plugs into
``app.rag.reranker.rerank(..., local_model=...)`` so CI runs the **real**
rerank code path (passage building, predict, stable sort, rerank_score
attachment, provider reporting) with no torch/sentence-transformers and no
network.

Determinism: the adapter scores candidates by their incoming rank (first
candidate highest), so the output order is exactly the retrieval order. That
keeps the rerank-gate baseline directly comparable to the retrieval gate while
still making any reordering/ordering bug visible (a reversed or unstable sort
changes ClauseHit/MRR and fails the gate with tolerance 0).

It is deliberately *not* a semantic model: its only job is deterministic
coverage of the deployed rerank plumbing.
"""

from __future__ import annotations

CI_RERANK_IMPL = "deterministic-rerank-v1"


class _ScoreArray:
    def __init__(self, values: list[float]):
        self._values = values

    def tolist(self) -> list[float]:
        return list(self._values)


class DeterministicCrossEncoder:
    """Rank-preserving fake cross-encoder with a ``predict().tolist()`` surface."""

    def __init__(self) -> None:
        self.calls: list[int] = []

    def predict(self, pairs, show_progress_bar: bool = False) -> _ScoreArray:
        self.calls.append(len(pairs))
        count = len(pairs)
        # Descending scores == incoming order; stable sort keeps it unchanged.
        return _ScoreArray([float(count - index) for index in range(count)])

"""批次五十四：graph_multihop golden / 切片 runner / 非退化对比。"""

from __future__ import annotations

from pathlib import Path

import pytest

from evals.chunking import split_corpus_file
from evals.clauses import clause_definitions
from evals.golden import VALID_TYPES, load_golden_set
from evals.graph_harness import run_slice

GOLDEN = Path(__file__).resolve().parents[2] / "evals" / "golden_set" / "graph_multihop_v1.json"


def test_graph_multihop_golden_schema_and_evidence_locators():
    assert "graph_multihop" in VALID_TYPES, "golden 类型闭集必须接受 graph_multihop"
    golden = load_golden_set(GOLDEN)
    assert len(golden.corpus_files) == 4
    positives = golden.positive_items()
    negatives = golden.negative_items()
    assert len(positives) >= 12, "graph_multihop 至少 12 条正例"
    assert len(negatives) == 2
    assert all(item.type == "graph_multihop" for item in golden.items)

    # 每条 gold/near-miss 证据必须能定位到语料中唯一的条/节定义位。
    for item in golden.items:
        for locator in [*item.gold, *item.near_miss]:
            text = (golden.corpus_dir / locator.file).read_text(encoding="utf-8")
            defs = set().union(*(clause_definitions(chunk) for chunk in split_corpus_file(text)))
            assert locator.clause in defs, f"{locator.label()} 不是定义位"


@pytest.mark.asyncio
async def test_graph_slice_non_degradation_and_real_provenance():
    golden = load_golden_set(GOLDEN)
    result = await run_slice(golden, top_k=5)

    assert result["items"] == len(golden.items)
    assert result["graph_provenance_violations"] == [], (
        "所有图谱命中必须带真实 chunk_id/document_id"
    )
    assert result["non_degradation_all"], result["non_degradation"]
    assert result["graph"]["clause_hit@5"] >= result["baseline"]["clause_hit@5"]
    assert result["graph"]["mrr"] >= result["baseline"]["mrr"]
    assert result["graph"]["empty_accuracy"] >= result["baseline"]["empty_accuracy"]
    # 图谱臂必须在切片上产生真实候选（否则非退化结论无意义）。
    assert result["graph_only"]["counts"]["positives"] == len(golden.positive_items())
    assert result["graph_only"]["clause_hit@5"] > 0
    assert result["graph"]["counts"]["errors"] == 0

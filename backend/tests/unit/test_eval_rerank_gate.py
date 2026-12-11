"""批次六十九：rerank-enabled eval gate 的判别力测试。

覆盖：
- 确定性 local 适配器（无 torch/网络）保持输入顺序且逐位可复现；
- **真实** ``app.rag.reranker.rerank`` 代码路径被覆盖（provider=local/status=ok、
  rerank_score 落盘），不是绕过 rerank 直接拷贝结果；
- 报告 meta/基线 protocol 记录 rerank_mode/provider/status——跳过 rerank 或
  静默降级会让协议比对/断言变红。
"""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import pytest

from app.core.config import settings
from app.rag.reranker import rerank
from evals.deterministic_reranker import CI_RERANK_IMPL, DeterministicCrossEncoder
from evals.golden import GoldenItem, GoldenSet, load_golden_set
from evals.harness import ItemRun
from evals.metrics import ItemOutcome
from evals.report import build_report
from evals.runner import (
    DEFAULT_GOLDEN,
    CompareError,
    _cmd_run_async,
    build_parser,
    compare_report,
    rerank_gate_problems,
    stamp_baseline,
)


def _hits() -> list[dict]:
    return [
        {"chunk_id": "a", "content": "alpha 条款", "filename": "a.md", "score": 0.9},
        {"chunk_id": "b", "content": "beta 条款", "filename": "b.md", "score": 0.8},
        {"chunk_id": "c", "content": "gamma 条款", "filename": "c.md", "score": 0.7},
    ]


def _golden() -> GoldenSet:
    return GoldenSet(
        dataset_id="unit",
        version=1,
        description="unit",
        path=None,  # type: ignore[arg-type]
        corpus_dir=None,  # type: ignore[arg-type]
        corpus_files=(),
        top_k=5,
    )


def _run() -> ItemRun:
    item = GoldenItem(id="q1", type="unit", query="alpha", expect="hit", gold=())
    outcome = ItemOutcome(item_id="q1", item_type="unit", expect="hit", status="ok", passed=True)
    return ItemRun(
        item=item,
        outcome=outcome,
        results=[],
        rerank_provider="local",
        rerank_status="ok",
        rerank_degraded=False,
    )


def test_adapter_is_rank_preserving_and_deterministic():
    adapter = DeterministicCrossEncoder()
    first = adapter.predict([["q", "a"], ["q", "b"], ["q", "c"]])
    second = adapter.predict([["q", "a"], ["q", "b"], ["q", "c"]])
    assert first.tolist() == second.tolist()
    scores = first.tolist()
    assert scores == sorted(scores, reverse=True)
    assert adapter.calls == [3, 3]


@pytest.mark.asyncio
async def test_real_rerank_path_with_adapter_reports_local(monkeypatch):
    monkeypatch.setattr(settings, "RAG_ENABLE_RERANKER", True)
    monkeypatch.setattr(settings, "RERANK_USE_LOCAL", True)
    hits = _hits()

    ordered, info = await rerank("alpha", hits, local_model=DeterministicCrossEncoder())

    assert info["status"] == "ok"
    assert info["provider"] == "local"
    assert info["path"] == "local"
    assert info["model"].endswith("(injected)")
    assert [h["chunk_id"] for h in ordered] == ["a", "b", "c"]
    assert all("rerank_score" in h for h in ordered[:3])


def test_report_meta_records_rerank_provider_and_status():
    report = build_report(
        _golden(),
        [_run()],
        index="eval_idx",
        org_id=9901,
        top_k=5,
        retriever_label="unit",
        retriever_mode="hybrid",
        embedding_mode="fake",
        provenance_mode="compat",
        rerank_mode="fake",
        rerank_impl=CI_RERANK_IMPL,
    )
    meta = report["meta"]
    assert meta["rerank_mode"] == "fake"
    assert meta["rerank_impl"] == CI_RERANK_IMPL
    assert meta["rerank_provider"] == "local"
    assert meta["rerank_status_counts"] == {"ok": 1}
    assert meta["rerank_degraded"] is False
    assert report["items"][0]["rerank_provider"] == "local"


def test_stamp_baseline_records_rerank_mode():
    report = build_report(
        _golden(),
        [_run()],
        index="eval_idx",
        org_id=9901,
        top_k=5,
        retriever_label="unit",
        retriever_mode="hybrid",
        embedding_mode="fake",
        provenance_mode="compat",
        rerank_mode="fake",
        rerank_impl=CI_RERANK_IMPL,
    )
    # 指标不是本测试重点；补齐 compare 必需 schema。
    report["aggregates"].update(
        {
            "clause_hit@1": 0.8,
            "clause_hit@3": 0.84,
            "clause_hit@5": 0.84,
            "near_miss@5": 0.16,
            "mrr": 0.82,
            "empty_accuracy": 1.0,
        }
    )
    report["aggregates"]["counts"] = {"errors": 0}
    report["meta"]["corpus_chunks"] = {"a.md": 1}
    baseline = stamp_baseline(report)
    assert baseline["protocol"]["rerank_mode"] == "fake"
    assert baseline["protocol"]["rerank_impl"] == CI_RERANK_IMPL


def test_gate_rejects_skipped_rerank_and_degradation():
    assert rerank_gate_problems([]), "空运行集不能被当成通过"

    ok = _run()
    assert rerank_gate_problems([ok]) == []

    skipped = replace(ok, rerank_provider=None, rerank_status=None)
    problems = rerank_gate_problems([skipped])
    assert any("local" in problem for problem in problems)

    degraded = replace(ok, rerank_degraded=True, rerank_status="degraded")
    problems = rerank_gate_problems([degraded])
    assert any("降级" in problem for problem in problems)


def test_compare_rejects_fake_mode_without_local_coverage():
    """纵深防御：runner 断言被绕过时，compare 也不能放行「声称跑了 rerank」的报告。"""
    report = build_report(
        _golden(),
        [_run()],
        index="eval_idx",
        org_id=9901,
        top_k=5,
        retriever_label="unit",
        retriever_mode="hybrid",
        embedding_mode="fake",
        provenance_mode="compat",
        rerank_mode="fake",
        rerank_impl=CI_RERANK_IMPL,
    )
    report["aggregates"].update(
        {
            "clause_hit@1": 0.8,
            "clause_hit@3": 0.84,
            "clause_hit@5": 0.84,
            "near_miss@5": 0.16,
            "mrr": 0.82,
            "empty_accuracy": 1.0,
            "counts": {"errors": 0},
        }
    )
    report["meta"]["corpus_chunks"] = {"a.md": 1}
    baseline = stamp_baseline(report)
    tampered = {**report, "meta": {**report["meta"], "rerank_provider": "none"}}
    with pytest.raises(CompareError, match="local"):
        compare_report(tampered, baseline)


def test_rerank_mode_is_part_of_gate_protocol():
    off_report = build_report(
        _golden(),
        [],
        index="eval_idx",
        org_id=9901,
        top_k=5,
        retriever_label="unit",
        retriever_mode="hybrid",
        embedding_mode="fake",
        provenance_mode="compat",
        rerank_mode="off",
    )
    off_report["aggregates"].update(
        {
            "clause_hit@1": 0.8,
            "clause_hit@3": 0.84,
            "clause_hit@5": 0.84,
            "near_miss@5": 0.16,
            "mrr": 0.82,
            "empty_accuracy": 1.0,
            "counts": {"errors": 0},
        }
    )
    off_report["meta"]["corpus_chunks"] = {"a.md": 1}
    baseline = stamp_baseline(off_report)
    fake_report = {
        **off_report,
        "meta": {**off_report["meta"], "rerank_mode": "fake"},
    }
    with pytest.raises(CompareError, match="rerank_mode"):
        compare_report(fake_report, baseline)


@pytest.mark.asyncio
@pytest.mark.parametrize("retriever", ["lexical", "graph"])
async def test_rerank_fake_covers_non_es_retriever_branches(retriever, tmp_path):
    """评审修复：graph/lexical 分支也必须执行 rerank 且带 rerank_impl（不得 UnboundLocalError）。"""
    out_dir = tmp_path / "out"
    argv = ["run", "--retriever", retriever, "--rerank", "fake", "--out", str(out_dir)]
    if retriever == "graph":
        argv.extend(["--graph-db", str(tmp_path / "graph.db")])
    args = build_parser().parse_args(argv)
    golden = load_golden_set(Path(DEFAULT_GOLDEN))

    rc = await _cmd_run_async(args, golden)

    assert rc == 0
    report = json.loads((out_dir / "latest.json").read_text(encoding="utf-8"))
    meta = report["meta"]
    assert meta["rerank_mode"] == "fake"
    assert meta["rerank_impl"] == CI_RERANK_IMPL
    assert meta["rerank_provider"] == "local"
    assert meta["rerank_status_counts"].get("ok", 0) > 0
    assert meta["rerank_degraded"] is False

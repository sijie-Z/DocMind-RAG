"""批次五十二 A1 叙述型分块评测 harness（离线单测）。

真实评测需要 embedding provider（`python -m evals.narrative_chunking`）；
这里用确定性伪嵌入验证 harness 结构、指标范围与"非退化"判定逻辑，
保证脚本本身不被改坏（例如 compare 恒真、窗口复现缺失）。
"""

import pytest

from evals import narrative_chunking as nc
from evals.deterministic_embedding import embed_text


async def _fake_embed(texts: list[str]) -> list[list[float]]:
    return [embed_text(text, dim=256) for text in texts]


def _summary(**overrides):
    base = {"hit@1": 0.8, "hit@3": 1.0, "hit@5": 1.0, "mrr": 0.9}
    head = {"hit@1": 0.8, "hit@3": 1.0, "hit@5": 1.0, "mrr": 0.9}
    for key, value in overrides.items():
        target = base if key.endswith("_base") else head
        target[key.removesuffix("_base").removesuffix("_head")] = value
    return {"base-neural-window": base, "head-local-window": head}


def test_compare_passes_on_equal_metrics():
    verdict = nc.compare(_summary())
    assert verdict["non_degraded"] is True


@pytest.mark.parametrize("metric", ["hit@1", "hit@3", "hit@5", "mrr"])
def test_compare_detects_any_degradation(metric):
    verdict = nc.compare(_summary(**{f"{metric}_head": 0.5}))
    assert verdict["non_degraded"] is False, f"{metric} 下降必须判定为退化"


@pytest.mark.asyncio
async def test_evaluate_reports_base_windows_and_head_zero_windows():
    docs = [nc.DOCS[0]]
    result = await nc.evaluate(_fake_embed, docs)

    assert set(result["summary"]) == {"base-neural-window", "head-local-window"}
    base = result["summary"]["base-neural-window"]
    head = result["summary"]["head-local-window"]
    assert base["window_embeddings"] > 0, "基线必须复现旧窗口 embedding 调用"
    assert head["window_embeddings"] == 0, "HEAD 不应再嵌入窗口"
    assert base["queries"] == head["queries"] == len(docs[0]["queries"])
    for row in (base, head):
        assert 0.0 <= row["hit@1"] <= row["hit@3"] <= row["hit@5"] <= 1.0
        assert 0.0 <= row["mrr"] <= 1.0
        assert row["evidence_misses"] == 0, "golden evidence 必须都能在某个 chunk 中找到"
    assert len(result["queries"]) == 2 * len(docs[0]["queries"])


@pytest.mark.asyncio
async def test_main_async_writes_report_and_exit_code(tmp_path):
    out = tmp_path / "narrative.json"
    code = await nc.main_async(_fake_embed, out=out)
    assert out.exists()
    assert code in (0, 1)
    payload = out.read_text(encoding="utf-8")
    assert "base-neural-window" in payload and "head-local-window" in payload

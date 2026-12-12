"""批次七十一 B：并行 fan-out / join / 失败策略 / 并发上限 / 每支时长。

变异判别：
- 把普通节点多出边改回「条件分支只走一条」→ fan-out 用例红（max_active<2、
  两条分支标记缺失）；
- join 不等待所有直接前驱 → join-context 用例红（慢分支 marker 缺失）；
- 删除并发上限 Semaphore → bounded 用例红（max_active>1）；
- fail-fast 改回 continue（或反之）→ 两个失败策略用例红。
"""

from __future__ import annotations

import pytest

from tests.unit._batch71_helpers import StubEngine, config, edge, node


def _fanout_config(**kwargs):
    return config(
        [
            node("start"),
            node("a"),
            node("b"),
            node("join"),
            node("out"),
        ],
        [
            edge("e1", "start", "a"),
            edge("e2", "start", "b"),
            edge("e3", "a", "join"),
            edge("e4", "b", "join"),
            edge("e5", "join", "out"),
        ],
        **kwargs,
    )


@pytest.mark.asyncio
async def test_fanout_runs_branches_concurrently_and_join_waits_for_both():
    engine = StubEngine(
        _fanout_config(),
        {"a": (0.05, False), "b": (0.20, False), "join": (0.0, False)},
    )
    result = await engine.execute({"text": "hi"})

    assert result["success"] is True, result
    assert engine.tracker.max_active >= 2, "并行分支未并发执行"
    # join 的输入状态必须同时包含快/慢两支的输出（join 等待所有入边）。
    context = result["context"]
    assert context.get("marker_a") is True
    assert context.get("marker_b") is True
    results = {r.node_id: r for r in engine.get_node_results()}
    assert results["join"].status == "completed"
    assert results["join"].duration is not None
    assert results["a"].duration is not None and results["b"].duration is not None


@pytest.mark.asyncio
async def test_bounded_concurrency_respects_max_concurrency_one():
    engine = StubEngine(
        _fanout_config(max_concurrency=1),
        {"a": (0.02, False), "b": (0.02, False)},
    )
    result = await engine.execute({})
    assert result["success"] is True
    assert engine.tracker.max_active == 1, "并发上限未生效"


@pytest.mark.asyncio
async def test_failure_strategy_fail_fast_stops_downstream():
    engine = StubEngine(
        _fanout_config(failure_strategy="fail_fast"),
        {"b": (0.01, True)},
    )
    result = await engine.execute({})

    assert result["success"] is False
    assert result["status"] == "failed"
    assert "boom-b" in (result.get("error") or "")
    assert "join" not in engine.tracker.calls
    assert "out" not in engine.tracker.calls


@pytest.mark.asyncio
async def test_failure_strategy_continue_records_failure_but_other_branch_completes():
    engine = StubEngine(
        _fanout_config(failure_strategy="continue"),
        {"b": (0.01, True)},
    )
    result = await engine.execute({})

    assert result["success"] is False, "节点失败必须上浮为整体失败"
    assert "boom-b" in (result.get("error") or "")
    # 失败分支没有 error 边：兼容旧语义，其它分支/下游继续（整次运行仍失败）。
    assert "join" in engine.tracker.calls
    assert "out" in engine.tracker.calls
    assert result["context"].get("marker_a") is True


@pytest.mark.asyncio
async def test_error_edge_runs_on_branch_failure_instead_of_normal_downstream():
    config_obj = config(
        [
            node("start"),
            node("a"),
            node("b"),
            node("handler"),
            node("join"),
            node("out"),
        ],
        [
            edge("e1", "start", "a"),
            edge("e2", "start", "b"),
            edge("e3", "a", "join"),
            edge("e4", "b", "handler", edge_type="error"),
            edge("e5", "handler", "join"),
            edge("e6", "join", "out"),
        ],
        failure_strategy="continue",
    )
    engine = StubEngine(config_obj, {"b": (0.01, True)})
    result = await engine.execute({})

    assert result["success"] is False
    assert "handler" in engine.tracker.calls, "error 边未激活"
    assert "join" in engine.tracker.calls
    results = {r.node_id: r for r in engine.get_node_results()}
    assert results["b"].status == "failed"


@pytest.mark.asyncio
async def test_join_waits_for_longer_branch_path():
    """快支 a->join 与慢支 b->c->join：join 必须等 c 完成，不能在更短的超步
    里提前执行（删除入边 resolved 检查 → join 先跑、marker_c 缺失）。"""
    config_obj = config(
        [
            node("start"),
            node("a"),
            node("b"),
            node("c"),
            node("join"),
            node("out"),
        ],
        [
            edge("e1", "start", "a"),
            edge("e2", "start", "b"),
            edge("e3", "a", "join"),
            edge("e4", "b", "c"),
            edge("e5", "c", "join"),
            edge("e6", "join", "out"),
        ],
    )
    engine = StubEngine(config_obj, {"b": (0.10, False), "c": (0.0, False)})
    captured: dict[str, list[str]] = {}

    from app.services.workflow_engine import NodeExecutor

    class _JoinCapture(NodeExecutor):
        async def execute(self, state):
            capture = captured.setdefault("markers", [])
            capture.append(
                ",".join(sorted(k for k in state.get("context", {}) if k.startswith("marker_")))
            )
            return {"node_outputs": {self.node.id: {"ok": True}}}

    original_get_executor = engine.get_executor

    def get_executor(node_obj):
        if node_obj.id == "join":
            return _JoinCapture(node_obj, {})
        return original_get_executor(node_obj)

    engine.get_executor = get_executor  # type: ignore[method-assign]
    result = await engine.execute({})

    assert result["success"] is True
    assert captured["markers"] == ["marker_a,marker_b,marker_c,marker_start"], (
        f"join 未等待长分支: {captured['markers']}"
    )


@pytest.mark.asyncio
async def test_parallel_branch_timing_recorded_per_node():
    engine = StubEngine(
        _fanout_config(),
        {"a": (0.03, False), "b": (0.10, False)},
    )
    await engine.execute({})
    results = {r.node_id: r for r in engine.get_node_results()}
    assert results["a"].duration is not None
    assert results["b"].duration is not None
    assert results["b"].duration >= results["a"].duration

"""批次七十一 C：子流程（输入/输出映射、深度/环、失败/权限、预算合并）。

变异判别：
- 删除深度上限 → depth 用例红；
- 删除调用链环检测 → cycle 用例红；
- 删除子用量并入父预算 → budget 用例红（子流程烧穿父预算仍报成功）；
- 删除权限错误包装 → permission 用例红（错误信息不含权限语义）。
"""

from __future__ import annotations

from typing import Any

import pytest

from app.services.workflow_engine import WorkflowEngine
from tests.unit._batch71_helpers import config, edge, node


def _sub_config(max_tokens: int | None = None, max_cost_usd: float | None = None):
    return config(
        [
            node(
                "sub",
                "subworkflow",
                workflowId=2,
                version="latest",
                inputMapping={"query": "{{input.text}}"},
                outputMapping={"child_answer": "output"},
            ),
            node("out", "output"),
        ],
        [edge("e1", "sub", "out")],
        max_tokens=max_tokens,
        max_cost_usd=max_cost_usd,
    )


def _runner(result: dict[str, Any] | None = None, error: Exception | None = None):
    calls: list[dict[str, Any]] = []

    async def runner(workflow_id, version, child_input, **kwargs):
        calls.append(
            {
                "workflow_id": workflow_id,
                "version": version,
                "input": child_input,
                **kwargs,
            }
        )
        if error is not None:
            raise error
        return result or {
            "success": True,
            "execution_id": 77,
            "output": "child done",
            "context": {"child_ctx": True},
            "node_outputs": {},
            "tokens_used": 10,
            "cost_used": 0.01,
        }

    return runner, calls


@pytest.mark.asyncio
async def test_subworkflow_success_maps_input_and_output():
    runner, calls = _runner()
    engine = WorkflowEngine(_sub_config(), workflow_id=1)
    engine.set_subworkflow_runner(runner)

    result = await engine.execute({"text": "hello"})

    assert result["success"] is True, result
    assert calls and calls[0]["workflow_id"] == 2
    assert calls[0]["version"] == "latest"
    assert calls[0]["input"] == {"query": "hello"}
    assert calls[0]["chain"] == [1, 2]
    assert calls[0]["depth"] == 1
    node_result = {r.node_id: r for r in engine.get_node_results()}["sub"]
    assert node_result.status == "completed"
    assert node_result.output["node_outputs"]["sub"]["child_execution_id"] == 77
    assert node_result.output["node_outputs"]["sub"]["child_answer"] == "child done"
    assert result["context"]["child_answer"] == "child done"


@pytest.mark.asyncio
async def test_subworkflow_depth_limit_rejected(monkeypatch):
    from app.core.config import settings

    monkeypatch.setattr(settings, "WORKFLOW_MAX_SUBWORKFLOW_DEPTH", 5)
    runner, calls = _runner()
    engine = WorkflowEngine(_sub_config(), workflow_id=1, subworkflow_depth=5)
    engine.set_subworkflow_runner(runner)

    result = await engine.execute({})

    assert result["success"] is False
    assert "深度" in (result.get("error") or "")
    assert calls == [], "超过深度上限仍调用了子流程"


@pytest.mark.asyncio
async def test_subworkflow_cycle_detected():
    runner, calls = _runner()
    engine = WorkflowEngine(_sub_config(), workflow_id=2)
    engine.set_subworkflow_runner(runner)

    result = await engine.execute({})

    assert result["success"] is False
    assert "环" in (result.get("error") or "")
    assert calls == []


@pytest.mark.asyncio
async def test_subworkflow_failure_propagates_to_node_failure():
    runner, _ = _runner(result={"success": False, "execution_id": 9, "error": "child boom"})
    engine = WorkflowEngine(_sub_config(), workflow_id=1)
    engine.set_subworkflow_runner(runner)

    result = await engine.execute({})

    assert result["success"] is False
    assert "child boom" in (result.get("error") or "")
    node_result = {r.node_id: r for r in engine.get_node_results()}["sub"]
    assert node_result.status == "failed"


@pytest.mark.asyncio
async def test_subworkflow_permission_error_is_deterministic_failure():
    runner, _ = _runner(error=PermissionError("跨组织"))
    engine = WorkflowEngine(_sub_config(), workflow_id=1)
    engine.set_subworkflow_runner(runner)

    result = await engine.execute({})

    assert result["success"] is False
    assert "权限" in (result.get("error") or "")


@pytest.mark.asyncio
async def test_subworkflow_usage_merged_into_parent_budget():
    # 子流程返回 80 token；父预算 50 → 必须 fail-closed，不能各算各的。
    runner, _ = _runner(
        result={
            "success": True,
            "execution_id": 5,
            "output": "ok",
            "context": {},
            "tokens_used": 80,
            "cost_used": 0.0,
        }
    )
    engine = WorkflowEngine(_sub_config(max_tokens=50), workflow_id=1)
    engine.set_subworkflow_runner(runner)

    result = await engine.execute({})

    assert result["success"] is False
    assert "预算" in (result.get("error") or "")
    assert engine._tokens_used == 80

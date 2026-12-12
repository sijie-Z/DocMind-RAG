"""批次七十一 D：HITL 暂停 / checkpoint / 恢复 / 幂等副作用 / 取消。

变异判别：
- 删除审批节点拦截（直接执行 approval executor）→ after 在暂停前运行，pause 用例红；
- 恢复时忽略 checkpoint（重跑已 complete 节点）→ resume 用例红（calls 含 start）；
- 删除已完成节点结果复用 → side-effect-guard 用例红（executor 被再次调用）；
- 删除 cancel_check → cancel 用例红（after/out 继续执行）。
"""

from __future__ import annotations

import pytest

from app.services.workflow_engine import WorkflowCancelledError
from tests.unit._batch71_helpers import CountingEngine, config, edge, node


def _approval_config():
    return config(
        [
            node("start"),
            node("approval", "approval", reason="需要主管审批", timeoutSeconds=3600),
            node("after"),
            node("out", "output"),
        ],
        [
            edge("e1", "start", "approval"),
            edge("e2", "approval", "after"),
            edge("e3", "after", "out"),
        ],
    )


@pytest.mark.asyncio
async def test_approval_node_pauses_with_checkpoint_and_token():
    checkpoints: list[dict] = []

    async def record(checkpoint):
        checkpoints.append(checkpoint)

    engine = CountingEngine(_approval_config())
    engine.set_checkpoint_callback(record)

    result = await engine.execute({"text": "hello"})

    assert result["status"] == "paused"
    assert result["success"] is True, "暂停不是失败"
    assert result["paused"] is True
    assert result["pause"]["node_id"] == "approval"
    assert result["pause"]["reason"] == "需要主管审批"
    assert result["resume_token"]
    assert engine.paused is True
    # 暂停之前只执行了 start；approval 未执行、after/out 未执行。
    assert engine.calls == ["start"]
    assert {r.node_id for r in engine.get_node_results()} == {"start"}

    checkpoint = engine.last_checkpoint
    assert checkpoint["status"] == "paused"
    assert checkpoint["pending_approval"]["node_id"] == "approval"
    assert checkpoint["node_status"]["start"] == "completed"
    assert checkpoint["node_status"]["approval"] == "pending"
    assert checkpoint["node_status"]["after"] == "pending"
    assert checkpoint["state"]["context"]["marker_start"] is True
    assert [item["status"] for item in checkpoints] == ["running", "paused"]


@pytest.mark.asyncio
async def test_resume_approve_continues_without_reexecuting_completed_nodes():
    engine = CountingEngine(_approval_config())
    await engine.execute({})
    checkpoint = engine.last_checkpoint
    assert checkpoint is not None

    resumed = CountingEngine(
        _approval_config(),
        resume_checkpoint=checkpoint,
        approval_decision="approved",
        approval_comment="同意",
    )
    result = await resumed.execute({})

    assert result["success"] is True, result
    assert result["status"] == "completed"
    # start 不重跑；approval 由恢复决策合成（不调用执行器）；after/out 继续。
    assert resumed.calls == ["after", "out"]
    results = {r.node_id: r for r in resumed.get_node_results()}
    assert results["start"].status == "completed"
    assert results["approval"].status == "completed"
    assert results["approval"].output["node_outputs"]["approval"]["decision"] == "approved"
    assert results["after"].status == "completed"


@pytest.mark.asyncio
async def test_completed_node_outputs_are_replayed_not_reexecuted():
    """崩溃恢复（DB 节点运行记录比 checkpoint 新）也不得重复副作用。"""
    engine = CountingEngine(
        _approval_config(),
        completed_node_outputs={
            "start": {
                "node_outputs": {"start": {"ok": True}},
                "context": {"marker_start": True},
            }
        },
    )
    # 无 checkpoint 时 replay 也生效：start 被视为已完成，从 approval 开始。
    result = await engine.execute({})

    assert result["status"] == "paused"
    assert engine.calls == [], "已完成节点被重复执行"
    assert engine.last_checkpoint["state"]["context"]["marker_start"] is True
    assert engine.last_checkpoint["node_status"]["start"] == "completed"


@pytest.mark.asyncio
async def test_cancel_check_stops_execution_at_next_superstep():
    checks = {"count": 0}

    async def cancel_check():
        checks["count"] += 1
        if checks["count"] > 1:
            raise WorkflowCancelledError("用户取消")

    engine = CountingEngine(_approval_config())
    engine.set_cancel_check(cancel_check)

    result = await engine.execute({})

    assert result["status"] == "cancelled"
    assert result["cancelled"] is True
    assert engine.calls == ["start"], "取消后仍继续执行了后续节点"


@pytest.mark.asyncio
async def test_reject_is_terminal_at_service_layer():
    """引擎只处理 approve；reject 由 API 终态收口（批注在 API 用例覆盖）。"""
    from app.services.workflow_run_service import TERMINAL_STATUSES

    assert "rejected" in TERMINAL_STATUSES
    assert "paused" not in TERMINAL_STATUSES

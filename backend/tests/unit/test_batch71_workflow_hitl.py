"""批次七十一 D：HITL 暂停 / checkpoint / 恢复 / 幂等副作用 / 取消。

变异判别：
- 删除审批节点拦截（直接执行 approval executor）→ after 在暂停前运行，pause 用例红；
- 恢复时忽略 checkpoint（重跑已 complete 节点）→ resume 用例红（calls 含 start）；
- 删除已完成节点结果复用 → side-effect-guard 用例红（executor 被再次调用）；
- 删除 cancel_check → cancel 用例红（after/out 继续执行）。
"""

from __future__ import annotations

import time
from datetime import UTC, datetime

import pytest
from langchain_core.messages import HumanMessage

from app.core.config import settings
from app.services.workflow_engine import NodeExecutor, WorkflowCancelledError
from tests.unit._batch71_helpers import CountingEngine, StubEngine, config, edge, node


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
async def test_approval_node_pauses_with_checkpoint_and_token(monkeypatch):
    # 批次七十七：运行中 checkpoint 默认每 N 节点持久化；本用例钉住「完成节点
    # 后先有一次 running、暂停再有一次 paused」，因此把间隔设为 1。
    monkeypatch.setattr(settings, "WORKFLOW_CHECKPOINT_INTERVAL_NODES", 1)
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
    # 审批超时必须是时区感知 UTC：本地墙钟会让超时比较偏移 +8h。
    expires_at = datetime.fromisoformat(result["pause"]["expires_at"])
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=UTC)
    delta = (expires_at - datetime.now(UTC)).total_seconds()
    assert 3590 <= delta <= 3610, f"expires_at 不是 ~1h UTC: {delta}s"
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
async def test_resume_does_not_duplicate_completed_state_updates_or_message_dicts():
    """批准恢复：checkpoint 已含 start 增量时，DB node-run 回放不得再 merge。

    旧缺陷：resume 无条件把 DB state_updates 再 merge 一次 → messages 出现两条
    相同历史，且 DB JSON 的 dict 消息未还原为 HumanMessage，LLM 节点读到原始 dict。
    """
    config_obj = _approval_config()
    seen_messages: list[list[tuple[str, str]]] = []

    class MessageEngine(CountingEngine):
        def get_executor(self, node_obj: NodeExecutor) -> NodeExecutor:
            if node_obj.id == "start":
                engine_ref = self

                class _Start(NodeExecutor):
                    async def execute(self, state):
                        engine_ref.calls.append("start")
                        return {
                            "messages": [HumanMessage(content="hello")],
                            "node_outputs": {"start": {"ok": True}},
                            "context": {"marker_start": True},
                        }

                return _Start(node_obj, {})

            if node_obj.id == "after":

                class _After(NodeExecutor):
                    async def execute(self, state):
                        seen_messages.append(
                            [
                                (type(message).__name__, getattr(message, "content", ""))
                                for message in state.get("messages", [])
                            ]
                        )
                        return {
                            "node_outputs": {"after": {"ok": True}},
                            "context": {"marker_after": True},
                        }

                return _After(node_obj, {})
            return super().get_executor(node_obj)

    paused = MessageEngine(config_obj)
    await paused.execute({})
    checkpoint = paused.last_checkpoint
    assert checkpoint is not None

    # 模拟 DB 中 start 的 state_updates（JSON 化消息为 dict）。
    db_updates = {
        "start": {
            "messages": [{"type": "human", "content": "hello"}],
            "node_outputs": {"start": {"ok": True}},
            "context": {"marker_start": True},
        }
    }
    resumed = MessageEngine(
        config_obj,
        resume_checkpoint=checkpoint,
        approval_decision="approved",
        completed_node_outputs=db_updates,
    )
    result = await resumed.execute({})

    assert result["success"] is True, result
    assert seen_messages, "after 节点未执行"
    assert seen_messages[0] == [("HumanMessage", "hello")], (
        f"恢复后消息重复/类型漂移: {seen_messages[0]}"
    )


@pytest.mark.asyncio
async def test_initial_run_enforces_total_duration_timeout():
    """首跑也必须武装 deadline（旧实现仅 resume_checkpoint 时计算）。"""
    config_obj = config(
        [node("start"), node("slow"), node("after")],
        [edge("e1", "start", "slow"), edge("e2", "slow", "after")],
        timeout_seconds=1,
    )
    engine = StubEngine(config_obj, {"slow": (1.2, False)})
    result = await engine.execute({})

    assert result["success"] is False
    assert "时长" in (result.get("error") or ""), result
    assert engine.tracker.calls == ["start", "slow"], "超时后仍执行了 after"
    results = {item.node_id: item for item in engine.get_node_results()}
    assert results["slow"].status == "completed"


@pytest.mark.asyncio
async def test_heartbeat_refreshes_during_long_node(monkeypatch):
    """长节点执行期间必须周期性心跳，否则租约会被误判过期。"""
    from app.core.config import settings

    monkeypatch.setattr(settings, "WORKFLOW_RESUME_HEARTBEAT_SECONDS", 1)
    config_obj = config(
        [node("start"), node("slow"), node("out", "output")],
        [edge("e1", "start", "slow"), edge("e2", "slow", "out")],
    )
    engine = StubEngine(config_obj, {"slow": (2.4, False)})
    beats: list[float] = []

    async def heartbeat() -> None:
        beats.append(time.monotonic())

    engine.set_heartbeat_callback(heartbeat)
    result = await engine.execute({})

    assert result["success"] is True
    assert len(beats) >= 2, f"长节点期间心跳次数不足: {beats}"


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

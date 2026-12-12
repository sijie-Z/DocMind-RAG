"""批次七十一 A2：loop 节点驱动的有界循环（环只允许通过 loop 节点）。

变异判别：
- 删除 loop 出口选择（始终走 continue）→ 用例超步上限失败；
- 删除环内节点重置 → 第二轮不执行/死锁 → body 调用次数用例红。
"""

from __future__ import annotations

import pytest

from app.services.workflow_engine import NodeExecutor, WorkflowEngine
from tests.unit._batch71_helpers import StubExecutor, Tracker, config, edge, node


class LoopEngine(WorkflowEngine):
    def __init__(self, workflow_config, specs=None, **kwargs):
        super().__init__(workflow_config, **kwargs)
        self.specs = specs or {}
        self.tracker = Tracker()

    def get_executor(self, node_obj) -> NodeExecutor:
        if node_obj.type == "loop":
            return super().get_executor(node_obj)
        delay, fail = self.specs.get(node_obj.id, (0.0, False))
        return StubExecutor(node_obj, self.tracker, delay=delay, fail=fail)


def _loop_config(max_iterations: int):
    return config(
        [
            node("in", "input"),
            node("loop", "loop", maxIterations=max_iterations),
            node("body"),
            node("out", "output"),
        ],
        [
            edge("e1", "in", "loop"),
            edge("e2", "loop", "body", label="continue"),
            edge("e3", "loop", "out", label="exit"),
            edge("e4", "body", "loop"),
        ],
    )


@pytest.mark.asyncio
async def test_loop_runs_bounded_iterations_then_exits():
    engine = LoopEngine(_loop_config(3))
    result = await engine.execute({})

    assert result["success"] is True, result
    assert engine.tracker.calls.count("body") == 2, "continue 分支应执行 2 轮后 exit"
    assert "out" in engine.tracker.calls
    results = {r.node_id: r for r in engine.get_node_results()}
    assert results["loop"].status == "completed"
    assert results["loop"].attempt >= 3, "loop 节点应每轮重新执行"


@pytest.mark.asyncio
async def test_loop_with_limit_one_exits_immediately():
    engine = LoopEngine(_loop_config(1))
    result = await engine.execute({})
    assert result["success"] is True
    assert engine.tracker.calls.count("body") == 0
    assert "out" in engine.tracker.calls

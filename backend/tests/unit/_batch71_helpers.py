"""批次七十一测试公共桩：图构造器 + 可计数/延时/失败的节点执行器。"""

from __future__ import annotations

import asyncio
from typing import Any

from app.schemas.workflow import WorkflowConfig, WorkflowEdge, WorkflowNode
from app.services.workflow_engine import NodeExecutor, WorkflowEngine


def node(node_id: str, node_type: str = "transform", **data: Any) -> WorkflowNode:
    return WorkflowNode(id=node_id, type=node_type, data=dict(data), position={"x": 0, "y": 0})


def edge(
    edge_id: str,
    source: str,
    target: str,
    *,
    label: str | None = None,
    edge_type: str | None = None,
) -> WorkflowEdge:
    return WorkflowEdge(
        id=edge_id,
        source=source,
        target=target,
        label=label,
        edgeType=edge_type,
    )


def config(nodes: list[WorkflowNode], edges: list[WorkflowEdge], **kwargs: Any) -> WorkflowConfig:
    return WorkflowConfig(nodes=nodes, edges=edges, **kwargs)


class Tracker:
    """记录节点调用顺序与同时活跃数。"""

    def __init__(self) -> None:
        self.active = 0
        self.max_active = 0
        self.calls: list[str] = []

    def enter(self, node_id: str) -> None:
        self.active += 1
        self.max_active = max(self.max_active, self.active)

    def leave(self, node_id: str) -> None:
        self.active -= 1
        self.calls.append(node_id)


class StubExecutor(NodeExecutor):
    def __init__(
        self,
        node_obj: WorkflowNode,
        tracker: Tracker,
        *,
        delay: float = 0.0,
        fail: bool = False,
        context_updates: dict[str, Any] | None = None,
    ):
        super().__init__(node_obj, {})
        self.tracker = tracker
        self.delay = delay
        self.fail = fail
        self.context_updates = context_updates or {}

    async def execute(self, state):
        self.tracker.enter(self.node.id)
        try:
            await asyncio.sleep(self.delay)
            if self.fail:
                raise ValueError(f"boom-{self.node.id}")
            return {
                "node_outputs": {self.node.id: {"ok": True}},
                "context": {f"marker_{self.node.id}": True, **self.context_updates},
            }
        finally:
            self.tracker.leave(self.node.id)


class StubEngine(WorkflowEngine):
    """覆盖 get_executor；specs: node_id -> (delay, fail)。"""

    def __init__(self, workflow_config: WorkflowConfig, specs=None, **kwargs: Any):
        super().__init__(workflow_config, **kwargs)
        self.specs = specs or {}
        self.tracker = Tracker()

    def get_executor(self, node_obj: WorkflowNode) -> NodeExecutor:
        delay, fail = self.specs.get(node_obj.id, (0.0, False))
        return StubExecutor(node_obj, self.tracker, delay=delay, fail=fail)


class CountingEngine(WorkflowEngine):
    """不睡眠的计数引擎；用于暂停/恢复副作用断言。"""

    def __init__(self, workflow_config: WorkflowConfig, **kwargs: Any):
        super().__init__(workflow_config, **kwargs)
        self.calls: list[str] = []
        self.context_updates: dict[str, Any] = {}

    def get_executor(self, node_obj: WorkflowNode) -> NodeExecutor:
        calls = self.calls
        updates = self.context_updates

        class _Counting(NodeExecutor):
            async def execute(self, state):
                calls.append(node_obj.id)
                return {
                    "node_outputs": {node_obj.id: {"ok": True}},
                    "context": {f"marker_{node_obj.id}": True, **updates},
                }

        return _Counting(node_obj, {})

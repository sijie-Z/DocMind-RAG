"""批次七十一 A：工作流图校验（入口/终点/可达/环/边类型/并行 fan-out/上限）。

变异判别：
- 删除严格入口/终点校验 → 多入口/无终点用例红；
- 删除可达性检查 → 不可达节点用例红；
- 删除「环必须经过 loop」→ 非法环用例红；
- 把普通节点多出边重新解释为条件分支 → fan-out 用例红；
- 删除条件默认边唯一性/重复标签检查 → 相应用例红。
"""

from __future__ import annotations

import pytest

from app.schemas.workflow import WorkflowEdge, WorkflowNode
from app.services.workflow_graph import (
    WorkflowGraphValidationError,
    effective_edge_type,
    preflight_workflow_graph,
    validate_workflow_graph,
)
from tests.unit._batch71_helpers import config, edge, node


def _split(items):
    nodes = [item for item in items if isinstance(item, WorkflowNode)]
    edges = [item for item in items if isinstance(item, WorkflowEdge)]
    return nodes, edges


def _validate(*items, **kwargs):
    nodes, edges = _split(items)
    return validate_workflow_graph(config(nodes, edges, **kwargs))


def _issues(*items, **kwargs) -> list[str]:
    nodes, edges = _split(items)
    with pytest.raises(WorkflowGraphValidationError) as exc:
        validate_workflow_graph(config(nodes, edges, **kwargs))
    return exc.value.issues


class TestValidGraphs:
    def test_linear_graph(self):
        analysis = _validate(
            node("in", "input"),
            node("out", "output"),
            edge("e1", "in", "out"),
        )
        assert analysis.entry_id == "in"
        assert analysis.end_ids == ("out",)
        assert analysis.edge_types["e1"] == "normal"

    def test_parallel_fan_out_and_join_are_valid(self):
        analysis = _validate(
            node("start"),
            node("a"),
            node("b"),
            node("join"),
            node("out", "output"),
            edge("e1", "start", "a"),
            edge("e2", "start", "b"),
            edge("e3", "a", "join"),
            edge("e4", "b", "join"),
            edge("e5", "join", "out"),
        )
        assert analysis.entry_id == "start"
        assert len(analysis.outgoing["start"]) == 2
        assert len(analysis.incoming["join"]) == 2

    def test_condition_multiple_edges_with_default(self):
        _validate(
            node("in", "input"),
            node("cond", "condition"),
            node("a"),
            node("b"),
            edge("e1", "in", "cond"),
            edge("e2", "cond", "a", label="translate"),
            edge("e3", "cond", "b", label="default"),
        )

    def test_loop_cycle_with_exit_is_valid(self):
        analysis = _validate(
            node("in", "input"),
            node("loop", "loop", maxIterations=3),
            node("body"),
            node("out", "output"),
            edge("e1", "in", "loop"),
            edge("e2", "loop", "body", label="continue"),
            edge("e3", "loop", "out", label="exit"),
            edge("e4", "body", "loop"),
        )
        assert analysis.cycles

    def test_condition_edge_type_inferred_from_source(self):
        condition_edge = edge("e2", "cond", "a", label="translate")
        assert effective_edge_type(condition_edge, "condition") == "condition"
        assert effective_edge_type(condition_edge, "transform") == "normal"

    def test_preflight_allows_draft_with_unreachable_nodes(self):
        assert (
            preflight_workflow_graph(
                config(
                    [node("in", "input"), node("out", "output"), node("draft")],
                    [edge("e1", "in", "out")],
                )
            )
            is not None
        )
        assert preflight_workflow_graph(config([], [])) is None


class TestInvalidGraphs:
    def test_duplicate_node_ids_rejected(self):
        issues = _issues(node("a"), node("a", "output"))
        assert any("节点 ID 重复" in issue for issue in issues)

    def test_multiple_entries_rejected(self):
        issues = _issues(
            node("in1", "input"),
            node("in2", "input"),
            node("out", "output"),
            edge("e1", "in1", "out"),
            edge("e2", "in2", "out"),
        )
        assert any("恰好有一个起始节点" in issue for issue in issues)

    def test_no_end_rejected(self):
        issues = _issues(
            node("in", "input"),
            node("a"),
            edge("e1", "in", "a"),
            edge("e2", "a", "in"),
        )
        assert any("至少需要一个终点" in issue for issue in issues)

    def test_unreachable_node_rejected_in_strict_mode(self):
        # 用一个「合法 loop 环 + 环外出口」构成不可达分量：入口仍唯一，
        # 专门命中的是可达性检查（而不是多入口检查）。
        issues = _issues(
            node("in", "input"),
            node("out", "output"),
            node("a"),
            node("loop", "loop"),
            node("island_out", "output"),
            edge("e1", "in", "out"),
            edge("e2", "a", "loop"),
            edge("e3", "loop", "a", label="continue"),
            edge("e4", "loop", "island_out", label="exit"),
        )
        assert any("不可达" in issue for issue in issues)

    def test_cycle_without_loop_rejected(self):
        issues = _issues(
            node("in", "input"),
            node("a"),
            node("b"),
            node("out", "output"),
            edge("e1", "in", "a"),
            edge("e2", "a", "b"),
            edge("e3", "b", "a"),
            edge("e4", "b", "out"),
        )
        assert any("未经 loop 节点的环" in issue for issue in issues)

    def test_cycle_entered_through_non_loop_node_rejected(self):
        """环入口必须直接连 loop：从 body 进入会让 body 等待 loop 回边而死锁。"""
        issues = _issues(
            node("in", "input"),
            node("loop", "loop"),
            node("body"),
            node("out", "output"),
            edge("e1", "in", "body"),
            edge("e2", "body", "loop"),
            edge("e3", "loop", "body", label="continue"),
            edge("e4", "loop", "out", label="exit"),
        )
        assert any("环只能从 loop 节点进入" in issue for issue in issues)

    def test_loop_without_exit_rejected(self):
        issues = _issues(
            node("in", "input"),
            node("loop", "loop"),
            node("body"),
            edge("e1", "in", "loop"),
            edge("e2", "loop", "body", label="continue"),
            edge("e3", "body", "loop"),
        )
        assert any("没有环外出口" in issue for issue in issues)

    def test_self_loop_rejected(self):
        issues = _issues(
            node("in", "input"),
            node("a"),
            edge("e1", "in", "a"),
            edge("e2", "a", "a"),
        )
        assert any("自环" in issue for issue in issues)

    def test_condition_edge_from_normal_node_rejected(self):
        issues = _issues(
            node("in", "input"),
            node("a"),
            node("out", "output"),
            edge("e1", "in", "a"),
            edge("e2", "a", "out", edge_type="condition"),
        )
        assert any(
            "不是条件/路由/循环节点" in issue or "不能是 condition 边" in issue for issue in issues
        )

    def test_condition_duplicate_labels_and_defaults_rejected(self):
        issues = _issues(
            node("in", "input"),
            node("cond", "condition"),
            node("a"),
            node("b"),
            node("c"),
            edge("e1", "in", "cond"),
            edge("e2", "cond", "a", label="x"),
            edge("e3", "cond", "b", label="x"),
            edge("e4", "cond", "c", label="default"),
            edge("e5", "cond", "a", label="default"),
        )
        assert any("分支标签重复" in issue for issue in issues)
        assert any("多条 default" in issue for issue in issues)

    def test_dangling_edge_rejected(self):
        issues = _issues(
            node("in", "input"),
            node("out", "output"),
            edge("e1", "in", "missing"),
        )
        assert any("不存在的节点" in issue for issue in issues)

    def test_node_limit_enforced(self, monkeypatch):
        from app.core.config import settings

        monkeypatch.setattr(settings, "WORKFLOW_MAX_NODES", 2)
        issues = _issues(
            node("in", "input"),
            node("a"),
            node("out", "output"),
            edge("e1", "in", "a"),
            edge("e2", "a", "out"),
        )
        assert any("节点数" in issue for issue in issues)

    def test_depth_limit_enforced(self, monkeypatch):
        from app.core.config import settings

        monkeypatch.setattr(settings, "WORKFLOW_MAX_DEPTH", 3)
        issues = _issues(
            node("in", "input"),
            node("a"),
            node("b"),
            node("c"),
            node("out", "output"),
            edge("e1", "in", "a"),
            edge("e2", "a", "b"),
            edge("e3", "b", "c"),
            edge("e4", "c", "out"),
        )
        assert any("深度" in issue for issue in issues)

    def test_empty_graph_not_executable(self):
        issues = _issues()
        assert any("至少需要一个节点" in issue for issue in issues)

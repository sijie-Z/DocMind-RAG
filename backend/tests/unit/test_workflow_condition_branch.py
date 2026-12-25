"""工作流条件分支路由判别性测试（竞品对标修复）。

现状缺陷：`workflow_engine.make_router` 直接按 `edge.label` 匹配
condition_result/route_result，label 为 None 时在路由场景可 `.lower()` 崩溃；
无匹配则静默走第一个目标——条件分支看似配置成功、实际永远走同一支。

变异点：
- 把 resolve_conditional_target 改回「默认返回 tgts[0]」→ 用例 1/2 红；
- 去掉 route_result 与 edge.target 的匹配 → 用例 3 红；
- 去掉 None 安全处理 → 用例 4 红；
- 去掉 label.strip() → 空白包裹标签用例红；
- 条件节点失败时仍 fire condition 边（C5）→ E2E fail-closed 用例红；
- Transform 空字符串输出回退到 input.text 或 OutputNode 忽略 last_output → 串联用例红。
"""

from __future__ import annotations

import pytest

from app.services.workflow_engine import resolve_conditional_target


def _targets(*pairs):
    return [{"target": target, "label": label, "sourceHandle": None} for target, label in pairs]


class TestConditionalTargetResolution:
    def test_condition_result_matches_edge_label(self):
        targets = _targets(("n-default", "default"), ("n-translate", "translate"))
        state = {"context": {"condition_result": "translate"}}
        assert resolve_conditional_target(targets, state) == "n-translate"

    def test_no_match_fails_closed_instead_of_silent_first(self):
        # 没有 default 边、也没有任何 label 命中时，不能静默走第一条
        targets = _targets(("n-a", "alpha"), ("n-code", "code"))
        state = {"context": {"condition_result": "analyze"}}
        with pytest.raises(ValueError, match="条件分支"):
            resolve_conditional_target(targets, state)

    def test_route_result_can_match_edge_target(self):
        # RouterNodeExecutor 的 route_result 是 routes[].target（节点 id），
        # 不是条件名；必须能直接按目标 id 命中。
        targets = _targets(("n-a", None), ("n-b", None))
        state = {"context": {"route_result": "n-b"}}
        assert resolve_conditional_target(targets, state, "router") == "n-b"

    def test_stale_router_result_does_not_poison_downstream_condition(self):
        """评审 A 回归：Router 未命中产出 route_result="default" 残留在共享
        context；下一个 ConditionNode 产出 translate 时必须走 translate 分支，
        不能被残留的 default 抢走。"""
        targets = _targets(("n-default", "default"), ("n-translate", "translate"))
        state = {"context": {"route_result": "default", "condition_result": "translate"}}
        assert resolve_conditional_target(targets, state, "condition") == "n-translate"

    def test_stale_router_target_does_not_poison_downstream_condition(self):
        """更一般情形：Router 命中的节点 id 残留，也不能覆盖 Condition 结果。"""
        targets = _targets(("n-a", "alpha"), ("n-b", "beta"))
        state = {"context": {"route_result": "n-a", "condition_result": "beta"}}
        assert resolve_conditional_target(targets, state, "condition") == "n-b"

    def test_none_label_does_not_crash(self):
        # Router 场景：label 全为 None 时只按 edge.target 命中，不能 .lower() 崩溃
        targets = _targets(("n-a", None), ("n-b", None))
        state = {"context": {"route_result": "n-a", "condition_result": None}}
        assert resolve_conditional_target(targets, state, "router") == "n-a"

    def test_none_label_reaches_label_comparison_without_crash(self):
        """评审 B 变异 M4：恢复 label.lower() 会让 None label 崩溃。
        前一条 None 测试被 target 短路，这里强制走到 label 比较路径。"""
        targets = _targets(("n-a", None), ("n-b", "beta"))
        state = {"context": {"condition_result": "beta"}}
        assert resolve_conditional_target(targets, state, "condition") == "n-b"

    def test_explicit_default_edge_when_no_specific_match(self):
        targets = _targets(("n-default", "default"), ("n-code", "code"))
        state = {"context": {"condition_result": "unknown"}}
        assert resolve_conditional_target(targets, state) == "n-default"

    def test_stripped_edge_label_and_default_branch(self):
        """I7：与 workflow_graph._edge_label 一致，前后空白的边标签也能命中。"""
        targets = _targets(("n-true", " true "), ("n-default", " default "))
        assert (
            resolve_conditional_target(targets, {"context": {"condition_result": "true"}})
            == "n-true"
        )
        assert (
            resolve_conditional_target(targets, {"context": {"condition_result": "unknown"}})
            == "n-default"
        )


class TestConditionBranchEndToEnd:
    @pytest.mark.asyncio
    async def test_condition_expression_routes_dag_to_matching_branch(self):
        """Phase 1C 端到端判别性测试：input -> condition -> [true/false] -> output。"""
        from app.schemas.workflow import WorkflowConfig, WorkflowEdge, WorkflowNode
        from app.services.workflow_engine import WorkflowEngine

        config = WorkflowConfig(
            nodes=[
                WorkflowNode(
                    id="input_1", type="input", data={"prompt": ""}, position={"x": 0, "y": 0}
                ),
                WorkflowNode(
                    id="cond_1",
                    type="condition",
                    data={"condition": "'紧急' in text"},
                    position={"x": 200, "y": 0},
                ),
                WorkflowNode(
                    id="node_urgent",
                    type="transform",
                    data={
                        "transformType": "template",
                        "inputSource": "input",
                        "template": "URGENT:{{input.text}}",
                    },
                    position={"x": 400, "y": -80},
                ),
                WorkflowNode(
                    id="node_normal",
                    type="transform",
                    data={
                        "transformType": "template",
                        "inputSource": "input",
                        "template": "NORMAL:{{input.text}}",
                    },
                    position={"x": 400, "y": 80},
                ),
                WorkflowNode(id="output_1", type="output", data={}, position={"x": 600, "y": 0}),
            ],
            edges=[
                WorkflowEdge(id="e1", source="input_1", target="cond_1"),
                WorkflowEdge(id="e2", source="cond_1", target="node_urgent", label="true"),
                WorkflowEdge(id="e3", source="cond_1", target="node_normal", label="false"),
                WorkflowEdge(id="e4", source="node_urgent", target="output_1"),
                WorkflowEdge(id="e5", source="node_normal", target="output_1"),
            ],
        )

        urgent_res = await WorkflowEngine(config).execute({"text": "紧急故障"})
        assert urgent_res["success"] is True
        assert urgent_res["node_outputs"]["node_urgent"]["result"] == "URGENT:紧急故障"
        assert urgent_res["output"] == "URGENT:紧急故障"
        assert "node_normal" not in urgent_res["node_outputs"]

        normal_res = await WorkflowEngine(config).execute({"text": "普通咨询"})
        assert normal_res["success"] is True
        assert normal_res["node_outputs"]["node_normal"]["result"] == "NORMAL:普通咨询"
        assert normal_res["output"] == "NORMAL:普通咨询"
        assert "node_urgent" not in normal_res["node_outputs"]

    @pytest.mark.asyncio
    async def test_failed_condition_fails_closed_without_firing_branches(self):
        """C5 回归：default continue 策略下条件求值失败严禁同时激活 true/false 分支。"""
        from app.schemas.workflow import WorkflowConfig, WorkflowEdge, WorkflowNode
        from app.services.workflow_engine import WorkflowEngine

        config = WorkflowConfig(
            failure_strategy="continue",
            nodes=[
                WorkflowNode(
                    id="input_1", type="input", data={"prompt": ""}, position={"x": 0, "y": 0}
                ),
                WorkflowNode(
                    id="cond_1",
                    type="condition",
                    data={"condition": '"".__class__'},
                    position={"x": 200, "y": 0},
                ),
                WorkflowNode(
                    id="b_true",
                    type="transform",
                    data={
                        "transformType": "template",
                        "inputSource": "input",
                        "template": "TRUE",
                    },
                    position={"x": 400, "y": -80},
                ),
                WorkflowNode(
                    id="b_false",
                    type="transform",
                    data={
                        "transformType": "template",
                        "inputSource": "input",
                        "template": "FALSE",
                    },
                    position={"x": 400, "y": 80},
                ),
                WorkflowNode(id="output_1", type="output", data={}, position={"x": 600, "y": 0}),
            ],
            edges=[
                WorkflowEdge(id="e1", source="input_1", target="cond_1"),
                WorkflowEdge(id="e2", source="cond_1", target="b_true", label="true"),
                WorkflowEdge(id="e3", source="cond_1", target="b_false", label="false"),
                WorkflowEdge(id="e4", source="b_true", target="output_1"),
                WorkflowEdge(id="e5", source="b_false", target="output_1"),
            ],
        )

        res = await WorkflowEngine(config).execute({"text": "hello"})
        assert res["success"] is False
        assert "b_true" not in res["node_outputs"]
        assert "b_false" not in res["node_outputs"]
        assert "output_1" not in res["node_outputs"]

    @pytest.mark.asyncio
    async def test_chained_transform_empty_output_reaches_downstream_and_output_node(self):
        """I4/I5 回归：Transform1 返回空串时，下游 last 与 OutputNode 必须保留空串语义。"""
        from app.schemas.workflow import WorkflowConfig, WorkflowEdge, WorkflowNode
        from app.services.workflow_engine import WorkflowEngine

        config = WorkflowConfig(
            nodes=[
                WorkflowNode(
                    id="input_1", type="input", data={"prompt": ""}, position={"x": 0, "y": 0}
                ),
                WorkflowNode(
                    id="tf_1",
                    type="transform",
                    data={
                        "transformType": "regex_extract",
                        "inputSource": "last",
                        "pattern": r"\d+",
                    },
                    position={"x": 200, "y": 0},
                ),
                WorkflowNode(
                    id="tf_2",
                    type="transform",
                    data={
                        "transformType": "template",
                        "inputSource": "last",
                        "template": "got={{source}}",
                    },
                    position={"x": 400, "y": 0},
                ),
                WorkflowNode(id="output_1", type="output", data={}, position={"x": 600, "y": 0}),
            ],
            edges=[
                WorkflowEdge(id="e1", source="input_1", target="tf_1"),
                WorkflowEdge(id="e2", source="tf_1", target="tf_2"),
                WorkflowEdge(id="e3", source="tf_2", target="output_1"),
            ],
        )

        res = await WorkflowEngine(config).execute({"text": "no digits here"})
        assert res["success"] is True
        assert res["node_outputs"]["tf_1"]["result"] == ""
        assert res["node_outputs"]["tf_2"]["result"] == "got="
        assert res["output"] == "got="

    @pytest.mark.asyncio
    async def test_direct_empty_transform_output_preserved_by_output_node(self):
        """N-R2-4 / I5：Transform 直接连 OutputNode 返回空串时不得回退到旧消息或输入。"""
        from app.schemas.workflow import WorkflowConfig, WorkflowEdge, WorkflowNode
        from app.services.workflow_engine import WorkflowEngine

        config = WorkflowConfig(
            nodes=[
                WorkflowNode(
                    id="input_1", type="input", data={"prompt": ""}, position={"x": 0, "y": 0}
                ),
                WorkflowNode(
                    id="tf_1",
                    type="transform",
                    data={
                        "transformType": "regex_extract",
                        "inputSource": "last",
                        "pattern": r"\d+",
                    },
                    position={"x": 200, "y": 0},
                ),
                WorkflowNode(id="output_1", type="output", data={}, position={"x": 400, "y": 0}),
            ],
            edges=[
                WorkflowEdge(id="e1", source="input_1", target="tf_1"),
                WorkflowEdge(id="e2", source="tf_1", target="output_1"),
            ],
        )

        res = await WorkflowEngine(config).execute({"text": "no digits"})
        assert res["success"] is True
        assert res["node_outputs"]["tf_1"]["result"] == ""
        assert res["output"] == ""

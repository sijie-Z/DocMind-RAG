"""批次七十四：角色定义 + 依赖 DAG + 工具子集 + 上下文模式（纯静态语义）。

变异点：
- 删除深度/扇出校验 → 对应用例红；
- 去掉父白名单交集 → 工具越权用例红；
- isolated 误传父上下文 / shared 未标记只读 → 上下文用例红。
"""

from __future__ import annotations

import pytest

import app.agent.core_tools  # noqa: F401 — 注册 search/analysis 工具
import app.agent.tools  # noqa: F401 — 注册 delegation 等工具
from app.agent.multi_agent import (
    CONTEXT_ISOLATED,
    CONTEXT_SHARED,
    CONTEXT_SUMMARY,
    MAX_SUBAGENT_DEPTH,
    MAX_SUBAGENT_FANOUT,
    MultiAgentValidationError,
    SubagentRole,
    SubagentTaskNode,
    build_context_block,
    build_plan,
    effective_allowed_tools,
    parse_roles,
    parse_task_nodes,
)


def test_plan_dag_layers_and_parallel_ready_nodes():
    nodes = parse_task_nodes(
        [
            {"id": "a", "task": "A"},
            {"id": "b", "task": "B"},
            {"id": "c", "task": "C", "depends_on": ["a"]},
            {"id": "d", "task": "D", "depends_on": ["a", "b"]},
            {"id": "e", "task": "E", "depends_on": ["c", "d"]},
            {"id": "f", "task": "F"},
        ]
    )
    plan = build_plan(nodes)
    assert plan.depth == 3
    assert plan.fanout == 3
    assert plan.levels == (("a", "b", "f"), ("c", "d"), ("e",))
    assert plan.by_id["e"].depends_on == ("c", "d")


def test_plan_rejects_cycle_missing_dependency_and_duplicate_id():
    with pytest.raises(MultiAgentValidationError, match="依赖不存在的"):
        build_plan([SubagentTaskNode(id="a", task="A", depends_on=("ghost",))])
    with pytest.raises(MultiAgentValidationError, match="不能依赖自身"):
        build_plan([SubagentTaskNode(id="a", task="A", depends_on=("a",))])
    with pytest.raises(MultiAgentValidationError, match="重复"):
        build_plan([SubagentTaskNode(id="a", task="A"), SubagentTaskNode(id="a", task="B")])
    with pytest.raises(MultiAgentValidationError, match="环"):
        build_plan(
            [
                SubagentTaskNode(id="a", task="A", depends_on=("b",)),
                SubagentTaskNode(id="b", task="B", depends_on=("a",)),
            ]
        )


def test_plan_enforces_depth_and_fanout_bounds():
    chain = [SubagentTaskNode(id=f"n{index}", task="x") for index in range(5)]
    for index in range(1, 5):
        chain[index] = SubagentTaskNode(id=f"n{index}", task="x", depends_on=(f"n{index - 1}",))
    assert build_plan(chain[:MAX_SUBAGENT_DEPTH]).depth == MAX_SUBAGENT_DEPTH
    with pytest.raises(MultiAgentValidationError, match="深度"):
        build_plan(chain)

    wide = [SubagentTaskNode(id=f"w{index}", task="x") for index in range(9)]
    with pytest.raises(MultiAgentValidationError, match="扇出"):
        build_plan(wide[: MAX_SUBAGENT_FANOUT + 1])
    assert build_plan(wide[:MAX_SUBAGENT_FANOUT]).fanout == MAX_SUBAGENT_FANOUT


def test_role_tool_subset_never_escalates_parent_permissions():
    role = SubagentRole(
        name="researcher",
        allowed_tools=(
            "delegate_subtask",
            "execute_python",
            "search_knowledge_base",
            "web_search",
            "not_a_real_tool",
        ),
    )
    effective = effective_allowed_tools(role, None)
    assert "search_knowledge_base" in effective
    assert "web_search" in effective
    # 递归防护 + 权限不提升：委派工具/代码执行/未知工具一律剔除。
    assert "delegate_subtask" not in effective
    assert "execute_python" not in effective
    assert "not_a_real_tool" not in effective

    # 父运行组织白名单进一步收窄（角色声明不能突破父权限）。
    narrowed = effective_allowed_tools(role, ["search_knowledge_base"])
    assert narrowed == ["search_knowledge_base"]

    # 空 allowed_tools = 安全 universe ∩ 父白名单（默认子集）。
    default_role = SubagentRole(name="default")
    assert set(effective_allowed_tools(default_role, None)) >= {"search_knowledge_base"}
    assert effective_allowed_tools(default_role, []) == []


def test_context_modes_isolated_summary_shared():
    context = "父代理的机密背景 " * 300
    assert build_context_block(context, CONTEXT_ISOLATED) == ""

    summary = build_context_block(context, CONTEXT_SUMMARY)
    assert "父代理上下文摘要（只读）" in summary
    assert len(summary) <= 2_200
    assert "机密背景" in summary

    shared = build_context_block(context, CONTEXT_SHARED)
    assert "共享上下文（只读）" in shared
    assert "不得修改父代理" in shared
    assert "机密背景" in shared

    with pytest.raises(MultiAgentValidationError, match="context_mode"):
        build_context_block(context, "public")


def test_role_validation_defaults_and_rejects_bad_shapes():
    roles = parse_roles(
        [
            {"name": "writer"},
            {
                "name": "reviewer",
                "instructions": "审阅",
                "allowed_tools": ["web_search", "web_search"],
                "model": "m",
                "context_mode": "summary",
            },
        ]
    )
    assert roles[0].context_mode == CONTEXT_ISOLATED
    assert roles[1].allowed_tools == ("web_search",)
    assert roles[1].context_mode == CONTEXT_SUMMARY

    with pytest.raises(MultiAgentValidationError, match="context_mode"):
        parse_roles([{"name": "x", "context_mode": "public"}])
    with pytest.raises(MultiAgentValidationError, match="重复"):
        parse_roles([{"name": "x"}, {"name": "x"}])
    with pytest.raises(MultiAgentValidationError, match="allowed_tools"):
        parse_roles([{"name": "x", "allowed_tools": "web_search"}])
    with pytest.raises(MultiAgentValidationError, match="id 不合法"):
        parse_task_nodes([{"id": "../etc", "task": "x"}])

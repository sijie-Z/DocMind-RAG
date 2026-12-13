"""批次七十四：DAG 并行、角色工具/上下文、失败策略、取消传播（执行面）。

变异点：
- 忽略 depends_on 提前执行 → 依赖上下文/跳过用例红；
- 吞掉子任务失败 → continue/fail 用例红；
- 取消不传播 / 不落 cancelled → 取消用例红。
"""

from __future__ import annotations

import pytest
from sqlalchemy import select

import app.agent.core_tools  # noqa: F401 — 注册 search/analysis 工具（工具子集 universe）
import app.agent.tools  # noqa: F401 — 注册 delegation 等工具
from app.agent.multi_agent import (
    FAILURE_CONTINUE,
    FAILURE_FAIL,
    ChildExecutionResult,
    MultiAgentCancelledError,
    MultiAgentChildFailedError,
    MultiAgentOrchestrator,
    SubagentRole,
    SubagentTaskNode,
    build_plan,
)
from app.models.multi_agent import AgentSubagentRun

from ._batch74_helpers import FakeRunner, as_dicts, create_org, make_factory

pytestmark = pytest.mark.asyncio
ORG = 1


async def _rows(factory, parent="p-1"):
    async with factory() as db:
        return list(
            (
                await db.execute(
                    select(AgentSubagentRun).where(AgentSubagentRun.parent_run_id == parent)
                )
            )
            .scalars()
            .all()
        )


def _orch(factory, runner, **kwargs):
    return MultiAgentOrchestrator(
        parent_run_id="p-1",
        organization_id=ORG,
        user_id=None,
        session_factory=factory,
        runner=runner,
        **kwargs,
    )


async def test_parallel_ready_nodes_and_dependency_context(tmp_path):
    engine, factory = await make_factory(tmp_path / "parallel.db")
    await create_org(engine)
    try:
        runner = FakeRunner(delay=0.05)
        nodes = [
            SubagentTaskNode(id="a", task="A"),
            SubagentTaskNode(id="b", task="B"),
            SubagentTaskNode(id="c", task="C", depends_on=("a", "b")),
        ]
        result = await _orch(factory, runner).run(build_plan(nodes), [SubagentRole(name="default")])
        assert result.outcome == "completed"
        assert runner.peak >= 2, "无依赖节点必须并行"
        assert runner.started[:2] in (["a", "b"], ["b", "a"])
        assert runner.started[2] == "c", "依赖节点必须等待 a/b 完成"
        by_id = as_dicts(result)
        assert by_id["c"]["depth"] == 2
        ctx_specs = {spec.child_task_id: spec for spec in runner.specs}
        assert "依赖子任务结果" in ctx_specs["c"].context_block
        assert "result-a" in ctx_specs["c"].context_block
        assert "result-b" in ctx_specs["c"].context_block
    finally:
        await engine.dispose()


async def test_role_tool_subset_and_model_in_runner_spec(tmp_path):
    engine, factory = await make_factory(tmp_path / "roles.db")
    await create_org(engine)
    try:
        runner = FakeRunner()
        role = SubagentRole(
            name="researcher",
            instructions="只做检索",
            allowed_tools=("search_knowledge_base", "execute_python", "delegate_subtask"),
            model="role-model",
            context_mode="summary",
        )
        result = await _orch(
            factory,
            runner,
            parent_tool_whitelist=["search_knowledge_base", "execute_python"],
            parent_context="父背景",
            default_model="default-model",
        ).run(
            build_plan([SubagentTaskNode(id="a", task="A", role="researcher")]),
            [role],
        )
        spec = runner.specs[0]
        assert spec.allowed_tools == ("search_knowledge_base",), "工具必须取安全交集"
        assert "execute_python" not in spec.allowed_tools
        assert "delegate_subtask" not in spec.allowed_tools
        assert spec.model == "role-model"
        row = as_dicts(result)["a"]
        assert row["role"] == "researcher"
        assert row["context_mode"] == "summary"
    finally:
        await engine.dispose()


async def test_context_modes_isolated_summary_shared_in_specs(tmp_path):
    engine, factory = await make_factory(tmp_path / "context.db")
    await create_org(engine)
    try:
        runner = FakeRunner()
        roles = [
            SubagentRole(name="iso"),
            SubagentRole(name="sum", context_mode="summary"),
            SubagentRole(name="shared", context_mode="shared"),
        ]
        nodes = [
            SubagentTaskNode(id="i", task="I", role="iso"),
            SubagentTaskNode(id="s", task="S", role="sum"),
            SubagentTaskNode(id="h", task="H", role="shared"),
        ]
        await _orch(factory, runner, parent_context="父上下文机密内容").run(
            build_plan(nodes), roles
        )
        specs = {spec.child_task_id: spec for spec in runner.specs}
        assert specs["i"].context_block == "", "isolated 默认看不到父上下文"
        assert "父代理上下文摘要（只读）" in specs["s"].context_block
        assert "父上下文机密内容" in specs["s"].context_block
        assert "共享上下文（只读）" in specs["h"].context_block
        assert "不得修改父代理" in specs["h"].context_block
    finally:
        await engine.dispose()


async def test_child_failure_continue_policy_keeps_independent_branches(tmp_path):
    engine, factory = await make_factory(tmp_path / "continue.db")
    await create_org(engine)
    try:
        runner = FakeRunner(fail_nodes={"a"})
        nodes = [
            SubagentTaskNode(id="a", task="A"),
            SubagentTaskNode(id="b", task="B"),
            SubagentTaskNode(id="c", task="C", depends_on=("a",)),
        ]
        result = await _orch(factory, runner, failure_policy=FAILURE_CONTINUE).run(
            build_plan(nodes), [SubagentRole(name="default")]
        )
        by_id = as_dicts(result)
        assert result.outcome == "partial"
        assert by_id["a"]["status"] == "failed"
        assert by_id["a"]["error_type"] == "child_error"
        assert by_id["b"]["status"] == "completed", "独立分支继续"
        assert by_id["c"]["status"] == "skipped"
        assert by_id["c"]["error_type"] == "dependency_failed"
        assert result.failures == ["a"]
    finally:
        await engine.dispose()


async def test_child_failure_fail_policy_raises_and_skips_remainder(tmp_path):
    engine, factory = await make_factory(tmp_path / "fail.db")
    await create_org(engine)
    try:
        runner = FakeRunner(fail_nodes={"a"})
        nodes = [
            SubagentTaskNode(id="a", task="A"),
            SubagentTaskNode(id="c", task="C", depends_on=("a",)),
        ]
        with pytest.raises(MultiAgentChildFailedError) as exc_info:
            await _orch(factory, runner, failure_policy=FAILURE_FAIL).run(
                build_plan(nodes), [SubagentRole(name="default")]
            )
        assert exc_info.value.failed == ["a"]
        rows = await _rows(factory)
        statuses = {row.child_task_id: row.status for row in rows}
        assert statuses["a"] == "failed"
        assert statuses["c"] == "skipped"
    finally:
        await engine.dispose()


async def test_cancel_propagation_marks_unfinished_children_cancelled(tmp_path):
    engine, factory = await make_factory(tmp_path / "cancel.db")
    await create_org(engine)
    try:
        checks = {"count": 0}

        async def cancel_check() -> bool:
            checks["count"] += 1
            # 第一次（层级开始前）不取消；进入执行后取消在飞子任务。
            return checks["count"] > 1

        runner = FakeRunner(delay=2.0)
        nodes = [
            SubagentTaskNode(id="a", task="A"),
            SubagentTaskNode(id="b", task="B"),
            SubagentTaskNode(id="c", task="C", depends_on=("a", "b")),
        ]
        with pytest.raises(MultiAgentCancelledError):
            await _orch(factory, runner, cancel_check=cancel_check).run(
                build_plan(nodes), [SubagentRole(name="default")]
            )
        rows = await _rows(factory)
        statuses = {row.child_task_id: row.status for row in rows}
        assert set(statuses.values()) == {"cancelled"}, statuses
        assert all(row.error_type == "cancelled" for row in rows)
    finally:
        await engine.dispose()


async def test_child_result_error_field_marks_failed(tmp_path):
    """runner 以结果字段报错（而非抛异常）同样必须如实 FAILED，不得吞掉。"""
    engine, factory = await make_factory(tmp_path / "result_error.db")
    await create_org(engine)
    try:
        runner = FakeRunner(
            results={
                "a": ChildExecutionResult(
                    summary="partial",
                    tokens_in=3,
                    tokens_out=2,
                    error="child reported failure",
                )
            }
        )
        result = await _orch(factory, runner, failure_policy=FAILURE_CONTINUE).run(
            build_plan([SubagentTaskNode(id="a", task="A")]),
            [SubagentRole(name="default")],
        )
        by_id = as_dicts(result)
        assert by_id["a"]["status"] == "failed"
        assert by_id["a"]["error_type"] == "child_error"
        assert "child reported failure" in (by_id["a"]["error_message"] or "")
    finally:
        await engine.dispose()


async def test_completed_child_result_reused_without_rerun(tmp_path):
    engine, factory = await make_factory(tmp_path / "cancel2.db")
    await create_org(engine)
    try:
        runner = FakeRunner()
        nodes = [SubagentTaskNode(id="a", task="A")]
        plan = build_plan(nodes)
        roles = [SubagentRole(name="default")]
        first = await _orch(factory, runner).run(plan, roles)
        assert as_dicts(first)["a"]["status"] == "completed"
        calls_before = list(runner.started)
        second = await _orch(factory, runner).run(plan, roles)
        assert runner.started == calls_before, "completed 子任务不得重复执行"
        assert as_dicts(second)["a"]["summary"] == "result-a"
    finally:
        await engine.dispose()

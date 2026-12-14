"""批次八十 P1：多 Agent 恢复完整 DAG、终态围栏、快照与节点预算。

变异点：
- 启动不持久化完整计划 → 从未领取节点恢复用例 RED；
- outcome 只按已有行计算 → 崩溃/残缺 DAG 用例 RED；
- 终态围栏重新接受 ``lease_owner is None`` → 迟到写覆盖 completed 用例 RED；
- 跳过行不写 role/model/budget 快照 → 快照用例 RED；
- 不执行 per-node ``budget_tokens`` → 预算用例 RED。
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from app.agent.multi_agent import (
    ChildExecutionResult,
    MultiAgentOrchestrator,
    SubagentRole,
    SubagentTaskNode,
    build_plan,
    build_plan_from_rows,
)
from app.models.multi_agent import AgentSubagentRun

from ._batch74_helpers import FakeRunner, as_dicts, create_org, make_factory

pytestmark = pytest.mark.asyncio
ORG = 1


def _orch(factory, runner, **kwargs):
    kwargs.setdefault("user_id", None)
    return MultiAgentOrchestrator(
        parent_run_id="p-1",
        organization_id=ORG,
        session_factory=factory,
        runner=runner,
        **kwargs,
    )


async def _rows(factory):
    async with factory() as db:
        return list(
            (
                await db.execute(
                    select(AgentSubagentRun).where(AgentSubagentRun.parent_run_id == "p-1")
                )
            )
            .scalars()
            .all()
        )


async def test_crash_recovery_rebuilds_never_claimed_nodes(tmp_path):
    """节点在崩溃前从未被领取（旧实现无行）也必须能从持久计划恢复。"""
    engine, factory = await make_factory(tmp_path / "never_claimed.db")
    await create_org(engine)
    try:
        roles = [
            SubagentRole(name="r1", allowed_tools=("search_knowledge_base",)),
            SubagentRole(name="r2", context_mode="summary"),
        ]
        first_runner = FakeRunner()
        first = _orch(factory, first_runner)
        await first.run(build_plan([SubagentTaskNode(id="a", task="A", role="r1")]), roles)

        # 第二步计划包含 b；模拟崩溃发生在 b 被领取之前：直接让本层调度
        # 抛异常（row 已由 _ensure_plan_rows 预先持久化）。
        crash_runner = FakeRunner()
        crashing = _orch(factory, crash_runner)
        plan = build_plan(
            [
                SubagentTaskNode(id="a", task="A", role="r1"),
                SubagentTaskNode(id="b", task="B", role="r2", depends_on=("a",)),
            ]
        )

        async def _boom(_nodes):
            raise RuntimeError("crash before b is claimed")

        crashing._run_level = _boom  # type: ignore[method-assign]
        with pytest.raises(RuntimeError):
            await crashing.run(plan, roles)

        rows = await _rows(factory)
        row_b = next(row for row in rows if row.child_task_id == "b")
        assert row_b.status == "pending", "未领取节点必须以 pending 行持久化"
        assert row_b.role_json["name"] == "r2"
        assert row_b.model is None or isinstance(row_b.model, str)

        # 恢复：build_plan_from_rows 必须看到 b，且只重跑 b（a completed 复用）。
        nodes, recovered_roles = build_plan_from_rows(rows)
        assert {node.id for node in nodes} == {"a", "b"}, "恢复计划丢失未领取节点"
        recover_runner = FakeRunner()
        result = await _orch(factory, recover_runner).recover(nodes, recovered_roles)
        assert result.outcome == "completed"
        assert recover_runner.started == ["b"]
        by_id = as_dicts(result)
        assert by_id["a"]["status"] == "completed"
        assert by_id["b"]["status"] == "completed"
    finally:
        await engine.dispose()


async def test_terminal_fence_rejects_late_write_after_completion(tmp_path):
    """completed 行释放租约后，``lease_owner=None`` 不是迟到写者的通行证。"""
    engine, factory = await make_factory(tmp_path / "fence.db")
    await create_org(engine)
    try:
        node = SubagentTaskNode(id="a", task="A")
        roles = [SubagentRole(name="default")]
        await _orch(factory, FakeRunner()).run(build_plan([node]), roles)

        late_writer = _orch(factory, FakeRunner())
        await late_writer._mark_node_terminal(
            node, status="failed", error_type="late", error_message="late writer"
        )

        rows = await _rows(factory)
        assert len(rows) == 1
        assert rows[0].status == "completed", "迟到写者不得覆盖 completed"
        assert rows[0].error_type is None
    finally:
        await engine.dispose()


async def test_terminal_fence_requires_concrete_lease_owner(tmp_path):
    """终态 SQL 围栏：无主租约/他人活跃租约都不能被迟到写者改成终态。

    与 completed 用例不同，这里行是 ``running``，不会命中「已终态」早退；
    唯一防线是终态条件 UPDATE 的 ``lease_owner == self.owner_id``。删除该
    条件后两条行都会被写成 failed → 本用例 RED。
    """
    engine, factory = await make_factory(tmp_path / "lease_fence.db")
    await create_org(engine)
    try:
        now = datetime.now(UTC)
        async with factory() as db:
            db.add_all(
                [
                    AgentSubagentRun(
                        organization_id=ORG,
                        parent_run_id="p-1",
                        child_task_id="no-lease",
                        child_run_id="child-no-lease",
                        task="A",
                        status="running",
                        context_mode="isolated",
                        depth=1,
                        lease_owner=None,
                        lease_expires_at=None,
                        created_at=now,
                        updated_at=now,
                    ),
                    AgentSubagentRun(
                        organization_id=ORG,
                        parent_run_id="p-1",
                        child_task_id="foreign-lease",
                        child_run_id="child-foreign",
                        task="B",
                        status="running",
                        context_mode="isolated",
                        depth=1,
                        lease_owner="other-executor",
                        lease_expires_at=now + timedelta(minutes=5),
                        created_at=now,
                        updated_at=now,
                    ),
                ]
            )
            await db.commit()

        late_writer = _orch(factory, FakeRunner())
        await late_writer._mark_node_terminal(
            SubagentTaskNode(id="no-lease", task="A"),
            status="failed",
            error_type="late",
            error_message="late writer",
        )
        await late_writer._mark_node_terminal(
            SubagentTaskNode(id="foreign-lease", task="B"),
            status="failed",
            error_type="late",
            error_message="late writer",
        )

        rows = {row.child_task_id: row for row in await _rows(factory)}
        assert rows["no-lease"].status == "running"
        assert rows["no-lease"].lease_owner is None
        assert rows["no-lease"].error_type is None
        assert rows["foreign-lease"].status == "running"
        assert rows["foreign-lease"].lease_owner == "other-executor"
        assert rows["foreign-lease"].error_type is None
    finally:
        await engine.dispose()


async def test_skipped_node_snapshot_is_lossless_and_recoverable(tmp_path):
    """skipped 行必须带角色/模型/上下文/预算/依赖快照，恢复不得放宽工具面。"""
    engine, factory = await make_factory(tmp_path / "skipped.db")
    await create_org(engine)
    try:
        roles = [
            SubagentRole(name="r1"),
            SubagentRole(
                name="r2",
                allowed_tools=("search_knowledge_base",),
                model="model-r2",
                context_mode="summary",
            ),
        ]
        runner = FakeRunner(fail_nodes={"a"})
        nodes = [
            SubagentTaskNode(id="a", task="A", role="r1"),
            SubagentTaskNode(
                id="b",
                task="B",
                role="r2",
                depends_on=("a",),
                budget_tokens=7,
            ),
        ]
        result = await _orch(factory, runner).run(build_plan(nodes), roles)
        assert result.outcome == "partial"
        assert as_dicts(result)["b"]["status"] == "skipped"

        rows = await _rows(factory)
        row_b = next(row for row in rows if row.child_task_id == "b")
        assert row_b.role_json["name"] == "r2"
        assert row_b.role_json["allowed_tools"] == ["search_knowledge_base"]
        assert row_b.role_json["context_mode"] == "summary"
        assert row_b.model == "model-r2"
        assert row_b.budget_tokens == 7
        assert row_b.depends_on_json == ["a"]

        recovered_nodes, recovered_roles = build_plan_from_rows([row_b])
        role = next(item for item in recovered_roles if item.name == "r2")
        assert role.allowed_tools == ("search_knowledge_base",)
        assert recovered_nodes[0].budget_tokens == 7
    finally:
        await engine.dispose()


async def test_per_node_budget_is_enforced(tmp_path):
    """节点预算必须下传并复核；超预算子任务如实 failed/budget_exceeded。"""
    engine, factory = await make_factory(tmp_path / "node_budget.db")
    await create_org(engine)
    try:
        runner = FakeRunner(
            results={
                "a": ChildExecutionResult(
                    summary="too expensive", tokens_in=10, tokens_out=5, cost_usd=0.001
                )
            }
        )
        node = SubagentTaskNode(id="a", task="A", budget_tokens=10)
        result = await _orch(factory, runner).run(
            build_plan([node]), [SubagentRole(name="default")]
        )

        assert runner.specs and runner.specs[0].budget_tokens == 10
        by_id = as_dicts(result)
        assert by_id["a"]["status"] == "failed"
        assert by_id["a"]["error_type"] == "budget_exceeded"
        assert result.outcome == "partial"
    finally:
        await engine.dispose()


async def test_default_runner_passes_node_budget_into_child_config(monkeypatch):
    """默认 runner 必须把节点预算传给子代理循环（而不是只落库）。"""
    captured: dict = {}

    async def fake_delegate(**kwargs):
        captured.update(kwargs)
        if False:  # pragma: no cover — 空异步生成器
            yield None

    monkeypatch.setattr("app.agent.subagent.delegate_task", fake_delegate)
    orchestrator = MultiAgentOrchestrator(
        parent_run_id="p-1",
        organization_id=ORG,
        user_id=None,
        client=object(),
        runner=None,
    )
    from app.agent.multi_agent import SubagentRunSpec

    spec = SubagentRunSpec(
        parent_run_id="p-1",
        child_task_id="a",
        child_run_id="child-a",
        organization_id=ORG,
        user_id=None,
        role=SubagentRole(name="default"),
        task="A",
        context_block="",
        allowed_tools=(),
        model=None,
        session_id=None,
        workspace_access="none",
        internal_system_task=True,
        budget_tokens=123,
    )
    result = await orchestrator._default_runner(spec)
    assert result.summary
    assert captured["max_total_tokens"] == 123

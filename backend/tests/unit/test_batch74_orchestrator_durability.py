"""批次七十四：持久子任务 / 崩溃恢复 / 共享预算 / 成本归因。

变异点：
- 恢复时忽略 completed 行 → 重复副作用用例红；
- 预算耗尽后继续执行 / 不上报 budget_exhausted → 预算用例红；
- 子任务 token/cost 不归到父 run → 成本聚合用例红。
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta

import pytest
from sqlalchemy import select, update

import app.agent.core_tools  # noqa: F401
import app.agent.tools  # noqa: F401
from app.agent.multi_agent import (
    ChildExecutionResult,
    MultiAgentBudgetExceededError,
    MultiAgentCancelledError,
    MultiAgentOrchestrator,
    SubagentRole,
    SubagentTaskNode,
    build_plan,
    build_plan_from_rows,
)
from app.models.multi_agent import AgentSubagentRun
from app.models.token_usage import TokenUsageRecord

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


async def test_crash_recovery_reruns_running_and_reuses_completed(tmp_path):
    engine, factory = await make_factory(tmp_path / "recover.db")
    await create_org(engine)
    try:
        runner = FakeRunner()
        nodes = [
            SubagentTaskNode(id="a", task="A", role="r1"),
            SubagentTaskNode(id="b", task="B", role="r2", depends_on=("a",)),
        ]
        roles = [
            SubagentRole(name="r1", allowed_tools=("search_knowledge_base",)),
            SubagentRole(name="r2", context_mode="summary"),
        ]
        plan = build_plan(nodes)
        first = await _orch(factory, runner, parent_context="ctx").run(plan, roles)
        assert as_dicts(first)["b"]["status"] == "completed"
        # 模拟崩溃：b 行停留 running、结果未落盘。
        async with factory() as db:
            row = (
                await db.execute(
                    select(AgentSubagentRun).where(AgentSubagentRun.child_task_id == "b")
                )
            ).scalar_one()
            row.status = "running"
            row.result_summary = None
            await db.commit()
        runner.started.clear()
        rows = await _rows(factory)
        recovered_nodes, recovered_roles = build_plan_from_rows(rows)
        recovered_plan = build_plan(recovered_nodes)
        result = await _orch(factory, runner, parent_context="ctx").recover(
            recovered_plan.nodes, recovered_roles
        )
        assert runner.started == ["b"], "completed a 复用；running b 重跑"
        by_id = as_dicts(result)
        assert by_id["a"]["status"] == "completed"
        assert by_id["b"]["status"] == "completed"
        # role_json / depends_on_json / depth 快照可用于恢复。
        row_b = next(row for row in rows if row.child_task_id == "b")
        assert row_b.role_json["context_mode"] == "summary"
        assert row_b.depends_on_json == ["a"]
        assert row_b.depth == 2
    finally:
        await engine.dispose()


async def test_shared_budget_exhaustion_skips_remaining(tmp_path):
    engine, factory = await make_factory(tmp_path / "budget.db")
    await create_org(engine)
    try:
        runner = FakeRunner(
            results={"a": ChildExecutionResult(summary="A", tokens_in=10, tokens_out=5)}
        )
        nodes = [
            SubagentTaskNode(id="a", task="A"),
            SubagentTaskNode(id="b", task="B", depends_on=("a",)),
            SubagentTaskNode(id="c", task="C", depends_on=("a",)),
        ]
        result = await _orch(factory, runner, budget_tokens=15).run(
            build_plan(nodes), [SubagentRole(name="default")]
        )
        assert result.budget_exhausted is True
        by_id = as_dicts(result)
        assert by_id["a"]["status"] == "completed"
        assert by_id["b"]["status"] == "skipped"
        assert by_id["b"]["error_type"] == "budget_exceeded"
        assert by_id["c"]["status"] == "skipped"
        assert runner.started == ["a"], "预算耗尽后不得继续启动子任务"
    finally:
        await engine.dispose()


async def test_pre_exhausted_budget_raises_before_any_child(tmp_path):
    engine, factory = await make_factory(tmp_path / "budget_pre.db")
    await create_org(engine)
    try:
        first_runner = FakeRunner(
            results={"a": ChildExecutionResult(summary="A", tokens_in=40, tokens_out=20)}
        )
        nodes = [SubagentTaskNode(id="a", task="A")]
        plan = build_plan(nodes)
        roles = [SubagentRole(name="default")]
        await _orch(factory, first_runner).run(plan, roles)
        second_runner = FakeRunner()
        with pytest.raises(MultiAgentBudgetExceededError) as exc_info:
            await _orch(factory, second_runner, budget_tokens=50).run(plan, roles)
        assert exc_info.value.used == 60
        assert exc_info.value.budget == 50
        assert second_runner.started == [], "入口超预算不得启动任何子任务"
    finally:
        await engine.dispose()


async def test_child_cost_and_tokens_aggregate_to_parent_run(tmp_path):
    engine, factory = await make_factory(tmp_path / "cost.db")
    await create_org(engine)
    try:
        runner = FakeRunner(
            results={
                "a": ChildExecutionResult(
                    summary="A", tokens_in=100, tokens_out=50, cost_usd=0.002, model="m-a"
                ),
                "b": ChildExecutionResult(
                    summary="B", tokens_in=10, tokens_out=5, cost_usd=0.001, model="m-b"
                ),
            }
        )
        nodes = [SubagentTaskNode(id="a", task="A"), SubagentTaskNode(id="b", task="B")]
        result = await _orch(factory, runner, user_id=1, audit_enabled=False).run(
            build_plan(nodes), [SubagentRole(name="default")]
        )
        by_id = as_dicts(result)
        assert by_id["a"]["tokens_in"] == 100
        assert by_id["a"]["tokens_out"] == 50
        assert by_id["a"]["cost_usd"] == pytest.approx(0.002)
        assert by_id["a"]["model"] == "m-a"
        async with factory() as db:
            usages = list(
                (
                    await db.execute(
                        select(TokenUsageRecord).where(TokenUsageRecord.organization_id == ORG)
                    )
                )
                .scalars()
                .all()
            )
        assert len(usages) == 2
        assert {usage.task_id for usage in usages} == {"p-1"}, "子任务用量归到父 run"
        assert {usage.source for usage in usages} == {"subagent"}
        assert all(usage.feature.startswith("subagent:") for usage in usages)
        assert sum(usage.input_tokens for usage in usages) == 110
        assert sum(usage.output_tokens for usage in usages) == 55
        assert sum(float(usage.cost_usd or 0) for usage in usages) == pytest.approx(0.003)
    finally:
        await engine.dispose()


async def test_failure_usage_is_still_reported(tmp_path):
    engine, factory = await make_factory(tmp_path / "failed_cost.db")
    await create_org(engine)
    try:
        runner = FakeRunner(
            results={
                "a": ChildExecutionResult(
                    summary="", tokens_in=7, tokens_out=3, cost_usd=0.0001, error="boom"
                )
            }
        )
        result = await _orch(factory, runner, user_id=1, audit_enabled=False).run(
            build_plan([SubagentTaskNode(id="a", task="A")]),
            [SubagentRole(name="default")],
        )
        by_id = as_dicts(result)
        assert by_id["a"]["status"] == "failed"
        assert by_id["a"]["total_tokens"] == 10
        async with factory() as db:
            usages = list((await db.execute(select(TokenUsageRecord))).scalars().all())
        assert len(usages) == 1, "失败子任务已发生的用量也要记账"
    finally:
        await engine.dispose()


async def test_duplicate_completed_rows_are_not_reinserted(tmp_path):
    engine, factory = await make_factory(tmp_path / "unique.db")
    await create_org(engine)
    try:
        runner = FakeRunner()
        nodes = [SubagentTaskNode(id="a", task="A")]
        plan = build_plan(nodes)
        roles = [SubagentRole(name="default")]
        await _orch(factory, runner).run(plan, roles)
        await _orch(factory, runner).run(plan, roles)
        rows = await _rows(factory)
        assert len(rows) == 1, "(parent_run_id, child_task_id) 必须唯一"
    finally:
        await engine.dispose()


async def test_usage_recorded_when_runner_raises(tmp_path):
    """评审 F3：runner 抛异常前已发生的用量必须落 FAILED 行与用量记录。"""
    engine, factory = await make_factory(tmp_path / "usage_exc.db")
    await create_org(engine)
    try:

        async def runner(spec):
            spec.usage_sink["usage_by_model"] = {"m-exc": (7, 3)}
            raise RuntimeError("boom after usage")

        result = await _orch(factory, runner, user_id=1, audit_enabled=False).run(
            build_plan([SubagentTaskNode(id="a", task="A")]),
            [SubagentRole(name="default")],
        )
        by_id = as_dicts(result)
        assert by_id["a"]["status"] == "failed"
        assert by_id["a"]["tokens_in"] == 7
        assert by_id["a"]["tokens_out"] == 3
        assert by_id["a"]["model"] == "m-exc"
        row = (await _rows(factory))[0]
        assert row.tokens_in == 7 and row.tokens_out == 3
        assert float(row.cost_usd or 0) > 0
        async with factory() as db:
            usages = list((await db.execute(select(TokenUsageRecord))).scalars().all())
        assert len(usages) == 1
        assert usages[0].task_id == "p-1"
        assert usages[0].input_tokens == 7 and usages[0].output_tokens == 3
    finally:
        await engine.dispose()


async def test_usage_recorded_when_child_cancelled(tmp_path):
    """评审 F3：取消前已发生的子任务用量同样落 CANCELLED 行与用量记录。"""
    engine, factory = await make_factory(tmp_path / "usage_cancel.db")
    await create_org(engine)
    try:
        checks = {"n": 0}
        started: list[str] = []

        async def cancel_check() -> bool:
            checks["n"] += 1
            # 前两次（层级开始 + 首个 0.25s 轮询）不取消，确保 runner 已开始
            # 并写入用量槽；第三次轮询再取消。
            return checks["n"] >= 3

        async def runner(spec):
            started.append(spec.child_task_id)
            spec.usage_sink["usage_by_model"] = {"m-cancel": (5, 2)}
            await asyncio.sleep(3.0)
            return ChildExecutionResult(summary="late")

        with pytest.raises(MultiAgentCancelledError):
            await _orch(
                factory, runner, user_id=1, cancel_check=cancel_check, audit_enabled=False
            ).run(
                build_plan([SubagentTaskNode(id="a", task="A")]),
                [SubagentRole(name="default")],
            )
        assert started == ["a"], "runner 必须在取消前已开始"
        row = (await _rows(factory))[0]
        assert row.status == "cancelled"
        assert row.tokens_in == 5 and row.tokens_out == 2
        assert row.lease_owner is None and row.lease_expires_at is None
        async with factory() as db:
            usages = list((await db.execute(select(TokenUsageRecord))).scalars().all())
        assert len(usages) == 1
        assert usages[0].task_id == "p-1"
    finally:
        await engine.dispose()


async def test_recover_skips_active_lease_and_reclaims_stale(tmp_path):
    """评审 F4：恢复只领取租约为空/已过期的行；活跃租约不得重复执行。"""
    engine, factory = await make_factory(tmp_path / "lease.db")
    await create_org(engine)
    try:
        now = datetime.utcnow()
        async with factory() as db:
            db.add(
                AgentSubagentRun(
                    organization_id=ORG,
                    parent_run_id="p-1",
                    child_task_id="a",
                    child_run_id="child-a",
                    role="default",
                    role_json={"name": "default"},
                    task="A",
                    status="running",
                    context_mode="isolated",
                    depth=1,
                    lease_owner="other-worker",
                    lease_expires_at=now + timedelta(seconds=60),
                    created_at=now,
                    updated_at=now,
                )
            )
            await db.commit()
        rows = await _rows(factory)
        nodes, roles = build_plan_from_rows(rows)
        first_runner = FakeRunner()
        first = await _orch(factory, first_runner).recover(nodes, roles)
        assert first_runner.started == [], "活跃租约不得被恢复执行"
        assert first.outcome == "partial"
        row = (await _rows(factory))[0]
        assert row.status == "running" and row.lease_owner == "other-worker"

        async with factory() as db:
            await db.execute(
                update(AgentSubagentRun)
                .where(AgentSubagentRun.child_task_id == "a")
                .values(lease_expires_at=datetime.utcnow() - timedelta(seconds=1))
            )
            await db.commit()
        rows = await _rows(factory)
        nodes, roles = build_plan_from_rows(rows)
        second_runner = FakeRunner()
        second = await _orch(factory, second_runner).recover(nodes, roles)
        assert second_runner.started == ["a"], "过期租约恢复必须重跑"
        assert as_dicts(second)["a"]["status"] == "completed"
        row = (await _rows(factory))[0]
        assert row.lease_owner is None and row.lease_expires_at is None
    finally:
        await engine.dispose()


async def test_concurrent_orchestrators_do_not_duplicate_child_execution(tmp_path):
    """评审 F4：两个执行者并发跑同一父 run，每个子任务只执行一次。"""
    engine, factory = await make_factory(tmp_path / "concurrent.db")
    await create_org(engine)
    try:
        runner = FakeRunner(delay=0.15)
        nodes = [SubagentTaskNode(id="a", task="A"), SubagentTaskNode(id="b", task="B")]
        plan = build_plan(nodes)
        roles = [SubagentRole(name="default")]
        first, second = await asyncio.gather(
            _orch(factory, runner).run(plan, roles),
            _orch(factory, runner).run(plan, roles),
            return_exceptions=True,
        )
        assert not isinstance(first, Exception), first
        assert not isinstance(second, Exception), second
        assert sorted(runner.started) == ["a", "b"], "并发恢复不得重复执行子任务"
        rows = await _rows(factory)
        assert {row.child_task_id for row in rows} == {"a", "b"}
        assert {row.status for row in rows} == {"completed"}
    finally:
        await engine.dispose()

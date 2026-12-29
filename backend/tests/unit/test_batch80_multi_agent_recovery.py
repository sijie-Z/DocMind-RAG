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


# ── Phase 2C: 原子共享预算预扣与释放 ────────────────────────────────────────


async def test_parallel_explicit_budget_prevents_toctou_overspend(tmp_path):
    """变异点：
    - 移除 _budget_lock / _reserved_tokens 预扣 → 3 个并发节点全部以 60 放行（总额 180 > 100，红）；
    - remaining=0 时仍返回 max(1, 0)=1 → 第 3 个节点不被跳过（红）。
    """
    import asyncio

    engine, factory = await make_factory(tmp_path / "atomic_explicit.db")
    await create_org(engine)
    try:
        entered = 0
        both_entered = asyncio.Event()
        third_skipped = asyncio.Event()
        release = asyncio.Event()
        seen_budgets: dict[str, int | None] = {}

        async def barrier_runner(spec):
            nonlocal entered
            seen_budgets[spec.child_task_id] = spec.budget_tokens
            entered += 1
            if entered >= 2:
                both_entered.set()
            await release.wait()
            return ChildExecutionResult(
                summary=f"ok:{spec.child_task_id}", tokens_in=30, tokens_out=10
            )

        orch = _orch(factory, barrier_runner, budget_tokens=100)
        orig_skip = orch._skip_node

        async def _tracking_skip(node, **kw):
            await orig_skip(node, **kw)
            third_skipped.set()

        orch._skip_node = _tracking_skip  # type: ignore[method-assign]
        nodes = [
            SubagentTaskNode(id="a", task="A", budget_tokens=60),
            SubagentTaskNode(id="b", task="B", budget_tokens=60),
            SubagentTaskNode(id="c", task="C", budget_tokens=60),
        ]
        run_task = asyncio.create_task(orch.run(build_plan(nodes), [SubagentRole(name="default")]))
        await asyncio.wait_for(both_entered.wait(), timeout=2.0)
        await asyncio.wait_for(third_skipped.wait(), timeout=2.0)
        release.set()
        result = await asyncio.wait_for(run_task, timeout=5.0)

        assert len(seen_budgets) == 2, f"只能放行 2 个并发节点，实际 {seen_budgets}"
        assert sorted(seen_budgets.values()) == [40, 60], (
            f"共享预算 100 下两节点预扣应为 [40, 60]，实际 {seen_budgets}"
        )
        by_id = as_dicts(result)
        skipped = [nid for nid, item in by_id.items() if item["status"] == "skipped"]
        assert len(skipped) == 1
        assert by_id[skipped[0]]["error_type"] == "budget_exceeded"
        assert orch._reserved_tokens == 0, "收尾后预扣账本必须归零"
    finally:
        await engine.dispose()


async def test_parallel_unbounded_and_mixed_budget_splits(tmp_path):
    """变异点：
    - budget_tokens=None 返回 None → seen_budgets 含 None（红）；
    - 3 路均分余数错误 → 1000 != [333, 333, 334]（红）；
    - 未释放未用预扣 → 第二层拿不到剩余额度（红）；
    - 混合 bounded+unbounded 时 unbounded 吃掉 explicit 兄弟池 → bounded 被跳过（红）。
    """
    import asyncio

    engine, factory = await make_factory(tmp_path / "atomic_unbounded.db")
    await create_org(engine)
    try:
        # 1) 3-way unbounded split 1000 → 333/333/334 + unused release to level 2
        seen_3: dict[str, int | None] = {}
        entered_3 = 0
        all_3_entered = asyncio.Event()
        release_3 = asyncio.Event()

        async def runner_3(spec):
            nonlocal entered_3
            seen_3[spec.child_task_id] = spec.budget_tokens
            if spec.child_task_id in ("a", "b", "c"):
                entered_3 += 1
                if entered_3 >= 3:
                    all_3_entered.set()
                await release_3.wait()
            return ChildExecutionResult(
                summary=f"ok:{spec.child_task_id}", tokens_in=10, tokens_out=10
            )

        orch = _orch(factory, runner_3, budget_tokens=1000)
        nodes = [
            SubagentTaskNode(id="a", task="A", budget_tokens=None),
            SubagentTaskNode(id="b", task="B", budget_tokens=None),
            SubagentTaskNode(id="c", task="C", budget_tokens=None),
            SubagentTaskNode(id="d", task="D", depends_on=("a", "b", "c"), budget_tokens=None),
        ]
        t = asyncio.create_task(orch.run(build_plan(nodes), [SubagentRole(name="default")]))
        await asyncio.wait_for(all_3_entered.wait(), timeout=2.0)
        release_3.set()
        result = await asyncio.wait_for(t, timeout=5.0)
        assert result.outcome == "completed"
        assert sorted(seen_3[k] for k in ("a", "b", "c")) == [333, 333, 334]
        assert seen_3["d"] == 940
        assert orch._reserved_tokens == 0

        # 2) Mixed bounded + unbounded in the same level: explicit siblings never starved
        seen_m: dict[str, int | None] = {}
        entered_m = 0
        all_entered_m = asyncio.Event()

        async def _runner_mixed(spec):
            nonlocal entered_m
            seen_m[spec.child_task_id] = spec.budget_tokens
            entered_m += 1
            if entered_m == 3:
                all_entered_m.set()
            await asyncio.wait_for(all_entered_m.wait(), timeout=2.0)
            return ChildExecutionResult(summary="ok", tokens_in=5, tokens_out=5)

        orch_m = _orch(factory, _runner_mixed, budget_tokens=1000)
        orch_m.parent_run_id = "p-mixed"
        mixed_nodes = [
            SubagentTaskNode(id="u1", task="U1", budget_tokens=None),
            SubagentTaskNode(id="b1", task="B1", budget_tokens=400),
            SubagentTaskNode(id="b2", task="B2", budget_tokens=400),
        ]
        res_m = await orch_m.run(build_plan(mixed_nodes), [SubagentRole(name="default")])
        assert res_m.outcome == "completed"
        assert seen_m["u1"] == 200
        assert seen_m["b1"] == 400 and seen_m["b2"] == 400
        assert orch_m._reserved_tokens == 0
    finally:
        await engine.dispose()


async def _record_and_ok(spec, sink):
    sink[spec.child_task_id] = spec.budget_tokens
    return ChildExecutionResult(summary="ok", tokens_in=5, tokens_out=5)


async def test_try_reserve_zero_remaining_and_node_zero_budget(tmp_path):
    """变异点：
    - _try_reserve_budget 放行 remaining=0 → allowed=True（红）；
    - node.budget_tokens=0 未拦截 → 放行（红）。
    """
    engine, factory = await make_factory(tmp_path / "zero_rem.db")
    await create_org(engine)
    try:
        orch = _orch(factory, FakeRunner(), budget_tokens=50)
        orch._used_tokens = 50
        assert await orch._try_reserve_budget(
            SubagentTaskNode(id="a", task="A", budget_tokens=30)
        ) == (False, 0, 0)
        assert await orch._try_reserve_budget(
            SubagentTaskNode(id="b", task="B", budget_tokens=None)
        ) == (False, 0, 0)
        assert (
            orch._effective_child_budget(SubagentTaskNode(id="a", task="A", budget_tokens=30)) == 0
        )
        orch._used_tokens = 0
        assert await orch._try_reserve_budget(
            SubagentTaskNode(id="z", task="Z", budget_tokens=0)
        ) == (False, 0, 0)
        # budget_tokens=0（不限制父共享预算）仍正常放行
        unlim = _orch(factory, FakeRunner(), budget_tokens=0)
        assert await unlim._try_reserve_budget(
            SubagentTaskNode(id="u", task="U", budget_tokens=None)
        ) == (True, None, 0)
    finally:
        await engine.dispose()


async def test_budget_single_settlement_with_inflight_sibling_and_db_error(tmp_path):
    """变异点：
    - 删除任意一处 budget_settled = True → 重复释放会扣减在飞兄弟预扣（_reserved_tokens != 50）或重复计入 _used_tokens（红）；
    - _mark_node_terminal 抛 DB 异常时未保留 spent_tokens → _used_tokens 丢账为 0（红）。
    """
    import asyncio

    engine, factory = await make_factory(tmp_path / "single_settle.db")
    await create_org(engine)
    try:
        expected_used = {
            "completed": 20,
            "exception": 20,
            "result_error": 20,
            "over_budget": 60,
            "lease_skip": 10,
            "cancelled": 10,
        }

        async def _assert_sibling_unaffected(case_name: str, mode: str):
            sibling_entered = asyncio.Event()
            release_sibling = asyncio.Event()
            observed_reserved: dict[str, int] = {}

            async def runner(spec):
                if spec.child_task_id == "hold":
                    sibling_entered.set()
                    await release_sibling.wait()
                    return ChildExecutionResult(summary="ok", tokens_in=5, tokens_out=5)
                await sibling_entered.wait()
                if mode == "exception":
                    spec.usage_sink["usage_by_model"] = {"m": (7, 3)}
                    raise RuntimeError("boom")
                if mode == "cancelled":
                    spec.usage_sink["usage_by_model"] = {"m": (6, 4)}
                    raise asyncio.CancelledError()
                if mode == "result_error":
                    return ChildExecutionResult(error="child err", tokens_in=6, tokens_out=4)
                if mode == "over_budget":
                    return ChildExecutionResult(summary="big", tokens_in=30, tokens_out=20)
                return ChildExecutionResult(summary="ok", tokens_in=5, tokens_out=5)

            orch = _orch(factory, runner, budget_tokens=200)
            orch.parent_run_id = f"p-{case_name}"
            nodes = [
                SubagentTaskNode(id="hold", task="H", budget_tokens=50),
                SubagentTaskNode(id="probe", task="P", budget_tokens=40),
            ]
            if mode == "lease_skip":
                orig_upsert = orch._upsert_running

                async def _skip_probe(node, role):
                    if node.id == "probe":
                        await sibling_entered.wait()
                        return None
                    return await orig_upsert(node, role)

                orch._upsert_running = _skip_probe  # type: ignore[method-assign]

            # 安装 hook 必须早于启动 orch.run，避免竞态窗口。
            orig_settle = orch._settle_budget
            probe_done = asyncio.Event()

            async def _watch_settle(reserved, actual):
                await orig_settle(reserved, actual)
                if reserved == 40:
                    probe_done.set()

            orch._settle_budget = _watch_settle  # type: ignore[method-assign]
            task = asyncio.create_task(orch.run(build_plan(nodes), [SubagentRole(name="default")]))
            await asyncio.wait_for(sibling_entered.wait(), timeout=2.0)
            if mode != "cancelled":
                await asyncio.wait_for(probe_done.wait(), timeout=3.0)
                await asyncio.sleep(0.02)
                observed_reserved["after_probe"] = orch._reserved_tokens
                release_sibling.set()
                await asyncio.wait_for(task, timeout=5.0)
                assert observed_reserved["after_probe"] == 50, (
                    f"{case_name}: 兄弟 hold 预扣 50 被错误双释放（实测 {observed_reserved['after_probe']}）"
                )
            else:
                with pytest.raises(asyncio.CancelledError):
                    await asyncio.wait_for(task, timeout=3.0)
            assert orch._reserved_tokens == 0, f"{case_name}: 收尾后 _reserved_tokens 必须归零"
            assert orch._used_tokens == expected_used[case_name], (
                f"{case_name}: _used_tokens 异常（实测 {orch._used_tokens}，预期 {expected_used[case_name]}）"
            )

        for name in (
            "completed",
            "exception",
            "result_error",
            "over_budget",
            "lease_skip",
            "cancelled",
        ):
            await _assert_sibling_unaffected(name, name)

        # _mark_node_terminal 抛 DB 异常时仍必须在 finally 计入 spent_tokens。
        orch_db = _orch(
            factory,
            lambda _spec: asyncio.sleep(
                0, result=ChildExecutionResult(summary="ok", tokens_in=12, tokens_out=8)
            ),
            budget_tokens=100,
        )
        orch_db.parent_run_id = "p-db-err"

        async def _db_boom(*_a, **_kw):
            raise RuntimeError("db write failed")

        orch_db._mark_node_terminal = _db_boom  # type: ignore[method-assign]
        with pytest.raises(RuntimeError, match="db write failed"):
            await orch_db.run(
                build_plan([SubagentTaskNode(id="d1", task="D", budget_tokens=40)]),
                [SubagentRole(name="default")],
            )
        assert orch_db._reserved_tokens == 0
        assert orch_db._used_tokens == 20, "DB 收尾失败不得丢弃已消耗的 spent_tokens"
    finally:
        await engine.dispose()

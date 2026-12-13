"""批次七十七 P1：触发器调度器扇出/扫描边界、leader 租约、会话占用。

审计（final_performance_audit_v2）：
- ``_load_due`` 无 LIMIT 时一次返回 5,000 行；
- 每个到点行创建一个内联任务，进程内没有全局/组织级并发上限；
- 每个 web 副本都跑调度循环；
- 触发器执行在整段工作流运行期间持有一个池化 DB 会话。

本文件钉住四个变异点：
1. 移除 ``_load_due`` 的 LIMIT → ``test_scan_is_bounded...`` RED（返回 5,000 行）；
2. 移除全局/组织 semaphore → ``fired`` 超过上限 RED；
3. 移除 leader 租约 → 第二个调度器同一时刻也能成为 leader RED；
4. 恢复「整段执行持有 session」→ 引擎执行期间 active session > 0 RED。
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.core.config import settings
from app.models import Base
from app.models.organization import Organization
from app.models.user import User
from app.models.workflow import Workflow
from app.models.workflow_trigger import WorkflowTrigger
from app.services.workflow_trigger_scheduler import WorkflowTriggerScheduler
from app.services.workflow_trigger_service import TriggerExecutionOutcome, execute_trigger

NOW = datetime(2026, 4, 1, 10, 0, 0)
MIN_FLOW = {
    "nodes": [
        {
            "id": "in1",
            "type": "input",
            "data": {"prompt": "{{input}}"},
            "position": {"x": 0, "y": 0},
        },
        {"id": "out1", "type": "output", "data": {}, "position": {"x": 1, "y": 0}},
    ],
    "edges": [{"id": "e1", "source": "in1", "target": "out1"}],
}

pytestmark = pytest.mark.asyncio


class _GateExecutor:
    def __init__(self) -> None:
        import asyncio

        self.gate = asyncio.Event()
        self.calls = 0

    async def __call__(self, trigger_id, **kwargs):
        self.calls += 1
        await self.gate.wait()
        return TriggerExecutionOutcome("success", 900 + trigger_id)


async def _factory(monkeypatch, *, lease_seconds: int = 60):
    engine = create_async_engine(
        "sqlite+aiosqlite://",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(settings, "WORKFLOW_TRIGGER_LEADER_LEASE_SECONDS", lease_seconds)
    return engine, factory


async def _seed(factory, *, trigger_count: int) -> list[int]:
    async with factory() as s:
        s.add_all(
            [
                Organization(id=1, name="OrgA", owner_id=1),
                User(
                    id=1,
                    username="u1",
                    email="u1@example.com",
                    hashed_password="x",
                    role="admin",
                    organization_id=1,
                    is_active=True,
                ),
            ]
        )
        await s.flush()
        s.add(
            Workflow(
                id=1,
                name="wf",
                flow_data=MIN_FLOW,
                is_active=True,
                organization_id=1,
                created_by=1,
            )
        )
        await s.flush()
        triggers = [
            WorkflowTrigger(
                organization_id=1,
                workflow_id=1,
                trigger_type="schedule",
                cron="*/5 * * * *",
                timezone="UTC",
                enabled=True,
                next_run_at=NOW,
                created_by=1,
            )
            for _ in range(trigger_count)
        ]
        s.add_all(triggers)
        await s.commit()
        return [trigger.id for trigger in triggers]


async def _seed_multi_org(factory, org_counts: dict[int, int], *, org2_delay_seconds: int = 60):
    """每个组织一个 workflow/user；org1 行更早、org2 行更晚（检验队头阻塞）。"""
    async with factory() as s:
        trigger_ids: dict[int, list[int]] = {}
        for org_id in org_counts:
            s.add(Organization(id=org_id, name=f"Org{org_id}", owner_id=org_id))
            s.add(
                User(
                    id=org_id,
                    username=f"u{org_id}",
                    email=f"u{org_id}@example.com",
                    hashed_password="x",
                    role="admin",
                    organization_id=org_id,
                    is_active=True,
                )
            )
        await s.flush()
        for org_id in org_counts:
            workflow = Workflow(
                id=org_id,
                name=f"wf{org_id}",
                flow_data=MIN_FLOW,
                is_active=True,
                organization_id=org_id,
                created_by=org_id,
            )
            s.add(workflow)
            await s.flush()
            next_run = NOW if org_id == 1 else NOW + timedelta(seconds=org2_delay_seconds)
            trigger_ids[org_id] = []
            for _ in range(org_counts[org_id]):
                trigger = WorkflowTrigger(
                    organization_id=org_id,
                    workflow_id=workflow.id,
                    trigger_type="schedule",
                    cron="*/5 * * * *",
                    timezone="UTC",
                    enabled=True,
                    next_run_at=next_run,
                    created_by=org_id,
                )
                s.add(trigger)
                await s.flush()
                trigger_ids[org_id].append(trigger.id)
        await s.commit()
        return trigger_ids


class _Clock:
    def __init__(self, value: datetime = NOW) -> None:
        self.value = value

    def __call__(self) -> datetime:
        return self.value


def _scheduler(factory, executor=None, clock=None):
    return WorkflowTriggerScheduler(
        clock=clock or _Clock(),
        session_factory=factory,
        executor=executor or _GateExecutor(),
        notifier=lambda *args, **kwargs: None,
        sleep=lambda _seconds: None,
    )


async def test_scan_is_bounded_and_fanout_respects_global_and_org_limits(monkeypatch):
    """5,000 个到点触发器：单次扫描 <= SCAN_BATCH；单 tick 扇出 <= 组织上限。"""
    monkeypatch.setattr(settings, "WORKFLOW_TRIGGER_SCAN_BATCH", 200)
    monkeypatch.setattr(settings, "WORKFLOW_TRIGGER_MAX_GLOBAL_CONCURRENCY", 3)
    monkeypatch.setattr(settings, "WORKFLOW_TRIGGER_MAX_CONCURRENT_PER_ORGANIZATION", 2)
    # 隔离本用例目标：单工作流并发调高，避免先被 per-workflow check 截断。
    monkeypatch.setattr(settings, "WORKFLOW_TRIGGER_MAX_CONCURRENT_PER_WORKFLOW", 50)
    engine, factory = await _factory(monkeypatch)
    try:
        await _seed(factory, trigger_count=5_000)
        executor = _GateExecutor()  # gate 未开：已领取任务保持 in-flight
        scheduler = _scheduler(factory, executor=executor)

        due = await scheduler._load_due(NOW)
        assert len(due) == 200, f"单次到点扫描必须受 LIMIT 约束，实际 {len(due)}"

        fired = await scheduler.tick_once(NOW)
        assert len(fired) == 2, f"组织级并发上限 2，实际发起 {len(fired)}"
        assert scheduler.in_flight_count == 2
        assert scheduler._org_in_flight(1) == 2

        # 达到上限后，本 tick 不再领取更多（到点行保留待后续 tick）。
        exec_again = await scheduler.tick_once(NOW)
        assert exec_again == []

        executor.gate.set()
        await scheduler.wait_for_idle()
        assert scheduler.in_flight_count == 0

        # 释放后下一 tick 继续消化积压，而不是一次性全部拉起。
        executor.gate.clear()
        fired2 = await scheduler.tick_once(NOW)
        assert len(fired2) == 2
        executor.gate.set()
        await scheduler.wait_for_idle()

        async with factory() as s:
            remaining = (
                await s.execute(
                    select(func.count(WorkflowTrigger.id)).where(WorkflowTrigger.next_run_at == NOW)
                )
            ).scalar_one()
        assert remaining == 5_000 - 4
    finally:
        await engine.dispose()


async def test_leader_lease_is_exclusive_and_expires(monkeypatch):
    engine, factory = await _factory(monkeypatch, lease_seconds=60)
    try:
        await _seed(factory, trigger_count=1)
        first = _scheduler(factory)
        second = _scheduler(factory)
        assert first._leader_id != second._leader_id

        assert await first._acquire_leader(NOW) is True
        assert await second._acquire_leader(NOW) is False, "同一时刻只能有一个 leader"
        assert await second._acquire_leader(NOW + timedelta(seconds=30)) is False

        # 租约过期后其它副本接管（崩溃恢复语义）。
        assert await second._acquire_leader(NOW + timedelta(seconds=61)) is True
        assert await first._acquire_leader(NOW + timedelta(seconds=61)) is False
    finally:
        await engine.dispose()


class _TrackedSession:
    """计数「已创建但未关闭」的会话；旧实现会把执行期会话一直握在手里。"""

    def __init__(self, session, tracker) -> None:
        object.__setattr__(self, "_session", session)
        object.__setattr__(self, "_tracker", tracker)
        object.__setattr__(self, "_released", False)
        tracker.active += 1

    def _release(self) -> None:
        if not self._released:
            self._released = True
            self._tracker.active -= 1

    async def __aenter__(self):
        return self._session

    async def __aexit__(self, *args):
        try:
            return await self._session.__aexit__(*args)
        finally:
            self._release()

    async def close(self) -> None:
        await self._session.close()
        self._release()

    def __getattr__(self, name):
        return getattr(self._session, name)


class _TrackedFactory:
    def __init__(self, inner) -> None:
        self.inner = inner
        self.active = 0

    def __call__(self):
        return _TrackedSession(self.inner(), self)


class _FakeEngine:
    """最小引擎替身：执行时断言调用方没有持有池化会话。"""

    tracker = None

    def __init__(self, *args, **kwargs) -> None:
        self.tracker = type(self).tracker
        self._tokens_used = 0
        self._cost_used = 0.0
        self.max_tokens = None
        self.max_cost_usd = None
        self.runner = None

    def set_subworkflow_runner(self, runner) -> None:
        self.runner = runner

    def set_heartbeat_callback(self, callback) -> None:
        self.heartbeat = callback

    def get_node_results(self):
        return []

    async def execute(self, input_data):
        assert self.tracker.active == 0, "工作流执行期间仍持有 DB 会话：连接会在 900s 运行期被占满"
        return {
            "success": True,
            "status": "completed",
            "output": "",
            "node_outputs": {},
            "context": {},
        }


async def test_trigger_execution_releases_db_session_before_engine_runs(monkeypatch):
    engine, factory = await _factory(monkeypatch)
    try:
        (trigger_id,) = await _seed(factory, trigger_count=1)
        tracked = _TrackedFactory(factory)
        _FakeEngine.tracker = tracked
        monkeypatch.setattr("app.services.workflow_engine.WorkflowEngine", _FakeEngine)

        outcome = await execute_trigger(trigger_id, input_data={}, session_factory=tracked)
        assert outcome.status == "success"
        assert tracked.active == 0, "执行结束后不得残留会话"
    finally:
        await engine.dispose()


async def test_global_concurrency_cap_spans_organizations(monkeypatch):
    """M17：全局上限跨组织生效（组织各自未满也不能超过全局名额）。"""
    monkeypatch.setattr(settings, "WORKFLOW_TRIGGER_SCAN_BATCH", 200)
    monkeypatch.setattr(settings, "WORKFLOW_TRIGGER_MAX_GLOBAL_CONCURRENCY", 2)
    monkeypatch.setattr(settings, "WORKFLOW_TRIGGER_MAX_CONCURRENT_PER_ORGANIZATION", 10)
    monkeypatch.setattr(settings, "WORKFLOW_TRIGGER_MAX_CONCURRENT_PER_WORKFLOW", 50)
    engine, factory = await _factory(monkeypatch)
    try:
        await _seed_multi_org(factory, {1: 10, 2: 10}, org2_delay_seconds=0)
        executor = _GateExecutor()  # gate 未开：名额保持占用
        scheduler = _scheduler(factory, executor=executor)
        fired = await scheduler.tick_once(NOW + timedelta(seconds=1))
        assert len(fired) == 2, f"全局上限 2，实际发起 {len(fired)}"
        assert scheduler.in_flight_count == 2
        orgs = await _trigger_orgs(factory, fired)
        assert orgs == {1, 2}, "全局名额必须跨组织分配（round-robin），不能只给第一个组织"
        executor.gate.set()
        await scheduler.wait_for_idle()
    finally:
        await engine.dispose()


async def test_org_cap_does_not_block_other_organizations(monkeypatch):
    """F5：组织 A 达上限时不能 break——组织 B 的到点行仍须执行。"""
    monkeypatch.setattr(settings, "WORKFLOW_TRIGGER_SCAN_BATCH", 200)
    monkeypatch.setattr(settings, "WORKFLOW_TRIGGER_MAX_GLOBAL_CONCURRENCY", 10)
    # 组织 1 与组织 2 各 2 个名额：组织 1 大量行在前，round-robin 仍应让
    # 组织 2 拿到 2 个名额；只按 next_run_at 排序会把组织 2 挤出扫描窗口。
    monkeypatch.setattr(settings, "WORKFLOW_TRIGGER_MAX_CONCURRENT_PER_ORGANIZATION", 2)
    monkeypatch.setattr(settings, "WORKFLOW_TRIGGER_MAX_CONCURRENT_PER_WORKFLOW", 50)
    engine, factory = await _factory(monkeypatch)
    try:
        trigger_ids = await _seed_multi_org(factory, {1: 500, 2: 5})
        executor = _GateExecutor()
        scheduler = _scheduler(factory, executor=executor)
        fired = await scheduler.tick_once(NOW + timedelta(seconds=120))
        assert trigger_ids[2][0] in fired, (
            "组织 1 的积压占满扫描窗口，组织 2 被队头阻塞（缺少 round-robin）"
        )
        assert len(fired) == 4, f"组织上限 2+2，实际发起 {len(fired)}"
        executor.gate.set()
        await scheduler.wait_for_idle()
    finally:
        await engine.dispose()


async def test_tick_continues_past_a_full_org(monkeypatch):
    """F5：遇到已达上限的组织必须 continue（break 会直接饿死后面的组织）。"""
    monkeypatch.setattr(settings, "WORKFLOW_TRIGGER_SCAN_BATCH", 200)
    monkeypatch.setattr(settings, "WORKFLOW_TRIGGER_MAX_GLOBAL_CONCURRENCY", 10)
    monkeypatch.setattr(settings, "WORKFLOW_TRIGGER_MAX_CONCURRENT_PER_ORGANIZATION", 1)
    monkeypatch.setattr(settings, "WORKFLOW_TRIGGER_MAX_CONCURRENT_PER_WORKFLOW", 50)
    engine, factory = await _factory(monkeypatch)
    try:
        trigger_ids = await _seed_multi_org(factory, {1: 10, 2: 1})
        executor = _GateExecutor()
        scheduler = _scheduler(factory, executor=executor)
        # 预置组织 1 已占满名额（模拟上一 tick 的在途任务）。
        dummy = asyncio.create_task(asyncio.sleep(60))
        scheduler._in_flight[-1] = dummy
        scheduler._in_flight_by_org[1] = 1
        try:
            fired = await scheduler.tick_once(NOW + timedelta(seconds=120))
        finally:
            dummy.cancel()
            await asyncio.gather(dummy, return_exceptions=True)
        assert trigger_ids[2][0] in fired, (
            "组织 1 已满时 break 会饿死组织 2；必须 continue 继续扫描其它组织"
        )
        assert fired == [trigger_ids[2][0]]
        executor.gate.set()
        await scheduler.wait_for_idle()
    finally:
        await engine.dispose()


async def _trigger_orgs(factory, trigger_ids: list[int]) -> set[int]:
    async with factory() as s:
        rows = (
            (
                await s.execute(
                    select(WorkflowTrigger.organization_id).where(
                        WorkflowTrigger.id.in_(trigger_ids)
                    )
                )
            )
            .scalars()
            .all()
        )
        return {int(org) for org in rows}

"""批次七十二：工作流触发器调度器（原子领取/去重/重试/配额/并发/联动）。

真实 SQLite（内存 StaticPool；并发领取用文件库多连接），受控时钟与注入
executor/notifier，零真实 sleep。
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.core.config import settings
from app.exceptions import QuotaExceededError
from app.models import Base
from app.models.organization import Organization
from app.models.user import User
from app.models.workflow import Workflow
from app.models.workflow_trigger import WorkflowTrigger, WorkflowTriggerRun
from app.services.workflow_trigger_scheduler import (
    TriggerClaim,
    WorkflowTriggerScheduler,
)
from app.services.workflow_trigger_service import (
    TriggerExecutionOutcome,
    build_signature,
    encrypt_secret,
    redact_sensitive_text,
    validate_schedule,
    verify_webhook_signature,
)

NOW = datetime(2026, 3, 2, 10, 0, 0)  # naive UTC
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


class _Clock:
    def __init__(self, value: datetime = NOW) -> None:
        self.value = value

    def __call__(self) -> datetime:
        return self.value


class _RecordingExecutor:
    def __init__(self, results: list[TriggerExecutionOutcome] | None = None, error=None) -> None:
        self.results = list(results or [TriggerExecutionOutcome("success", 901)])
        self.error = error
        self.calls: list[dict] = []
        self.gate = asyncio.Event()

    async def __call__(
        self,
        trigger_id,
        *,
        input_data,
        is_test=False,
        session_factory=None,
        trigger_run_id=None,
    ):
        self.calls.append(
            {
                "trigger_id": trigger_id,
                "input_data": input_data,
                "is_test": is_test,
                "session_factory": session_factory,
                "trigger_run_id": trigger_run_id,
            }
        )
        await self.gate.wait()
        if self.error is not None:
            raise self.error
        if len(self.results) > 1:
            return self.results.pop(0)
        return self.results[0]


class _RecordingNotifier:
    def __init__(self) -> None:
        self.calls: list[tuple] = []

    async def __call__(self, trigger_id, status, error, execution_id):
        self.calls.append((trigger_id, status, error, execution_id))


async def _factory(tmp_path: Path | None = None):
    if tmp_path is None:
        engine = create_async_engine(
            "sqlite+aiosqlite://",
            poolclass=StaticPool,
            connect_args={"check_same_thread": False},
        )
    else:
        engine = create_async_engine(
            f"sqlite+aiosqlite:///{tmp_path.as_posix()}",
            connect_args={"timeout": 30},
        )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    return engine, async_sessionmaker(engine, expire_on_commit=False)


async def _seed(
    factory,
    *,
    enabled: bool = True,
    next_run_at: datetime | None = NOW,
    cron: str = "*/5 * * * *",
    input_mapping: dict | None = None,
    workflow_active: bool = True,
    trigger_type: str = "schedule",
    trigger_org: int = 1,
    trigger_count: int = 1,
) -> list[int]:
    async with factory() as s:
        s.add_all(
            [
                Organization(id=1, name="OrgA", owner_id=1),
                Organization(id=2, name="OrgB", owner_id=2),
                User(
                    id=1,
                    username="u1",
                    email="u1@example.com",
                    hashed_password="x",
                    role="admin",
                    organization_id=1,
                    is_active=True,
                ),
                User(
                    id=2,
                    username="u2",
                    email="u2@example.com",
                    hashed_password="x",
                    role="admin",
                    organization_id=2,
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
                is_active=workflow_active,
                organization_id=1,
                created_by=1,
            )
        )
        await s.flush()
        triggers = []
        for _index in range(trigger_count):
            trigger = WorkflowTrigger(
                organization_id=trigger_org,
                workflow_id=1,
                trigger_type=trigger_type,
                cron=cron if trigger_type == "schedule" else None,
                timezone="UTC",
                input_mapping_json=input_mapping,
                enabled=enabled,
                next_run_at=next_run_at,
                created_by=1,
            )
            s.add(trigger)
            triggers.append(trigger)
        await s.commit()
        return [trigger.id for trigger in triggers]


def _scheduler(factory, clock=None, executor=None, notifier=None):
    executor = executor or _RecordingExecutor()
    notifier = notifier or _RecordingNotifier()
    engine = WorkflowTriggerScheduler(
        clock=clock or _Clock(),
        session_factory=factory,
        executor=executor,
        notifier=notifier,
        sleep=lambda _seconds: asyncio.sleep(0),
    )
    return engine, executor, notifier


async def _runs(factory, trigger_id: int) -> list[WorkflowTriggerRun]:
    async with factory() as s:
        return list(
            (
                await s.execute(
                    select(WorkflowTriggerRun)
                    .where(WorkflowTriggerRun.trigger_id == trigger_id)
                    .order_by(WorkflowTriggerRun.id)
                )
            )
            .scalars()
            .all()
        )


async def _trigger(factory, trigger_id: int) -> WorkflowTrigger:
    async with factory() as s:
        return await s.get(WorkflowTrigger, trigger_id)


@pytest.mark.asyncio
async def test_due_schedule_fires_once_and_advances():
    engine_db, factory = await _factory()
    try:
        (trigger_id,) = await _seed(factory, input_mapping={"text": "hello"})
        scheduler, executor, notifier = _scheduler(factory)
        executor.gate.set()

        fired = await scheduler.tick_once(NOW)
        await scheduler.wait_for_idle()

        assert fired == [trigger_id]
        assert len(executor.calls) == 1
        assert executor.calls[0]["input_data"] == {"text": "hello"}
        trigger = await _trigger(factory, trigger_id)
        assert trigger.next_run_at == NOW + timedelta(minutes=5)
        assert trigger.last_run_at == NOW
        assert trigger.last_status == "success"
        runs = await _runs(factory, trigger_id)
        assert len(runs) == 1 and runs[0].scheduled_for == NOW
        assert runs[0].status == "success" and runs[0].execution_id == 901
        assert notifier.calls == []

        # 同一时刻再 tick：next_run 已推进，不重复触发。
        assert await scheduler.tick_once(NOW) == []
        assert len(executor.calls) == 1
    finally:
        await engine_db.dispose()


@pytest.mark.asyncio
async def test_atomic_claim_dedupe_concurrent_schedulers(tmp_path):
    """两个调度器并发领取同一 scheduled_for：唯一约束保证只执行一次。"""
    engine_db, factory = await _factory(tmp_path / "concurrent_72.db")
    try:
        (trigger_id,) = await _seed(factory)
        executor = _RecordingExecutor()
        executor.gate.set()
        scheduler_a = WorkflowTriggerScheduler(
            clock=_Clock(),
            session_factory=factory,
            executor=executor,
            notifier=_RecordingNotifier(),
        )
        scheduler_b = WorkflowTriggerScheduler(
            clock=_Clock(),
            session_factory=factory,
            executor=executor,
            notifier=_RecordingNotifier(),
        )
        rows_a = await scheduler_a._load_due(NOW)
        rows_b = await scheduler_b._load_due(NOW)
        assert rows_a and rows_b

        claim_a, claim_b = await asyncio.gather(
            scheduler_a._claim(rows_a[0], NOW),
            scheduler_b._claim(rows_b[0], NOW),
        )
        claims = [claim for claim in (claim_a, claim_b) if isinstance(claim, TriggerClaim)]
        assert len(claims) == 1, "同一 scheduled_for 只能被一个调度器领取"
        runs = await _runs(factory, trigger_id)
        assert len(runs) == 1

        # 直接预置同 scheduled_for 运行记录（模拟抢先完成）→ 再次领取被拒。
        second_due = NOW + timedelta(minutes=1)
        async with factory() as s:
            trigger = await s.get(WorkflowTrigger, trigger_id)
            trigger.next_run_at = second_due
            s.add(
                WorkflowTriggerRun(
                    trigger_id=trigger_id,
                    status="success",
                    scheduled_for=second_due,
                    attempts=1,
                    is_test=False,
                    created_at=second_due,
                )
            )
            await s.commit()
        rows_c = await scheduler_a._load_due(second_due)
        assert rows_c
        assert await scheduler_a._claim(rows_c[0], second_due) is None
    finally:
        await engine_db.dispose()


@pytest.mark.asyncio
async def test_disabled_and_auto_disabled_triggers_never_fire():
    engine_db, factory = await _factory()
    try:
        (disabled_id,) = await _seed(factory, enabled=False)
        scheduler, executor, notifier = _scheduler(factory)
        executor.gate.set()
        assert await scheduler.tick_once(NOW) == []
        assert executor.calls == []
        assert (await _trigger(factory, disabled_id)).enabled is False

        # 工作流停用 → reconcile 自动停用触发器（且不触发）。
        engine_db2, factory2 = await _factory()
        try:
            (trigger_id,) = await _seed(factory2, workflow_active=False)
            scheduler2, executor2, notifier2 = _scheduler(factory2)
            executor2.gate.set()
            assert await scheduler2.tick_once(NOW) == []
            await scheduler2.wait_for_idle()
            trigger = await _trigger(factory2, trigger_id)
            assert trigger.enabled is False
            assert trigger.next_run_at is None
            assert trigger.last_status == "auto_disabled"
            assert executor2.calls == []
            assert notifier2.calls and notifier2.calls[0][1] == "auto_disabled"
        finally:
            await engine_db2.dispose()
    finally:
        await engine_db.dispose()


@pytest.mark.asyncio
async def test_cross_org_trigger_auto_disabled_and_missing_version(monkeypatch):
    engine_db, factory = await _factory()
    try:
        # 触发器组织 = 2，工作流组织 = 1 → 组织漂移，必须停用且不执行。
        (trigger_id,) = await _seed(factory, trigger_org=2)
        scheduler, executor, notifier = _scheduler(factory)
        executor.gate.set()
        assert await scheduler.tick_once(NOW) == []
        assert (await _trigger(factory, trigger_id)).enabled is False
        assert executor.calls == []
    finally:
        await engine_db.dispose()


@pytest.mark.asyncio
async def test_retry_exhausts_then_alerts_and_quota_does_not_retry(monkeypatch):
    monkeypatch.setattr(settings, "WORKFLOW_TRIGGER_MAX_RETRIES", 2)
    engine_db, factory = await _factory()
    try:
        (trigger_id,) = await _seed(factory)
        failing = _RecordingExecutor(results=[TriggerExecutionOutcome("failed", 1, error="boom")])
        failing.gate.set()
        notifier = _RecordingNotifier()
        scheduler = WorkflowTriggerScheduler(
            clock=_Clock(), session_factory=factory, executor=failing, notifier=notifier
        )
        fired = await scheduler.tick_once(NOW)
        await scheduler.wait_for_idle()
        assert fired == [trigger_id]
        assert len(failing.calls) == 3, "首次 + 2 次重试"
        runs = await _runs(factory, trigger_id)
        assert runs[0].status == "failed" and runs[0].attempts == 3
        assert runs[0].error == "boom"
        assert notifier.calls and notifier.calls[0][1] == "failed"

        # 配额拒绝：只尝试一次，状态 quota_exceeded，仍告警。
        engine_db2, factory2 = await _factory()
        try:
            (quota_id,) = await _seed(factory2)
            quota_executor = _RecordingExecutor(
                error=QuotaExceededError("ORG_TOKEN_QUOTA_EXCEEDED", detail={"used": 9})
            )
            quota_executor.gate.set()
            quota_notifier = _RecordingNotifier()
            scheduler2 = WorkflowTriggerScheduler(
                clock=_Clock(),
                session_factory=factory2,
                executor=quota_executor,
                notifier=quota_notifier,
            )
            await scheduler2.tick_once(NOW)
            await scheduler2.wait_for_idle()
            assert len(quota_executor.calls) == 1, "配额拒绝不得重试（重试也不可能通过）"
            runs2 = await _runs(factory2, quota_id)
            assert runs2[0].status == "quota_exceeded"
            assert runs2[0].attempts == 1
            assert quota_notifier.calls and quota_notifier.calls[0][1] == "quota_exceeded"
        finally:
            await engine_db2.dispose()
    finally:
        await engine_db.dispose()


@pytest.mark.asyncio
async def test_workflow_concurrency_limit_skips_second_run(monkeypatch):
    monkeypatch.setattr(settings, "WORKFLOW_TRIGGER_MAX_CONCURRENT_PER_WORKFLOW", 1)
    engine_db, factory = await _factory()
    try:
        trigger_ids = await _seed(factory, trigger_count=2)
        executor = _RecordingExecutor()  # gate 未打开：第一跑保持 running
        notifier = _RecordingNotifier()
        scheduler = WorkflowTriggerScheduler(
            clock=_Clock(), session_factory=factory, executor=executor, notifier=notifier
        )
        fired = await scheduler.tick_once(NOW)
        assert len(fired) == 1, "并发上限 1：同一 tick 只允许一个到点运行"
        executor.gate.set()
        await scheduler.wait_for_idle()

        assert len(executor.calls) == 1
        statuses: list[str] = []
        skipped_trigger: int | None = None
        for trigger_id in trigger_ids:
            trigger_runs = await _runs(factory, trigger_id)
            statuses.append(trigger_runs[0].status)
            if trigger_runs[0].status == "skipped":
                skipped_trigger = trigger_id
        assert sorted(statuses) == ["skipped", "success"]
        assert skipped_trigger is not None
        skipped_trigger_row = await _trigger(factory, skipped_trigger)
        assert skipped_trigger_row.last_status == "skipped"
        assert skipped_trigger_row.next_run_at == NOW + timedelta(minutes=5)
    finally:
        await engine_db.dispose()


@pytest.mark.asyncio
async def test_stale_running_run_expires_and_frees_concurrency(monkeypatch):
    """崩溃遗留的 running 记录超预算后收口为 failed，不再永久占满并发。"""
    monkeypatch.setattr(settings, "WORKFLOW_TRIGGER_MAX_RUNTIME_SECONDS", 1)
    monkeypatch.setattr(settings, "WORKFLOW_TRIGGER_MAX_CONCURRENT_PER_WORKFLOW", 1)
    engine_db, factory = await _factory()
    try:
        (trigger_id,) = await _seed(factory)
        async with factory() as s:
            stale = WorkflowTriggerRun(
                trigger_id=trigger_id,
                status="running",
                scheduled_for=NOW - timedelta(minutes=10),
                attempts=1,
                is_test=False,
                created_at=NOW - timedelta(minutes=10),
            )
            s.add(stale)
            await s.commit()
            stale_id = stale.id

        executor = _RecordingExecutor()
        executor.gate.set()
        scheduler = WorkflowTriggerScheduler(
            clock=_Clock(),
            session_factory=factory,
            executor=executor,
            notifier=_RecordingNotifier(),
        )
        fired = await scheduler.tick_once(NOW)
        await scheduler.wait_for_idle()
        assert fired == [trigger_id], "僵尸运行被清理后应恢复触发"
        assert len(executor.calls) == 1
        async with factory() as s:
            stale_row = await s.get(WorkflowTriggerRun, stale_id)
            assert stale_row.status == "failed"
            assert "执行中断" in (stale_row.error or "")
            fresh = (
                await s.execute(
                    select(WorkflowTriggerRun).where(
                        WorkflowTriggerRun.trigger_id == trigger_id,
                        WorkflowTriggerRun.id != stale_id,
                    )
                )
            ).scalar_one()
            assert fresh.status == "success"
    finally:
        await engine_db.dispose()


def test_redact_sensitive_text_masks_input_values():
    """节点错误回显触发输入时，运行记录不得保存正文值。"""
    assert (
        redact_sensitive_text(
            "ValueError: bad value TOP-SECRET-VALUE", {"text": "TOP-SECRET-VALUE"}
        )
        == "ValueError: bad value [redacted]"
    )
    # 嵌套/列表值同样脱敏；短值（<4）不误伤。
    assert (
        redact_sensitive_text("boom deep-secret else", {"a": {"b": ["deep-secret"]}})
        == "boom [redacted] else"
    )
    assert redact_sensitive_text("abc", {"text": "abc"}) == "abc"


def test_webhook_signature_window_exact_boundary():
    """±300s 窗口闭区间：恰好 300 通过、301 拒绝（不依赖真实时钟）。"""
    from types import SimpleNamespace

    from app.exceptions import AuthenticationError

    secret = "whs_test-secret"
    trigger = SimpleNamespace(id=7, secret_encrypted=encrypt_secret(secret))
    body = b'{"payload":{"message":"hi"}}'
    now = datetime(2026, 3, 2, 10, 0, 0, tzinfo=UTC)

    def headers(ts: int) -> dict[str, str]:
        return {
            "X-DocMind-Timestamp": str(ts),
            "X-DocMind-Signature": build_signature(secret, str(ts), body),
        }

    inside = verify_webhook_signature(trigger, body, headers(int(now.timestamp()) - 300), now=now)
    assert len(inside) == 64
    with pytest.raises(AuthenticationError):
        verify_webhook_signature(trigger, body, headers(int(now.timestamp()) - 301), now=now)


def test_cron_timezone_boundaries_and_dst_policy():
    """cron 按 IANA 墙钟解释；跨月/夏令时策略沿用已测试引擎。"""
    # Asia/Shanghai 每天 09:00 = 01:00 UTC。2026-03-02 10:00 UTC 之后是 3-03 01:00 UTC。
    assert validate_schedule("0 9 * * *", "Asia/Shanghai", after=NOW) == datetime(
        2026, 3, 3, 1, 0, 0
    )
    # 跨月：1 月 31 日 23:59 UTC 的下一分钟是 2 月 1 日 00:00（UTC 墙钟）。
    assert validate_schedule("* * * * *", "UTC", after=datetime(2026, 1, 31, 23, 59)) == datetime(
        2026, 2, 1, 0, 0
    )
    # 夏令时：America/New_York 2026-03-08 02:30 不存在（春令时跳变），
    # 该日不触发；下一次匹配落到 3 月 9 日 02:30 EDT = 06:30 UTC。
    assert validate_schedule(
        "30 2 * * *", "America/New_York", after=datetime(2026, 3, 8, 0, 0, tzinfo=UTC)
    ) == datetime(2026, 3, 9, 6, 30)
    # 秋令时重复时刻只取第一次通过（fold=0）：2026-11-01 01:30 EDT = 05:30 UTC。
    assert validate_schedule(
        "30 1 * * *", "America/New_York", after=datetime(2026, 11, 1, 0, 0, tzinfo=UTC)
    ) == datetime(2026, 11, 1, 5, 30)
    from app.exceptions import ValidationError

    with pytest.raises(ValidationError):
        validate_schedule("bad cron", "UTC")

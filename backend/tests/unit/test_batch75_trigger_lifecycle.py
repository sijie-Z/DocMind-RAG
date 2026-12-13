"""批次七十五 M-12/M-13：触发器创建者离组自动停用 + 调度扫描有界。

变异点：
- 删除 ``_reconcile`` 的 creator_inactive/creator_left_organization 判定 →
  离组用例红；
- 删除 ``_load_due``/``_reconcile`` 的 ``WORKFLOW_TRIGGER_SCAN_BATCH`` 上限 →
  扫描有界用例红。
"""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.core.config import settings
from app.models import Base
from app.models.organization import Organization, user_organization
from app.models.user import User
from app.models.workflow import Workflow
from app.models.workflow_trigger import WorkflowTrigger
from app.services.workflow_trigger_scheduler import WorkflowTriggerScheduler

NOW = datetime(2030, 1, 1, 12, 0, 0)
MIN_FLOW = {"nodes": [], "edges": []}


async def _setup():
    engine = create_async_engine(
        "sqlite+aiosqlite://",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as session:
        session.add_all(
            [
                Organization(id=1, name="Org A", owner_id=1),
                Organization(id=2, name="Org B", owner_id=2),
                User(
                    id=1,
                    username="moved",
                    email="moved@example.com",
                    hashed_password="x",
                    organization_id=2,  # 主组织已切到 B，且无 A 成员关系
                    is_active=True,
                ),
                User(
                    id=2,
                    username="author",
                    email="author@example.com",
                    hashed_password="x",
                    organization_id=1,
                    is_active=True,
                ),
            ]
        )
        await session.flush()
        await session.execute(
            user_organization.insert(),
            [
                {"user_id": 1, "organization_id": 2},
                {"user_id": 2, "organization_id": 1},
            ],
        )
        session.add(
            Workflow(
                id=1,
                name="wf",
                flow_data=MIN_FLOW,
                is_active=True,
                organization_id=1,
                created_by=2,
            )
        )
        await session.flush()
        await session.commit()
    return engine, factory


def _scheduler(factory) -> WorkflowTriggerScheduler:
    async def _notify(*_args, **_kwargs):
        return None

    return WorkflowTriggerScheduler(clock=lambda: NOW, session_factory=factory, notifier=_notify)


@pytest.mark.asyncio
async def test_reconcile_disables_trigger_when_creator_left_organization():
    engine, factory = await _setup()
    try:
        async with factory() as session:
            trigger = WorkflowTrigger(
                id=1,
                organization_id=1,
                workflow_id=1,
                trigger_type="schedule",
                cron="*/5 * * * *",
                timezone="UTC",
                enabled=True,
                next_run_at=NOW,
                created_by=1,  # 已不在组织 A
            )
            session.add(trigger)
            await session.commit()

        scheduler = _scheduler(factory)
        disabled = await scheduler._reconcile(NOW)
        assert disabled == [1]

        async with factory() as session:
            row = await session.get(WorkflowTrigger, 1)
            assert row is not None
            assert row.enabled is False
            assert row.last_status == "auto_disabled"
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_due_scan_is_bounded(monkeypatch):
    engine, factory = await _setup()
    try:
        async with factory() as session:
            for index in range(5):
                session.add(
                    WorkflowTrigger(
                        id=index + 1,
                        organization_id=1,
                        workflow_id=1,
                        trigger_type="schedule",
                        cron="*/5 * * * *",
                        timezone="UTC",
                        enabled=True,
                        next_run_at=NOW - timedelta(minutes=1),
                        created_by=2,
                    )
                )
            await session.commit()

        monkeypatch.setattr(settings, "WORKFLOW_TRIGGER_SCAN_BATCH", 2)
        scheduler = _scheduler(factory)
        due = await scheduler._load_due(NOW)
        assert len(due) == 2
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_reconcile_rotation_prevents_limit_starvation(monkeypatch):
    """LIMIT 不能永远卡在前 N 条有效触发器上，否则后面的失效项永不处理。"""
    engine, factory = await _setup()
    try:
        async with factory() as session:
            # 1-4 有效（成员 2），5 失效（创建者 1 已离组）。
            for index in range(4):
                session.add(
                    WorkflowTrigger(
                        id=index + 1,
                        organization_id=1,
                        workflow_id=1,
                        trigger_type="schedule",
                        cron="*/5 * * * *",
                        timezone="UTC",
                        enabled=True,
                        next_run_at=NOW,
                        created_by=2,
                    )
                )
            session.add(
                WorkflowTrigger(
                    id=5,
                    organization_id=1,
                    workflow_id=1,
                    trigger_type="schedule",
                    cron="*/5 * * * *",
                    timezone="UTC",
                    enabled=True,
                    next_run_at=NOW,
                    created_by=1,
                )
            )
            await session.commit()

        monkeypatch.setattr(settings, "WORKFLOW_TRIGGER_SCAN_BATCH", 2)
        scheduler = _scheduler(factory)
        disabled: list[int] = []
        for _ in range(5):
            disabled.extend(await scheduler._reconcile(NOW))
            if 5 in disabled:
                break
        assert 5 in disabled, disabled

        async with factory() as session:
            row = await session.get(WorkflowTrigger, 5)
            assert row is not None and row.enabled is False
    finally:
        await engine.dispose()

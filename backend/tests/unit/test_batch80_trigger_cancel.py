"""批次八十 P1：触发器取消必须真正停止引擎，调度器不得覆盖终止态。

变异点：
- 删除 ``WorkflowEngine._check_cancel`` 对 bool 返回值的处理 → 引擎用例 RED
  （取消后仍执行节点并返回 completed）；
- 调度器收口改回无条件 ``run.status = outcome.status`` → 调度器用例 RED
  （人工 cancelled 被迟到的 success 覆盖）；
- ``_load_due`` 恢复全量窗口排序 → 有界扫描用例 RED（SQL 出现 row_number）。
"""

from __future__ import annotations

from datetime import datetime

import pytest
from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

import app.models  # noqa: F401 — 注册全部表
from app.core.database import Base
from app.models.organization import Organization
from app.models.user import User
from app.models.workflow import Workflow, WorkflowExecution
from app.models.workflow_trigger import WorkflowTrigger, WorkflowTriggerRun
from app.schemas.workflow import WorkflowConfig
from app.services.workflow_engine import WorkflowEngine
from app.services.workflow_trigger_scheduler import TriggerClaim, WorkflowTriggerScheduler
from app.services.workflow_trigger_service import (
    TriggerExecutionOutcome,
    _claim_execution_start,
)

pytestmark = pytest.mark.asyncio
NOW = datetime(2026, 5, 1, 10, 0, 0)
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


async def _factory():
    engine = create_async_engine(
        "sqlite+aiosqlite://",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    return engine, async_sessionmaker(engine, expire_on_commit=False)


async def _seed(factory, *, trigger_count: int = 1):
    async with factory() as session:
        session.add_all(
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
        await session.flush()
        workflow = Workflow(
            id=1,
            name="wf",
            flow_data=MIN_FLOW,
            is_active=True,
            organization_id=1,
            created_by=1,
        )
        session.add(workflow)
        await session.flush()
        triggers = []
        for _ in range(trigger_count):
            trigger = WorkflowTrigger(
                organization_id=1,
                workflow_id=1,
                trigger_type="schedule",
                cron="*/5 * * * *",
                timezone="UTC",
                enabled=True,
                next_run_at=NOW,
                created_by=1,
            )
            session.add(trigger)
            triggers.append(trigger)
        await session.commit()
        return [int(trigger.id) for trigger in triggers]


async def test_engine_honors_boolean_trigger_cancel_check():
    """触发器 cancel_check 返回 True 时，引擎必须在节点执行前停止。"""
    checks: list[int] = []

    async def cancel_check() -> bool:
        checks.append(1)
        return True

    engine = WorkflowEngine(
        WorkflowConfig(**MIN_FLOW),
        organization_id=1,
        user_id=1,
        cancel_check=cancel_check,
    )

    result = await engine.execute({})

    assert checks, "取消检查必须在每个超步前执行"
    assert result["status"] == "cancelled"
    assert result.get("cancelled") is True
    assert engine.node_results == {}, "取消后不得再执行节点副作用"


async def test_execution_start_cas_preserves_pending_cancel():
    """执行记录在租约落地前被取消：CAS 不得把它改回 running。"""
    engine, factory = await _factory()
    try:
        await _seed(factory)
        async with factory() as session:
            session.add_all(
                [
                    WorkflowExecution(id=50, workflow_id=1, organization_id=1, status="pending"),
                    WorkflowExecution(id=51, workflow_id=1, organization_id=1, status="cancelled"),
                ]
            )
            await session.commit()

        cancelled_status = await _claim_execution_start(
            factory, 51, workflow_id=1, lease_token="lease:cancelled"
        )
        assert cancelled_status == "cancelled"
        claimed = await _claim_execution_start(factory, 50, workflow_id=1, lease_token="lease:ok")
        assert claimed is None

        async with factory() as session:
            row51 = await session.get(WorkflowExecution, 51)
            row50 = await session.get(WorkflowExecution, 50)
        assert row51.status == "cancelled", "启动租约覆盖了待启动取消"
        assert row51.resume_token is None
        assert row50.status == "running"
        assert row50.resume_token == "lease:ok"
    finally:
        await engine.dispose()


async def test_scheduler_does_not_overwrite_manually_cancelled_run():
    """人工取消已把 run/last_status 置 cancelled；迟到的 success 不得覆盖。"""
    engine, factory = await _factory()
    try:
        (trigger_id,) = await _seed(factory)
        async with factory() as session:
            run = WorkflowTriggerRun(
                trigger_id=trigger_id,
                status="running",
                scheduled_for=NOW,
                started_at=NOW,
            )
            session.add(run)
            await session.commit()
            await session.refresh(run)
            run_id = int(run.id)

        async def executor(trigger_id, *, trigger_run_id, **_kwargs):
            # 模拟人工取消端点：execution cancelled + sync_trigger_run_status。
            async with factory() as session:
                run = await session.get(WorkflowTriggerRun, trigger_run_id)
                run.status = "cancelled"
                run.error = "用户取消"
                trigger = await session.get(WorkflowTrigger, trigger_id)
                trigger.last_status = "cancelled"
                await session.commit()
            # 引擎/执行器仍返回迟到的成功（旧缺陷形态）。
            return TriggerExecutionOutcome("success", 999)

        scheduler = WorkflowTriggerScheduler(
            clock=lambda: NOW,
            session_factory=factory,
            executor=executor,
            notifier=lambda *args, **kwargs: None,
        )
        claim = TriggerClaim(
            run_id=run_id,
            trigger_id=trigger_id,
            workflow_id=1,
            trigger_name="#1",
            scheduled_for=NOW,
            fired_at=NOW,
            input_data={},
        )
        await scheduler._execute_and_finalize(claim)

        async with factory() as session:
            run = await session.get(WorkflowTriggerRun, run_id)
            trigger = await session.get(WorkflowTrigger, trigger_id)
        assert run.status == "cancelled", "调度器不得用迟到成功覆盖人工取消"
        assert run.error == "用户取消"
        assert trigger.last_status == "cancelled", "trigger.last_status 不得被覆盖"
    finally:
        await engine.dispose()


async def test_due_scan_is_bounded_without_full_window_sort():
    """到点扫描必须使用有界候选 + 索引序，不得对全部到点行做窗口排序。"""
    engine, factory = await _factory()
    try:
        await _seed(factory, trigger_count=50)
        statements: list[str] = []

        @event.listens_for(engine.sync_engine, "before_cursor_execute")
        def _capture(conn, cursor, statement, parameters, context, executemany):
            statements.append(statement)

        scheduler = WorkflowTriggerScheduler(
            clock=lambda: NOW,
            session_factory=factory,
            executor=lambda **kwargs: None,
            notifier=lambda *args, **kwargs: None,
        )
        due = await scheduler._load_due(NOW)
        assert len(due) == 50
        sql = " ".join(statements).lower()
        assert "limit" in sql, "到点扫描必须带 LIMIT"
        assert "row_number" not in sql, "窗口函数会先对全部到点行排序（无界）"
        async with factory() as session:
            rows = list((await session.execute(select(WorkflowTrigger.id))).scalars())
        assert len(rows) == 50
    finally:
        await engine.dispose()

"""批次七十二复审：触发器执行必须接子流程 runner（与手动执行同权限/预算）。"""

from __future__ import annotations

from datetime import datetime

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.models import Base
from app.models.organization import Organization
from app.models.user import User
from app.models.workflow import Workflow, WorkflowExecution
from app.models.workflow_trigger import WorkflowTrigger, WorkflowTriggerRun
from app.services.workflow_trigger_service import (
    execute_trigger,
    sync_trigger_run_status,
)

NOW = datetime(2026, 3, 2, 10, 0, 0)


def _node(node_id: str, node_type: str, data: dict | None = None) -> dict:
    return {
        "id": node_id,
        "type": node_type,
        "data": data or {},
        "position": {"x": 0, "y": 0},
    }


CHILD_FLOW = {
    "nodes": [_node("in1", "input", {"prompt": "{{input}}"}), _node("out1", "output")],
    "edges": [{"id": "e1", "source": "in1", "target": "out1"}],
}
PARENT_FLOW = {
    "nodes": [
        _node("in1", "input", {"prompt": "{{input}}"}),
        _node(
            "sub",
            "subworkflow",
            {
                "workflowId": 2,
                "version": "latest",
                "inputMapping": {"text": "{{input.text}}"},
                "outputMapping": {"child_result": "output"},
            },
        ),
        _node("out1", "output"),
    ],
    "edges": [
        {"id": "e1", "source": "in1", "target": "sub"},
        {"id": "e2", "source": "sub", "target": "out1"},
    ],
}


@pytest.mark.asyncio
async def test_trigger_execution_wires_subworkflow_runner():
    engine = create_async_engine(
        "sqlite+aiosqlite://",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with factory() as s:
            s.add_all(
                [
                    Organization(id=1, name="OrgA", owner_id=1),
                    User(
                        id=1,
                        username="u1",
                        email="u1@example.com",
                        hashed_password="x",
                        role="user",
                        organization_id=1,
                        is_active=True,
                    ),
                    Workflow(
                        id=1,
                        name="parent",
                        flow_data=PARENT_FLOW,
                        is_active=True,
                        organization_id=1,
                        created_by=1,
                    ),
                    Workflow(
                        id=2,
                        name="child",
                        flow_data=CHILD_FLOW,
                        is_active=True,
                        organization_id=1,
                        created_by=1,
                    ),
                ]
            )
            await s.flush()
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
            s.add(trigger)
            await s.commit()
            trigger_id = trigger.id

        outcome = await execute_trigger(
            trigger_id,
            input_data={"text": "hello-child"},
            session_factory=factory,
        )
        assert outcome.status == "success", outcome.error

        async with factory() as s:
            executions = (
                (await s.execute(select(WorkflowExecution).order_by(WorkflowExecution.id)))
                .scalars()
                .all()
            )
            parent = next(row for row in executions if row.workflow_id == 1)
            child = next(row for row in executions if row.workflow_id == 2)
            assert parent.status == "completed"
            assert child.status == "completed"
            assert child.parent_execution_id == parent.id, "子流程执行未关联父执行"
            assert child.executed_by == 1
            assert child.organization_id == 1
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_trigger_stale_engine_cannot_write_checkpoint_or_heartbeat(monkeypatch):
    """批次八十二 M7b：触发执行被新 resume 接管后，旧引擎回调必须被租约 fence。

    变异判别：删除 trigger checkpoint WHERE 的 resume_token 条件 / 删除
    heartbeat 的 token 比较 → 旧引擎覆盖新租约 checkpoint/saved_at → 本用例红。
    """
    engine = create_async_engine(
        "sqlite+aiosqlite://",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with factory() as s:
            s.add_all(
                [
                    Organization(id=1, name="OrgA", owner_id=1),
                    User(
                        id=1,
                        username="u1",
                        email="u1@example.com",
                        hashed_password="x",
                        role="user",
                        organization_id=1,
                        is_active=True,
                    ),
                    Workflow(
                        id=1,
                        name="wf",
                        flow_data=CHILD_FLOW,
                        is_active=True,
                        organization_id=1,
                        created_by=1,
                    ),
                ]
            )
            await s.flush()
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
            s.add(trigger)
            await s.commit()
            trigger_id = trigger.id

        takeover_checkpoint = {
            "status": "running",
            "workflow_id": 1,
            "saved_at": "2020-01-01T00:00:00+00:00",
            "owner": "new-lease",
        }
        captured: dict = {}

        class _FakeEngine:
            def __init__(self, config, **kwargs):
                self.execution_id = kwargs["execution_id"]
                captured["checkpoint"] = kwargs["checkpoint_callback"]

            def set_heartbeat_callback(self, callback) -> None:
                captured["heartbeat"] = callback

            def set_subworkflow_runner(self, runner) -> None:
                captured["runner"] = runner

            async def execute(self, input_data):
                # 模拟：租约过期，新 resume 接管了同一执行行。
                async with factory() as s:
                    row = await s.get(WorkflowExecution, self.execution_id)
                    row.status = "running"
                    row.resume_token = "lease:new"
                    row.checkpoint_json = dict(takeover_checkpoint)
                    await s.commit()
                await captured["checkpoint"]({"status": "stale-write", "owner": "old-lease"})
                await captured["heartbeat"]()
                return {"status": "completed", "success": True}

            def get_node_results(self):
                return []

        monkeypatch.setattr("app.services.workflow_engine.WorkflowEngine", _FakeEngine)
        await execute_trigger(
            trigger_id,
            input_data={"text": "takeover"},
            session_factory=factory,
        )

        async with factory() as s:
            row = (
                await s.execute(select(WorkflowExecution).where(WorkflowExecution.workflow_id == 1))
            ).scalar_one()
        assert row.resume_token == "lease:new", "旧触发引擎不得改写租约归属"
        assert row.status == "running", "旧触发引擎的终态写入必须被 fence"
        assert row.checkpoint_json == takeover_checkpoint, (
            "旧触发引擎的 checkpoint/心跳不得覆盖新租约行: "
            f"{row.checkpoint_json} != {takeover_checkpoint}"
        )
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_sync_trigger_run_status_after_hitl_resume_reject():
    """审批恢复/拒绝/取消必须把终态写回触发器运行记录（不再永久 paused）。"""
    engine = create_async_engine(
        "sqlite+aiosqlite://",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with factory() as s:
            s.add_all(
                [
                    Organization(id=1, name="OrgA", owner_id=1),
                    User(
                        id=1,
                        username="u1",
                        email="u1@example.com",
                        hashed_password="x",
                        role="user",
                        organization_id=1,
                        is_active=True,
                    ),
                    Workflow(
                        id=1,
                        name="wf",
                        flow_data=CHILD_FLOW,
                        is_active=True,
                        organization_id=1,
                        created_by=1,
                    ),
                ]
            )
            await s.flush()
            trigger = WorkflowTrigger(
                organization_id=1,
                workflow_id=1,
                trigger_type="schedule",
                cron="*/5 * * * *",
                timezone="UTC",
                enabled=True,
                next_run_at=NOW,
                last_status="paused",
                created_by=1,
            )
            s.add(trigger)
            await s.flush()
            run = WorkflowTriggerRun(
                trigger_id=trigger.id,
                execution_id=999,
                status="paused",
                attempts=1,
                is_test=False,
            )
            s.add(run)
            await s.commit()
            trigger_id, run_id = trigger.id, run.id

        async with factory() as s:
            assert await sync_trigger_run_status(s, 999, "completed") == run_id
            run = await s.get(WorkflowTriggerRun, run_id)
            trigger = await s.get(WorkflowTrigger, trigger_id)
            assert run.status == "success" and run.finished_at is not None
            assert trigger.last_status == "success"

            # 再次暂停 → 拒绝：failed 且带原因。
            run.status = "paused"
            run.finished_at = None
            trigger.last_status = "paused"
            await s.commit()
            await sync_trigger_run_status(s, 999, "rejected", error="审批被拒绝")
            run = await s.get(WorkflowTriggerRun, run_id)
            trigger = await s.get(WorkflowTrigger, trigger_id)
            assert run.status == "failed"
            assert run.error == "审批被拒绝"
            assert trigger.last_status == "failed"

            # 无关联执行：幂等空操作。
            assert await sync_trigger_run_status(s, 123456, "completed") is None
    finally:
        await engine.dispose()

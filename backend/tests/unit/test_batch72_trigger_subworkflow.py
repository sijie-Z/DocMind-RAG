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
from app.models.workflow import Workflow, WorkflowExecution, WorkflowNodeRun
from app.models.workflow_trigger import WorkflowTrigger, WorkflowTriggerRun
from app.services.workflow_trigger_service import (
    _finalize_execution,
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
                captured["node_run"] = kwargs["node_run_callback"]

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
                await captured["node_run"](
                    {
                        "node_id": "stale-trigger-node",
                        "node_type": "input",
                        "status": "completed",
                        "attempt": 1,
                    }
                )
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
        async with factory() as s:
            stale_rows = (
                (
                    await s.execute(
                        select(WorkflowNodeRun).where(
                            WorkflowNodeRun.node_id == "stale-trigger-node"
                        )
                    )
                )
                .scalars()
                .all()
            )
        assert stale_rows == [], "旧触发引擎不得为新租约追加节点运行行"
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_trigger_node_run_write_is_atomic_against_takeover_between_check_and_insert(
    monkeypatch,
):
    """批次八十二复审：触发节点运行插入与租约谓词必须原子（无先读后写窗口）。"""
    from sqlalchemy import update

    import app.services.workflow_trigger_service as trigger_mod
    from app.services.workflow_trigger_service import _execution_callbacks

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
            s.add(
                Workflow(
                    id=1,
                    name="wf",
                    flow_data=CHILD_FLOW,
                    is_active=True,
                    organization_id=1,
                    created_by=1,
                )
            )
            await s.flush()
            execution = WorkflowExecution(
                workflow_id=1,
                status="running",
                resume_token="lease:old",
                checkpoint_json={"status": "running", "owner": "old-lease"},
            )
            s.add(execution)
            await s.commit()
            execution_id = execution.id

        _checkpoint_cb, node_run_cb, _heartbeat_cb = _execution_callbacks(
            factory,
            execution_id=execution_id,
            workflow_id=1,
            lease_token="lease:old",
        )
        original_insert = trigger_mod.record_node_run_on_session

        async def takeover_then_insert(db, payload, **kwargs):
            await db.execute(
                update(WorkflowExecution)
                .where(WorkflowExecution.id == execution_id)
                .values(status="running", resume_token="lease:new")
                .execution_options(synchronize_session=False)
            )
            await db.commit()
            return await original_insert(db, payload, **kwargs)

        monkeypatch.setattr(trigger_mod, "record_node_run_on_session", takeover_then_insert)
        await node_run_cb(
            {
                "node_id": "stale-race-trigger-node",
                "node_type": "input",
                "status": "completed",
                "attempt": 1,
            }
        )

        async with factory() as s:
            stale_rows = (
                (
                    await s.execute(
                        select(WorkflowNodeRun).where(
                            WorkflowNodeRun.node_id == "stale-race-trigger-node"
                        )
                    )
                )
                .scalars()
                .all()
            )
        assert stale_rows == [], "接管后旧触发引擎不得插入节点运行行"
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_trigger_terminal_write_is_fenced_by_lease():
    """批次八十二：触发执行终态写入必须绑定本 worker 租约。

    变异判别：删除 ``_finalize_execution`` 的 ``expected_lease_token`` WHERE →
    旧触发引擎会把新 resume 接管后的 running 行覆盖成 completed → 本用例红。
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
            s.add(
                Workflow(
                    id=1,
                    name="wf",
                    flow_data=CHILD_FLOW,
                    is_active=True,
                    organization_id=1,
                    created_by=1,
                )
            )
            await s.flush()
            execution = WorkflowExecution(
                workflow_id=1,
                status="running",
                resume_token="lease:new",
                checkpoint_json={"status": "running", "owner": "new-lease"},
            )
            s.add(execution)
            await s.commit()
            execution_id = execution.id

        await _finalize_execution(
            factory,
            execution_id,
            status="completed",
            error=None,
            resume_token=None,
            expected_lease_token="lease:old",
        )
        async with factory() as s:
            row = await s.get(WorkflowExecution, execution_id)
        assert row.status == "running" and row.resume_token == "lease:new", (
            "旧租约的触发终态写入必须 rowcount=0"
        )

        await _finalize_execution(
            factory,
            execution_id,
            status="completed",
            error=None,
            resume_token=None,
            expected_lease_token="lease:new",
        )
        async with factory() as s:
            row = await s.get(WorkflowExecution, execution_id)
        assert row.status == "completed" and row.resume_token is None
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_trigger_heartbeat_toctou_cannot_override_new_lease():
    """触发心跳读行后被接管：原子条件 UPDATE 必须拒绝旧租约写入。"""
    from sqlalchemy import update

    from app.services.workflow_trigger_service import _execution_callbacks

    engine = create_async_engine(
        "sqlite+aiosqlite://",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    takeover_checkpoint = {
        "status": "running",
        "workflow_id": 1,
        "saved_at": "2021-01-01T00:00:00+00:00",
        "owner": "new-lease",
    }
    try:
        async with factory() as s:
            s.add(
                Workflow(
                    id=1,
                    name="wf",
                    flow_data=CHILD_FLOW,
                    is_active=True,
                    organization_id=1,
                    created_by=1,
                )
            )
            await s.flush()
            execution = WorkflowExecution(
                workflow_id=1,
                status="running",
                resume_token="lease:old",
                checkpoint_json={
                    "status": "running",
                    "workflow_id": 1,
                    "saved_at": "2020-01-01T00:00:00+00:00",
                    "owner": "old-lease",
                },
            )
            s.add(execution)
            await s.commit()
            execution_id = execution.id

        class _TakeoverCtx:
            def __init__(self):
                self._cm = None
                self.taken = False

            async def __aenter__(self):
                self._cm = factory()
                session = await self._cm.__aenter__()
                original_get = session.get

                async def get_then_takeover(model, ident, *args, **kwargs):
                    loaded = await original_get(model, ident, *args, **kwargs)
                    if model is WorkflowExecution and not self.taken:
                        self.taken = True
                        await session.execute(
                            update(WorkflowExecution)
                            .where(WorkflowExecution.id == ident)
                            .values(
                                status="running",
                                resume_token="lease:new",
                                checkpoint_json=dict(takeover_checkpoint),
                            )
                            .execution_options(synchronize_session=False)
                        )
                        await session.commit()
                    return loaded

                session.get = get_then_takeover
                return session

            async def __aexit__(self, exc_type, exc, tb):
                return await self._cm.__aexit__(exc_type, exc, tb)

        class _TakeoverFactory:
            def __call__(self):
                return _TakeoverCtx()

        _checkpoint_cb, _node_cb, heartbeat_cb = _execution_callbacks(
            _TakeoverFactory(),
            execution_id=execution_id,
            workflow_id=1,
            lease_token="lease:old",
        )
        await heartbeat_cb()

        async with factory() as s:
            row = await s.get(WorkflowExecution, execution_id)
        assert row.resume_token == "lease:new"
        assert row.checkpoint_json == takeover_checkpoint, (
            "触发心跳 TOCTOU 不得覆盖新租约 checkpoint: "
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

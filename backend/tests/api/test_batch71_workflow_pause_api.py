"""批次七十一 E：HITL/检查点/恢复/取消/子流程 API 端到端。

真 SQLite（``Base.metadata.create_all`` + StaticPool）+ 真引擎 + httpx ASGI。

变异判别：
- 端点把 paused 误写成 completed/failed → pause 用例红；
- 恢复忽略 checkpoint/node-run 复用 → 节点运行行重复计数用例红；
- 删除令牌校验 → wrong-token 用例红；
- 删除超时收口 → timeout 用例红；
- 子流程不建关联执行记录 → parent_execution_id 用例红。
"""

from __future__ import annotations

import asyncio
import copy
from unittest.mock import MagicMock

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

PAUSE_REASON = "需要主管审批"


def _flow_with_approval(timeout_seconds: int = 3600) -> dict:
    return {
        "nodes": [
            {
                "id": "in1",
                "type": "input",
                "data": {"prompt": "{{input}}"},
                "position": {"x": 0, "y": 0},
            },
            {
                "id": "ap1",
                "type": "approval",
                "data": {"reason": PAUSE_REASON, "timeoutSeconds": timeout_seconds},
                "position": {"x": 1, "y": 0},
            },
            {"id": "out1", "type": "output", "data": {}, "position": {"x": 2, "y": 0}},
        ],
        "edges": [
            {"id": "e1", "source": "in1", "target": "ap1"},
            {"id": "e2", "source": "ap1", "target": "out1"},
        ],
    }


def _linear_flow(prefix: str = "") -> dict:
    return {
        "nodes": [
            {
                "id": f"in{prefix}",
                "type": "input",
                "data": {"prompt": "{{input}}"},
                "position": {"x": 0, "y": 0},
            },
            {"id": f"out{prefix}", "type": "output", "data": {}, "position": {"x": 1, "y": 0}},
        ],
        "edges": [{"id": f"e{prefix}", "source": f"in{prefix}", "target": f"out{prefix}"}],
    }


def _make_user():
    user = MagicMock()
    user.id = 1
    user.username = "wfowner"
    user.organization_id = 1
    user.role = "user"
    user.is_superuser = False
    user.is_active = True
    return user


async def _seed(flow_data: dict, *, extra_flows: list[dict] | None = None):
    from app.models import Base
    from app.models.workflow import Workflow

    db_engine = create_async_engine("sqlite+aiosqlite:///:memory:", poolclass=StaticPool)
    async with db_engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(db_engine, expire_on_commit=False)
    extra_ids: list[int] = []
    async with factory() as session:
        for extra in extra_flows or []:
            row = Workflow(name="extra", flow_data=extra, created_by=1, organization_id=1)
            session.add(row)
            await session.flush()
            extra_ids.append(row.id)
        workflow = Workflow(
            name="batch71-api", flow_data=flow_data, created_by=1, organization_id=1
        )
        session.add(workflow)
        await session.commit()
        workflow_id = workflow.id
    return db_engine, factory, workflow_id, extra_ids


async def _call(factory, method: str, url: str, **kwargs):
    from app.core.database import get_db
    from app.core.security import get_current_user
    from app.main import app

    async def _override_db():
        async with factory() as session:
            yield session

    app.dependency_overrides[get_db] = _override_db
    app.dependency_overrides[get_current_user] = _make_user
    try:
        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            return await client.request(method, url, **kwargs)
    finally:
        app.dependency_overrides.clear()


@pytest.fixture
def audit_calls(monkeypatch):
    from app.services.audit_service import audit_service

    calls: list[tuple[tuple, dict]] = []

    async def fake(*args, **kwargs):
        calls.append((args, kwargs))

    monkeypatch.setattr(audit_service, "log_activity", fake)
    return calls


async def _execute_paused(factory, workflow_id: int) -> dict:
    response = await _call(
        factory,
        "POST",
        f"/api/v1/workflows/{workflow_id}/execute",
        params={"stream": "false"},
        json={"text": "hello"},
    )
    assert response.status_code == 200, response.text
    return response.json()["data"]


async def _execution_row(factory, execution_id: int):
    from app.models.workflow import WorkflowExecution

    async with factory() as session:
        return await session.get(WorkflowExecution, execution_id)


async def _node_run_rows(factory, execution_id: int):
    from app.models.workflow import WorkflowNodeRun

    async with factory() as session:
        return (
            (
                await session.execute(
                    select(WorkflowNodeRun).where(WorkflowNodeRun.execution_id == execution_id)
                )
            )
            .scalars()
            .all()
        )


@pytest.mark.asyncio
async def test_execute_pauses_persists_checkpoint_and_lists_paused(audit_calls):
    db_engine, factory, workflow_id, _ = await _seed(_flow_with_approval())
    try:
        data = await _execute_paused(factory, workflow_id)
        assert data["status"] == "paused"
        assert data["paused"] is True
        assert data["resume_token"]
        assert data["pause"]["reason"] == PAUSE_REASON
        assert data["pause"]["node_id"] == "ap1"

        execution = await _execution_row(factory, data["execution_id"])
        assert execution.status == "paused"
        assert execution.resume_token == data["resume_token"]
        assert execution.checkpoint_json["pending_approval"]["node_id"] == "ap1"
        assert execution.checkpoint_json["node_status"]["in1"] == "completed"
        assert execution.completed_at is None
        node_ids = {item["node_id"]: item["status"] for item in execution.node_results}
        assert node_ids == {"in1": "completed"}

        listing = await _call(factory, "GET", "/api/v1/workflows/executions/paused")
        assert listing.status_code == 200, listing.text
        items = listing.json()["data"]["items"]
        assert any(item["id"] == data["execution_id"] for item in items)
        item = next(item for item in items if item["id"] == data["execution_id"])
        assert item["pause_reason"] == PAUSE_REASON
        assert item["resume_token"] == data["resume_token"]
        assert any(args and args[1] == "workflow_execution_pause" for args, _ in audit_calls)
    finally:
        await db_engine.dispose()


@pytest.mark.asyncio
async def test_resume_approve_completes_without_duplicate_node_runs(audit_calls):
    db_engine, factory, workflow_id, _ = await _seed(_flow_with_approval())
    try:
        paused = await _execute_paused(factory, workflow_id)
        response = await _call(
            factory,
            "POST",
            f"/api/v1/workflows/executions/{paused['execution_id']}/resume",
            json={
                "decision": "approve",
                "comment": "同意",
                "resume_token": paused["resume_token"],
            },
        )
        assert response.status_code == 200, response.text
        data = response.json()["data"]
        assert data["status"] == "completed"
        assert data["output"]["success"] is True

        execution = await _execution_row(factory, paused["execution_id"])
        assert execution.status == "completed"
        assert execution.completed_at is not None
        assert execution.resume_token is None
        results = {item["node_id"]: item for item in execution.node_results}
        assert results["ap1"]["status"] == "completed"
        assert results["ap1"]["output"]["node_outputs"]["ap1"]["decision"] == "approved"
        assert results["out1"]["status"] == "completed"

        rows = await _node_run_rows(factory, paused["execution_id"])
        counts: dict[str, int] = {}
        for row in rows:
            counts[row.node_id] = counts.get(row.node_id, 0) + 1
        assert counts == {"in1": 1, "ap1": 1, "out1": 1}, f"节点被重复执行: {counts}"
        assert {row.attempt for row in rows} == {1}
        actions = [args[1] for args, _ in audit_calls if args]
        assert "workflow_execution_resume" in actions
    finally:
        await db_engine.dispose()


@pytest.mark.asyncio
async def test_resume_rejects_wrong_token(audit_calls):
    db_engine, factory, workflow_id, _ = await _seed(_flow_with_approval())
    try:
        paused = await _execute_paused(factory, workflow_id)
        response = await _call(
            factory,
            "POST",
            f"/api/v1/workflows/executions/{paused['execution_id']}/resume",
            json={"decision": "approve", "resume_token": "wrong-token"},
        )
        assert response.status_code == 400, response.text
        execution = await _execution_row(factory, paused["execution_id"])
        assert execution.status == "paused"
    finally:
        await db_engine.dispose()


@pytest.mark.asyncio
async def test_initial_run_holds_lease_and_heartbeats_during_long_node(monkeypatch, audit_calls):
    """首跑即持 lease；长节点心跳持续刷新 saved_at，窗口内 resume 必须 409。"""
    from app.core.config import settings
    from app.main import app
    from app.models.workflow import WorkflowExecution
    from app.services.workflow_engine import NodeExecutor, WorkflowEngine

    monkeypatch.setattr(settings, "WORKFLOW_RESUME_HEARTBEAT_SECONDS", 1)
    monkeypatch.setattr(settings, "WORKFLOW_RESUME_LEASE_SECONDS", 2)
    original_get_executor = WorkflowEngine.get_executor

    class _SlowNode(NodeExecutor):
        async def execute(self, state):
            await asyncio.sleep(3.5)
            return {
                "node_outputs": {self.node.id: {"ok": True}},
                "context": {"slow_done": True},
            }

    def fake_get_executor(self, node_obj):
        if node_obj.id == "slow":
            return _SlowNode(node_obj, {})
        return original_get_executor(self, node_obj)

    monkeypatch.setattr(WorkflowEngine, "get_executor", fake_get_executor)

    flow = {
        "nodes": [
            {
                "id": "in1",
                "type": "input",
                "data": {"prompt": "{{input}}"},
                "position": {"x": 0, "y": 0},
            },
            {"id": "slow", "type": "transform", "data": {}, "position": {"x": 1, "y": 0}},
            {"id": "out1", "type": "output", "data": {}, "position": {"x": 2, "y": 0}},
        ],
        "edges": [
            {"id": "e1", "source": "in1", "target": "slow"},
            {"id": "e2", "source": "slow", "target": "out1"},
        ],
    }
    db_engine, factory, workflow_id, _ = await _seed(flow)
    from app.core.database import get_db
    from app.core.security import get_current_user

    async def _override_db():
        async with factory() as session:
            yield session

    app.dependency_overrides[get_db] = _override_db
    app.dependency_overrides[get_current_user] = _make_user
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            execute_task = asyncio.create_task(
                client.post(
                    f"/api/v1/workflows/{workflow_id}/execute",
                    params={"stream": "false"},
                    json={"text": "slow"},
                )
            )
            await asyncio.sleep(2.6)

            async with factory() as session:
                row = (
                    (
                        await session.execute(
                            select(WorkflowExecution)
                            .where(WorkflowExecution.workflow_id == workflow_id)
                            .order_by(WorkflowExecution.id.desc())
                        )
                    )
                    .scalars()
                    .first()
                )
            assert row is not None and row.status == "running"
            assert (row.resume_token or "").startswith("lease:"), "首跑未持有 lease"

            blocked = await client.post(
                f"/api/v1/workflows/executions/{row.id}/resume",
                json={"decision": "approve", "resume_token": "lease-probe"},
            )
            assert blocked.status_code == 409, blocked.text

            executed = await execute_task
            assert executed.status_code == 200, executed.text
            assert executed.json()["data"]["status"] == "completed"

        async with factory() as session:
            row = (
                (
                    await session.execute(
                        select(WorkflowExecution)
                        .where(WorkflowExecution.workflow_id == workflow_id)
                        .order_by(WorkflowExecution.id.desc())
                    )
                )
                .scalars()
                .first()
            )
        assert row.status == "completed"
        assert row.resume_token is None
    finally:
        app.dependency_overrides.clear()
        await db_engine.dispose()


@pytest.mark.asyncio
async def test_resume_lease_blocks_duplicate_engine_until_stale(audit_calls):
    """同一执行被恢复引擎持有 lease 时重复 resume 409；租约过期后允许接管。"""
    db_engine, factory, workflow_id, _ = await _seed(_flow_with_approval())
    try:
        paused = await _execute_paused(factory, workflow_id)
        from datetime import UTC, datetime, timedelta

        from app.models.workflow import WorkflowExecution

        async with factory() as session:
            row = await session.get(WorkflowExecution, paused["execution_id"])
            checkpoint = dict(row.checkpoint_json)
            checkpoint["saved_at"] = datetime.now(UTC).isoformat()
            row.status = "running"
            row.resume_token = "lease:active"
            row.checkpoint_json = checkpoint
            await session.commit()

        blocked = await _call(
            factory,
            "POST",
            f"/api/v1/workflows/executions/{paused['execution_id']}/resume",
            json={"decision": "approve", "resume_token": paused["resume_token"]},
        )
        assert blocked.status_code == 409, blocked.text
        execution = await _execution_row(factory, paused["execution_id"])
        assert execution.status == "running"

        # 未租约但 saved_at 新鲜的 running 行同样不得被并发 resume 接管。
        async with factory() as session:
            row = await session.get(WorkflowExecution, paused["execution_id"])
            checkpoint = dict(row.checkpoint_json)
            checkpoint["saved_at"] = datetime.now(UTC).isoformat()
            row.resume_token = None
            row.checkpoint_json = checkpoint
            await session.commit()
        unleased = await _call(
            factory,
            "POST",
            f"/api/v1/workflows/executions/{paused['execution_id']}/resume",
            json={"decision": "approve", "resume_token": paused["resume_token"]},
        )
        assert unleased.status_code == 409, unleased.text

        # 租约过期（模拟 worker 崩溃）→ 新恢复请求接管并完成。
        async with factory() as session:
            row = await session.get(WorkflowExecution, paused["execution_id"])
            checkpoint = dict(row.checkpoint_json)
            checkpoint["saved_at"] = (datetime.now(UTC) - timedelta(seconds=3600)).isoformat()
            row.checkpoint_json = checkpoint
            await session.commit()

        resumed = await _call(
            factory,
            "POST",
            f"/api/v1/workflows/executions/{paused['execution_id']}/resume",
            json={"decision": "approve", "resume_token": paused["resume_token"]},
        )
        assert resumed.status_code == 200, resumed.text
        execution = await _execution_row(factory, paused["execution_id"])
        assert execution.status == "completed"
        assert execution.resume_token is None
    finally:
        await db_engine.dispose()


@pytest.mark.asyncio
async def test_reject_endpoint_terminal_and_audited(audit_calls):
    db_engine, factory, workflow_id, _ = await _seed(_flow_with_approval())
    try:
        paused = await _execute_paused(factory, workflow_id)
        response = await _call(
            factory,
            "POST",
            f"/api/v1/workflows/executions/{paused['execution_id']}/reject",
            json={"reason": "资料不全", "resume_token": paused["resume_token"]},
        )
        assert response.status_code == 200, response.text
        assert response.json()["data"]["status"] == "rejected"
        execution = await _execution_row(factory, paused["execution_id"])
        assert execution.status == "rejected"
        assert execution.error_message == "资料不全"
        assert execution.completed_at is not None
        again = await _call(
            factory,
            "POST",
            f"/api/v1/workflows/executions/{paused['execution_id']}/resume",
            json={"decision": "approve", "resume_token": paused["resume_token"]},
        )
        assert again.status_code == 409
        assert any(args and args[1] == "workflow_execution_reject" for args, _ in audit_calls)
    finally:
        await db_engine.dispose()


@pytest.mark.asyncio
async def test_paused_timeout_expires_to_timed_out(audit_calls):
    db_engine, factory, workflow_id, _ = await _seed(_flow_with_approval(timeout_seconds=1))
    try:
        paused = await _execute_paused(factory, workflow_id)
        execution = await _execution_row(factory, paused["execution_id"])
        checkpoint = copy.deepcopy(execution.checkpoint_json)
        checkpoint["pending_approval"]["expires_at"] = "2000-01-01T00:00:00"
        async with factory() as session:
            row = await session.get(type(execution), execution.id)
            row.checkpoint_json = checkpoint
            await session.commit()

        response = await _call(
            factory,
            "POST",
            f"/api/v1/workflows/executions/{paused['execution_id']}/resume",
            json={"decision": "approve", "resume_token": paused["resume_token"]},
        )
        assert response.status_code == 409, response.text
        execution = await _execution_row(factory, paused["execution_id"])
        assert execution.status == "timed_out"
        assert execution.resume_token is None
        assert any(args and args[1] == "workflow_execution_timeout" for args, _ in audit_calls)

        listing = await _call(factory, "GET", "/api/v1/workflows/executions/paused")
        ids = [item["id"] for item in listing.json()["data"]["items"]]
        assert paused["execution_id"] not in ids
    finally:
        await db_engine.dispose()


@pytest.mark.asyncio
async def test_conditional_finalize_never_overwrites_cancelled_execution():
    """cancel 与完成竞态：条件 UPDATE 只允许 pending/running，不覆盖已取消终态。"""
    from app.api.v1.endpoints.workflow import _conditional_execution_update
    from app.models.workflow import WorkflowExecution

    db_engine, factory, workflow_id, _ = await _seed(_flow_with_approval())
    try:
        async with factory() as session:
            execution = WorkflowExecution(
                workflow_id=workflow_id,
                status="cancelled",
                input_data={"text": "x"},
            )
            session.add(execution)
            await session.commit()
            execution_id = execution.id

        async with factory() as session:
            updated = await _conditional_execution_update(
                session,
                execution_id,
                ("pending", "running"),
                {"status": "completed", "error_message": None},
            )
            assert updated is False
            row = await session.get(WorkflowExecution, execution_id)
            assert row.status == "cancelled"
    finally:
        await db_engine.dispose()


@pytest.mark.asyncio
async def test_cancel_paused_execution_clears_checkpoint_and_token(audit_calls):
    db_engine, factory, workflow_id, _ = await _seed(_flow_with_approval())
    try:
        paused = await _execute_paused(factory, workflow_id)
        response = await _call(
            factory,
            "POST",
            f"/api/v1/workflows/executions/{paused['execution_id']}/cancel",
        )
        assert response.status_code == 200, response.text
        assert response.json()["data"]["status"] == "cancelled"
        execution = await _execution_row(factory, paused["execution_id"])
        assert execution.status == "cancelled"
        assert execution.resume_token is None
        assert execution.checkpoint_json is None
        assert execution.completed_at is not None
        assert any(args and args[1] == "workflow_execution_cancel" for args, _ in audit_calls)
    finally:
        await db_engine.dispose()


@pytest.mark.asyncio
async def test_stale_running_manual_execution_resume_defaults_to_creator(audit_calls):
    """手工执行（无触发器标记）过期 lease 接管不得 500：以创建者身份续跑。

    回归 batch75 H-04：claim commit 后 ORM 属性可能过期；actor 解析必须只用
    标量快照，并在主体不可解析时回退审批人/创建者而不是抛错。
    """
    from datetime import UTC, datetime, timedelta

    from app.models.workflow import WorkflowExecution

    db_engine, factory, workflow_id, _ = await _seed(_linear_flow())
    try:
        async with factory() as session:
            session.add(
                WorkflowExecution(
                    workflow_id=workflow_id,
                    organization_id=1,
                    executed_by=1,
                    status="running",
                    resume_token="lease:stale",
                    checkpoint_json={
                        "saved_at": (datetime.now(UTC) - timedelta(hours=1)).isoformat()
                    },
                    input_data={"text": "hello"},
                )
            )
            await session.commit()
            execution_id = (
                await session.execute(
                    select(WorkflowExecution.id).order_by(WorkflowExecution.id.desc())
                )
            ).scalar_one()

        response = await _call(
            factory,
            "POST",
            f"/api/v1/workflows/executions/{execution_id}/resume",
            json={"decision": "approve", "resume_token": "lease:stale"},
        )
        assert response.status_code == 200, response.text
        assert response.json()["data"]["status"] == "completed"

        row = await _execution_row(factory, execution_id)
        assert row is not None and row.status == "completed"
        assert row.resume_token is None
    finally:
        await db_engine.dispose()

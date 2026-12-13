"""批次七十七 P1：工作流 node_rows 增量、checkpoint 间隔、执行详情分页。

审计：每个节点都把**累计** node_outputs/context 写进 workflow_node_runs 与
checkpoint（200 节点 ≈ 150–800MB 写放大）；执行详情返回整份 node_results。

变异点：
- 恢复累计 state_updates → ``test_node_run_payloads_are_delta_only`` RED；
- 移除 checkpoint 间隔（逐节点 emit）→ ``test_running_checkpoints...`` RED；
- 移除详情切片 → ``test_execution_detail_paginates...`` RED。
"""

from __future__ import annotations

from unittest.mock import MagicMock

import httpx
import pytest

from app.core.config import settings
from app.schemas.workflow import WorkflowConfig
from app.services.workflow_engine import WorkflowEngine

pytestmark = pytest.mark.asyncio


def _chain_flow(transform_count: int) -> dict:
    nodes = [
        {
            "id": "in1",
            "type": "input",
            "data": {"prompt": "{{input}}"},
            "position": {"x": 0, "y": 0},
        }
    ]
    edges = []
    previous = "in1"
    for index in range(transform_count):
        node_id = f"t{index}"
        nodes.append(
            {
                "id": node_id,
                "type": "transform",
                "data": {
                    "transformType": "text_slice",
                    "inputSource": previous,
                },
                "position": {"x": index + 1, "y": 0},
            }
        )
        edges.append({"id": f"e_{node_id}", "source": previous, "target": node_id})
        previous = node_id
    nodes.append(
        {
            "id": "out1",
            "type": "output",
            "data": {},
            "position": {"x": transform_count + 1, "y": 0},
        }
    )
    edges.append({"id": "e_out", "source": previous, "target": "out1"})
    return {"nodes": nodes, "edges": edges}


async def _run_engine(transform_count: int, *, interval: int):
    checkpoints: list[dict] = []
    node_runs: list[dict] = []

    async def checkpoint_cb(checkpoint):
        checkpoints.append(checkpoint)

    async def node_run_cb(payload):
        node_runs.append(payload)

    engine = WorkflowEngine(
        WorkflowConfig(**_chain_flow(transform_count)),
        organization_id=1,
        user_id=1,
        workflow_id=1,
        execution_id=1,
        checkpoint_callback=checkpoint_cb,
        node_run_callback=node_run_cb,
    )
    old_interval = settings.WORKFLOW_CHECKPOINT_INTERVAL_NODES
    settings.WORKFLOW_CHECKPOINT_INTERVAL_NODES = interval
    try:
        result = await engine.execute({"text": "hello"})
    finally:
        settings.WORKFLOW_CHECKPOINT_INTERVAL_NODES = old_interval
    return result, checkpoints, node_runs


async def test_node_run_payloads_are_delta_only():
    result, _checkpoints, node_runs = await _run_engine(3, interval=100)
    assert result.get("success") is True
    by_node = {payload["node_id"]: payload for payload in node_runs}
    t2 = by_node["t2"]
    outputs = t2["state_updates_json"]["node_outputs"]
    assert set(outputs) == {"t2"}, f"node_run 必须只存本节点增量，实际 {sorted(outputs)}"
    assert "in1" not in outputs and "t1" not in outputs


async def test_running_checkpoints_are_interval_bounded():
    # 1 input + 21 transforms + 1 output = 23 个节点；interval=5 → 4 次运行中快照。
    result, checkpoints, _node_runs = await _run_engine(21, interval=5)
    assert result.get("success") is True
    assert len(checkpoints) == 4, f"interval=5/23 节点应 4 次 checkpoint，实际 {len(checkpoints)}"
    running = [cp for cp in checkpoints if cp.get("status") == "running"]
    assert len(running) == 4


def _make_user():
    user = MagicMock()
    user.id = 1
    user.username = "wfowner"
    user.organization_id = 1
    user.role = "user"
    user.is_superuser = False
    user.is_active = True
    return user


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


async def test_execution_detail_paginates_node_results():
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
    from sqlalchemy.pool import StaticPool

    from app.models import Base
    from app.models.workflow import Workflow, WorkflowExecution

    engine = create_async_engine("sqlite+aiosqlite:///:memory:", poolclass=StaticPool)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with factory() as session:
            workflow = Workflow(
                name="wf", flow_data=_chain_flow(1), created_by=1, organization_id=1
            )
            session.add(workflow)
            await session.flush()
            execution = WorkflowExecution(
                workflow_id=workflow.id,
                organization_id=1,
                executed_by=1,
                status="completed",
                input_data={},
                node_results=[
                    {"node_id": f"n{index}", "node_type": "transform", "status": "completed"}
                    for index in range(500)
                ],
            )
            session.add(execution)
            await session.commit()
            execution_id = execution.id

        default = await _call(factory, "GET", f"/api/v1/workflows/executions/{execution_id}")
        assert default.status_code == 200, default.text
        data = default.json()["data"]
        assert len(data["node_results"]) == 50, "默认详情必须限制 node_results 页大小"
        assert data["node_results_total"] == 500
        assert data["node_results_has_more"] is True

        paged = await _call(
            factory,
            "GET",
            f"/api/v1/workflows/executions/{execution_id}",
            params={"node_results_offset": 480, "node_results_limit": 50},
        )
        payload = paged.json()["data"]
        assert len(payload["node_results"]) == 20
        assert payload["node_results_offset"] == 480
        assert payload["node_results_has_more"] is False
        assert payload["node_results"][0]["node_id"] == "n480"
    finally:
        await engine.dispose()

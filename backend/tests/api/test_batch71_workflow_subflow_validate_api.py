"""批次七十一 E2：严格图校验端点 + 子流程执行关联（真库 + 真引擎）。

变异判别：
- 删除 /validate 的严格校验 → unreachable 用例红（valid=true）；
- 子流程 runner 不写 parent_execution_id → 关联用例红；
- 子流程不校验权限 → 权限用例红（跨组织 404/失败）。
"""

from __future__ import annotations

from unittest.mock import MagicMock

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool


def _make_user(user_id: int = 1, org_id: int = 1):
    user = MagicMock()
    user.id = user_id
    user.username = f"user{user_id}"
    user.organization_id = org_id
    user.role = "user"
    user.is_superuser = False
    user.is_active = True
    return user


async def _call(factory, method: str, url: str, user=None, **kwargs):
    from app.core.database import get_db
    from app.core.security import get_current_user
    from app.main import app

    async def _override_db():
        async with factory() as session:
            yield session

    app.dependency_overrides[get_db] = _override_db
    app.dependency_overrides[get_current_user] = lambda: user or _make_user()
    try:
        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            return await client.request(method, url, **kwargs)
    finally:
        app.dependency_overrides.clear()


async def _engine_and_factory():
    from app.models import Base

    engine = create_async_engine("sqlite+aiosqlite:///:memory:", poolclass=StaticPool)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    return engine, async_sessionmaker(engine, expire_on_commit=False)


def _linear(prefix: str) -> dict:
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


def _parent_flow(child_id: int, version: str | int = "latest") -> dict:
    return {
        "nodes": [
            {
                "id": "pin",
                "type": "input",
                "data": {"prompt": "{{input}}"},
                "position": {"x": 0, "y": 0},
            },
            {
                "id": "sub1",
                "type": "subworkflow",
                "data": {
                    "workflowId": child_id,
                    "version": version,
                    "inputMapping": {"text": "{{input.text}}"},
                    "outputMapping": {"child_output": "output"},
                },
                "position": {"x": 1, "y": 0},
            },
            {"id": "pout", "type": "output", "data": {}, "position": {"x": 2, "y": 0}},
        ],
        "edges": [
            {"id": "pe1", "source": "pin", "target": "sub1"},
            {"id": "pe2", "source": "sub1", "target": "pout"},
        ],
    }


@pytest.mark.asyncio
async def test_node_definitions_expose_batch71_node_types():
    engine, factory = await _engine_and_factory()
    try:
        response = await _call(factory, "GET", "/api/v1/workflows/nodes/definitions")
        assert response.status_code == 200, response.text
        types = {item["node_type"] for item in response.json()["data"]}
        assert {"approval", "loop", "subworkflow"} <= types
        # 幂等：重复获取不重复播种。
        again = await _call(factory, "GET", "/api/v1/workflows/nodes/definitions")
        rows = again.json()["data"]
        assert len([item for item in rows if item["node_type"] == "approval"]) == 1
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_validate_endpoint_reports_unreachable_and_multiple_entries():
    from app.models.workflow import Workflow

    engine, factory = await _engine_and_factory()
    try:
        flow = _linear("v")
        flow["nodes"].append(
            {"id": "island", "type": "transform", "data": {}, "position": {"x": 3, "y": 0}}
        )
        async with factory() as session:
            workflow = Workflow(name="invalid", flow_data=flow, created_by=1, organization_id=1)
            session.add(workflow)
            await session.commit()
            workflow_id = workflow.id

        response = await _call(factory, "POST", f"/api/v1/workflows/{workflow_id}/validate")
        assert response.status_code == 200, response.text
        data = response.json()["data"]
        assert data["valid"] is False
        joined = "；".join(data["issues"])
        assert "不可达" in joined or "起始节点" in joined

        ok_flow_response = await _call(
            factory,
            "POST",
            "/api/v1/workflows/",
            json={"name": "valid", "flow_data": _linear("ok")},
        )
        assert ok_flow_response.status_code == 200, ok_flow_response.text
        valid_id = ok_flow_response.json()["data"]["id"]
        valid = await _call(factory, "POST", f"/api/v1/workflows/{valid_id}/validate")
        assert valid.json()["data"]["valid"] is True
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_validate_endpoint_can_target_a_fixed_version():
    """默认校验草稿；发布前应能校验即将发布的 target 版本快照。"""
    from app.models.workflow import Workflow, WorkflowVersion

    engine, factory = await _engine_and_factory()
    try:
        invalid_version_flow = _linear("v")
        invalid_version_flow["nodes"].append(
            {"id": "island", "type": "transform", "data": {}, "position": {"x": 9, "y": 9}}
        )
        async with factory() as session:
            workflow = Workflow(
                name="draft-vs-version",
                flow_data=_linear("draft"),
                created_by=1,
                organization_id=1,
            )
            session.add(workflow)
            await session.flush()
            version = WorkflowVersion(
                workflow_id=workflow.id,
                organization_id=1,
                version_number=1,
                flow_data=invalid_version_flow,
                name="v1",
                created_by=1,
            )
            session.add(version)
            await session.commit()
            workflow_id = workflow.id

        draft = await _call(factory, "POST", f"/api/v1/workflows/{workflow_id}/validate")
        assert draft.json()["data"]["valid"] is True
        assert draft.json()["data"]["source"] == "draft"

        target = await _call(
            factory,
            "POST",
            f"/api/v1/workflows/{workflow_id}/validate?version_number=1",
        )
        data = target.json()["data"]
        assert data["valid"] is False
        assert data["version_number"] == 1
        assert data["source"] == "version"
        assert any("不可达" in issue or "起始节点" in issue for issue in data["issues"])

        missing = await _call(
            factory,
            "POST",
            f"/api/v1/workflows/{workflow_id}/validate?version_number=99",
        )
        assert missing.status_code == 404
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_subworkflow_creates_child_execution_linked_to_parent():
    from app.models.workflow import Workflow, WorkflowExecution

    engine, factory = await _engine_and_factory()
    try:
        async with factory() as session:
            child = Workflow(name="child", flow_data=_linear("c"), created_by=1, organization_id=1)
            session.add(child)
            await session.flush()
            parent = Workflow(
                name="parent",
                flow_data=_parent_flow(child.id),
                created_by=1,
                organization_id=1,
            )
            session.add(parent)
            await session.commit()
            parent_id, child_id = parent.id, child.id

        response = await _call(
            factory,
            "POST",
            f"/api/v1/workflows/{parent_id}/execute",
            params={"stream": "false"},
            json={"text": "hello"},
        )
        assert response.status_code == 200, response.text
        data = response.json()["data"]
        assert data["output"]["success"] is True, data
        parent_execution_id = data["execution_id"]

        async with factory() as session:
            rows = (
                (
                    await session.execute(
                        select(WorkflowExecution).where(WorkflowExecution.workflow_id == child_id)
                    )
                )
                .scalars()
                .all()
            )
        assert len(rows) == 1, "子流程未创建独立执行记录"
        child_execution = rows[0]
        assert child_execution.parent_execution_id == parent_execution_id
        assert child_execution.status == "completed"

        sub_result = next(item for item in data["node_results"] if item["node_id"] == "sub1")
        assert sub_result["status"] == "completed"
        assert (
            sub_result["output"]["node_outputs"]["sub1"]["child_execution_id"] == child_execution.id
        )
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_subworkflow_fixed_version_is_bound_to_child_execution():
    from app.models.workflow import Workflow, WorkflowExecution, WorkflowVersion

    engine, factory = await _engine_and_factory()
    try:
        async with factory() as session:
            child = Workflow(
                name="versioned-child", flow_data=_linear("v1"), created_by=1, organization_id=1
            )
            session.add(child)
            await session.flush()
            v1 = WorkflowVersion(
                workflow_id=child.id,
                organization_id=1,
                version_number=1,
                flow_data=_linear("v1"),
                name="v1",
                created_by=1,
            )
            v2 = WorkflowVersion(
                workflow_id=child.id,
                organization_id=1,
                version_number=2,
                flow_data=_linear("v2"),
                name="v2",
                created_by=1,
            )
            session.add_all([v1, v2])
            parent = Workflow(
                name="parent-fixed-version",
                flow_data=_parent_flow(child.id, version="2"),
                created_by=1,
                organization_id=1,
            )
            session.add(parent)
            await session.commit()
            parent_id, child_id, v2_id = parent.id, child.id, v2.id

        response = await _call(
            factory,
            "POST",
            f"/api/v1/workflows/{parent_id}/execute",
            params={"stream": "false"},
            json={"text": "hello"},
        )
        assert response.status_code == 200, response.text
        assert response.json()["data"]["output"]["success"] is True
        async with factory() as session:
            child_execution = (
                (
                    await session.execute(
                        select(WorkflowExecution).where(WorkflowExecution.workflow_id == child_id)
                    )
                )
                .scalars()
                .one()
            )
        assert child_execution.workflow_version_id == v2_id, "固定版本未绑定到子执行"
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_subworkflow_integer_version_pins_exact_version_not_latest():
    """节点配置 {"version": 2}（JSON 数字）也必须精确绑定 v2，不得回落 latest/v1。"""
    from app.models.workflow import Workflow, WorkflowExecution, WorkflowVersion

    engine, factory = await _engine_and_factory()
    try:
        async with factory() as session:
            child = Workflow(
                name="int-version-child",
                flow_data=_linear("v1"),
                created_by=1,
                organization_id=1,
            )
            session.add(child)
            await session.flush()
            v1 = WorkflowVersion(
                workflow_id=child.id,
                organization_id=1,
                version_number=1,
                flow_data=_linear("v1"),
                name="v1",
                created_by=1,
            )
            v2 = WorkflowVersion(
                workflow_id=child.id,
                organization_id=1,
                version_number=2,
                flow_data=_linear("v2"),
                name="v2",
                created_by=1,
            )
            session.add_all([v1, v2])
            parent = Workflow(
                name="parent-int-version",
                flow_data=_parent_flow(child.id, version=2),
                created_by=1,
                organization_id=1,
            )
            session.add(parent)
            await session.commit()
            parent_id, child_id, v2_id = parent.id, child.id, v2.id

        response = await _call(
            factory,
            "POST",
            f"/api/v1/workflows/{parent_id}/execute",
            params={"stream": "false"},
            json={"text": "hello"},
        )
        assert response.status_code == 200, response.text
        assert response.json()["data"]["output"]["success"] is True
        async with factory() as session:
            child_execution = (
                (
                    await session.execute(
                        select(WorkflowExecution).where(WorkflowExecution.workflow_id == child_id)
                    )
                )
                .scalars()
                .one()
            )
        assert child_execution.workflow_version_id == v2_id, "整数版本回落到了 latest/v1"
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_subworkflow_permission_denied_for_other_org():
    from app.models.workflow import Workflow, WorkflowExecution

    engine, factory = await _engine_and_factory()
    try:
        async with factory() as session:
            child = Workflow(
                name="foreign-child",
                flow_data=_linear("f"),
                created_by=9,
                organization_id=2,
            )
            session.add(child)
            await session.flush()
            parent = Workflow(
                name="parent-org1",
                flow_data=_parent_flow(child.id),
                created_by=1,
                organization_id=1,
            )
            session.add(parent)
            await session.commit()
            parent_id, child_id = parent.id, child.id

        response = await _call(
            factory,
            "POST",
            f"/api/v1/workflows/{parent_id}/execute",
            params={"stream": "false"},
            json={"text": "hello"},
        )
        # 子流程不可见 → 子节点失败；父执行整体 failed，且不泄露子流程内容。
        assert response.status_code == 200, response.text
        data = response.json()["data"]
        assert data["output"]["success"] is False
        sub_result = next(item for item in data["node_results"] if item["node_id"] == "sub1")
        assert sub_result["status"] == "failed"
        assert "权限" in (sub_result["error"] or "")
        async with factory() as session:
            child_executions = (
                (
                    await session.execute(
                        select(WorkflowExecution).where(WorkflowExecution.workflow_id == child_id)
                    )
                )
                .scalars()
                .all()
            )
        assert child_executions == [], "无权子流程仍创建了执行记录"
    finally:
        await engine.dispose()

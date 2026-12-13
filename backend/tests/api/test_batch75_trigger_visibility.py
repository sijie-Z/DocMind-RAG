"""批次七十五 H-04：触发器 confused deputy。

- 管理员创建的触发器执行记录不得被工作流作者（普通成员）读取；
- 触发器执行以工作流所有者身份运行（最小权限），而不是触发器创建者。

变异点：
- 删除 ``_assert_trigger_execution_visible`` → 成员读取到管理员触发器输出（红）；
- ``execute_trigger`` 改回 ``executed_by=trigger.created_by`` → 最小权限用例红。
"""

from __future__ import annotations

from datetime import datetime

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.models import Base
from app.models.organization import Organization, user_organization
from app.models.rbac import Role, user_organization_role_association
from app.models.user import User
from app.models.workflow import Workflow, WorkflowExecution
from app.models.workflow_trigger import WorkflowTrigger, WorkflowTriggerRun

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


@pytest.fixture(autouse=True)
def _silence_audit(monkeypatch):
    from app.services.audit_service import audit_service

    async def _fake(*_args, **_kwargs):
        return None

    monkeypatch.setattr(audit_service, "log_activity", _fake)


def _user(uid: int, org: int | None, *, superuser: bool = False) -> User:
    return User(
        id=uid,
        username=f"user{uid}",
        email=f"user{uid}@example.com",
        hashed_password="x",
        role="user",
        organization_id=org,
        is_active=True,
        is_superuser=superuser,
    )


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
                Organization(id=2, name="Org B", owner_id=3),
                _user(1, 1),  # OrgAdmin + 触发器创建者
                _user(2, 1),  # 普通成员 + 工作流作者
                _user(3, 2),
                _user(4, 1),  # 另一个 OrgAdmin（显式授权判断）
                _user(99, None, superuser=True),
            ]
        )
        await session.flush()
        role = Role(name="OrgAdmin", description="组织管理员", is_system_role=False)
        session.add(role)
        await session.flush()
        await session.execute(
            user_organization.insert(),
            [
                {"user_id": 1, "organization_id": 1},
                {"user_id": 2, "organization_id": 1},
                {"user_id": 3, "organization_id": 2},
                {"user_id": 4, "organization_id": 1},
            ],
        )
        await session.execute(
            user_organization_role_association.insert(),
            [
                {"user_id": 1, "organization_id": 1, "role_id": role.id},
                {"user_id": 4, "organization_id": 1, "role_id": role.id},
            ],
        )
        # 成员编写的工作流；管理员为它挂了触发器。
        session.add(
            Workflow(
                id=1,
                name="member-wf",
                flow_data=MIN_FLOW,
                is_active=True,
                organization_id=1,
                created_by=2,
            )
        )
        await session.flush()
        session.add(
            WorkflowTrigger(
                id=1,
                organization_id=1,
                workflow_id=1,
                trigger_type="schedule",
                cron="*/5 * * * *",
                timezone="UTC",
                enabled=True,
                next_run_at=datetime(2030, 1, 1),
                created_by=1,
            )
        )
        session.add(
            WorkflowExecution(
                id=100,
                workflow_id=1,
                organization_id=1,
                executed_by=2,
                status="completed",
                input_data={"input": "trigger input"},
                output_data={"secret": "admin-acl-private-doc"},
                node_results=[{"node_id": "out1", "output": {"secret": "admin-acl-private-doc"}}],
            )
        )
        await session.flush()
        session.add(
            WorkflowTriggerRun(
                trigger_id=1,
                execution_id=100,
                status="success",
                scheduled_for=datetime(2030, 1, 1),
            )
        )
        await session.commit()
    return engine, factory


async def _call(factory, user, method: str, url: str, **kwargs):
    from app.core.database import get_db
    from app.core.security import get_current_user
    from app.main import app

    async def _override_db():
        async with factory() as session:
            yield session

    app.dependency_overrides[get_db] = _override_db
    app.dependency_overrides[get_current_user] = lambda: user
    try:
        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            return await client.request(method, url, **kwargs)
    finally:
        app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_member_author_cannot_read_admin_trigger_output():
    engine, factory = await _setup()
    try:
        # 工作流作者（普通成员）即使能看到自己的工作流，也不得读取管理员
        # 触发器发起的执行输出。
        response = await _call(factory, _user(2, 1), "GET", "/api/v1/workflows/executions/100")
        assert response.status_code == 404, response.text
        assert "admin-acl-private-doc" not in response.text

        # 触发器创建者（管理员）可读。
        response = await _call(factory, _user(1, 1), "GET", "/api/v1/workflows/executions/100")
        assert response.status_code == 200, response.text
        assert response.json()["data"]["output_data"]["secret"] == "admin-acl-private-doc"

        # 同组织其他管理员可读（显式 admin 授权）。
        response = await _call(factory, _user(4, 1), "GET", "/api/v1/workflows/executions/100")
        assert response.status_code == 200, response.text

        # 平台超管可读。
        response = await _call(
            factory, _user(99, None, superuser=True), "GET", "/api/v1/workflows/executions/100"
        )
        assert response.status_code == 200, response.text
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_trigger_executes_as_workflow_owner_not_creator():
    """管理员创建的触发器在成员工作流上必须以成员所有者身份执行。"""
    engine, factory = await _setup()
    try:
        from app.services.workflow_trigger_service import execute_trigger

        outcome = await execute_trigger(
            1,
            input_data={"input": "hello"},
            is_test=True,
            session_factory=factory,
        )
        assert outcome.status == "success", outcome.error

        async with factory() as db:
            rows = (
                (await db.execute(select(WorkflowExecution).order_by(WorkflowExecution.id)))
                .scalars()
                .all()
            )
            executed = [row for row in rows if row.id != 100]
            assert len(executed) == 1
            # 工作流 created_by=2（普通成员）；触发器 created_by=1（管理员）。
            assert executed[0].executed_by == 2
    finally:
        await engine.dispose()


async def _add_marked_execution(factory, execution_id: int, creator_id: int = 1) -> None:
    """插入一条带持久触发器标记、但没有 run 关联的执行（模拟 orphan）。"""
    async with factory() as db:
        db.add(
            WorkflowExecution(
                id=execution_id,
                workflow_id=1,
                organization_id=1,
                executed_by=2,
                status="completed",
                input_data={
                    "input": "trigger input",
                    "_workflow_trigger_creator": creator_id,
                    "_workflow_trigger_id": 1,
                },
                output_data={"secret": "admin-acl-private-doc"},
                node_results=[{"node_id": "out1", "output": {"secret": "admin-acl-private-doc"}}],
            )
        )
        await db.commit()


@pytest.mark.asyncio
async def test_orphan_trigger_execution_remains_hidden_from_member():
    """test-fire 未建 run 行 / 运行行被删：持久标记仍必须拦住工作流作者。"""
    engine, factory = await _setup()
    try:
        await _add_marked_execution(factory, 200)

        response = await _call(factory, _user(2, 1), "GET", "/api/v1/workflows/executions/200")
        assert response.status_code == 404, response.text
        assert "admin-acl-private-doc" not in response.text

        response = await _call(factory, _user(1, 1), "GET", "/api/v1/workflows/executions/200")
        assert response.status_code == 200, response.text

        # 执行列表同样不向成员展示 orphan 触发器执行。
        response = await _call(factory, _user(2, 1), "GET", "/api/v1/workflows/executions")
        assert response.status_code == 200, response.text
        ids = {item["id"] for item in response.json()["data"]["items"]}
        assert 200 not in ids
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_trigger_delete_orphan_still_hidden_from_member():
    """触发器删除会删 run 行；执行记录靠 input_data 标记继续受限。"""
    engine, factory = await _setup()
    try:
        from app.services.workflow_trigger_service import execute_trigger

        outcome = await execute_trigger(
            1, input_data={"input": "hello"}, is_test=True, session_factory=factory
        )
        assert outcome.status == "success", outcome.error
        execution_id = outcome.execution_id
        assert execution_id is not None

        response = await _call(factory, _user(1, 1), "DELETE", "/api/v1/workflows/1/triggers/1")
        assert response.status_code == 200, response.text

        response = await _call(
            factory, _user(2, 1), "GET", f"/api/v1/workflows/executions/{execution_id}"
        )
        assert response.status_code == 404, response.text
        response = await _call(
            factory, _user(1, 1), "GET", f"/api/v1/workflows/executions/{execution_id}"
        )
        assert response.status_code == 200, response.text
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_retry_overwritten_execution_still_hidden_from_member():
    """调度重试把 run.execution_id 覆盖为最新执行后，旧执行仍须受限。"""
    engine, factory = await _setup()
    try:
        await _add_marked_execution(factory, 201)
        async with factory() as db:
            # run 现在指向「最新」执行 100；201 是被覆盖的旧尝试。
            run = (await db.execute(select(WorkflowTriggerRun))).scalar_one()
            run.execution_id = 100
            await db.commit()

        response = await _call(factory, _user(2, 1), "GET", "/api/v1/workflows/executions/201")
        assert response.status_code == 404, response.text
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_trigger_run_history_only_for_creator_or_admin():
    engine, factory = await _setup()
    try:
        response = await _call(factory, _user(2, 1), "GET", "/api/v1/workflows/1/triggers/1/runs")
        assert response.status_code == 404, response.text
        assert "execution_id" not in response.text

        response = await _call(factory, _user(1, 1), "GET", "/api/v1/workflows/1/triggers/1/runs")
        assert response.status_code == 200, response.text
        assert response.json()["data"]["items"][0]["execution_id"] == 100
    finally:
        await engine.dispose()


class _FakeEngine:
    instances: list[_FakeEngine] = []

    def __init__(self, config, **kwargs):
        self.kwargs = kwargs
        self.last_checkpoint = None
        _FakeEngine.instances.append(self)

    def set_checkpoint_callback(self, *_args, **_kwargs):
        return None

    def set_node_run_callback(self, *_args, **_kwargs):
        return None

    def set_heartbeat_callback(self, *_args, **_kwargs):
        return None

    def set_subworkflow_runner(self, *_args, **_kwargs):
        return None

    def set_cancel_check(self, *_args, **_kwargs):
        return None

    async def execute(self, _input):
        return {"success": True, "status": "completed"}

    def get_node_results(self):
        return []


@pytest.mark.asyncio
async def test_hitl_resume_preserves_original_execution_identity(monkeypatch):
    """审批人（管理员）resume 时，续跑引擎必须使用原执行主体（成员）身份。"""
    engine, factory = await _setup()
    try:
        from app.api.v1.endpoints import workflow as workflow_module

        async with factory() as db:
            db.add(
                WorkflowExecution(
                    id=300,
                    workflow_id=1,
                    organization_id=1,
                    executed_by=2,  # 成员作者
                    status="paused",
                    resume_token="resume-token",
                    checkpoint_json={"saved_at": "2030-01-01T00:00:00+00:00"},
                    input_data={"input": "hello"},
                )
            )
            await db.commit()

        _FakeEngine.instances.clear()
        monkeypatch.setattr(workflow_module, "WorkflowEngine", _FakeEngine)

        response = await _call(
            factory,
            _user(1, 1),  # 管理员审批人
            "POST",
            "/api/v1/workflows/executions/300/resume",
            json={"decision": "approve", "resume_token": "resume-token"},
        )
        assert response.status_code == 200, response.text
        assert _FakeEngine.instances, "resume 未启动引擎"
        assert _FakeEngine.instances[0].kwargs["user_id"] == 2
    finally:
        await engine.dispose()

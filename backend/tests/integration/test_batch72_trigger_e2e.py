"""批次七十二 E2E：工作流定时触发器与签名 Webhook 的真实链路。

RUN_INTEGRATION=1 + 真实 MySQL（临时库，用后即删）。HTTP 端点、SQLite 之外的
真实 MySQL 事务、调度器原子领取、工作流引擎、执行/运行记录落库全真；LLM 不需要
（工作流为 input→output）。审计写库打桩。
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import socket
import time
import uuid
from contextlib import asynccontextmanager
from datetime import datetime
from types import SimpleNamespace
from urllib.parse import urlparse

import httpx
import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import app.models  # noqa: F401
from app.core.config import settings
from app.core.database import Base
from app.models.organization import Organization
from app.models.rbac import Role, user_organization_role_association
from app.models.user import User
from app.models.workflow import Workflow, WorkflowExecution
from app.models.workflow_trigger import WorkflowTrigger, WorkflowTriggerRun
from app.services import identity_rate_limit
from app.services.workflow_trigger_scheduler import WorkflowTriggerScheduler

pytestmark = pytest.mark.skipif(
    os.getenv("RUN_INTEGRATION") != "1",
    reason="需要真实 MySQL（设置 RUN_INTEGRATION=1，并确保可达）",
)


def _assert_trigger_execution_input(input_data: dict, trigger_id: int, expected_text: str) -> None:
    """批次七十五：执行输入含内部触发器归属标记（保留键）。

    只对业务字段做精确断言；标记必须存在且指向本次触发器，可见性/身份依赖它。
    """
    assert isinstance(input_data, dict)
    assert input_data.get("_workflow_trigger_id") == trigger_id
    assert "_workflow_trigger_creator" in input_data
    public_input = {
        key: value for key, value in input_data.items() if not key.startswith("_workflow_trigger")
    }
    assert public_input == {"text": expected_text}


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


def _mysql_reachable() -> bool:
    raw = settings.DATABASE_URL.split("://", 1)[-1]
    parsed = urlparse("//" + raw)
    try:
        with socket.create_connection((parsed.hostname, parsed.port or 3306), timeout=2):
            return True
    except OSError:
        return False


if not _mysql_reachable():
    pytestmark = [pytestmark, pytest.mark.skip(reason="MySQL 不可达")]


@asynccontextmanager
async def _temp_mysql_stack(monkeypatch):
    from app.services.audit_service import audit_service

    async def _noop_log_activity(*args, **kwargs):
        return None

    monkeypatch.setattr(audit_service, "log_activity", _noop_log_activity)

    base_url = settings.DATABASE_URL
    tmp_db = f"docmind_b72_e2e_{uuid.uuid4().hex[:8]}"
    tmp_url = base_url.rsplit("/", 1)[0] + "/" + tmp_db
    admin_engine = create_async_engine(base_url, isolation_level="AUTOCOMMIT")
    engine = None
    try:
        async with admin_engine.connect() as conn:
            await conn.execute(text(f"CREATE DATABASE {tmp_db} CHARACTER SET utf8mb4"))
        engine = create_async_engine(tmp_url)
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        factory = async_sessionmaker(engine, expire_on_commit=False)
        async with factory() as session:
            user = User(
                username=f"b72-{uuid.uuid4().hex[:8]}",
                email=f"{uuid.uuid4().hex[:8]}@example.com",
                hashed_password="x",
                is_superuser=False,
                is_active=True,
            )
            session.add(user)
            await session.flush()
            org = Organization(name=f"b72-org-{uuid.uuid4().hex[:8]}", owner_id=user.id)
            session.add(org)
            await session.flush()
            user.organization_id = org.id
            role = Role(name="OrgAdmin", description="org admin", is_system_role=False)
            session.add(role)
            await session.flush()
            await session.execute(
                user_organization_role_association.insert(),
                [{"user_id": user.id, "organization_id": org.id, "role_id": role.id}],
            )
            workflow = Workflow(
                name="e2e-flow",
                flow_data=MIN_FLOW,
                is_active=True,
                organization_id=org.id,
                created_by=user.id,
            )
            session.add(workflow)
            await session.commit()
            await session.refresh(user)
            await session.refresh(workflow)
            user_id, org_id, workflow_id = user.id, org.id, workflow.id
        detached_user = SimpleNamespace(
            id=user_id,
            username="e2e",
            organization_id=org_id,
            is_superuser=False,
            is_active=True,
            role="user",
        )
        yield SimpleNamespace(
            factory=factory,
            engine=engine,
            user=detached_user,
            workflow_id=workflow_id,
            org_id=org_id,
        )
    finally:
        if engine is not None:
            await engine.dispose()
        async with admin_engine.connect() as conn:
            await conn.execute(text(f"DROP DATABASE IF EXISTS {tmp_db}"))
        await admin_engine.dispose()


@asynccontextmanager
async def _client(factory, user):
    from app.core.database import get_db
    from app.core.security import get_current_user
    from app.main import app

    async def _override_db():
        async with factory() as session:
            yield session

    app.dependency_overrides[get_db] = _override_db
    app.dependency_overrides[get_current_user] = lambda: user
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            yield client
    finally:
        app.dependency_overrides.clear()


def _sign(secret: str, timestamp: str, body: bytes) -> str:
    mac = hmac.new(secret.encode(), f"{timestamp}.".encode() + body, hashlib.sha256)
    return "sha256=" + mac.hexdigest()


@pytest.mark.asyncio
async def test_schedule_trigger_end_to_end(monkeypatch):
    """HTTP 创建定时触发器 → 调度器真实 tick → 工作流执行/运行记录落库。"""
    async with (
        _temp_mysql_stack(monkeypatch) as stack,
        _client(stack.factory, stack.user) as client,
    ):
        created = await client.post(
            f"/api/v1/workflows/{stack.workflow_id}/triggers",
            json={
                "type": "schedule",
                "cron": "*/5 * * * *",
                "timezone": "UTC",
                "input_mapping": {"text": "e2e-schedule"},
            },
        )
        assert created.status_code == 200, created.text
        trigger_id = created.json()["data"]["id"]

        due = datetime(2026, 3, 2, 10, 0, 0)
        async with stack.factory() as session:
            trigger = await session.get(WorkflowTrigger, trigger_id)
            trigger.next_run_at = due
            await session.commit()

        notifier_calls: list[tuple] = []

        async def notifier(*args):
            notifier_calls.append(args)

        scheduler = WorkflowTriggerScheduler(
            clock=lambda: due,
            session_factory=stack.factory,
            notifier=notifier,
        )
        fired = await scheduler.tick_once(due)
        await scheduler.wait_for_idle()
        assert fired == [trigger_id]

        async with stack.factory() as session:
            runs = (
                (
                    await session.execute(
                        select(WorkflowTriggerRun).where(
                            WorkflowTriggerRun.trigger_id == trigger_id
                        )
                    )
                )
                .scalars()
                .all()
            )
            assert len(runs) == 1
            assert runs[0].status == "success"
            execution = await session.get(WorkflowExecution, runs[0].execution_id)
            assert execution is not None
            assert execution.status == "completed"
            _assert_trigger_execution_input(execution.input_data, trigger_id, "e2e-schedule")
            trigger = await session.get(WorkflowTrigger, trigger_id)
            assert trigger.last_status == "success"
            assert trigger.next_run_at == due.replace(minute=5)
        assert notifier_calls == []


@pytest.mark.asyncio
async def test_webhook_trigger_end_to_end(monkeypatch):
    """HTTP 创建 webhook → 签名 POST → 真实执行 → 防重放 401。"""
    identity_rate_limit.reset_caches()
    async with (
        _temp_mysql_stack(monkeypatch) as stack,
        _client(stack.factory, stack.user) as client,
    ):
        created = await client.post(
            f"/api/v1/workflows/{stack.workflow_id}/triggers",
            json={
                "type": "webhook",
                "input_mapping": {"text": "payload.message"},
            },
        )
        assert created.status_code == 200, created.text
        data = created.json()["data"]
        token = data["webhook"]["token"]
        secret = data["webhook"]["secret"]
        trigger_id = data["id"]

        body = json.dumps({"payload": {"message": "e2e-webhook"}}).encode()
        ts = str(int(time.time()))
        headers = {
            "X-DocMind-Signature": _sign(secret, ts, body),
            "X-DocMind-Timestamp": ts,
            "Content-Type": "application/json",
        }
        response = await client.post(
            f"/api/v1/workflow-hooks/{token}", content=body, headers=headers
        )
        assert response.status_code == 200, response.text
        assert response.json()["data"]["status"] == "success"

        async with stack.factory() as session:
            run = (
                await session.execute(
                    select(WorkflowTriggerRun).where(WorkflowTriggerRun.trigger_id == trigger_id)
                )
            ).scalar_one()
            assert run.status == "success"
            execution = await session.get(WorkflowExecution, run.execution_id)
            _assert_trigger_execution_input(execution.input_data, trigger_id, "e2e-webhook")
            assert execution.status == "completed"
            trigger = await session.get(WorkflowTrigger, trigger_id)
            assert trigger.last_status == "success"

        replay = await client.post(f"/api/v1/workflow-hooks/{token}", content=body, headers=headers)
        assert replay.status_code == 401, replay.text
        assert replay.json()["message"] == "签名无效"

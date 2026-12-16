"""批次八十六安全 v4 API 回归：V4-C1 / V4-H3 / V4-H1。

- V4-C1：普通成员的组织绑定 ``dm_`` Key 不得被 ``is_org_admin`` 视为 OrgAdmin
  （评测管理端 403）；真正 OrgAdmin 与绑定组织内超管 Key 仍放行。
- V4-H3：组织绑定超管 Key 只在绑定组织内生效；跨组织 users.py 管理动作与
  workflow_triggers 管理/执行入口全部 404/403，绑定组织内仍可用。
- V4-H1：作者无法经子流程 inputMapping / 手工执行 body 伪造
  ``_workflow_trigger_creator`` 读取管理员代执行输出；触发器子执行沿服务器
  父执行链继承归属。

变异判别：
- ``is_org_admin`` 恢复「绑定 key == 目标组织即 True」→ C1 用例红；
- users.py / workflow.py 恢复裸 ``is_superuser`` 早退 → H3 用例红；
- 子流程透传保留键或可见性信任子执行自身标记 → H1 用例红。
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

import app.models  # noqa: F401 -- register all models for create_all
from app.core.database import Base, get_db
from app.core.security import get_current_user
from app.models.chat import ChatSession, ChatSessionStatus
from app.models.document import (
    Document,
    DocumentAcl,
    DocumentStatus,
    DocumentType,
    DocumentVisibility,
)
from app.models.organization import Organization, user_organization
from app.models.review import ReviewCase, ReviewEvidence, ReviewItem
from app.models.user import User
from app.models.workflow import Workflow, WorkflowExecution
from app.models.workflow_trigger import WorkflowTrigger
from app.services.api_key_service import api_key_service
from app.services.auth_service import auth_service
from app.services.permission_service import permission_service

ORG_A = 1
ORG_B = 2
MEMBER_ID = 10
ORGADMIN_ID = 11
SUPERUSER_ID = 12
TARGET_SUPERUSER_ID = 13
TARGET_B_ID = 20
TARGET_A_ID = 21
WORKFLOW_A_ID = 100
WORKFLOW_B_ID = 200
TRIGGER_A_ID = 1
TRIGGER_B_ID = 2
EXECUTION_B_ID = 500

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


async def _seed(factory) -> None:
    async with factory() as db:
        db.add_all(
            [
                Organization(id=ORG_A, name="Org A", owner_id=ORGADMIN_ID),
                Organization(id=ORG_B, name="Org B", owner_id=TARGET_B_ID),
            ]
        )
        db.add_all(
            [
                User(
                    id=MEMBER_ID,
                    username="member",
                    email="member@example.test",
                    hashed_password="member-hash",
                    organization_id=ORG_A,
                    is_active=True,
                ),
                User(
                    id=ORGADMIN_ID,
                    username="orgadmin",
                    email="orgadmin@example.test",
                    hashed_password="orgadmin-hash",
                    organization_id=ORG_A,
                    is_active=True,
                    role="admin",
                ),
                User(
                    id=SUPERUSER_ID,
                    username="root",
                    email="root@example.test",
                    hashed_password="root-hash",
                    organization_id=ORG_A,
                    is_active=True,
                    is_superuser=True,
                ),
                User(
                    id=TARGET_SUPERUSER_ID,
                    username="other-root",
                    email="other-root@example.test",
                    hashed_password="other-root-hash",
                    organization_id=ORG_A,
                    is_active=True,
                    role="admin",
                    is_superuser=True,
                ),
                User(
                    id=TARGET_B_ID,
                    username="victim-b",
                    email="victim-b@example.test",
                    hashed_password="victim-b-hash",
                    organization_id=ORG_B,
                    is_active=True,
                ),
                User(
                    id=TARGET_A_ID,
                    username="member-a2",
                    email="member-a2@example.test",
                    hashed_password="victim-a-hash",
                    organization_id=ORG_A,
                    is_active=True,
                ),
            ]
        )
        await db.flush()
        await db.execute(
            user_organization.insert(),
            [
                {"user_id": MEMBER_ID, "organization_id": ORG_A},
                {"user_id": ORGADMIN_ID, "organization_id": ORG_A},
                {"user_id": TARGET_A_ID, "organization_id": ORG_A},
                {"user_id": TARGET_SUPERUSER_ID, "organization_id": ORG_A},
                {"user_id": TARGET_B_ID, "organization_id": ORG_B},
            ],
        )
        db.add_all(
            [
                Workflow(
                    id=WORKFLOW_A_ID,
                    name="wf-a",
                    flow_data=MIN_FLOW,
                    is_active=True,
                    organization_id=ORG_A,
                    created_by=ORGADMIN_ID,
                ),
                Workflow(
                    id=WORKFLOW_B_ID,
                    name="wf-b",
                    flow_data=MIN_FLOW,
                    is_active=True,
                    organization_id=ORG_B,
                    created_by=TARGET_B_ID,
                ),
            ]
        )
        await db.flush()
        db.add_all(
            [
                WorkflowTrigger(
                    id=TRIGGER_A_ID,
                    organization_id=ORG_A,
                    workflow_id=WORKFLOW_A_ID,
                    trigger_type="schedule",
                    cron="*/5 * * * *",
                    timezone="UTC",
                    enabled=True,
                    next_run_at=datetime(2030, 1, 1),
                    created_by=ORGADMIN_ID,
                ),
                WorkflowTrigger(
                    id=TRIGGER_B_ID,
                    organization_id=ORG_B,
                    workflow_id=WORKFLOW_B_ID,
                    trigger_type="schedule",
                    cron="*/5 * * * *",
                    timezone="UTC",
                    enabled=True,
                    next_run_at=datetime(2030, 1, 1),
                    created_by=TARGET_B_ID,
                ),
                WorkflowExecution(
                    id=EXECUTION_B_ID,
                    workflow_id=WORKFLOW_B_ID,
                    organization_id=ORG_B,
                    executed_by=TARGET_B_ID,
                    status="completed",
                    input_data={"input": "b"},
                    output_data={"secret": "org-b-hidden"},
                ),
                ChatSession(
                    id="sess-org-a",
                    user_id=SUPERUSER_ID,
                    organization_id=ORG_A,
                    title="org-a-session",
                    status=ChatSessionStatus.ACTIVE,
                ),
                ChatSession(
                    id="sess-org-b",
                    user_id=SUPERUSER_ID,
                    organization_id=ORG_B,
                    title="org-b-session",
                    status=ChatSessionStatus.ACTIVE,
                ),
            ]
        )
        await db.commit()
        await permission_service.initialize_default_permissions_and_roles(db)
        await permission_service.set_org_admin(db, ORGADMIN_ID, ORG_A, True)
        await db.commit()


@asynccontextmanager
async def _app_context(monkeypatch):
    from app.main import app
    from app.services.audit_service import audit_service

    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    await _seed(factory)

    async def override_db():
        async with factory() as session:
            yield session

    monkeypatch.setattr(auth_service, "is_token_blacklisted", AsyncMock(return_value=False))
    monkeypatch.setattr(audit_service, "log_activity", AsyncMock(return_value=None))
    previous = app.dependency_overrides.get(get_db)
    app.dependency_overrides[get_db] = override_db
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://batch86-test") as client:
            yield SimpleNamespace(client=client, factory=factory)
    finally:
        if previous is None:
            app.dependency_overrides.pop(get_db, None)
        else:
            app.dependency_overrides[get_db] = previous
        await engine.dispose()


async def _create_key(env, *, user_id: int, org_id: int, scopes: list[str]) -> str:
    async with env.factory() as db:
        user = await db.get(User, user_id)
        _, raw_key = await api_key_service.create_key(
            db,
            user=user,
            name=f"key-{user_id}-{org_id}",
            scopes=scopes,
            org_id=org_id,
        )
        return raw_key


def _headers(raw_key: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {raw_key}"}


# ── V4-C1 ──────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_member_bound_key_denied_admin_endpoint_orgadmin_allowed(monkeypatch):
    async with _app_context(monkeypatch) as env:
        member_key = await _create_key(
            env,
            user_id=MEMBER_ID,
            org_id=ORG_A,
            scopes=["knowledge:read", "credentials:manage", "workflow:write"],
        )
        admin_key = await _create_key(
            env, user_id=ORGADMIN_ID, org_id=ORG_A, scopes=["knowledge:read"]
        )
        superuser_key = await _create_key(
            env, user_id=SUPERUSER_ID, org_id=ORG_A, scopes=["knowledge:read"]
        )

        # 普通成员的组织绑定 key（含自签 credentials:manage）不是 OrgAdmin。
        response = await env.client.get(
            "/api/v1/evaluation/sampling/settings", headers=_headers(member_key)
        )
        assert response.status_code == 403, response.text

        # 成员也不能凭绑定 key 创建触发器（组织管理动作）。
        response = await env.client.post(
            f"/api/v1/workflows/{WORKFLOW_A_ID}/triggers",
            json={"type": "schedule", "cron": "*/10 * * * *", "timezone": "UTC"},
            headers=_headers(member_key),
        )
        assert response.status_code == 403, response.text

        # 真正的 OrgAdmin 与绑定组织内超管仍可访问管理端。
        response = await env.client.get(
            "/api/v1/evaluation/sampling/settings", headers=_headers(admin_key)
        )
        assert response.status_code == 200, response.text
        response = await env.client.get(
            "/api/v1/evaluation/sampling/settings", headers=_headers(superuser_key)
        )
        assert response.status_code == 200, response.text


# ── V4-H3 users.py ─────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_bound_superuser_key_cross_org_user_admin_blocked(monkeypatch):
    async with _app_context(monkeypatch) as env:
        key = await _create_key(
            env, user_id=SUPERUSER_ID, org_id=ORG_A, scopes=["credentials:manage"]
        )
        headers = _headers(key)

        # 跨组织创建管理员：拒绝且不落库。
        response = await env.client.post(
            "/api/v1/users/",
            json={
                "username": "new-org-b-admin",
                "email": "new-org-b-admin@example.test",
                "password": "ValidPass123!",
                "organization_ids": [ORG_B],
                "role": "admin",
            },
            headers=headers,
        )
        assert response.status_code == 403, response.text
        async with env.factory() as db:
            created = (
                await db.execute(select(User).where(User.username == "new-org-b-admin"))
            ).scalar_one_or_none()
            assert created is None

        # 跨组织重置密码 / 重置 MFA / 改角色 / 删除 / 更新：全部拒绝且无副作用。
        response = await env.client.put(
            f"/api/v1/users/{TARGET_B_ID}/password",
            json={"new_password": "Hijacked123!"},
            headers=headers,
        )
        assert response.status_code == 403, response.text

        response = await env.client.post(f"/api/v1/users/{TARGET_B_ID}/mfa/reset", headers=headers)
        assert response.status_code == 403, response.text

        response = await env.client.put(
            f"/api/v1/users/{TARGET_B_ID}/role",
            params={"role": "admin"},
            headers=headers,
        )
        assert response.status_code == 403, response.text

        response = await env.client.delete(f"/api/v1/users/{TARGET_B_ID}", headers=headers)
        assert response.status_code == 403, response.text

        response = await env.client.put(
            f"/api/v1/users/{TARGET_B_ID}",
            json={"nickname": "pwned"},
            headers=headers,
        )
        assert response.status_code == 403, response.text

        async with env.factory() as db:
            victim = await db.get(User, TARGET_B_ID)
            assert victim.hashed_password == "victim-b-hash"
            assert victim.is_active is True
            assert victim.role != "admin"
            assert victim.full_name != "pwned"

        # 绑定组织内（Org A）同一把 key 仍可管理：更新成员资料成功。
        response = await env.client.put(
            f"/api/v1/users/{TARGET_A_ID}",
            json={"nickname": "allowed-in-a"},
            headers=headers,
        )
        assert response.status_code == 200, response.text


# ── V4-H3 workflow_triggers / workflow scope ───────────────────────────


@pytest.mark.asyncio
async def test_bound_superuser_key_cross_org_workflow_triggers_blocked(monkeypatch):
    async with _app_context(monkeypatch) as env:
        key = await _create_key(
            env,
            user_id=SUPERUSER_ID,
            org_id=ORG_A,
            scopes=["workflow:read", "workflow:write"],
        )
        headers = _headers(key)

        # 跨组织工作流/触发器全部 404（不泄露存在性）。
        for method, url, kwargs in (
            ("GET", f"/api/v1/workflows/{WORKFLOW_B_ID}/triggers", {}),
            ("GET", f"/api/v1/workflows/{WORKFLOW_B_ID}/triggers/{TRIGGER_B_ID}", {}),
            (
                "POST",
                f"/api/v1/workflows/{WORKFLOW_B_ID}/triggers",
                {"json": {"type": "schedule", "cron": "*/5 * * * *", "timezone": "UTC"}},
            ),
            ("POST", f"/api/v1/workflows/{WORKFLOW_B_ID}/triggers/{TRIGGER_B_ID}/rotate", {}),
            (
                "POST",
                f"/api/v1/workflows/{WORKFLOW_B_ID}/triggers/{TRIGGER_B_ID}/test-fire",
                {"json": {"input": {}}},
            ),
            ("GET", f"/api/v1/workflows/{WORKFLOW_B_ID}/triggers/{TRIGGER_B_ID}/runs", {}),
        ):
            response = await env.client.request(method, url, headers=headers, **kwargs)
            assert response.status_code == 404, (method, url, response.text)
            assert "org-b-hidden" not in response.text

        async with env.factory() as db:
            executions_b = (
                (
                    await db.execute(
                        select(WorkflowExecution).where(
                            WorkflowExecution.workflow_id == WORKFLOW_B_ID
                        )
                    )
                )
                .scalars()
                .all()
            )
            assert [row.id for row in executions_b] == [EXECUTION_B_ID], (
                "test-fire 不得执行 B 工作流"
            )
            triggers_b = (
                (
                    await db.execute(
                        select(WorkflowTrigger).where(WorkflowTrigger.workflow_id == WORKFLOW_B_ID)
                    )
                )
                .scalars()
                .all()
            )
            assert triggers_b[0].created_by == TARGET_B_ID

        # 绑定组织内（Org A）仍可读触发器并创建新触发器（超管身份仅在绑定组织内生效）。
        response = await env.client.get(
            f"/api/v1/workflows/{WORKFLOW_A_ID}/triggers", headers=headers
        )
        assert response.status_code == 200, response.text
        response = await env.client.get(
            f"/api/v1/workflows/{WORKFLOW_A_ID}/triggers/{TRIGGER_A_ID}/runs", headers=headers
        )
        assert response.status_code == 200, response.text
        response = await env.client.post(
            f"/api/v1/workflows/{WORKFLOW_A_ID}/triggers",
            json={"type": "schedule", "cron": "*/15 * * * *", "timezone": "UTC"},
            headers=headers,
        )
        assert response.status_code == 200, response.text


# ── V4-H1 子流程 provenance ────────────────────────────────────────────

SUBWORKFLOW_CHILD_FLOW = {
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


def _parent_flow(child_workflow_id: int) -> dict:
    return {
        "nodes": [
            {
                "id": "in1",
                "type": "input",
                "data": {"prompt": "{{input}}"},
                "position": {"x": 0, "y": 0},
            },
            {
                "id": "sub",
                "type": "subworkflow",
                "data": {
                    "workflowId": child_workflow_id,
                    "version": "latest",
                    "inputMapping": {
                        "text": "{{input.text}}",
                        "_workflow_trigger_creator": 10,
                        "_workflow_trigger_id": 1,
                        "_workflow_trigger_test": True,
                    },
                    "outputMapping": {"child_result": "output"},
                },
                "position": {"x": 1, "y": 0},
            },
            {"id": "out1", "type": "output", "data": {}, "position": {"x": 2, "y": 0}},
        ],
        "edges": [
            {"id": "e1", "source": "in1", "target": "sub"},
            {"id": "e2", "source": "sub", "target": "out1"},
        ],
    }


def _approval_flow() -> dict:
    """子流程含审批节点：执行到 ap1 时暂停并产生 resume_token（V4-L14）。"""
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
                "data": {"reason": "需要主管审批", "timeoutSeconds": 3600},
                "position": {"x": 1, "y": 0},
            },
            {"id": "out1", "type": "output", "data": {}, "position": {"x": 2, "y": 0}},
        ],
        "edges": [
            {"id": "e1", "source": "in1", "target": "ap1"},
            {"id": "e2", "source": "ap1", "target": "out1"},
        ],
    }


@asynccontextmanager
async def _subworkflow_context(monkeypatch):
    from app.main import app
    from app.services.audit_service import audit_service

    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as db:
        db.add_all(
            [
                Organization(id=ORG_A, name="Org A", owner_id=ORGADMIN_ID),
                User(
                    id=MEMBER_ID,
                    username="author",
                    email="author@example.test",
                    hashed_password="x",
                    organization_id=ORG_A,
                    is_active=True,
                ),
                User(
                    id=ORGADMIN_ID,
                    username="admin",
                    email="admin@example.test",
                    hashed_password="x",
                    organization_id=ORG_A,
                    is_active=True,
                    role="admin",
                ),
            ]
        )
        await db.flush()
        await db.execute(
            user_organization.insert(),
            [
                {"user_id": MEMBER_ID, "organization_id": ORG_A},
                {"user_id": ORGADMIN_ID, "organization_id": ORG_A},
            ],
        )
        db.add_all(
            [
                Workflow(
                    id=300,
                    name="child-c",
                    flow_data=SUBWORKFLOW_CHILD_FLOW,
                    is_active=True,
                    organization_id=ORG_A,
                    created_by=MEMBER_ID,
                ),
                Workflow(
                    id=301,
                    name="parent-w",
                    flow_data=_parent_flow(300),
                    is_active=True,
                    organization_id=ORG_A,
                    created_by=MEMBER_ID,
                ),
            ]
        )
        await db.commit()
        await permission_service.initialize_default_permissions_and_roles(db)
        await permission_service.set_org_admin(db, ORGADMIN_ID, ORG_A, True)
        await db.commit()

    async def override_db():
        async with factory() as session:
            yield session

    monkeypatch.setattr(audit_service, "log_activity", AsyncMock(return_value=None))
    previous = app.dependency_overrides.get(get_db)
    app.dependency_overrides[get_db] = override_db
    try:
        yield SimpleNamespace(factory=factory, app=app)
    finally:
        app.dependency_overrides.pop(get_current_user, None)
        if previous is None:
            app.dependency_overrides.pop(get_db, None)
        else:
            app.dependency_overrides[get_db] = previous
        await engine.dispose()


async def _call_as(env, user: SimpleNamespace, method: str, url: str, **kwargs):
    from app.main import app

    app.dependency_overrides[get_current_user] = lambda: user
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://batch86-sub") as client:
        return await client.request(method, url, **kwargs)


def _author() -> SimpleNamespace:
    return SimpleNamespace(
        id=MEMBER_ID, organization_id=ORG_A, is_superuser=False, is_active=True, role="user"
    )


def _admin() -> SimpleNamespace:
    return SimpleNamespace(
        id=ORGADMIN_ID, organization_id=ORG_A, is_superuser=False, is_active=True, role="admin"
    )


@pytest.mark.asyncio
async def test_author_cannot_forge_trigger_creator_via_subworkflow_mapping(monkeypatch):
    async with _subworkflow_context(monkeypatch) as env:
        # 管理员 B 手动执行作者 A 的工作流；body 与 inputMapping 同时携带伪造标记。
        response = await _call_as(
            env,
            _admin(),
            "POST",
            "/api/v1/workflows/301/execute",
            params={"stream": "false"},
            json={
                "text": "admin-secret-input",
                "_workflow_trigger_creator": MEMBER_ID,
                "_workflow_trigger_id": 1,
            },
        )
        assert response.status_code == 200, response.text

        async with env.factory() as db:
            parent = (
                await db.execute(
                    select(WorkflowExecution).where(WorkflowExecution.workflow_id == 301)
                )
            ).scalar_one()
            child = (
                await db.execute(
                    select(WorkflowExecution).where(WorkflowExecution.workflow_id == 300)
                )
            ).scalar_one()
            child_id = child.id
            assert child.parent_execution_id == parent.id
            assert child.executed_by == ORGADMIN_ID
            assert "_workflow_trigger_creator" not in (parent.input_data or {})
            assert "_workflow_trigger_creator" not in (child.input_data or {})
            assert child.input_data == {"text": "admin-secret-input"}

        # 作者 A 不能凭伪造创建者读取管理员代执行的子执行输出。
        response = await _call_as(env, _author(), "GET", f"/api/v1/workflows/executions/{child_id}")
        assert response.status_code == 404, response.text

        # 执行主体/管理员 B 可读（正常路径未被破坏）。
        response = await _call_as(env, _admin(), "GET", f"/api/v1/workflows/executions/{child_id}")
        assert response.status_code == 200, response.text


@pytest.mark.asyncio
async def test_trigger_subworkflow_inherits_parent_trigger_provenance(monkeypatch):
    from app.services.workflow_trigger_service import execute_trigger

    async with _subworkflow_context(monkeypatch) as env:
        async with env.factory() as db:
            trigger = WorkflowTrigger(
                organization_id=ORG_A,
                workflow_id=301,
                trigger_type="schedule",
                cron="*/5 * * * *",
                timezone="UTC",
                enabled=True,
                next_run_at=datetime(2030, 1, 1),
                created_by=ORGADMIN_ID,
            )
            db.add(trigger)
            await db.commit()
            trigger_id = trigger.id

        outcome = await execute_trigger(
            trigger_id,
            input_data={"text": "trigger-input", "_workflow_trigger_creator": MEMBER_ID},
            session_factory=env.factory,
        )
        assert outcome.status == "success", outcome.error

        async with env.factory() as db:
            parent = (
                await db.execute(
                    select(WorkflowExecution).where(WorkflowExecution.workflow_id == 301)
                )
            ).scalar_one()
            child = (
                await db.execute(
                    select(WorkflowExecution).where(WorkflowExecution.workflow_id == 300)
                )
            ).scalar_one()
            child_id = child.id
            assert child.parent_execution_id == parent.id
            # 触发器执行以工作流所有者（作者 A）身份运行；子执行 executed_by=A。
            assert child.executed_by == MEMBER_ID
            # 顶层伪造的保留键被剥离，输入只保留普通字段。
            assert child.input_data == {"text": "trigger-input"}

        # 作者 A 虽为子执行 executed_by，但父执行归属触发器创建者 B：
        # 子执行不得宽于父执行可见性。
        response = await _call_as(env, _author(), "GET", f"/api/v1/workflows/executions/{child_id}")
        assert response.status_code == 404, response.text

        # 触发器创建者 B 可读子执行。
        response = await _call_as(env, _admin(), "GET", f"/api/v1/workflows/executions/{child_id}")
        assert response.status_code == 200, response.text


@pytest.mark.asyncio
async def test_bound_superuser_key_override_confined_workflow_and_user_reads(monkeypatch):
    """V4-H3：workflow.py 读/执行/执行详情与 users.py 读接口同样按绑定组织限制。"""
    from app.main import app

    async with _app_context(monkeypatch) as env:
        bound_root = SimpleNamespace(
            id=SUPERUSER_ID,
            username="root",
            email="root@example.test",
            organization_id=ORG_A,
            is_active=True,
            role="admin",
            is_superuser=True,
            api_key_id="key-bound-root",
            token_organization_id=ORG_A,
        )
        app.dependency_overrides[get_current_user] = lambda: bound_root
        try:
            response = await env.client.get(f"/api/v1/workflows/{WORKFLOW_B_ID}")
            assert response.status_code == 404, response.text
            response = await env.client.post(
                f"/api/v1/workflows/{WORKFLOW_B_ID}/execute",
                params={"stream": "false"},
                json={"text": "cross-org"},
            )
            assert response.status_code == 404, response.text
            response = await env.client.get(f"/api/v1/workflows/executions/{EXECUTION_B_ID}")
            assert response.status_code == 404, response.text
            response = await env.client.get(f"/api/v1/workflows/{WORKFLOW_A_ID}")
            assert response.status_code == 200, response.text

            response = await env.client.get(f"/api/v1/users/{TARGET_B_ID}")
            assert response.status_code == 403, response.text
            response = await env.client.get(f"/api/v1/users/{TARGET_A_ID}")
            assert response.status_code == 200, response.text
        finally:
            app.dependency_overrides.pop(get_current_user, None)


@pytest.mark.asyncio
async def test_paused_child_execution_does_not_persist_resume_token(monkeypatch):
    """V4-L14：子流程暂停转 failed 时不得持久化/回显 resume_token。

    变异判别：删除 ``_make_subworkflow_runner``暂停分支的 resume_token
    剥离 → 非管理员父工作流作者读取子执行详情时拿到恢复令牌 → 本用例红。
    """
    async with _subworkflow_context(monkeypatch) as env:
        async with env.factory() as db:
            db.add_all(
                [
                    Workflow(
                        id=302,
                        name="child-approval",
                        flow_data=_approval_flow(),
                        is_active=True,
                        organization_id=ORG_A,
                        created_by=MEMBER_ID,
                    ),
                    Workflow(
                        id=303,
                        name="parent-approval",
                        flow_data=_parent_flow(302),
                        is_active=True,
                        organization_id=ORG_A,
                        created_by=MEMBER_ID,
                    ),
                ]
            )
            await db.commit()

        response = await _call_as(
            env,
            _author(),
            "POST",
            "/api/v1/workflows/303/execute",
            params={"stream": "false"},
            json={"text": "need approval"},
        )
        assert response.status_code == 200, response.text

        async with env.factory() as db:
            child = (
                await db.execute(
                    select(WorkflowExecution).where(WorkflowExecution.workflow_id == 302)
                )
            ).scalar_one()
            child_id = child.id
            assert child.status == "failed"
            assert "暂停" in (child.error_message or "")
            assert child.resume_token is None
            stored_output = child.output_data or {}
            assert "resume_token" not in stored_output
            assert "resume_token" not in (stored_output.get("pause") or {})

        # 非管理员父工作流作者可读自己的子执行，但响应中不得出现恢复令牌。
        response = await _call_as(env, _author(), "GET", f"/api/v1/workflows/executions/{child_id}")
        assert response.status_code == 200, response.text
        data = response.json()["data"]
        assert data["resume_token"] is None
        output_data = data["output_data"] or {}
        assert "resume_token" not in output_data
        assert "resume_token" not in (output_data.get("pause") or {})
        assert '"resume_token": "' not in response.text


@pytest.mark.asyncio
async def test_bound_superuser_key_cannot_modify_platform_superuser_target(monkeypatch):
    """V4-H3：绑定组织超管 Key 不得修改/停用/接管平台超管账号（含同组织）。"""
    async with _app_context(monkeypatch) as env:
        key = await _create_key(
            env, user_id=SUPERUSER_ID, org_id=ORG_A, scopes=["credentials:manage"]
        )
        headers = _headers(key)

        response = await env.client.put(
            f"/api/v1/users/{TARGET_SUPERUSER_ID}",
            json={"status": "inactive", "nickname": "pwned"},
            headers=headers,
        )
        assert response.status_code == 403, response.text

        response = await env.client.put(
            f"/api/v1/users/{TARGET_SUPERUSER_ID}/password",
            json={"new_password": "Hijacked123!"},
            headers=headers,
        )
        assert response.status_code == 403, response.text

        response = await env.client.post(
            f"/api/v1/users/{TARGET_SUPERUSER_ID}/mfa/reset", headers=headers
        )
        assert response.status_code == 403, response.text

        response = await env.client.put(
            f"/api/v1/users/{TARGET_SUPERUSER_ID}/role",
            params={"role": "user"},
            headers=headers,
        )
        assert response.status_code == 403, response.text

        async with env.factory() as db:
            target = await db.get(User, TARGET_SUPERUSER_ID)
            assert target.is_active is True
            assert target.is_superuser is True
            assert target.hashed_password == "other-root-hash"
            assert target.role == "admin"
            assert target.full_name != "pwned"


@pytest.mark.asyncio
async def test_bound_superuser_key_session_lists_and_rpc_confined_to_bound_org(monkeypatch):
    """V4-H3：会话列表与 RPC 不得对绑定超管 Key 启用全局 org 旁路。"""
    async with _app_context(monkeypatch) as env:
        chat_key = await _create_key(env, user_id=SUPERUSER_ID, org_id=ORG_A, scopes=["chat:read"])
        for url in ("/api/v1/chat/conversations", "/api/v1/agent/sessions"):
            response = await env.client.get(url, headers=_headers(chat_key))
            assert response.status_code == 200, response.text
            body = response.json()
            data = body.get("data", body)
            items = (
                data.get("data") or data.get("sessions") or data.get("items") or []
                if isinstance(data, dict)
                else data
            )
            ids = {item["id"] for item in items}
            assert "sess-org-a" in ids
            assert "sess-org-b" not in ids

        captured: dict = {}

        class _FakeRPCService:
            def __init__(self, *, organization_id, user_id, is_superuser=False, **_kwargs):
                captured.update(
                    organization_id=organization_id,
                    user_id=user_id,
                    is_superuser=is_superuser,
                )

            def build_dispatcher(self, send=None):
                class _Dispatcher:
                    async def handle_message(self, message):
                        return {"jsonrpc": "2.0", "id": message.get("id"), "result": {}}

                return _Dispatcher()

        monkeypatch.setattr("app.rpc.http.RPCService", _FakeRPCService)
        monkeypatch.setattr("app.rpc.http.settings.RPC_HTTP_ENABLED", True, raising=False)
        rpc_key = await _create_key(env, user_id=SUPERUSER_ID, org_id=ORG_A, scopes=["rpc"])
        response = await env.client.post(
            "/api/v1/rpc",
            json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
            headers=_headers(rpc_key),
        )
        assert response.status_code == 200, response.text
        assert captured == {
            "organization_id": ORG_A,
            "user_id": SUPERUSER_ID,
            "is_superuser": False,
        }


async def _seed_review_scope_data(env) -> None:
    async with env.factory() as db:
        docs = [
            Document(
                id=doc_id,
                filename=f"{doc_id}.pdf",
                file_path=f"{ORG_A}/{doc_id}.pdf",
                file_size=100,
                file_type=DocumentType.PDF,
                status=DocumentStatus.INDEXED,
                organization_id=ORG_A,
                uploaded_by=ORGADMIN_ID,
                visibility=DocumentVisibility.ORGANIZATION,
            )
            for doc_id in ("doc-a-policy", "doc-a-base", "doc-a-rev")
        ]
        docs.extend(
            [
                Document(
                    id="doc-a-private",
                    filename="doc-a-private.pdf",
                    file_path=f"{ORG_A}/doc-a-private.pdf",
                    file_size=100,
                    file_type=DocumentType.PDF,
                    status=DocumentStatus.INDEXED,
                    organization_id=ORG_A,
                    uploaded_by=MEMBER_ID,
                    visibility=DocumentVisibility.PRIVATE,
                ),
                Document(
                    id="doc-a-granted",
                    filename="doc-a-granted.pdf",
                    file_path=f"{ORG_A}/doc-a-granted.pdf",
                    file_size=100,
                    file_type=DocumentType.PDF,
                    status=DocumentStatus.INDEXED,
                    organization_id=ORG_A,
                    uploaded_by=MEMBER_ID,
                    visibility=DocumentVisibility.PRIVATE,
                ),
            ]
        )
        db.add_all(docs)
        db.add(
            DocumentAcl(
                id="acl-doc-a-granted",
                document_id="doc-a-granted",
                subject_type="user",
                subject_id=SUPERUSER_ID,
            )
        )
        db.add_all(
            [
                ReviewCase(
                    id="rev-org-b-1",
                    organization_id=ORG_B,
                    title="Org B Secret Review Case",
                    policy_document_id="doc-b-policy",
                    base_document_id="doc-b-base",
                    revised_document_id="doc-b-rev",
                    checklist_version="v1",
                    status="ready",
                    created_by=TARGET_B_ID,
                ),
                ReviewCase(
                    id="rev-org-a-ok",
                    organization_id=ORG_A,
                    title="Org A Public Review Case",
                    policy_document_id="doc-a-policy",
                    base_document_id="doc-a-base",
                    revised_document_id="doc-a-rev",
                    checklist_version="v1",
                    status="ready",
                    created_by=ORGADMIN_ID,
                ),
                ReviewCase(
                    id="rev-org-a-private",
                    organization_id=ORG_A,
                    title="Org A Private Review Case",
                    policy_document_id="doc-a-private",
                    base_document_id="doc-a-base",
                    revised_document_id="doc-a-rev",
                    checklist_version="v1",
                    status="ready",
                    created_by=ORGADMIN_ID,
                ),
                ReviewCase(
                    id="rev-org-a-granted",
                    organization_id=ORG_A,
                    title="Org A Granted Review Case",
                    policy_document_id="doc-a-granted",
                    base_document_id="doc-a-base",
                    revised_document_id="doc-a-rev",
                    checklist_version="v1",
                    status="ready",
                    created_by=ORGADMIN_ID,
                ),
                ReviewItem(
                    id="item-b-1",
                    case_id="rev-org-b-1",
                    item_key="payment_term",
                    ordinal=1,
                    status="pending",
                ),
                ReviewEvidence(
                    id="ev-org-b-1",
                    case_id="rev-org-b-1",
                    item_id="item-b-1",
                    side="base",
                    role="candidate",
                    selected=False,
                    document_id="doc-b-base",
                    doc_role="contract",
                    document_sha256="b" * 64,
                    chunk_id_at_capture="chunk-b-1",
                    chunk_index=0,
                    quote_text="Org B secret quote",
                    quote_sha256="q" * 64,
                    text_provenance="parser_original",
                ),
            ]
        )
        await db.commit()


@pytest.mark.asyncio
async def test_bound_superuser_key_review_endpoints_confined_to_bound_org(monkeypatch):
    """V4-H3：组织绑定超管 Key 不得读写其它组织核验案件（review 服务层修复）。"""
    from app.main import app

    async with _app_context(monkeypatch) as env:
        await _seed_review_scope_data(env)
        read_key = await _create_key(
            env, user_id=SUPERUSER_ID, org_id=ORG_A, scopes=["knowledge:read"]
        )
        write_key = await _create_key(
            env, user_id=SUPERUSER_ID, org_id=ORG_A, scopes=["knowledge:write"]
        )
        read_headers = _headers(read_key)
        write_headers = _headers(write_key)

        for url in (
            "/api/v1/reviews/rev-org-b-1",
            "/api/v1/reviews/rev-org-b-1/exports",
            "/api/v1/reviews/rev-org-b-1/redlines",
            "/api/v1/reviews/rev-org-b-1/redlines/sub-1",
            "/api/v1/reviews/rev-org-b-1/exports/exp-1/download",
            "/api/v1/reviews/evidence/ev-org-b-1",
        ):
            response = await env.client.get(url, headers=read_headers)
            assert response.status_code == 403, (url, response.text)
            assert "Org B Secret" not in response.text
            assert "Org B secret quote" not in response.text

        write_requests = [
            (
                "POST",
                "/api/v1/reviews/rev-org-b-1/redlines",
                {"files": {"file": ("evil.docx", b"PK\x03\x04", "application/octet-stream")}},
            ),
            ("POST", "/api/v1/reviews/rev-org-b-1/archive", {}),
            ("POST", "/api/v1/reviews/rev-org-b-1/export", {}),
            ("POST", "/api/v1/reviews/rev-org-b-1/analyze", {}),
            (
                "PUT",
                "/api/v1/reviews/rev-org-b-1/items/item-b-1/evidence",
                {
                    "json": {
                        "side": "base",
                        "chunk_id": "chunk-b-1",
                        "role": "main",
                        "selected": True,
                    }
                },
            ),
            (
                "PUT",
                "/api/v1/reviews/rev-org-b-1/items/item-b-1/decision",
                {"json": {"status": "verified", "note": "cross-org"}},
            ),
            (
                "PUT",
                "/api/v1/reviews/rev-org-b-1/redlines/sub-1/rows/row-1/disposition",
                {"json": {"disposition": "reviewed", "expected_lock_version": 1}},
            ),
        ]
        for method, url, kwargs in write_requests:
            response = await env.client.request(method, url, headers=write_headers, **kwargs)
            assert response.status_code == 403, (method, url, response.text)
            assert "Org B Secret" not in response.text

        # 绑定组织内：公开案件可读；私有文档按 ACL 拦截；显式授权后可读。
        response = await env.client.get("/api/v1/reviews/rev-org-a-ok", headers=read_headers)
        assert response.status_code == 200, response.text
        response = await env.client.get("/api/v1/reviews/rev-org-a-private", headers=read_headers)
        assert response.status_code == 404, response.text
        response = await env.client.get("/api/v1/reviews/rev-org-a-granted", headers=read_headers)
        assert response.status_code == 200, response.text

        # 候选列表同样对绑定超管施加 viewer ACL（不再 viewer_user_id=None）。
        response = await env.client.get("/api/v1/reviews/candidates", headers=read_headers)
        assert response.status_code == 200, response.text
        candidate_ids = {item["document_id"] for item in response.json()["data"]["items"]}
        assert {"doc-a-policy", "doc-a-base", "doc-a-rev"} <= candidate_ids
        assert "doc-a-private" not in candidate_ids
        assert "doc-a-granted" in candidate_ids

        # 未绑定平台超管旁路保持：可读任意组织案件，候选列表 viewer=None。
        unbound_superuser = SimpleNamespace(
            id=SUPERUSER_ID,
            organization_id=ORG_A,
            is_superuser=True,
            is_active=True,
            role="admin",
        )
        app.dependency_overrides[get_current_user] = lambda: unbound_superuser
        try:
            response = await env.client.get("/api/v1/reviews/rev-org-b-1")
            assert response.status_code == 200, response.text
            assert "Org B Secret Review Case" in response.text
            response = await env.client.get("/api/v1/reviews/candidates")
            assert response.status_code == 200, response.text
            unbound_ids = {item["document_id"] for item in response.json()["data"]["items"]}
            assert "doc-a-private" in unbound_ids
            assert "doc-a-granted" in unbound_ids
        finally:
            app.dependency_overrides.pop(get_current_user, None)


@pytest.mark.asyncio
async def test_bound_superuser_agent_chat_stream_and_commands_confined(monkeypatch):
    """V4-H3：agent/chat/commands 的 bypass_org/is_superuser 上下文按绑定组织收敛。"""
    import app.agent.commands.execution as execution_mod
    import app.api.v1.endpoints.agent as agent_api
    import app.api.v1.endpoints.chat as chat_api
    import app.api.v1.endpoints.commands as commands_api
    from app.agent.commands.types import CommandExecution
    from app.agent.config import AgentConfig
    from app.agent.events import AgentEvent
    from app.agent.service import agent_service
    from app.core.config import settings
    from app.main import app

    async with _app_context(monkeypatch) as env:
        bound = SimpleNamespace(
            id=SUPERUSER_ID,
            username="root",
            email="root@example.test",
            organization_id=ORG_A,
            is_active=True,
            role="admin",
            is_superuser=True,
            api_key_id="bound-key-agent",
            token_organization_id=ORG_A,
            api_key_scopes=["chat:write", "chat:read"],
        )
        app.dependency_overrides[get_current_user] = lambda: bound
        captured: dict[str, list] = {
            "history_scopes": [],
            "agent_save": [],
            "chat_save": [],
            "command_ctx": [],
        }
        try:

            async def _no_cfg(cls, key):
                return None

            monkeypatch.setattr(AgentConfig, "load_from_redis", classmethod(_no_cfg))

            async def _no_quota(*_args, **_kwargs):
                return None

            monkeypatch.setattr(
                agent_api.organization_settings_service, "ensure_monthly_quota", _no_quota
            )
            monkeypatch.setattr(
                chat_api.organization_settings_service, "ensure_monthly_quota", _no_quota
            )
            monkeypatch.setattr(
                agent_api.eval_online_loop_service,
                "schedule_production_sample",
                lambda **_kwargs: None,
            )

            async def _resolve(_db, _user):
                return SimpleNamespace(client=None, model="server-model", source="server")

            monkeypatch.setattr(agent_api, "resolve_for_user", _resolve)
            monkeypatch.setattr(chat_api, "resolve_for_user", _resolve)

            async def _fake_load(session_id, user_id, scope):
                captured["history_scopes"].append(scope)
                return []

            monkeypatch.setattr(agent_api, "_load_session_messages", _fake_load)

            async def _fake_agent_save(*args, **kwargs):
                captured["agent_save"].append(
                    {
                        "bypass_org": kwargs.get("bypass_org", False),
                        "organization_id": kwargs.get(
                            "organization_id", args[3] if len(args) > 3 else None
                        ),
                    }
                )
                return "msg-agent"

            monkeypatch.setattr(agent_api, "_save_session_interaction", _fake_agent_save)

            async def _fake_chat_save(*args, **kwargs):
                captured["chat_save"].append(
                    {
                        "bypass_org": kwargs.get("bypass_org", False),
                        "organization_id": kwargs.get(
                            "organization_id", args[3] if len(args) > 3 else None
                        ),
                    }
                )
                return "msg-chat"

            monkeypatch.setattr(chat_api, "save_session_interaction", _fake_chat_save)

            async def _fake_agent_chat(**_kwargs):
                yield AgentEvent(type="chunk", content="answer", task_id="task-1")
                yield AgentEvent(
                    type="done",
                    content="",
                    task_state="completed",
                    final_answer="answer",
                    task_id="task-1",
                )

            monkeypatch.setattr(agent_service, "chat", _fake_agent_chat)

            # /agent/chat：历史加载与终态落库均不得给绑定超管 Key org 旁路。
            response = await env.client.post(
                "/api/v1/agent/chat",
                json={
                    "query": "hello",
                    "session_id": "sess-org-b",
                    "enable_planning": False,
                },
            )
            assert response.status_code == 200, response.text
            assert captured["history_scopes"]
            assert captured["history_scopes"][-1].bypass_org is False
            assert captured["history_scopes"][-1].org_id == ORG_A
            assert captured["agent_save"]
            assert captured["agent_save"][-1]["bypass_org"] is False
            assert captured["agent_save"][-1]["organization_id"] == ORG_A

            # /chat/stream useAgent：历史与落库同样不得旁路到 ORG_B。
            monkeypatch.setattr(chat_api, "DEEP_ANALYSIS_GUARD_ENABLED", False)
            response = await env.client.post(
                "/api/v1/chat/stream",
                json={"content": "hello", "useAgent": True, "conversationId": "sess-org-b"},
            )
            assert response.status_code == 200, response.text
            assert captured["history_scopes"][-1].bypass_org is False
            assert captured["chat_save"]
            assert captured["chat_save"][-1]["bypass_org"] is False
            assert captured["chat_save"][-1]["organization_id"] == ORG_A

            # 命令通道：agent/chat、chat/stream、commands/execute 的
            # CommandContext.is_superuser 对绑定超管 Key 必须为 False。
            async def _fake_execute(agent, line, **_kwargs):
                captured["command_ctx"].append(agent)
                return CommandExecution(
                    command="probe",
                    line=line,
                    success=True,
                    content=f"superuser={agent.is_superuser}",
                    execution_id="exec-1",
                )

            monkeypatch.setattr(execution_mod, "execute", _fake_execute)
            monkeypatch.setattr(
                commands_api,
                "execute",
                lambda agent, line, **kw: _fake_execute(agent, line, **kw),
            )
            monkeypatch.setattr(commands_api, "resolve_is_admin", AsyncMock(return_value=False))
            monkeypatch.setattr(settings, "COMMANDS_ENABLED", True)

            response = await env.client.post("/api/v1/agent/chat", json={"query": "/probe"})
            assert response.status_code == 200, response.text
            assert "superuser=False" in response.text
            assert "superuser=True" not in response.text

            response = await env.client.post(
                "/api/v1/chat/stream",
                json={"content": "/probe", "useAgent": True},
            )
            assert response.status_code == 200, response.text
            assert "superuser=False" in response.text
            assert "superuser=True" not in response.text

            response = await env.client.post("/api/v1/commands/execute", json={"line": "/probe"})
            assert response.status_code == 200, response.text
            assert response.json()["data"]["content"] == "superuser=False"
            assert captured["command_ctx"]
            assert all(ctx.is_superuser is False for ctx in captured["command_ctx"])
            assert all(ctx.organization_id == ORG_A for ctx in captured["command_ctx"])

            # 按 id 读取 agent 会话：绑定 Key 不得读取 ORG_B 会话。
            response = await env.client.get("/api/v1/agent/sessions/sess-org-b")
            assert response.status_code == 404, response.text
            response = await env.client.get("/api/v1/agent/sessions/sess-org-a")
            assert response.status_code == 200, response.text
        finally:
            app.dependency_overrides.pop(get_current_user, None)


def _bound_agent_user() -> SimpleNamespace:
    return SimpleNamespace(
        id=SUPERUSER_ID,
        username="root",
        email="root@example.test",
        organization_id=ORG_A,
        is_active=True,
        role="admin",
        is_superuser=True,
        api_key_id="bound-key-agent-save",
        token_organization_id=ORG_A,
        api_key_scopes=["chat:write", "chat:read"],
    )


def _capture_save(saves: list[dict]):
    async def _fake_save(*args, **kwargs):
        saves.append(
            {
                "session_id": args[0] if args else kwargs.get("session_id"),
                "user_id": args[1] if len(args) > 1 else kwargs.get("user_id"),
                "organization_id": args[3] if len(args) > 3 else kwargs.get("organization_id"),
                "bypass_org": kwargs.get("bypass_org", False),
            }
        )
        return "msg-saved"

    return _fake_save


@pytest.mark.asyncio
async def test_bound_superuser_queue_chat_and_continuation_save_bypass_false(monkeypatch):
    """V4-H3：queue 首跑与 queue continuation 落库旁路对绑定超管 Key 必须为 False。"""
    from datetime import UTC, datetime

    import app.api.v1.endpoints.agent as agent_api
    from app.agent.config import AgentConfig
    from app.agent.runtime.follower import RunFrame
    from app.main import app
    from app.models.agent_task import TaskStatus

    async with _app_context(monkeypatch) as env:
        bound = _bound_agent_user()
        app.dependency_overrides[get_current_user] = lambda: bound
        saves: list[dict] = []
        try:

            async def _no_quota(*_args, **_kwargs):
                return None

            async def _no_cfg(cls, key):
                return None

            async def _resolve(_db, _user):
                return SimpleNamespace(source="server", client=None, model="server-model")

            async def _fake_load(session_id, user_id, scope):
                return []

            async def _ok(*_args, **_kwargs):
                return None

            async def _pending(**kwargs):
                return kwargs["task_id"]

            async def _read_state(task_id):
                return None

            async def _follow(task_id, **_kwargs):
                yield RunFrame(
                    id="1-0",
                    event="chunk",
                    data={"type": "chunk", "content": "answer", "task_id": task_id},
                )
                yield RunFrame(
                    id="2-0",
                    event="done",
                    data={
                        "type": "done",
                        "task_state": "completed",
                        "final_answer": "answer",
                        "task_id": task_id,
                    },
                    terminal=True,
                )

            monkeypatch.setattr(agent_api, "runtime_mode", lambda: "queue")
            monkeypatch.setattr(
                agent_api.organization_settings_service, "ensure_monthly_quota", _no_quota
            )
            monkeypatch.setattr(AgentConfig, "load_from_redis", classmethod(_no_cfg))
            monkeypatch.setattr(agent_api, "resolve_for_user", _resolve)
            monkeypatch.setattr(agent_api, "_load_session_messages", _fake_load)
            monkeypatch.setattr(agent_api, "_save_session_interaction", _capture_save(saves))
            monkeypatch.setattr(
                agent_api.eval_online_loop_service,
                "schedule_production_sample",
                lambda **_kwargs: None,
            )
            monkeypatch.setattr(agent_api.runtime_store, "store_run_config", _ok)
            monkeypatch.setattr(agent_api.runtime_store, "mark_queue_owned", _ok)
            monkeypatch.setattr(agent_api.runtime_store, "enqueue_run", _ok)
            monkeypatch.setattr(agent_api.checkpoint, "create_pending_task", _pending)
            monkeypatch.setattr(agent_api.runtime_claim, "read_task_state", _read_state)
            monkeypatch.setattr(agent_api.runtime_follower, "follow_run_events", _follow)

            response = await env.client.post(
                "/api/v1/agent/chat",
                json={"query": "hello", "session_id": "sess-org-b"},
            )
            assert response.status_code == 200, response.text
            assert saves, "queue 首跑完成必须调用落库"
            assert saves[-1]["bypass_org"] is False
            assert saves[-1]["organization_id"] == ORG_A

            task = SimpleNamespace(
                status=TaskStatus.FAILED,
                query="queue resume",
                session_id="sess-org-b",
                created_at=datetime.now(UTC),
            )
            monkeypatch.setattr(agent_api.checkpoint, "load_task", AsyncMock(return_value=task))
            monkeypatch.setattr(
                agent_api.runtime_store, "lease_exists", AsyncMock(return_value=False)
            )
            monkeypatch.setattr(
                agent_api.checkpoint,
                "prepare_queue_resume",
                AsyncMock(return_value=(task, {"session_id": "sess-org-b"})),
            )
            monkeypatch.setattr(
                agent_api.checkpoint, "is_ready_final_snapshot", lambda _payload: False
            )
            monkeypatch.setattr(
                agent_api.runtime_store, "last_event_id", AsyncMock(return_value=None)
            )
            monkeypatch.setattr(
                agent_api.runtime_queue_resume, "arm_continuation", AsyncMock(return_value="1-0")
            )
            before = len(saves)
            response = await env.client.post("/api/v1/agent/tasks/task-queue-cont/resume")
            assert response.status_code == 200, response.text
            assert len(saves) > before, "queue continuation 完成必须调用落库"
            assert saves[-1]["bypass_org"] is False
            assert saves[-1]["organization_id"] == ORG_A
        finally:
            app.dependency_overrides.pop(get_current_user, None)


@pytest.mark.asyncio
async def test_bound_superuser_inline_resume_save_bypass_false(monkeypatch):
    """V4-H3：inline /tasks/{id}/resume 落库 bypass_org 对绑定超管 Key 为 False。"""
    from datetime import UTC, datetime

    import app.api.v1.endpoints.agent as agent_api
    from app.agent.config import AgentConfig
    from app.agent.events import AgentEvent
    from app.main import app
    from app.models.agent_task import TaskStatus

    async with _app_context(monkeypatch) as env:
        bound = _bound_agent_user()
        app.dependency_overrides[get_current_user] = lambda: bound
        saves: list[dict] = []
        try:

            async def _no_quota(*_args, **_kwargs):
                return None

            async def _no_cfg(cls, key):
                return None

            async def _resolve(_db, _user):
                return SimpleNamespace(source="server", client=None, model="server-model")

            async def _resume_chat(task_id, **_kwargs):
                yield AgentEvent(type="chunk", content="answer", task_id=task_id)
                yield AgentEvent(
                    type="done",
                    content="",
                    task_state="completed",
                    final_answer="answer",
                    task_id=task_id,
                )

            monkeypatch.setattr(agent_api, "runtime_mode", lambda: "inline")
            monkeypatch.setattr(
                agent_api.organization_settings_service, "ensure_monthly_quota", _no_quota
            )
            monkeypatch.setattr(AgentConfig, "load_from_redis", classmethod(_no_cfg))
            monkeypatch.setattr(agent_api, "resolve_for_user", _resolve)
            monkeypatch.setattr(
                agent_api, "_fallback_resume_config", AsyncMock(return_value=AgentConfig())
            )
            monkeypatch.setattr(agent_api, "_save_session_interaction", _capture_save(saves))
            monkeypatch.setattr(
                agent_api.eval_online_loop_service,
                "schedule_production_sample",
                lambda **_kwargs: None,
            )
            task = SimpleNamespace(
                id="task-inline-resume",
                query="resume query",
                session_id="sess-org-b",
                created_at=datetime.now(UTC),
                status=TaskStatus.RUNNING,
            )
            monkeypatch.setattr(
                agent_api.agent_service,
                "prepare_resume",
                AsyncMock(return_value=(task, {"session_id": "sess-org-b"})),
            )
            monkeypatch.setattr(agent_api.agent_service, "resume_chat", _resume_chat)

            response = await env.client.post("/api/v1/agent/tasks/task-inline-resume/resume")
            assert response.status_code == 200, response.text
            assert saves
            assert saves[-1]["bypass_org"] is False
            assert saves[-1]["organization_id"] == ORG_A
        finally:
            app.dependency_overrides.pop(get_current_user, None)


@pytest.mark.asyncio
async def test_bound_superuser_approval_and_plan_approval_save_bypass_false(monkeypatch):
    """V4-H3：审批/计划审批续跑落库 bypass_org：

    - 绑定超管 Key 审批平台超管任务（DB 读取的 resume_user 无 key 绑定属性）
      不得因 resume_user 是超管而拿到 bypass_org=True；
    - 计划审批续跑对绑定超管 Key 同样为 False。
    """
    from datetime import UTC, datetime

    import app.api.v1.endpoints.agent as agent_api
    from app.agent.config import AgentConfig
    from app.agent.events import AgentEvent
    from app.main import app
    from app.models.agent_task import TaskStatus

    async with _app_context(monkeypatch) as env:
        bound = _bound_agent_user()
        app.dependency_overrides[get_current_user] = lambda: bound
        saves: list[dict] = []
        try:

            async def _no_quota(*_args, **_kwargs):
                return None

            async def _no_cfg(cls, key):
                return None

            async def _resolve(_db, _user):
                return SimpleNamespace(source="server", client=None, model="server-model")

            async def _resume_chat(task_id, **_kwargs):
                yield AgentEvent(type="chunk", content="answer", task_id=task_id)
                yield AgentEvent(
                    type="done",
                    content="",
                    task_state="completed",
                    final_answer="answer",
                    task_id=task_id,
                )

            monkeypatch.setattr(agent_api, "runtime_mode", lambda: "inline")
            monkeypatch.setattr(
                agent_api.organization_settings_service, "ensure_monthly_quota", _no_quota
            )
            monkeypatch.setattr(
                agent_api, "is_org_approval_supervisor", AsyncMock(return_value=False)
            )
            monkeypatch.setattr(AgentConfig, "load_from_redis", classmethod(_no_cfg))
            monkeypatch.setattr(agent_api, "resolve_for_user", _resolve)
            monkeypatch.setattr(
                agent_api, "_fallback_resume_config", AsyncMock(return_value=AgentConfig())
            )
            monkeypatch.setattr(agent_api, "_save_session_interaction", _capture_save(saves))
            monkeypatch.setattr(
                agent_api.eval_online_loop_service,
                "schedule_production_sample",
                lambda **_kwargs: None,
            )
            monkeypatch.setattr(agent_api.agent_service, "resume_chat", _resume_chat)

            approval_task = SimpleNamespace(
                id="task-approval",
                user_id=TARGET_SUPERUSER_ID,
                query="approval query",
                session_id="sess-org-b",
                created_at=datetime.now(UTC),
                status=TaskStatus.RUNNING,
            )
            monkeypatch.setattr(
                agent_api.checkpoint,
                "apply_approval_decision",
                AsyncMock(
                    return_value=(
                        approval_task,
                        {"session_id": "sess-org-b"},
                        {"decision": "approve", "tool_name": "probe"},
                    )
                ),
            )
            response = await env.client.post(
                "/api/v1/agent/tasks/task-approval/approval",
                json={"decision": "approve"},
            )
            assert response.status_code == 200, response.text
            assert saves
            assert saves[-1]["bypass_org"] is False
            assert saves[-1]["organization_id"] == ORG_A
            assert saves[-1]["session_id"] == "sess-org-b"

            plan_task = SimpleNamespace(
                id="task-plan",
                user_id=SUPERUSER_ID,
                query="plan query",
                session_id="sess-org-b",
                created_at=datetime.now(UTC),
                status=TaskStatus.RUNNING,
            )
            monkeypatch.setattr(
                agent_api.checkpoint,
                "apply_plan_approval_decision",
                AsyncMock(
                    return_value=(
                        plan_task,
                        {"session_id": "sess-org-b"},
                        {"decision": "approve", "terminal": False, "rejections": 0},
                    )
                ),
            )
            before = len(saves)
            response = await env.client.post(
                "/api/v1/agent/tasks/task-plan/plan-approval",
                json={"decision": "approve"},
            )
            assert response.status_code == 200, response.text
            assert len(saves) > before
            assert saves[-1]["bypass_org"] is False
            assert saves[-1]["organization_id"] == ORG_A
        finally:
            app.dependency_overrides.pop(get_current_user, None)

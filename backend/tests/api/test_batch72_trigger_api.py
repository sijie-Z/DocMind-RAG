"""批次七十二：工作流触发器管理 API（CRUD/RBAC/一次展示/轮换/测试触发）。"""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.models import Base
from app.models.organization import Organization
from app.models.organization_settings import OrganizationSettings
from app.models.rbac import Role, user_organization_role_association
from app.models.token_usage import TokenUsageRecord
from app.models.user import User
from app.models.workflow import Workflow, WorkflowExecution, WorkflowVersion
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
    """审计写入默认会尝试真实 MySQL；API 行为测试里替换为空实现。"""
    from app.services.audit_service import audit_service

    async def fake(*args, **kwargs):
        return None

    monkeypatch.setattr(audit_service, "log_activity", fake)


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


async def _setup(*, quota_exhausted: bool = False):
    engine = create_async_engine(
        "sqlite+aiosqlite://",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as s:
        s.add_all(
            [
                Organization(id=1, name="OrgA", owner_id=1),
                Organization(id=2, name="OrgB", owner_id=3),
                Organization(id=3, name="OrgQuota", owner_id=5),
                _user(1, 1),
                _user(2, 1),
                _user(3, 2),
                _user(5, 3),
                _user(99, None, superuser=True),
                OrganizationSettings(organization_id=3, monthly_token_quota=100),
                TokenUsageRecord(
                    user_id=5,
                    organization_id=3,
                    model="m",
                    source="rag_chat",
                    input_tokens=150,
                    output_tokens=0,
                    created_at=datetime.now(UTC),
                ),
            ]
        )
        await s.flush()
        role = Role(name="OrgAdmin", description="组织管理员", is_system_role=False)
        s.add(role)
        await s.flush()
        await s.execute(
            user_organization_role_association.insert(),
            [
                {"user_id": 1, "organization_id": 1, "role_id": role.id},
                {"user_id": 3, "organization_id": 2, "role_id": role.id},
                {"user_id": 5, "organization_id": 3, "role_id": role.id},
            ],
        )
        s.add_all(
            [
                Workflow(
                    id=1,
                    name="wf-A",
                    flow_data=MIN_FLOW,
                    is_active=True,
                    organization_id=1,
                    created_by=1,
                ),
                Workflow(
                    id=2,
                    name="wf-B",
                    flow_data=MIN_FLOW,
                    is_active=True,
                    organization_id=2,
                    created_by=3,
                ),
                Workflow(
                    id=3,
                    name="wf-quota",
                    flow_data=MIN_FLOW,
                    is_active=True,
                    organization_id=3,
                    created_by=5,
                ),
            ]
        )
        await s.commit()
        # 为 workflow 1 造一个已发布版本：触发器创建时应默认钉死该版本。
        version = WorkflowVersion(
            workflow_id=1,
            organization_id=1,
            version_number=1,
            flow_data=MIN_FLOW,
            name="wf-A",
            created_by=1,
            published_at=datetime.now(UTC).replace(tzinfo=None),
        )
        s.add(version)
        await s.flush()
        workflow = await s.get(Workflow, 1)
        workflow.current_version_id = version.id
        workflow.published_version_id = version.id
        await s.commit()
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
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
            return await ac.request(method, url, **kwargs)
    finally:
        app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_schedule_trigger_crud_enable_disable_next_run():
    engine, factory = await _setup()
    try:
        admin = _user(1, 1)
        r = await _call(
            factory,
            admin,
            "POST",
            "/api/v1/workflows/1/triggers",
            json={"type": "schedule", "cron": "*/5 * * * *", "timezone": "UTC"},
        )
        assert r.status_code == 200, r.text
        data = r.json()["data"]
        trigger_id = data["id"]
        assert data["next_run_at"] is not None and data["enabled"] is True
        assert data["type"] == "schedule"

        # 停用 → next_run 清空；重新启用 → 重新计算。
        r = await _call(
            factory,
            admin,
            "PATCH",
            f"/api/v1/workflows/1/triggers/{trigger_id}",
            json={"enabled": False},
        )
        assert r.status_code == 200, r.text
        assert r.json()["data"]["enabled"] is False
        assert r.json()["data"]["next_run_at"] is None

        r = await _call(
            factory,
            admin,
            "PATCH",
            f"/api/v1/workflows/1/triggers/{trigger_id}",
            json={"enabled": True, "cron": "0 9 * * *", "timezone": "Asia/Shanghai"},
        )
        assert r.status_code == 200, r.text
        assert r.json()["data"]["next_run_at"] is not None
        assert r.json()["data"]["cron"] == "0 9 * * *"

        # 非法 cron → 400（不是 500）。
        r = await _call(
            factory,
            admin,
            "PATCH",
            f"/api/v1/workflows/1/triggers/{trigger_id}",
            json={"cron": "not-a-cron"},
        )
        assert r.status_code == 400, r.text

        r = await _call(factory, admin, "GET", "/api/v1/workflows/1/triggers")
        assert r.status_code == 200
        assert [item["id"] for item in r.json()["data"]["items"]] == [trigger_id]
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_trigger_pins_current_version_by_default_explicit_null_means_latest():
    """安全默认：未指定版本时钉死创建当刻的 published→current 快照；
    显式传 null 才表示运行时解析 latest。"""
    engine, factory = await _setup()
    try:
        async with factory() as s:
            version_id = (
                await s.execute(select(WorkflowVersion.id).where(WorkflowVersion.workflow_id == 1))
            ).scalar_one()
        admin = _user(1, 1)
        r = await _call(
            factory,
            admin,
            "POST",
            "/api/v1/workflows/1/triggers",
            json={"type": "schedule", "cron": "*/5 * * * *", "timezone": "UTC"},
        )
        assert r.status_code == 200, r.text
        assert r.json()["data"]["workflow_version_id"] == version_id, "默认必须钉死版本"
        assert r.json()["data"]["version_number"] == 1

        r = await _call(
            factory,
            admin,
            "POST",
            "/api/v1/workflows/1/triggers",
            json={
                "type": "webhook",
                "workflow_version_id": None,
            },
        )
        assert r.status_code == 200, r.text
        assert r.json()["data"]["workflow_version_id"] is None, "显式 null = latest"
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_webhook_secret_one_time_display_and_hashed_storage():
    engine, factory = await _setup()
    try:
        r = await _call(
            factory,
            _user(1, 1),
            "POST",
            "/api/v1/workflows/1/triggers",
            json={"type": "webhook"},
        )
        assert r.status_code == 200, r.text
        data = r.json()["data"]
        token = data["webhook"]["token"]
        secret = data["webhook"]["secret"]
        assert token.startswith("wht_") and secret.startswith("whs_")
        assert token in data["webhook"]["url"]
        trigger_id = data["id"]

        # 数据库：无明文，有 SHA-256 与密文。
        async with factory() as s:
            row = await s.get(WorkflowTrigger, trigger_id)
            assert row.webhook_token_hash == hashlib.sha256(token.encode()).hexdigest()
            assert row.secret_hash == hashlib.sha256(secret.encode()).hexdigest()
            assert row.secret_encrypted and secret not in row.secret_encrypted
            assert token not in (row.webhook_token_hash or "")
            dumped = json.dumps(
                {
                    "token_hash": row.webhook_token_hash,
                    "secret_hash": row.secret_hash,
                    "secret_encrypted": row.secret_encrypted,
                    "hint": row.webhook_token_hint,
                }
            )
            assert secret not in dumped

        # 详情/列表/运行历史永不再返回明文。
        for url in (
            f"/api/v1/workflows/1/triggers/{trigger_id}",
            "/api/v1/workflows/1/triggers",
            f"/api/v1/workflows/1/triggers/{trigger_id}/runs",
        ):
            r = await _call(factory, _user(1, 1), "GET", url)
            assert r.status_code == 200, r.text
            body = r.text
            assert secret not in body
            assert token not in body.replace(data["webhook"]["url"], "")
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_rbac_member_read_admin_write_cross_org_404():
    engine, factory = await _setup()
    try:
        admin = _user(1, 1)
        r = await _call(
            factory,
            admin,
            "POST",
            "/api/v1/workflows/1/triggers",
            json={"type": "schedule", "cron": "*/5 * * * *", "timezone": "UTC"},
        )
        assert r.status_code == 200
        trigger_id = r.json()["data"]["id"]

        member = _user(2, 1)
        r = await _call(factory, member, "GET", "/api/v1/workflows/1/triggers")
        assert r.status_code == 200, "组织成员只读：可看组织内他人工作流的触发器"
        r = await _call(
            factory,
            member,
            "POST",
            "/api/v1/workflows/1/triggers",
            json={"type": "schedule", "cron": "*/5 * * * *", "timezone": "UTC"},
        )
        assert r.status_code == 403, "普通成员写 → 403"
        r = await _call(
            factory,
            member,
            "PATCH",
            f"/api/v1/workflows/1/triggers/{trigger_id}",
            json={"enabled": False},
        )
        assert r.status_code == 403

        # 跨组织：org B 管理员对 org A 工作流一律 404（不泄露存在性）。
        other = _user(3, 2)
        for method, url, payload in (
            ("GET", "/api/v1/workflows/1/triggers", None),
            ("GET", f"/api/v1/workflows/1/triggers/{trigger_id}", None),
            ("POST", "/api/v1/workflows/1/triggers", {"type": "webhook"}),
            ("PATCH", f"/api/v1/workflows/1/triggers/{trigger_id}", {"enabled": False}),
            ("POST", f"/api/v1/workflows/1/triggers/{trigger_id}/rotate", None),
        ):
            r = await _call(factory, other, method, url, json=payload)
            assert r.status_code == 404, (method, url, r.status_code, r.text)

        # 平台超管可跨组织管理。
        r = await _call(
            factory, _user(99, None, superuser=True), "GET", "/api/v1/workflows/2/triggers"
        )
        assert r.status_code == 200
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_api_key_scopes_enforced_for_workflow_triggers():
    from app.services.api_key_service import valid_scopes

    assert {"workflow:read", "workflow:write"} <= valid_scopes()
    engine, factory = await _setup()
    try:
        read_key_user = _user(1, 1)
        read_key_user.api_key_scopes = ["workflow:read"]
        r = await _call(factory, read_key_user, "GET", "/api/v1/workflows/1/triggers")
        assert r.status_code == 200
        r = await _call(
            factory,
            read_key_user,
            "POST",
            "/api/v1/workflows/1/triggers",
            json={"type": "schedule", "cron": "*/5 * * * *", "timezone": "UTC"},
        )
        assert r.status_code == 403, "只有 workflow:read 的 key 不能写"

        write_key_user = _user(1, 1)
        write_key_user.api_key_scopes = ["workflow:write"]
        r = await _call(
            factory,
            write_key_user,
            "POST",
            "/api/v1/workflows/1/triggers",
            json={"type": "schedule", "cron": "*/5 * * * *", "timezone": "UTC"},
        )
        assert r.status_code == 200, r.text

        # 无 workflow scope 的 key：读写都 403。
        chat_key_user = _user(1, 1)
        chat_key_user.api_key_scopes = ["chat:read"]
        assert (
            await _call(factory, chat_key_user, "GET", "/api/v1/workflows/1/triggers")
        ).status_code == 403
        assert (
            await _call(
                factory,
                chat_key_user,
                "POST",
                "/api/v1/workflows/1/triggers",
                json={"type": "webhook"},
            )
        ).status_code == 403
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_rotate_invalidates_old_token_and_test_fire_marks_test():
    engine, factory = await _setup()
    try:
        admin = _user(1, 1)
        r = await _call(
            factory, admin, "POST", "/api/v1/workflows/1/triggers", json={"type": "webhook"}
        )
        data = r.json()["data"]
        trigger_id = data["id"]
        old_token = data["webhook"]["token"]
        old_secret = data["webhook"]["secret"]

        r = await _call(factory, admin, "POST", f"/api/v1/workflows/1/triggers/{trigger_id}/rotate")
        assert r.status_code == 200, r.text
        rotated = r.json()["data"]
        new_token = rotated["webhook"]["token"]
        new_secret = rotated["webhook"]["secret"]
        assert new_token != old_token and new_secret != old_secret
        assert old_secret not in r.text.replace(new_secret, "")

        async with factory() as s:
            assert (
                await s.execute(
                    select(WorkflowTrigger).where(
                        WorkflowTrigger.webhook_token_hash
                        == hashlib.sha256(old_token.encode()).hexdigest()
                    )
                )
            ).scalar_one_or_none() is None
            row = await s.get(WorkflowTrigger, trigger_id)
            assert row.webhook_token_hash == hashlib.sha256(new_token.encode()).hexdigest()

        # 测试触发：明确标记 test，不污染 last_run_at/last_status。
        r = await _call(
            factory,
            admin,
            "POST",
            f"/api/v1/workflows/1/triggers/{trigger_id}/test",
            json={"input": {"text": "hello"}},
        )
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["data"]["is_test"] is True
        assert body["data"]["status"] in {"success", "paused"}, body

        async with factory() as s:
            trigger = await s.get(WorkflowTrigger, trigger_id)
            assert trigger.last_run_at is None and trigger.last_status is None
            run = (
                await s.execute(
                    select(WorkflowTriggerRun).where(
                        WorkflowTriggerRun.trigger_id == trigger_id,
                        WorkflowTriggerRun.is_test.is_(True),
                    )
                )
            ).scalar_one()
            execution = await s.get(WorkflowExecution, run.execution_id)
            assert execution is not None
            assert execution.input_data.get("_workflow_trigger_test") is True
            assert execution.input_data.get("text") == "hello"
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_test_fire_quota_429_and_no_execution_record():
    engine, factory = await _setup(quota_exhausted=True)
    try:
        admin = _user(5, 3)
        r = await _call(
            factory, admin, "POST", "/api/v1/workflows/3/triggers", json={"type": "webhook"}
        )
        assert r.status_code == 200, r.text
        trigger_id = r.json()["data"]["id"]

        r = await _call(
            factory,
            admin,
            "POST",
            f"/api/v1/workflows/3/triggers/{trigger_id}/test",
            json={"input": {"text": "hello"}},
        )
        assert r.status_code == 429, r.text
        assert r.json()["error_code"] == "ORG_TOKEN_QUOTA_EXCEEDED"
        async with factory() as s:
            executions = (await s.execute(select(WorkflowExecution))).scalars().all()
            assert executions == [], "配额 429 时不得留下执行记录"
            runs = (await s.execute(select(WorkflowTriggerRun))).scalars().all()
            assert runs == []
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_delete_trigger_and_workflow_delete_disables_linkage():
    engine, factory = await _setup()
    try:
        admin = _user(1, 1)
        r = await _call(
            factory,
            admin,
            "POST",
            "/api/v1/workflows/1/triggers",
            json={"type": "schedule", "cron": "*/5 * * * *", "timezone": "UTC"},
        )
        trigger_id = r.json()["data"]["id"]

        # 工作流软删 → 触发器自动停用（删除联动）。
        r = await _call(factory, admin, "DELETE", "/api/v1/workflows/1")
        assert r.status_code == 200, r.text
        async with factory() as s:
            trigger = await s.get(WorkflowTrigger, trigger_id)
            assert trigger.enabled is False
            assert trigger.next_run_at is None
            assert trigger.last_status == "auto_disabled"

        # 再建一个工作流与触发器，验证 DELETE 触发器端点。
        async with factory() as s:
            s.add(
                Workflow(
                    id=10,
                    name="wf-del",
                    flow_data=MIN_FLOW,
                    is_active=True,
                    organization_id=1,
                    created_by=1,
                )
            )
            await s.commit()
        r = await _call(
            factory,
            admin,
            "POST",
            "/api/v1/workflows/10/triggers",
            json={"type": "webhook"},
        )
        assert r.status_code == 200, r.text
        new_trigger_id = r.json()["data"]["id"]
        r = await _call(factory, admin, "DELETE", f"/api/v1/workflows/10/triggers/{new_trigger_id}")
        assert r.status_code == 200, r.text
        r = await _call(factory, admin, "GET", "/api/v1/workflows/10/triggers")
        assert r.status_code == 200
        assert r.json()["data"]["items"] == []
    finally:
        await engine.dispose()

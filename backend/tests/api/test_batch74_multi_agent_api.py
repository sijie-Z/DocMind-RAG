"""批次七十四：团队模板 CRUD + 多 Agent 子任务 API + trace 子代理树。

覆盖：管理员 RBAC / 跨组织 404 / API Key scope；DAG 执行与持久行；trace 返回
子代理树但不返回 task 原文/结果摘要；共享预算 429；failure_policy=fail 409；
崩溃恢复复用 completed、重跑 running。
"""

from __future__ import annotations

import asyncio
from datetime import datetime
from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import app.models  # noqa: F401
from app.agent.multi_agent import ChildExecutionResult, MultiAgentOrchestrator
from app.core.database import Base, get_db
from app.core.security import get_current_user
from app.models.agent_task import AgentTask, TaskStatus
from app.models.multi_agent import AgentSubagentRun
from app.models.organization import Organization, user_organization
from app.models.organization_settings import OrganizationSettings
from app.models.rbac import (
    ORG_ADMIN_ROLE_NAME,
    PermissionType,
    Role,
    user_organization_role_association,
)
from app.services.audit_service import audit_service
from app.services.permission_service import permission_service

pytestmark = pytest.mark.asyncio

BASE = "/api/v1/organizations"


def _user(uid: int, org: int | None):
    return SimpleNamespace(
        id=uid,
        username=f"user{uid}",
        organization_id=org,
        is_superuser=False,
        is_active=True,
        role="user",
    )


@pytest.fixture
async def api(tmp_path, monkeypatch):
    from app.core import database as db_module

    db_path = tmp_path / "multi_agent_api.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_path.as_posix()}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(db_module, "AsyncSessionLocal", factory, raising=True)

    async with factory() as db:
        db.add_all(
            [
                Organization(id=1, name="Org One", owner_id=10),
                Organization(id=2, name="Org Two", owner_id=20),
                Role(id=1, name=ORG_ADMIN_ROLE_NAME, is_system_role=True),
            ]
        )
        await db.execute(
            user_organization_role_association.insert().values(
                user_id=10, organization_id=1, role_id=1
            )
        )
        await db.execute(user_organization.insert().values(user_id=30, organization_id=1))
        await db.execute(
            user_organization_role_association.insert().values(
                user_id=20, organization_id=2, role_id=1
            )
        )
        db.add_all(
            [
                AgentTask(
                    id="run-1",
                    user_id=10,
                    organization_id=1,
                    status=TaskStatus.COMPLETED,
                    query="secret parent query",
                ),
                AgentTask(
                    id="run-2",
                    user_id=10,
                    organization_id=1,
                    status=TaskStatus.RUNNING,
                    query="secret parent query 2",
                ),
                AgentTask(
                    id="run-other",
                    user_id=20,
                    organization_id=2,
                    status=TaskStatus.COMPLETED,
                    query="other org query",
                ),
            ]
        )
        await db.commit()

    audit_calls: list[dict] = []

    async def _capture_audit(**kwargs):
        audit_calls.append(kwargs)

    monkeypatch.setattr(audit_service, "log_activity", _capture_audit)

    async def _permissions(*args, **kwargs):
        return {PermissionType.VIEW_ORGANIZATION.value}

    monkeypatch.setattr(permission_service, "get_user_permissions", _permissions, raising=True)

    runner_specs: list = []

    async def _fake_runner(self, spec):
        runner_specs.append(spec)
        if spec.child_task_id == "a":
            return ChildExecutionResult(
                summary="result-a",
                tokens_in=20,
                tokens_out=10,
                cost_usd=0.002,
                latency_ms=5,
                model="fake-a",
            )
        return ChildExecutionResult(
            summary="result-b",
            tokens_in=10,
            tokens_out=5,
            cost_usd=0.001,
            latency_ms=7,
            model="fake-b",
        )

    monkeypatch.setattr(MultiAgentOrchestrator, "_default_runner", _fake_runner, raising=True)
    monkeypatch.setattr(
        "app.dependencies.get_rag_pipeline",
        lambda: SimpleNamespace(openai_client=object()),
    )

    state = SimpleNamespace(user=_user(10, 1))
    from app.main import app

    async def _db_gen():
        async with factory() as session:
            yield session

    app.dependency_overrides[get_db] = _db_gen
    app.dependency_overrides[get_current_user] = lambda: state.user
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    client = httpx.AsyncClient(transport=transport, base_url="http://test")
    try:
        yield SimpleNamespace(
            client=client,
            factory=factory,
            state=state,
            audit=audit_calls,
            engine=engine,
            runner_specs=runner_specs,
            monkeypatch=monkeypatch,
        )
    finally:
        await client.aclose()
        app.dependency_overrides.pop(get_db, None)
        app.dependency_overrides.pop(get_current_user, None)
        await engine.dispose()


def _template_payload(name="tpl"):
    return {
        "name": name,
        "description": "团队模板",
        "roles": [
            {
                "name": "researcher",
                "instructions": "检索并总结",
                "allowed_tools": ["search_knowledge_base", "execute_python"],
                "model": "m-role",
                "context_mode": "summary",
            }
        ],
    }


async def test_team_template_crud_roundtrip(api):
    created = await api.client.post(f"{BASE}/1/agent-team-templates", json=_template_payload())
    assert created.status_code == 200, created.text
    template = created.json()["data"]["template"]
    assert template["roles"][0]["name"] == "researcher"
    assert template["roles"][0]["context_mode"] == "summary"

    listing = await api.client.get(f"{BASE}/1/agent-team-templates")
    assert listing.status_code == 200
    assert [item["id"] for item in listing.json()["data"]["templates"]] == [template["id"]]

    detail = await api.client.get(f"{BASE}/1/agent-team-templates/{template['id']}")
    assert detail.status_code == 200
    assert detail.json()["data"]["template"]["name"] == "tpl"

    updated = await api.client.put(
        f"{BASE}/1/agent-team-templates/{template['id']}",
        json={"name": "tpl2", "roles": [{"name": "writer"}]},
    )
    assert updated.status_code == 200
    assert updated.json()["data"]["template"]["name"] == "tpl2"
    assert updated.json()["data"]["template"]["roles"][0]["name"] == "writer"

    deleted = await api.client.delete(f"{BASE}/1/agent-team-templates/{template['id']}")
    assert deleted.status_code == 200
    assert deleted.json()["data"]["deleted"] is True
    missing = await api.client.get(f"{BASE}/1/agent-team-templates/{template['id']}")
    assert missing.status_code == 404
    assert any(call["action"].startswith("agent_team_template_") for call in api.audit)


async def test_team_template_conflict_validation_rbac_and_cross_org(api):
    created = await api.client.post(f"{BASE}/1/agent-team-templates", json=_template_payload())
    assert created.status_code == 200
    template_id = created.json()["data"]["template"]["id"]
    duplicate = await api.client.post(f"{BASE}/1/agent-team-templates", json=_template_payload())
    assert duplicate.status_code == 409
    assert duplicate.json()["error_code"] == "CONFLICT"

    bad = await api.client.post(
        f"{BASE}/1/agent-team-templates",
        json={"name": "bad", "roles": [{"name": "r", "context_mode": "public"}]},
    )
    assert bad.status_code == 422
    bad_role = await api.client.post(
        f"{BASE}/1/agent-team-templates",
        json={"name": "bad2", "roles": [{"name": "bad role!"}]},
    )
    assert bad_role.status_code == 400
    assert bad_role.json()["error_code"] == "VALIDATION_ERROR"

    # 普通成员（非管理员）→ 403。
    api.state.user = _user(30, 1)
    forbidden = await api.client.get(f"{BASE}/1/agent-team-templates")
    assert forbidden.status_code == 403
    assert forbidden.json()["error_code"] == "AUTHORIZATION_ERROR"

    # 跨组织（org2 管理员访问 org1）→ 404，不泄露归属。
    api.state.user = _user(20, 2)
    cross = await api.client.get(f"{BASE}/1/agent-team-templates")
    assert cross.status_code == 404
    cross_detail = await api.client.get(f"{BASE}/1/agent-team-templates/{template_id}")
    assert cross_detail.status_code == 404
    cross_run = await api.client.get(f"{BASE}/1/agent-runs/run-1/subagents")
    assert cross_run.status_code == 404


async def test_template_api_key_scope_enforced(api):
    api.state.user = SimpleNamespace(**_user(10, 1).__dict__, api_key_scopes=["knowledge:read"])
    denied = await api.client.get(f"{BASE}/1/agent-team-templates")
    assert denied.status_code == 403
    assert denied.json()["error_code"] == "AUTHORIZATION_ERROR"

    api.state.user = SimpleNamespace(**_user(10, 1).__dict__, api_key_scopes=["chat:read"])
    allowed = await api.client.get(f"{BASE}/1/agent-team-templates")
    assert allowed.status_code == 200
    write_denied = await api.client.post(f"{BASE}/1/agent-team-templates", json=_template_payload())
    assert write_denied.status_code == 403
    assert write_denied.json()["error_code"] == "AUTHORIZATION_ERROR"


async def test_start_subagents_executes_dag_and_trace_has_tree(api):
    payload = {
        "roles": [
            {"name": "r1", "allowed_tools": ["search_knowledge_base"]},
            {"name": "r2", "context_mode": "shared"},
        ],
        "tasks": [
            {"id": "a", "task": "secret child task A", "role": "r1"},
            {"id": "b", "task": "secret child task B", "role": "r2", "depends_on": ["a"]},
        ],
        "context": "parent context",
    }
    started = await api.client.post(f"{BASE}/1/agent-runs/run-1/subagents", json=payload)
    assert started.status_code == 200, started.text
    data = started.json()["data"]
    assert data["outcome"] == "completed"
    assert {item["child_task_id"] for item in data["children"]} == {"a", "b"}
    assert data["usage"]["total_tokens"] == 45
    assert data["usage"]["cost_usd"] == 0.003
    assert {item["status"] for item in data["children"]} == {"completed"}

    listed = await api.client.get(f"{BASE}/1/agent-runs/run-1/subagents")
    assert listed.status_code == 200
    tree = listed.json()["data"]
    assert [root["child_task_id"] for root in tree["subagents"]] == ["a"]
    assert tree["subagents"][0]["children"][0]["child_task_id"] == "b"
    assert tree["subagents"][0]["children"][0]["context_mode"] == "shared"
    assert tree["usage"]["total_tokens"] == 45

    trace = await api.client.get(f"{BASE}/1/agent-runs/run-1/trace")
    assert trace.status_code == 200, trace.text
    trace_data = trace.json()["data"]
    assert len(trace_data["subagent_flat"]) == 2
    assert trace_data["subagent_flat"][0]["role"] == "r1"
    assert trace_data["subagent_usage"]["total_tokens"] == 45
    # 父 run 用量聚合包含子任务（token_usage_records.task_id=parent）。
    assert trace_data["usage"]["total_tokens"] == 45
    serialized = trace.text
    assert "secret child task" not in serialized
    assert '"summary"' not in serialized
    for item in trace_data["subagents"]:
        assert "summary" not in item and "task" not in item
        for child in item.get("children", []):
            assert "summary" not in child and "task" not in child


async def test_start_subagents_inherits_org_tool_whitelist(api):
    """评审 F1：API 子任务必须继承组织 tool_whitelist，角色不能绕过组织策略。"""
    async with api.factory() as db:
        db.add(
            OrganizationSettings(
                organization_id=1,
                tool_whitelist='["search_knowledge_base"]',
            )
        )
        await db.commit()
    api.runner_specs.clear()
    payload = {
        "roles": [
            {
                "name": "r1",
                "allowed_tools": ["search_knowledge_base", "web_search"],
            }
        ],
        "tasks": [{"id": "a", "task": "A", "role": "r1"}],
    }
    started = await api.client.post(f"{BASE}/1/agent-runs/run-2/subagents", json=payload)
    assert started.status_code == 200, started.text
    assert api.runner_specs, "子任务必须真实执行"
    assert api.runner_specs[0].allowed_tools == ("search_knowledge_base",)
    assert "web_search" not in api.runner_specs[0].allowed_tools


class _FakeRedis:
    def __init__(self) -> None:
        self.values: dict[str, str] = {}

    async def setex(self, key: str, _ttl: int, value: str) -> None:
        self.values[key] = value

    async def get(self, key: str) -> str | None:
        return self.values.get(key)

    async def delete(self, key: str) -> None:
        self.values.pop(key, None)


async def test_live_cancel_flag_propagates_to_children(api):
    """评审 F2：live cancel 只写 Redis 旗；子任务执行必须观察并取消。"""
    from app.agent import checkpoint

    fake_redis = _FakeRedis()
    api.monkeypatch.setattr(checkpoint, "redis_client", fake_redis, raising=True)
    started_nodes: list[str] = []

    async def _slow_runner(self, spec):
        started_nodes.append(spec.child_task_id)
        await asyncio.sleep(0.8)
        return ChildExecutionResult(summary="late", tokens_in=1, tokens_out=1)

    from app.agent.multi_agent import MultiAgentOrchestrator as Orch

    api.monkeypatch.setattr(Orch, "_default_runner", _slow_runner, raising=True)
    try:
        payload = {
            "roles": [{"name": "r1"}],
            "tasks": [{"id": "a", "task": "A", "role": "r1"}],
        }
        request_task = asyncio.create_task(
            api.client.post(f"{BASE}/1/agent-runs/run-2/subagents", json=payload)
        )
        for _ in range(50):
            if started_nodes:
                break
            await asyncio.sleep(0.02)
        assert started_nodes == ["a"], "子任务必须已开始执行"
        assert await checkpoint.request_cancel("run-2")
        response = await asyncio.wait_for(request_task, timeout=10)
        assert response.status_code == 409, response.text
        assert response.json()["error_code"] == "SUBAGENT_CANCELLED"
        async with api.factory() as db:
            row = (
                await db.execute(
                    select(AgentSubagentRun).where(
                        AgentSubagentRun.parent_run_id == "run-2",
                        AgentSubagentRun.child_task_id == "a",
                    )
                )
            ).scalar_one()
            assert row.status == "cancelled"
            assert row.lease_owner is None
    finally:
        await checkpoint.clear_cancel_flag("run-2")


async def test_budget_429_and_failure_policy_409(api):
    async with api.factory() as db:
        db.add(
            AgentSubagentRun(
                organization_id=1,
                parent_run_id="run-1",
                child_task_id="old",
                child_run_id="old-run",
                task="old",
                status="completed",
                context_mode="isolated",
                depth=1,
                tokens_in=100,
                tokens_out=0,
                created_at=datetime.utcnow(),
                updated_at=datetime.utcnow(),
            )
        )
        await db.commit()
    payload = {
        "roles": [{"name": "r1"}],
        "tasks": [{"id": "a", "task": "A", "role": "r1"}],
        "budget_tokens": 50,
    }
    budget = await api.client.post(f"{BASE}/1/agent-runs/run-1/subagents", json=payload)
    assert budget.status_code == 429, budget.text
    assert budget.json()["error_code"] == "SUBAGENT_BUDGET_EXCEEDED"
    assert budget.json()["detail"] == {"used": 100, "budget": 50}

    async def _failing_runner(self, spec):
        raise RuntimeError("child exploded")

    from app.agent.multi_agent import MultiAgentOrchestrator as Orch

    original = Orch._default_runner
    Orch._default_runner = _failing_runner
    try:
        failed = await api.client.post(
            f"{BASE}/1/agent-runs/run-2/subagents",
            json={
                "roles": [{"name": "r1"}],
                "tasks": [
                    {"id": "a", "task": "A", "role": "r1"},
                    {"id": "b", "task": "B", "role": "r1", "depends_on": ["a"]},
                ],
                "failure_policy": "fail",
            },
        )
    finally:
        Orch._default_runner = original
    assert failed.status_code == 409, failed.text
    assert failed.json()["error_code"] == "SUBAGENT_FAILED"
    async with api.factory() as db:
        parent = await db.get(AgentTask, "run-2")
        assert parent.last_error_type == "subagent_failed"


async def test_template_service_cross_org_404(api):
    """服务层也必须按组织收口：跨组织模板 id 一律 NotFound（独立于路由门禁）。"""
    from app.exceptions import NotFoundError
    from app.services.multi_agent_service import get_template

    created = await api.client.post(f"{BASE}/1/agent-team-templates", json=_template_payload())
    template_id = created.json()["data"]["template"]["id"]
    async with api.factory() as db:
        with pytest.raises(NotFoundError):
            await get_template(db, 2, template_id)
        row = await get_template(db, 1, template_id)
        assert row.name == "tpl"


async def test_recovery_reuses_completed_and_reruns_running(api):
    calls: list[str] = []

    async def _recording_runner(self, spec):
        calls.append(spec.child_task_id)
        return ChildExecutionResult(
            summary=f"recovered-{spec.child_task_id}", tokens_in=1, tokens_out=1
        )

    from app.agent.multi_agent import MultiAgentOrchestrator as Orch

    original = Orch._default_runner
    Orch._default_runner = _recording_runner
    now = datetime.utcnow()
    try:
        async with api.factory() as db:
            db.add_all(
                [
                    AgentSubagentRun(
                        organization_id=1,
                        parent_run_id="run-1",
                        child_task_id="a",
                        child_run_id="a-run",
                        role="r1",
                        role_json={"name": "r1", "context_mode": "isolated"},
                        task="A",
                        status="completed",
                        context_mode="isolated",
                        depth=1,
                        tokens_in=10,
                        tokens_out=5,
                        result_summary="cached-a",
                        created_at=now,
                        updated_at=now,
                    ),
                    AgentSubagentRun(
                        organization_id=1,
                        parent_run_id="run-1",
                        child_task_id="b",
                        child_run_id="b-run",
                        role="r1",
                        role_json={"name": "r1", "context_mode": "isolated"},
                        task="B",
                        status="running",
                        context_mode="isolated",
                        depth=2,
                        depends_on_json=["a"],
                        created_at=now,
                        updated_at=now,
                    ),
                ]
            )
            await db.commit()
        recovered = await api.client.post(f"{BASE}/1/agent-runs/run-1/subagents/recover")
        assert recovered.status_code == 200, recovered.text
        assert calls == ["b"], "completed a 必须复用，running b 重跑"
        children = {item["child_task_id"]: item for item in recovered.json()["data"]["children"]}
        assert "summary" not in children["a"], "API 不返回子任务结果摘要"
        assert "summary" not in children["b"]
        assert children["a"]["status"] == "completed"
        assert children["b"]["status"] == "completed"
    finally:
        Orch._default_runner = original

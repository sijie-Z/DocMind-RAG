"""批次六十一：成本硬停 + 预算设置 API（sqlite 全链，不连真实服务）。

覆盖：
- 所有 LLM / RAG / Agent / 工作流 / 调度入口在调用前返回 HTTP 429
  ``ORG_COST_QUOTA_EXCEEDED``（同一评估器同时检查 token 与成本）；
- 错误信封 detail 带 used/quota/reset_at，且是 JSON 而不是半截 SSE；
- 跨组织隔离：A 成本超限不影响 B；超管入口旁路（审计在服务层单测）；
- 组织设置：成本配额/阈值/开关/接收人管理员可写、普通成员 403、审计落库；
- 告警历史端点管理员可读、普通成员 403。

变异判别力：任一入口删掉 ``ensure_monthly_quota`` 调用 → 对应用例红；
成本配额被忽略 → 所有成本 429 用例红；聚合漏 org → 跨组织用例红。
"""

import json
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

import app.models  # noqa: F401  # 注册全部表供 create_all
from app.core.database import Base
from app.models.budget_alert import BudgetAlert
from app.models.organization import Organization
from app.models.organization_settings import OrganizationSettings
from app.models.rbac import Role, user_organization_role_association
from app.models.scheduled_task import ScheduledTask, ScheduleType
from app.models.token_usage import TokenUsageRecord
from app.models.user import User
from app.models.workflow import Workflow

SETTINGS = "/api/v1/organizations"
CHAT_STREAM = "/api/v1/chat/stream"
AGENT_CHAT = "/api/v1/agent/chat"
AGENT_RESUME = "/api/v1/agent/tasks/t-missing/resume"
AGENT_APPROVAL = "/api/v1/agent/tasks/t-missing/approval"
WORKFLOW_EXECUTE = "/api/v1/workflows/1/execute"
RAG_EVAL = "/api/v1/monitoring/rag-eval"
RAG_EVAL_BATCH = "/api/v1/monitoring/rag-eval-batch"
SCHED_RUN_NOW = "/api/v1/scheduled-tasks/sched-over/run-now"


def _make_user(uid=1, org=1, superuser=False):
    return SimpleNamespace(
        id=uid,
        username=f"user{uid}",
        organization_id=org,
        is_superuser=superuser,
        is_active=True,
        role="user",
    )


@pytest.fixture
async def api():
    from app.core.database import get_db
    from app.core.security import get_current_user
    from app.main import app

    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as s:
        s.add_all(
            [
                Organization(id=1, name="org-a", owner_id=1),
                Organization(id=2, name="org-b", owner_id=2),
                Organization(id=3, name="org-c", owner_id=3),
                User(
                    id=1,
                    username="user1",
                    email="u1@example.com",
                    hashed_password="x",
                    organization_id=1,
                    is_active=True,
                ),
                User(
                    id=2,
                    username="user2",
                    email="u2@example.com",
                    hashed_password="x",
                    organization_id=2,
                    is_active=True,
                ),
                User(
                    id=3,
                    username="user3",
                    email="u3@example.com",
                    hashed_password="x",
                    organization_id=1,
                    is_active=True,
                ),
                # 组织 1：token 配额充足，成本配额 100 / 已用 150（超限）。
                # 入口测试关闭告警，避免每个 429 用例额外派发通知；告警语义
                # 由服务层阈值/去重用例覆盖。
                OrganizationSettings(
                    organization_id=1,
                    monthly_token_quota=1_000_000,
                    monthly_cost_quota_usd=100,
                    budget_warning_thresholds=[80, 100],
                    budget_alert_enabled=False,
                ),
                # 组织 2：成本配额 100 / 已用 10（未超限）。
                OrganizationSettings(
                    organization_id=2,
                    monthly_token_quota=1_000_000,
                    monthly_cost_quota_usd=100,
                ),
                # 组织 3：无成本配置 = 不限额。
                OrganizationSettings(
                    organization_id=3,
                    monthly_token_quota=1_000_000,
                ),
                TokenUsageRecord(
                    user_id=1,
                    organization_id=1,
                    model="m",
                    source="rag_chat",
                    input_tokens=10,
                    output_tokens=0,
                    cost_usd=150.0,
                    created_at=datetime.now(UTC),
                ),
                TokenUsageRecord(
                    user_id=2,
                    organization_id=2,
                    model="m",
                    source="rag_chat",
                    input_tokens=10,
                    output_tokens=0,
                    cost_usd=10.0,
                    created_at=datetime.now(UTC),
                ),
                Workflow(
                    id=1,
                    name="wf",
                    organization_id=1,
                    created_by=1,
                    is_active=True,
                    flow_data={"nodes": [], "edges": []},
                ),
                ScheduledTask(
                    id="sched-over",
                    name="超限任务",
                    prompt="p",
                    schedule_type=ScheduleType.CRON,
                    cron_expr="0 9 * * *",
                    timezone="UTC",
                    enabled=True,
                    next_run_at=datetime(2026, 12, 1, 9, 0),
                    created_by=1,
                    organization_id=1,
                ),
            ]
        )
        await s.flush()
        admin_role = Role(name="OrgAdmin", description="组织管理员", is_system_role=False)
        s.add(admin_role)
        await s.flush()
        await s.execute(
            user_organization_role_association.insert(),
            [
                {"user_id": 1, "organization_id": 1, "role_id": admin_role.id},
                {"user_id": 2, "organization_id": 2, "role_id": admin_role.id},
            ],
        )
        await s.commit()

    state = SimpleNamespace(user=_make_user())

    async def _override_db():
        async with factory() as s:
            yield s

    def _override_user():
        return state.user

    app.dependency_overrides[get_db] = _override_db
    app.dependency_overrides[get_current_user] = _override_user
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
        yield SimpleNamespace(client=ac, state=state, factory=factory)
    app.dependency_overrides.clear()
    await engine.dispose()


def _assert_cost_429(response: httpx.Response, *, used=150.0, quota=100.0) -> None:
    assert response.status_code == 429, response.text
    assert response.headers.get("content-type", "").startswith("application/json"), (
        "成本配额拒绝必须是 JSON 429，不能是 text/event-stream 半截流"
    )
    body = response.json()
    assert body["error_code"] == "ORG_COST_QUOTA_EXCEEDED", body
    assert body["success"] is False
    assert body["detail"]["used"] == pytest.approx(used)
    assert body["detail"]["quota"] == pytest.approx(quota)
    assert isinstance(body["detail"]["reset_at"], str) and body["detail"]["reset_at"]


# ── 所有入口：成本硬停 429 ─────────────────────────────────────────────


@pytest.mark.parametrize(
    "path,body",
    [
        (CHAT_STREAM, {"content": "你好"}),
        (AGENT_CHAT, {"query": "你好"}),
        (AGENT_RESUME, None),
        (AGENT_APPROVAL, {"decision": "approve"}),
        (WORKFLOW_EXECUTE, {}),
        (RAG_EVAL, {"question": "q", "answer": "a", "context": []}),
        (RAG_EVAL_BATCH, {"items": [{"question": "q", "answer": "a", "context": []}]}),
        (SCHED_RUN_NOW, None),
    ],
)
async def test_every_entry_returns_cost_quota_429(api, path, body):
    kwargs = {} if body is None else {"json": body}
    r = await api.client.post(path, **kwargs)
    _assert_cost_429(r)


async def test_scheduled_run_now_does_not_start_when_cost_exceeded(api):
    with patch(
        "app.api.v1.endpoints.scheduled_tasks.scheduler_engine.run_now",
        new=AsyncMock(),
    ) as run_now:
        r = await api.client.post(SCHED_RUN_NOW)
    _assert_cost_429(r)
    run_now.assert_not_awaited()


# ── 跨组织隔离 / 超管旁路 ──────────────────────────────────────────────


async def test_cross_org_cost_isolation(api):
    api.state.user = _make_user(uid=2, org=2)
    with patch(
        "app.services.answer_quality_eval_service.evaluate_single",
        new=AsyncMock(
            return_value={
                "faithfulness": 0.9,
                "relevancy": 0.8,
                "context_precision": 0.7,
                "details": {},
            }
        ),
    ):
        r = await api.client.post(RAG_EVAL, json={"question": "q", "answer": "a", "context": []})
    assert r.status_code == 200, r.text
    assert r.json()["faithfulness"] == 0.9


async def test_superuser_bypasses_cost_quota_at_entry(api, monkeypatch):
    from app.services.audit_service import audit_service

    calls: list[dict] = []

    async def _capture(user_id, action, **kwargs):
        calls.append({"user_id": user_id, "action": action, **kwargs})

    monkeypatch.setattr(audit_service, "log_activity", _capture)
    api.state.user = _make_user(uid=99, org=1, superuser=True)
    with patch(
        "app.services.answer_quality_eval_service.evaluate_single",
        new=AsyncMock(
            return_value={
                "faithfulness": 1.0,
                "relevancy": 1.0,
                "context_precision": 1.0,
                "details": {},
            }
        ),
    ):
        r = await api.client.post(RAG_EVAL, json={"question": "q", "answer": "a", "context": []})
    assert r.status_code == 200, r.text
    assert [c["action"] for c in calls] == ["org_cost_quota_bypass"]


# ── 组织设置 / 告警历史 API ────────────────────────────────────────────


async def test_settings_get_includes_cost_usage_for_member(api):
    r = await api.client.get(f"{SETTINGS}/1/settings")
    assert r.status_code == 200, r.text
    usage = r.json()["usage"]
    assert usage["monthly_cost_quota_usd"] == pytest.approx(100.0)
    assert usage["month_cost_usd"] == pytest.approx(150.0)
    assert usage["cost_usage_percent"] == pytest.approx(150.0)
    assert usage["budget_warning_thresholds"] == [80, 100]
    assert usage["budget_alert_enabled"] is False


async def test_settings_put_new_budget_fields_admin_only_and_audited(api, monkeypatch):
    from app.services.audit_service import audit_service

    calls: list[dict] = []

    async def _capture(user_id, action, **kwargs):
        calls.append({"user_id": user_id, "action": action, **kwargs})

    monkeypatch.setattr(audit_service, "log_activity", _capture)

    # 普通成员（非 OrgAdmin）禁止写。
    api.state.user = _make_user(uid=3, org=1)
    r = await api.client.put(f"{SETTINGS}/1/settings", json={"monthly_cost_quota_usd": 200})
    assert r.status_code == 403, r.text

    api.state.user = _make_user(uid=1, org=1)
    r = await api.client.put(
        f"{SETTINGS}/1/settings",
        json={
            "monthly_cost_quota_usd": 200.5,
            "budget_warning_thresholds": [50, 90],
            "budget_alert_enabled": False,
            "budget_alert_recipients": [1],
        },
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["settings"]["monthly_cost_quota_usd"]["value"] == pytest.approx(200.5)
    assert body["settings"]["budget_warning_thresholds"]["value"] == [50, 90]
    assert body["settings"]["budget_alert_enabled"]["value"] is False
    assert body["settings"]["budget_alert_recipients"]["value"] == [1]

    assert len(calls) == 1
    assert calls[0]["action"] == "update_organization_settings"
    detail = json.loads(calls[0]["detail"])
    assert "monthly_cost_quota_usd" in detail
    assert "budget_warning_thresholds" in detail


@pytest.mark.parametrize(
    "payload",
    [
        {"budget_warning_thresholds": [0]},
        {"budget_warning_thresholds": [101]},
        {"budget_warning_thresholds": ["80"]},
        {"monthly_cost_quota_usd": -1},
        {"budget_alert_recipients": [0]},
    ],
)
async def test_settings_put_rejects_invalid_budget_values(api, payload):
    api.state.user = _make_user(uid=1, org=1)
    r = await api.client.put(f"{SETTINGS}/1/settings", json=payload)
    assert r.status_code == 422, r.text


async def test_budget_alert_history_admin_only(api):
    async with api.factory() as db:
        db.add(
            BudgetAlert(
                organization_id=1,
                period="2026-12",
                threshold=80,
                kind="cost",
                status="created",
                used_value=80,
                quota_value=100,
            )
        )
        await db.commit()

    # 普通成员 403。
    api.state.user = _make_user(uid=3, org=1)
    r = await api.client.get(f"{SETTINGS}/1/settings/budget-alerts")
    assert r.status_code == 403, r.text

    # 组织管理员可读；只含聚合值。
    api.state.user = _make_user(uid=1, org=1)
    r = await api.client.get(f"{SETTINGS}/1/settings/budget-alerts")
    assert r.status_code == 200, r.text
    items = r.json()["items"]
    assert len(items) == 1
    assert items[0]["kind"] == "cost"
    assert items[0]["threshold"] == 80
    assert items[0]["used_value"] == pytest.approx(80.0)
    assert "prompt" not in json.dumps(items)

    # 跨组织不可读：按「组织不存在」404（不做组织枚举 oracle）。
    api.state.user = _make_user(uid=2, org=2)
    r = await api.client.get(f"{SETTINGS}/1/settings/budget-alerts")
    assert r.status_code == 404, r.text


# ── 批次六十一：解析上传 / 搜索建议入口预算闸门 ───────────────────────────


async def test_parse_upload_returns_cost_429_before_parse(api, monkeypatch):
    """POST /chat/parse-upload 的 LLM 摘要路径必须先过预算闸门。"""
    from app.models.rbac import PermissionType
    from app.services.document_parser import DocumentParser

    # H-04 之后该端点还要求 DOCUMENT_UPLOAD RBAC；本用例只验证配额优先于
    # 解析，因此显式授予上传权限，让请求能走到配额闸门。
    async def _grant(_db, _user, organization_id=None):
        return {PermissionType.DOCUMENT_UPLOAD.value}

    monkeypatch.setattr("app.core.security.permission_service.get_user_permissions", _grant)

    parsed: list[str] = []

    async def _parse(self, path, **kwargs):
        parsed.append(path)
        return {"chunks": []}

    monkeypatch.setattr(DocumentParser, "parse_local_file", _parse)

    r = await api.client.post(
        "/api/v1/chat/parse-upload",
        files={"file": ("a.txt", b"hello world", "text/plain")},
    )
    _assert_cost_429(r)
    assert parsed == [], "配额拒绝必须先于解析/LLM 摘要调用"


async def test_parse_upload_requires_document_upload_permission(api, monkeypatch):
    """F6/H-04：缺少 DOCUMENT_UPLOAD 的成员必须 403，且解析器不被调用。"""
    from app.services.document_parser import DocumentParser

    async def _grant_empty(_db, _user, organization_id=None):
        return set()

    monkeypatch.setattr("app.core.security.permission_service.get_user_permissions", _grant_empty)
    parsed: list[str] = []

    async def _parse(self, path, **kwargs):
        parsed.append(path)
        return {"chunks": []}

    monkeypatch.setattr(DocumentParser, "parse_local_file", _parse)

    r = await api.client.post(
        "/api/v1/chat/parse-upload",
        files={"file": ("a.txt", b"hello world", "text/plain")},
    )
    assert r.status_code == 403, r.text
    assert parsed == [], "权限拒绝必须发生在读取/解析之前"


async def test_suggestions_returns_cost_429_before_llm(api, monkeypatch):
    """GET /knowledge/suggestions 的 LLM 分解路径必须先过预算闸门。"""
    from app.models.rbac import PermissionType
    from app.services.knowledge_service import knowledge_service

    async def _grant(_db, _user, organization_id=None):
        return {PermissionType.SEARCH_KNOWLEDGE_BASE.value}

    monkeypatch.setattr("app.core.security.permission_service.get_user_permissions", _grant)
    suggestions = AsyncMock()
    monkeypatch.setattr(knowledge_service, "get_search_suggestions", suggestions)

    r = await api.client.get(
        "/api/v1/knowledge/suggestions", params={"q": "annual", "organization_id": 1}
    )
    _assert_cost_429(r)
    suggestions.assert_not_awaited()

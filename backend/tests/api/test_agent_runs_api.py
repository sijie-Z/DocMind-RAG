"""组织级 Agent Run Trace/成本 API（批次五十）——RBAC、隔离、分页、CSV 安全。

覆盖：组织管理员 + VIEW_ORGANIZATION 双门；跨组织非成员统一 404；成员非管理员
403；分页默认 20 / 上限 50（收敛而非 422）；状态/模型/错误/task_id/会话/时间
过滤；trace 只返回脱敏时间线与调用元数据（不含 query/回答/prompt）；llm_call_log
缺失时优雅降级；CSV 导出有界、表头固定、公式注入中和、审计 agent_trace_export。
"""

from __future__ import annotations

import csv
import io
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.core import database as db_module
from app.core.database import Base, get_db
from app.core.security import get_current_user
from app.models.agent_task import AgentTask, TaskStatus
from app.models.organization import Organization, user_organization
from app.models.rbac import (
    ORG_ADMIN_ROLE_NAME,
    PermissionType,
    Role,
    user_organization_role_association,
)
from app.models.token_usage import TokenUsageRecord
from app.services.audit_service import audit_service
from app.services.permission_service import permission_service

pytestmark = pytest.mark.asyncio

BASE_URL = "/api/v1/organizations"


def _user(uid: int, org: int | None, *, superuser: bool = False):
    return SimpleNamespace(
        id=uid,
        username=f"user{uid}",
        organization_id=org,
        is_superuser=superuser,
        is_active=True,
        role="user",
    )


@pytest.fixture
async def api(monkeypatch):
    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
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
        # owner 同时是 org2 的成员 + OrgAdmin：用于验证「组织绑定 API Key 不得漂移」。
        # 成员关系行必须真实存在——否则 404 来自「非成员」而不是 binding check，
        # 删除 binding check 后测试仍绿（假绿）。
        await db.execute(user_organization.insert().values(user_id=10, organization_id=2))
        await db.execute(
            user_organization_role_association.insert().values(
                user_id=10, organization_id=2, role_id=1
            )
        )
        await db.commit()

    monkeypatch.setattr(
        permission_service,
        "get_user_permissions",
        _async_return({PermissionType.VIEW_ORGANIZATION.value}),
    )
    audit_calls: list[dict] = []

    async def _capture_audit(**kwargs):
        audit_calls.append(kwargs)

    monkeypatch.setattr(audit_service, "log_activity", _capture_audit)

    state = SimpleNamespace(user=_user(10, 1))
    app = _app()

    async def _db_gen():
        async with factory() as session:
            yield session

    app.dependency_overrides[get_db] = _db_gen
    app.dependency_overrides[get_current_user] = lambda: state.user
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    client = httpx.AsyncClient(transport=transport, base_url="http://test")
    try:
        yield SimpleNamespace(
            client=client, factory=factory, state=state, audit=audit_calls, monkeypatch=monkeypatch
        )
    finally:
        await client.aclose()
        app.dependency_overrides.pop(get_db, None)
        app.dependency_overrides.pop(get_current_user, None)
        await engine.dispose()


def _async_return(value):
    async def _inner(*args, **kwargs):
        return value

    return _inner


def _app():
    from app.main import app

    return app


async def _add_task(
    factory,
    task_id: str,
    *,
    org_id: int = 1,
    user_id: int = 10,
    status: TaskStatus = TaskStatus.COMPLETED,
    created_at: datetime,
    session_id: str | None = None,
    model: str | None = "deepseek-chat",
    total_tokens: int | None = 0,
    cost_usd: float | None = 0.0,
    last_error: str | None = None,
    last_error_type: str | None = None,
) -> None:
    async with factory() as db:
        db.add(
            AgentTask(
                id=task_id,
                user_id=user_id,
                organization_id=org_id,
                query="TOP_SECRET_QUERY",
                status=status,
                session_id=session_id,
                total_tokens=total_tokens,
                cost_usd=cost_usd,
                primary_model=model,
                last_error=last_error,
                last_error_type=last_error_type,
                created_at=created_at,
                completed_at=(
                    created_at + timedelta(seconds=2)
                    if status
                    in {
                        TaskStatus.COMPLETED,
                        TaskStatus.FAILED,
                        TaskStatus.CANCELLED,
                        TaskStatus.REJECTED,
                    }
                    else None
                ),
            )
        )
        await db.commit()


async def _add_usage(
    factory,
    task_id: str,
    *,
    model: str,
    input_tokens: int,
    output_tokens: int,
    cost_usd: float,
    org_id: int = 1,
    created_at: datetime | None = None,
) -> None:
    async with factory() as db:
        db.add(
            TokenUsageRecord(
                user_id=10,
                organization_id=org_id,
                model=model,
                source="agent",
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                cost_usd=cost_usd,
                task_id=task_id,
                feature="agent",
                created_at=created_at or datetime.now(UTC),
            )
        )
        await db.commit()


BASE = datetime(2026, 12, 1, 10, 0, tzinfo=UTC)


async def _seed_runs(factory) -> None:
    await _add_task(
        factory, "run-a1", created_at=BASE, session_id="sess-1", total_tokens=150, cost_usd=0.0015
    )
    await _add_task(
        factory,
        "run-a2",
        status=TaskStatus.FAILED,
        created_at=BASE + timedelta(minutes=1),
        model="other-model",
        total_tokens=30,
        cost_usd=0.0002,
        last_error="provider timeout after 30s",
        last_error_type="llm_failure",
    )
    await _add_task(
        factory,
        "run-a3",
        status=TaskStatus.WAITING_APPROVAL,
        created_at=BASE + timedelta(minutes=2),
        model="deepseek-chat",
        total_tokens=10,
        cost_usd=0.0001,
    )
    await _add_task(
        factory,
        "run-b1",
        org_id=2,
        user_id=20,
        created_at=BASE + timedelta(minutes=3),
        total_tokens=9999,
        cost_usd=9.9,
    )
    await _add_usage(
        factory,
        "run-a1",
        model="deepseek-chat",
        input_tokens=100,
        output_tokens=50,
        cost_usd=0.0015,
    )
    await _add_usage(
        factory, "run-a2", model="other-model", input_tokens=10, output_tokens=20, cost_usd=0.0002
    )


def _write_llm_log(tmp_path):
    path = tmp_path / "llm_calls.jsonl"
    records = [
        {
            "ts": "2026-12-01T10:00:00+00:00",
            "task_id": "run-a1",
            "request_id": "req-1",
            "model": "deepseek-chat",
            "tokens_in": 100,
            "tokens_out": 50,
            "latency_ms": 12.5,
            "prompt_hash": "hash-1",
            "tool_calls": 1,
            "error": None,
            "span_id": "span-root",
            "span_type": "llm",
            "prompt": "TOP_SECRET_PROMPT",
            "completion": "TOP_SECRET_ANSWER",
        },
        {
            "ts": "2026-12-01T10:00:01+00:00",
            "task_id": "run-a1",
            "request_id": "req-1",
            "model": "deepseek-chat",
            "tokens_in": 5,
            "tokens_out": 5,
            "latency_ms": 3.0,
            "prompt_hash": "hash-2",
            "tool_calls": 0,
            "error": '=HYPERLINK("http://evil")',
            "span_id": "span-child",
            "parent_span_id": "span-root",
            "span_type": "tool",
        },
        {
            "ts": "2026-12-01T10:00:02+00:00",
            "task_id": "run-b1",
            "request_id": "req-b",
            "model": "other-model",
            "tokens_in": 1,
            "tokens_out": 1,
            "latency_ms": 1.0,
        },
    ]
    path.write_text("\n".join(json.dumps(item) for item in records) + "\n", encoding="utf-8")
    return path


def _patch_replay(api, task_id: str = "run-a1") -> None:
    from app.agent.replay.engine import ReplayEngine
    from app.api.v1.endpoints import organizations

    engine = ReplayEngine()
    ctx = {
        "task_id": task_id,
        "query": "TOP_SECRET_QUERY",
        "goal": "TOP_SECRET_ANSWER",
        "plan_summary": "TOP_SECRET_ANSWER",
        "steps_completed": 1,
        "steps": [
            {
                "step_id": "s1",
                "description": "检索资料",
                "tool_used": "search",
                "status": "completed",
                "result_summary": "TOP_SECRET_ANSWER",
                "error": None,
                "duration_ms": 12.0,
                "tokens_used": 5,
                "started_at": 1.0,
                "finished_at": 2.0,
            }
        ],
        "findings": [{"source_step": "s1", "content": "TOP_SECRET_ANSWER"}],
        "decisions": [
            {"phase": "plan", "action": "act", "reasoning": "TOP_SECRET_ANSWER", "triggered_by": ""}
        ],
        "failures": ["TOP_SECRET_ANSWER"],
        "duration_ms": 50.0,
        "total_tokens": 150,
        "progress": 1.0,
        "start_time": 1.0,
    }

    class _FakeReplay:
        async def load(self, requested, *, exact=False):
            return ctx if requested == task_id else None

        def format_timeline(self, payload):
            return engine.format_timeline(payload)

    api.monkeypatch.setattr(organizations, "_replay_engine", _FakeReplay())
    api.monkeypatch.setattr(
        "app.agent.llm_call_reader.resolve_log_path",
        lambda task_id=None: None,
    )


async def test_list_orders_filters_and_never_leaks_prompt(api):
    await _seed_runs(api.factory)
    response = await api.client.get(f"{BASE_URL}/1/agent-runs")
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["total"] == 3, "跨组织 run 不得出现在列表"
    assert [run["id"] for run in data["runs"]] == ["run-a3", "run-a2", "run-a1"]
    assert data["page"] == 1 and data["page_size"] == 20
    assert data["has_more"] is False
    assert "TOP_SECRET" not in response.text
    failed = next(run for run in data["runs"] if run["id"] == "run-a2")
    assert failed["status"] == "failed" and failed["last_error_type"] == "llm_failure"
    paused = next(run for run in data["runs"] if run["id"] == "run-a3")
    assert paused["status"] == "waiting_approval"

    for params, expected in [
        ({"status": "failed"}, ["run-a2"]),
        ({"primary_model": "other-model"}, ["run-a2"]),
        ({"error_type": "llm_failure"}, ["run-a2"]),
        ({"task_id": "run-a1"}, ["run-a1"]),
        ({"session_id": "sess-1"}, ["run-a1"]),
        ({"created_after": (BASE + timedelta(seconds=30)).isoformat()}, ["run-a3", "run-a2"]),
        ({"created_before": (BASE + timedelta(seconds=30)).isoformat()}, ["run-a1"]),
    ]:
        filtered = await api.client.get(f"{BASE_URL}/1/agent-runs", params=params)
        assert filtered.status_code == 200, (params, filtered.text)
        assert [run["id"] for run in filtered.json()["data"]["runs"]] == expected, params

    invalid = await api.client.get(
        f"{BASE_URL}/1/agent-runs",
        params={
            "created_after": (BASE + timedelta(days=1)).isoformat(),
            "created_before": BASE.isoformat(),
        },
    )
    assert invalid.status_code == 400, "倒置时间范围必须拒绝（ValidationError → 400）"

    # naive/aware 混用不得 500；+08:00 被换算为 UTC（18:00+08:00 == 10:00Z）。
    mixed = await api.client.get(
        f"{BASE_URL}/1/agent-runs",
        params={
            "created_after": "2026-12-01T10:00:00Z",
            "created_before": "2026-12-01T10:04:00",
        },
    )
    assert mixed.status_code == 200, mixed.text
    assert [run["id"] for run in mixed.json()["data"]["runs"]] == ["run-a3", "run-a2", "run-a1"]
    offset = await api.client.get(
        f"{BASE_URL}/1/agent-runs",
        params={"created_before": "2026-12-01T18:00:00+08:00"},
    )
    assert offset.status_code == 200, offset.text
    assert [run["id"] for run in offset.json()["data"]["runs"]] == ["run-a1"]


async def test_pagination_defaults_and_clamps(api):
    for index in range(25):
        await _add_task(
            api.factory,
            f"page-{index:02d}",
            created_at=BASE + timedelta(seconds=index),
        )
    first = (await api.client.get(f"{BASE_URL}/1/agent-runs")).json()["data"]
    assert first["page_size"] == 20 and len(first["runs"]) == 20
    assert first["total"] == 25 and first["has_more"] is True
    assert first["runs"][0]["id"] == "page-24"

    second = (await api.client.get(f"{BASE_URL}/1/agent-runs", params={"page": 2})).json()["data"]
    assert len(second["runs"]) == 5 and second["has_more"] is False

    clamped = (await api.client.get(f"{BASE_URL}/1/agent-runs", params={"page_size": 999})).json()[
        "data"
    ]
    assert clamped["page_size"] == 50 and len(clamped["runs"]) == 25

    beyond = (await api.client.get(f"{BASE_URL}/1/agent-runs", params={"page": 99})).json()["data"]
    assert beyond["runs"] == [] and beyond["total"] == 25

    assert (await api.client.get(f"{BASE_URL}/1/agent-runs", params={"page": 0})).status_code == 422
    assert (
        await api.client.get(f"{BASE_URL}/1/agent-runs", params={"page_size": 0})
    ).status_code == 422


async def test_rbac_cross_org_and_superuser_matrix(api):
    await _seed_runs(api.factory)

    api.state.user = _user(11, 1)  # 同组织普通成员（无 OrgAdmin）
    assert (await api.client.get(f"{BASE_URL}/1/agent-runs")).status_code == 403
    assert (await api.client.get(f"{BASE_URL}/1/agent-runs/run-a1/trace")).status_code == 403
    assert (await api.client.get(f"{BASE_URL}/1/agent-runs/export")).status_code == 403
    assert (await api.client.get(f"{BASE_URL}/1/agent-runs/run-a1/trace/export")).status_code == 403

    api.state.user = _user(20, 2)  # 跨组织非成员：不泄露组织存在性
    for path in (
        f"{BASE_URL}/1/agent-runs",
        f"{BASE_URL}/1/agent-runs/run-a1/trace",
        f"{BASE_URL}/1/agent-runs/export",
        f"{BASE_URL}/1/agent-runs/run-a1/trace/export",
    ):
        assert (await api.client.get(path)).status_code == 404, path

    api.state.user = _user(99, None, superuser=True)
    assert (await api.client.get(f"{BASE_URL}/1/agent-runs")).status_code == 200
    assert (await api.client.get(f"{BASE_URL}/2/agent-runs")).status_code == 200
    assert (await api.client.get(f"{BASE_URL}/1/agent-runs/run-b1/trace")).status_code == 404
    assert (await api.client.get(f"{BASE_URL}/2/agent-runs/run-b1/trace")).status_code == 200
    assert (await api.client.get(f"{BASE_URL}/999/agent-runs")).status_code == 404
    assert (await api.client.get(f"{BASE_URL}/1/agent-runs/nope/trace")).status_code == 404

    # 组织绑定 API Key 是不可漂移的上下文：owner 同时属于 org1/org2 且两边都是
    # 管理员时，绑定 org1 的 key 仍不得读取 org2（否则是跨租户泄漏）。
    api.state.user = SimpleNamespace(
        **_user(10, 1).__dict__,
        api_key_id="key-bound-1",
        token_organization_id=1,
    )
    assert (await api.client.get(f"{BASE_URL}/1/agent-runs")).status_code == 200
    assert (await api.client.get(f"{BASE_URL}/2/agent-runs")).status_code == 404
    assert (await api.client.get(f"{BASE_URL}/2/agent-runs/run-b1/trace")).status_code == 404


async def test_view_organization_permission_is_required(api):
    """即使 OrgAdmin，缺少 per-org VIEW_ORGANIZATION 也一律 403（双门独立）。"""
    await _seed_runs(api.factory)
    api.monkeypatch.setattr(permission_service, "get_user_permissions", _async_return(set()))
    api.state.user = _user(10, 1)
    for path in (
        f"{BASE_URL}/1/agent-runs",
        f"{BASE_URL}/1/agent-runs/run-a1/trace",
        f"{BASE_URL}/1/agent-runs/export",
        f"{BASE_URL}/1/agent-runs/run-a1/trace/export",
    ):
        assert (await api.client.get(path)).status_code == 403, path


async def test_trace_shape_usage_and_prompt_free_timeline(api, tmp_path):
    await _seed_runs(api.factory)
    _patch_replay(api)
    log_path = _write_llm_log(tmp_path)
    api.monkeypatch.setattr(
        "app.agent.llm_call_reader.resolve_log_path", lambda task_id=None: log_path
    )

    response = await api.client.get(f"{BASE_URL}/1/agent-runs/run-a1/trace")
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["run"]["id"] == "run-a1" and data["run"]["status"] == "completed"
    assert data["has_replay"] is True
    assert data["timeline"]["steps"][0]["tool_used"] == "search"
    assert "result_summary" not in data["timeline"]["steps"][0]
    assert "query" not in data["timeline"] and "findings" not in data["timeline"]

    assert data["usage"]["total_tokens"] == 150
    assert data["usage"]["cost_usd"] == pytest.approx(0.0015)
    assert data["usage"]["primary_model"] == "deepseek-chat"
    assert data["usage"]["by_model"] == [
        {
            "model": "deepseek-chat",
            "input_tokens": 100,
            "output_tokens": 50,
            "total_tokens": 150,
            "cost_usd": 0.0015,
            "requests": 1,
            "first_at": data["usage"]["by_model"][0]["first_at"],
            "last_at": data["usage"]["by_model"][0]["last_at"],
        }
    ]

    assert data["llm_calls_source"] == "llm_call_log"
    assert len(data["llm_calls"]) == 2
    first = data["llm_calls"][0]
    assert first["latency_ms"] == 12.5 and first["request_id"] == "req-1"
    assert first["total_tokens"] == 150 and first["cost_usd"] > 0
    assert data["llm_calls_truncated"] is False
    assert data["spans"][0]["span_id"] == "span-root"
    assert data["spans"][0]["children"][0]["span_id"] == "span-child"

    # 正文/提示词/密钥绝不出现在响应里（JSONL 额外键被白名单丢弃）。
    assert "TOP_SECRET_QUERY" not in response.text
    assert "TOP_SECRET_ANSWER" not in response.text
    assert "TOP_SECRET_PROMPT" not in response.text
    assert '"prompt"' not in response.text and '"completion"' not in response.text


async def test_trace_llm_log_absence_degrades_gracefully(api):
    await _seed_runs(api.factory)
    _patch_replay(api)
    response = await api.client.get(f"{BASE_URL}/1/agent-runs/run-a1/trace")
    assert response.status_code == 200
    data = response.json()["data"]
    assert data["timeline"]["steps"][0]["step_id"] == "s1", "回放可用时 timeline 仍应返回"
    assert data["llm_calls"] == []
    assert data["llm_calls_source"] == "none"
    assert data["spans"] is None
    assert data["usage"]["total_tokens"] == 150


async def test_trace_tail_window_malformed_fields_and_truncation(api, tmp_path):
    """全局 JSONL：尾部窗口 + 半写字段跳过；超限保留最近调用且如实标记 truncated。"""
    await _seed_runs(api.factory)
    _patch_replay(api)
    path = tmp_path / "llm_calls.jsonl"
    records = [
        {
            "ts": "2026-12-01T10:00:00+00:00",
            "task_id": "run-a1",
            "request_id": "old-1",
            "model": "deepseek-chat",
            "tokens_in": 10,
            "tokens_out": 5,
            "latency_ms": 1.0,
        },
        {
            "ts": "2026-12-01T10:00:01+00:00",
            "task_id": "run-a1",
            "request_id": "old-2",
            "model": "deepseek-chat",
            "tokens_in": 20,
            "tokens_out": 10,
            "latency_ms": 2.0,
        },
        # 半写/带外写入：tokens_in 非数值 → 必须跳过而不是 500。
        {
            "ts": "2026-12-01T10:00:02+00:00",
            "task_id": "run-a1",
            "request_id": "bad",
            "model": "deepseek-chat",
            "tokens_in": "n/a",
            "tokens_out": 1,
        },
        {
            "ts": "2026-12-01T10:00:03+00:00",
            "task_id": "run-a1",
            "request_id": "new-3",
            "model": "deepseek-chat",
            "tokens_in": 30,
            "tokens_out": 15,
            "latency_ms": 3.0,
        },
    ]
    path.write_text("\n".join(json.dumps(item) for item in records) + "\n", encoding="utf-8")
    api.monkeypatch.setattr("app.agent.llm_call_reader.resolve_log_path", lambda task_id=None: path)
    from app.api.v1.endpoints import organizations

    api.monkeypatch.setattr(organizations, "AGENT_RUN_TRACE_MAX_CALLS", 2)

    response = await api.client.get(f"{BASE_URL}/1/agent-runs/run-a1/trace")
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["llm_calls_truncated"] is True
    assert [call["request_id"] for call in data["llm_calls"]] == ["old-2", "new-3"]
    assert all(call["latency_ms"] is not None for call in data["llm_calls"])


async def test_trace_historical_nulls_are_not_fabricated_as_zero(api):
    await _seed_runs(api.factory)
    await _add_task(
        api.factory,
        "run-hist",
        created_at=BASE + timedelta(minutes=5),
        total_tokens=None,
        cost_usd=None,
        model=None,
    )
    _patch_replay(api)

    historical = await api.client.get(f"{BASE_URL}/1/agent-runs/run-hist/trace")
    assert historical.status_code == 200
    usage = historical.json()["data"]["usage"]
    assert usage["total_tokens"] is None and usage["cost_usd"] is None
    assert usage["primary_model"] is None

    # 无 token_usage 记录但 run 行有聚合时，trace 如实回退到行值。
    stored = await api.client.get(f"{BASE_URL}/1/agent-runs/run-a3/trace")
    stored_usage = stored.json()["data"]["usage"]
    assert stored_usage["total_tokens"] == 10
    assert stored_usage["cost_usd"] == pytest.approx(0.0001)
    assert stored_usage["primary_model"] == "deepseek-chat"


async def test_csv_formula_prefixes_are_neutralized():
    from app.api.v1.endpoints.organizations import _csv_safe

    for prefix in ("=", "+", "-", "@", "\t", "\r"):
        assert _csv_safe(f"{prefix}cmd").startswith("'"), prefix
    assert _csv_safe(None) == ""
    assert _csv_safe("normal-value") == "normal-value"


async def test_trace_failed_run_error_summary_and_no_replay(api):
    await _seed_runs(api.factory)
    from app.api.v1.endpoints import organizations

    class _NoReplay:
        async def load(self, requested, *, exact=False):
            return None

        def format_timeline(self, payload):  # pragma: no cover
            raise AssertionError("no payload")

    api.monkeypatch.setattr(organizations, "_replay_engine", _NoReplay())
    api.monkeypatch.setattr("app.agent.llm_call_reader.resolve_log_path", lambda task_id=None: None)
    response = await api.client.get(f"{BASE_URL}/1/agent-runs/run-a2/trace")
    assert response.status_code == 200
    data = response.json()["data"]
    assert data["has_replay"] is False and data["timeline"] is None
    assert data["error_summary"]["error_type"] == "llm_failure"
    assert data["error_summary"]["message"] == "provider timeout after 30s"
    assert "TOP_SECRET" not in response.text
    assert data["usage"]["total_tokens"] == 30
    assert data["usage"]["by_model"][0]["model"] == "other-model"


async def test_list_export_is_bounded_safe_and_audited(api):
    await _seed_runs(api.factory)
    response = await api.client.get(f"{BASE_URL}/1/agent-runs/export")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/csv")
    assert response.headers["content-disposition"].startswith('attachment; filename="agent-runs-1-')
    rows = list(csv.reader(io.StringIO(response.text)))
    assert rows[0] == [
        "task_id",
        "status",
        "total_tokens",
        "cost_usd",
        "primary_model",
        "completed_steps",
        "total_steps",
        "created_at",
        "finished_at",
        "last_error_type",
    ]
    assert len(rows) == 1 + 3, "只导出本组织 run"
    assert "TOP_SECRET" not in response.text
    assert api.audit[-1]["action"] == "agent_trace_export"
    assert api.audit[-1]["target_type"] == "agent_run_list"
    assert "TOP_SECRET" not in str(api.audit[-1].get("detail") or "")

    from app.api.v1.endpoints import organizations

    api.monkeypatch.setattr(organizations, "AGENT_RUN_EXPORT_MAX_ROWS", 2)
    bounded = await api.client.get(f"{BASE_URL}/1/agent-runs/export", params={"limit": 999999})
    assert len(list(csv.reader(io.StringIO(bounded.text)))) == 1 + 2
    assert "TOP_SECRET" not in bounded.text


async def test_trace_export_rows_formula_safety_and_audit(api, tmp_path):
    await _seed_runs(api.factory)
    log_path = _write_llm_log(tmp_path)
    api.monkeypatch.setattr(
        "app.agent.llm_call_reader.resolve_log_path", lambda task_id=None: log_path
    )
    response = await api.client.get(f"{BASE_URL}/1/agent-runs/run-a1/trace/export")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/csv")
    assert response.headers["content-disposition"].startswith(
        'attachment; filename="agent-trace-run-a1'
    )
    rows = list(csv.reader(io.StringIO(response.text)))
    assert rows[0] == [
        "time",
        "model",
        "input_tokens",
        "output_tokens",
        "total_tokens",
        "cost_usd",
        "latency_ms",
        "request_id",
        "tool_calls",
        "error",
    ]
    assert len(rows) == 1 + 2, "只导出该 run 的调用行（他 run 日志被过滤）"
    error_cell = rows[2][9]
    assert error_cell.startswith("'="), "CSV 公式注入必须被中和"
    assert "TOP_SECRET" not in response.text

    actions = [call["action"] for call in api.audit]
    assert "agent_trace_export" in actions
    assert api.audit[-1]["target_type"] == "agent_task"
    assert api.audit[-1]["target_id"] == "run-a1"

    # llm_call_log 缺失：退回按模型聚合行；latency/request_id 留空。
    api.monkeypatch.setattr("app.agent.llm_call_reader.resolve_log_path", lambda task_id=None: None)
    fallback = await api.client.get(f"{BASE_URL}/1/agent-runs/run-a2/trace/export")
    assert fallback.status_code == 200
    fallback_rows = list(csv.reader(io.StringIO(fallback.text)))
    assert len(fallback_rows) == 1 + 1
    assert fallback_rows[1][1] == "other-model"
    assert fallback_rows[1][6] == ""


async def test_trace_export_is_bounded_by_constant(api, tmp_path):
    """trace CSV 的 10k 硬顶由 AGENT_RUN_EXPORT_MAX_ROWS 收敛；删 min() 即 RED。"""
    await _seed_runs(api.factory)
    path = tmp_path / "llm_calls.jsonl"
    records = [
        {
            "ts": f"2026-12-01T10:00:0{i}+00:00",
            "task_id": "run-a1",
            "request_id": f"cap-{i}",
            "model": "deepseek-chat",
            "tokens_in": 1,
            "tokens_out": 1,
        }
        for i in range(5)
    ]
    path.write_text("\n".join(json.dumps(item) for item in records) + "\n", encoding="utf-8")
    api.monkeypatch.setattr("app.agent.llm_call_reader.resolve_log_path", lambda task_id=None: path)
    from app.api.v1.endpoints import organizations

    api.monkeypatch.setattr(organizations, "AGENT_RUN_EXPORT_MAX_ROWS", 2)

    response = await api.client.get(
        f"{BASE_URL}/1/agent-runs/run-a1/trace/export", params={"limit": 999_999}
    )
    assert response.status_code == 200, response.text
    rows = list(csv.reader(io.StringIO(response.text)))
    assert len(rows) == 1 + 2, "常量收敛必须覆盖请求里的超大 limit"
    assert [rows[1][7], rows[2][7]] == ["cap-3", "cap-4"], "保留最近两条调用"
    detail = json.loads(api.audit[-1]["detail"])
    assert detail["rows"] == 2 and detail["bounded_limit"] == 2


async def test_export_requires_admin_and_is_org_scoped(api):
    await _seed_runs(api.factory)
    api.state.user = _user(20, 2)
    assert (await api.client.get(f"{BASE_URL}/1/agent-runs/export")).status_code == 404
    assert (await api.client.get(f"{BASE_URL}/1/agent-runs/run-a1/trace/export")).status_code == 404
    assert api.audit == [], "越权导出不得写导出审计（先 404 后审计）"

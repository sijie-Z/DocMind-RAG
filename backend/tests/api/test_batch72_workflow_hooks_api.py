"""批次七十二：工作流 Webhook 入站（HMAC/时间窗/重放/轮换/跨组织/限流）。"""

from __future__ import annotations

import hashlib
import hmac
import json
import time
from datetime import UTC, datetime

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.core.config import settings
from app.models import Base
from app.models.organization import Organization
from app.models.organization_settings import OrganizationSettings
from app.models.rbac import Role, user_organization_role_association
from app.models.token_usage import TokenUsageRecord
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


def _sign(secret: str, timestamp: str, body: bytes) -> str:
    mac = hmac.new(secret.encode("utf-8"), f"{timestamp}.".encode() + body, hashlib.sha256)
    return "sha256=" + mac.hexdigest()


def _sign_plain(secret: str, timestamp: str, body: bytes) -> str:
    """等价签名方案：timestamp + body（无 "."），用于重放绕过回归。"""
    mac = hmac.new(secret.encode("utf-8"), timestamp.encode() + body, hashlib.sha256)
    return "sha256=" + mac.hexdigest()


def _headers(secret: str, body: bytes, *, timestamp: int | None = None) -> dict[str, str]:
    ts = str(int(time.time()) if timestamp is None else timestamp)
    return {
        "X-DocMind-Signature": _sign(secret, ts, body),
        "X-DocMind-Timestamp": ts,
        "Content-Type": "application/json",
    }


def _user(uid: int, org: int | None) -> User:
    return User(
        id=uid,
        username=f"user{uid}",
        email=f"user{uid}@example.com",
        hashed_password="x",
        role="user",
        organization_id=org,
        is_active=True,
        is_superuser=False,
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
                _user(3, 2),
                _user(5, 3),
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
    return engine, factory


async def _call(factory, user, method: str, url: str, **kwargs):
    from app.core.database import get_db
    from app.core.security import get_current_user
    from app.main import app

    async def _override_db():
        async with factory() as session:
            yield session

    app.dependency_overrides[get_db] = _override_db
    if user is not None:
        app.dependency_overrides[get_current_user] = lambda: user
    else:
        app.dependency_overrides.pop(get_current_user, None)
    try:
        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
            return await ac.request(method, url, **kwargs)
    finally:
        app.dependency_overrides.clear()


@pytest.fixture(autouse=True)
def _audit_calls(monkeypatch):
    """审计写入默认会尝试真实 MySQL；测试里捕获参数并断言不含 secret/正文。"""
    from app.services.audit_service import audit_service

    calls: list[tuple[tuple, dict]] = []

    async def fake(*args, **kwargs):
        calls.append((args, kwargs))

    monkeypatch.setattr(audit_service, "log_activity", fake)
    return calls


async def _create_webhook_trigger(factory, *, workflow_id: int = 1, mapping=None):
    payload = {"type": "webhook"}
    if mapping is not None:
        payload["input_mapping"] = mapping
    r = await _call(
        factory, _user(1, 1), "POST", f"/api/v1/workflows/{workflow_id}/triggers", json=payload
    )
    assert r.status_code == 200, r.text
    return r.json()["data"]


async def _hook(factory, token: str, secret: str, body: dict, *, timestamp=None):
    raw = json.dumps(body, separators=(",", ":")).encode()
    return await _call(
        factory,
        None,
        "POST",
        f"/api/v1/workflow-hooks/{token}",
        content=raw,
        headers=_headers(secret, raw, timestamp=timestamp),
    )


@pytest.mark.asyncio
async def test_valid_signature_maps_input_and_executes():
    from app.services import identity_rate_limit

    identity_rate_limit.reset_caches()
    engine, factory = await _setup()
    try:
        data = await _create_webhook_trigger(factory, mapping={"text": "payload.message"})
        token = data["webhook"]["token"]
        secret = data["webhook"]["secret"]
        r = await _hook(factory, token, secret, {"payload": {"message": "hello"}})
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["data"]["status"] == "success"
        assert secret not in r.text

        async with factory() as s:
            trigger = await s.get(WorkflowTrigger, data["id"])
            assert trigger.last_status == "success"
            assert trigger.last_run_at is not None
            run = (
                await s.execute(
                    select(WorkflowTriggerRun).where(WorkflowTriggerRun.trigger_id == data["id"])
                )
            ).scalar_one()
            assert run.status == "success" and run.execution_id is not None
            execution = await s.get(WorkflowExecution, run.execution_id)
            # H-04：执行记录携带内部触发器归属标记（保留键），映射结果本身不变。
            public_input = {
                key: value
                for key, value in execution.input_data.items()
                if not key.startswith("_workflow_trigger")
            }
            assert public_input == {"text": "hello"}, "输入映射未生效"
            assert execution.status == "completed"
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_bad_missing_expired_signature_all_401_uniform(monkeypatch):
    from app.services import identity_rate_limit
    from app.services import workflow_trigger_service as trigger_svc

    identity_rate_limit.reset_caches()
    # 冻结服务端时钟：±301s 边界不再受真实秒数推进影响（flaky 回归）。
    frozen = datetime(2026, 3, 2, 10, 0, 0, tzinfo=UTC)
    monkeypatch.setattr(trigger_svc, "_utcnow", lambda: frozen)
    frozen_ts = int(frozen.timestamp())
    engine, factory = await _setup()
    try:
        data = await _create_webhook_trigger(factory)
        token = data["webhook"]["token"]
        secret = data["webhook"]["secret"]
        raw = json.dumps({"payload": {"message": "hi"}}, separators=(",", ":")).encode()

        cases = [
            {},  # 缺签名头
            {**_headers("whs_wrong", raw, timestamp=frozen_ts)},  # 错误 secret
            {**_headers(secret, raw, timestamp=frozen_ts - 301)},  # 过期
            {**_headers(secret, raw, timestamp=frozen_ts + 301)},  # 未来
            {
                "X-DocMind-Signature": "sha256=deadbeef",
                "X-DocMind-Timestamp": str(frozen_ts),
            },
        ]
        for headers in cases:
            r = await _call(
                factory,
                None,
                "POST",
                f"/api/v1/workflow-hooks/{token}",
                content=raw,
                headers={**headers, "Content-Type": "application/json"},
            )
            assert r.status_code == 401, (headers, r.status_code, r.text)
            assert r.json()["error_code"] == "AUTHENTICATION_ERROR"
            assert r.json()["message"] == "签名无效"
        async with factory() as s:
            assert (await s.execute(select(WorkflowTriggerRun))).scalars().all() == []
            assert (await s.execute(select(WorkflowExecution))).scalars().all() == []
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_replay_rejected_and_only_one_run():
    from app.services import identity_rate_limit

    identity_rate_limit.reset_caches()
    engine, factory = await _setup()
    try:
        data = await _create_webhook_trigger(factory)
        token, secret = data["webhook"]["token"], data["webhook"]["secret"]
        body = {"payload": {"message": "once"}}
        ts = int(time.time())
        first = await _hook(factory, token, secret, body, timestamp=ts)
        assert first.status_code == 200, first.text
        second = await _hook(factory, token, secret, body, timestamp=ts)
        assert second.status_code == 401, "同一签名请求重放必须拒绝"
        assert second.json()["message"] == "签名无效"
        async with factory() as s:
            runs = (await s.execute(select(WorkflowTriggerRun))).scalars().all()
            assert len(runs) == 1
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_replay_rejected_even_with_alternate_signature_scheme():
    """同一 timestamp+body 换等价签名方案/编码重放也必须 401（规范重放键）。"""
    from app.services import identity_rate_limit

    identity_rate_limit.reset_caches()
    engine, factory = await _setup()
    try:
        data = await _create_webhook_trigger(factory)
        token, secret = data["webhook"]["token"], data["webhook"]["secret"]
        body = {"payload": {"message": "scheme-replay"}}
        ts = int(time.time())
        raw = json.dumps(body, separators=(",", ":")).encode()

        first = await _call(
            factory,
            None,
            "POST",
            f"/api/v1/workflow-hooks/{token}",
            content=raw,
            headers=_headers(secret, raw, timestamp=ts),
        )
        assert first.status_code == 200, first.text

        # 方案 B：timestampbody（无 "."），同一时间戳与 body。
        plain_headers = {
            "X-DocMind-Signature": _sign_plain(secret, str(ts), raw),
            "X-DocMind-Timestamp": str(ts),
            "Content-Type": "application/json",
        }
        second = await _call(
            factory,
            None,
            "POST",
            f"/api/v1/workflow-hooks/{token}",
            content=raw,
            headers=plain_headers,
        )
        assert second.status_code == 401, second.text
        assert second.json()["message"] == "签名无效"

        # 方案 C：裸 hex（无 sha256= 前缀）同样命中规范重放键。
        bare_headers = {
            "X-DocMind-Signature": _sign_plain(secret, str(ts), raw).removeprefix("sha256="),
            "X-DocMind-Timestamp": str(ts),
            "Content-Type": "application/json",
        }
        third = await _call(
            factory,
            None,
            "POST",
            f"/api/v1/workflow-hooks/{token}",
            content=raw,
            headers=bare_headers,
        )
        assert third.status_code == 401, third.text

        async with factory() as s:
            runs = (await s.execute(select(WorkflowTriggerRun))).scalars().all()
            assert len(runs) == 1, "重放变体不得新增运行记录"
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_unknown_disabled_workflow_disabled_cross_org_all_404():
    from app.services import identity_rate_limit

    identity_rate_limit.reset_caches()
    engine, factory = await _setup()
    try:
        data = await _create_webhook_trigger(factory)
        token, secret = data["webhook"]["token"], data["webhook"]["secret"]

        # 未知 token。
        r = await _hook(factory, "wht_unknown", secret, {"a": 1})
        assert r.status_code == 404
        assert r.json()["message"] == "Webhook 不存在"

        # 触发器停用。
        await _call(
            factory,
            _user(1, 1),
            "PATCH",
            f"/api/v1/workflows/1/triggers/{data['id']}",
            json={"enabled": False},
        )
        r = await _hook(factory, token, secret, {"a": 1})
        assert r.status_code == 404

        # 重新启用后正常；再停用工作流 → 404。
        await _call(
            factory,
            _user(1, 1),
            "PATCH",
            f"/api/v1/workflows/1/triggers/{data['id']}",
            json={"enabled": True},
        )
        assert (await _hook(factory, token, secret, {"a": 2})).status_code == 200
        await _call(factory, _user(1, 1), "DELETE", "/api/v1/workflows/1")
        r = await _hook(factory, token, secret, {"a": 3})
        assert r.status_code == 404
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_cross_org_tamper_404_and_rotate_old_token_invalid():
    from app.services import identity_rate_limit

    identity_rate_limit.reset_caches()
    engine, factory = await _setup()
    try:
        data = await _create_webhook_trigger(factory)
        token, secret = data["webhook"]["token"], data["webhook"]["secret"]

        # 轮换：旧 token 立即 404，新 token+secret 可用。
        r = await _call(
            factory,
            _user(1, 1),
            "POST",
            f"/api/v1/workflows/1/triggers/{data['id']}/rotate",
        )
        assert r.status_code == 200
        new_token = r.json()["data"]["webhook"]["token"]
        new_secret = r.json()["data"]["webhook"]["secret"]
        assert (await _hook(factory, token, secret, {"a": 1})).status_code == 404
        assert (await _hook(factory, new_token, new_secret, {"a": 1})).status_code == 200

        # 跨组织数据漂移（触发器组织被改写）→ 404，不执行。
        async with factory() as s:
            trigger = await s.get(WorkflowTrigger, data["id"])
            trigger.organization_id = 2
            await s.commit()
        r = await _hook(factory, new_token, new_secret, {"a": 2})
        assert r.status_code == 404
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_body_limit_413_and_rate_limit_429(monkeypatch):
    from app.services import identity_rate_limit

    identity_rate_limit.reset_caches()
    monkeypatch.setattr(settings, "WORKFLOW_HOOK_MAX_BODY_BYTES", 1024)
    engine, factory = await _setup()
    try:
        data = await _create_webhook_trigger(factory)
        token, secret = data["webhook"]["token"], data["webhook"]["secret"]
        big = {"payload": "x" * 4096}
        r = await _hook(factory, token, secret, big)
        assert r.status_code == 413, r.text
    finally:
        await engine.dispose()

    # 限流：同一 token 每分钟 2 次，第 3 次 429 + Retry-After。
    identity_rate_limit.reset_caches()
    monkeypatch.setattr(settings, "WORKFLOW_HOOK_RATE_LIMIT_PER_MINUTE", 2)
    engine2, factory2 = await _setup()
    try:
        data = await _create_webhook_trigger(factory2)
        token, secret = data["webhook"]["token"], data["webhook"]["secret"]
        assert (await _hook(factory2, token, secret, {"n": 1})).status_code == 200
        assert (await _hook(factory2, token, secret, {"n": 2})).status_code == 200
        blocked = await _hook(factory2, token, secret, {"n": 3})
        assert blocked.status_code == 429, blocked.text
        assert blocked.json()["error_code"] == "RATE_LIMIT_EXCEEDED"
        assert int(blocked.headers["Retry-After"]) >= 1
    finally:
        await engine2.dispose()


@pytest.mark.asyncio
async def test_quota_exhausted_429_run_quota_exceeded_no_execution():
    from app.services import identity_rate_limit

    identity_rate_limit.reset_caches()
    engine, factory = await _setup(quota_exhausted=True)
    try:
        r = await _call(
            factory,
            _user(5, 3),
            "POST",
            "/api/v1/workflows/3/triggers",
            json={"type": "webhook"},
        )
        assert r.status_code == 200, r.text
        data = r.json()["data"]
        token, secret = data["webhook"]["token"], data["webhook"]["secret"]

        r = await _hook(factory, token, secret, {"payload": {"message": "quota"}})
        assert r.status_code == 429, r.text
        assert r.json()["error_code"] == "ORG_TOKEN_QUOTA_EXCEEDED"
        async with factory() as s:
            assert (await s.execute(select(WorkflowExecution))).scalars().all() == []
            run = (
                await s.execute(
                    select(WorkflowTriggerRun).where(WorkflowTriggerRun.trigger_id == data["id"])
                )
            ).scalar_one()
            assert run.status == "quota_exceeded"
            assert run.finished_at is not None
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_webhook_concurrency_limit_429(monkeypatch):
    from app.services import identity_rate_limit

    identity_rate_limit.reset_caches()
    monkeypatch.setattr(settings, "WORKFLOW_TRIGGER_MAX_CONCURRENT_PER_WORKFLOW", 1)
    engine, factory = await _setup()
    try:
        data = await _create_webhook_trigger(factory)
        token, secret = data["webhook"]["token"], data["webhook"]["secret"]
        async with factory() as s:
            s.add(
                WorkflowTriggerRun(
                    trigger_id=data["id"],
                    status="running",
                    attempts=1,
                    is_test=False,
                    created_at=datetime.now(UTC).replace(tzinfo=None),
                )
            )
            await s.commit()
        r = await _hook(factory, token, secret, {"payload": {"message": "busy"}})
        assert r.status_code == 429, r.text
        assert r.json()["error_code"] == "RATE_LIMIT_EXCEEDED"
        assert int(r.headers["Retry-After"]) >= 1
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_audit_and_run_never_store_secret_or_body(_audit_calls):
    from app.services import identity_rate_limit

    identity_rate_limit.reset_caches()
    engine, factory = await _setup()
    try:
        data = await _create_webhook_trigger(factory)
        token, secret = data["webhook"]["token"], data["webhook"]["secret"]
        sensitive_body = {"payload": {"message": "TOP-SECRET-BODY-VALUE"}}
        r = await _hook(factory, token, secret, sensitive_body)
        assert r.status_code == 200, r.text

        # 审计调用参数不得出现 secret 或正文内容。
        dumped = json.dumps(
            [{"args": list(args), "kwargs": kwargs} for args, kwargs in _audit_calls],
            default=str,
        )
        assert secret not in dumped
        assert "TOP-SECRET-BODY-VALUE" not in dumped

        # 运行记录不存正文；secret 不在任何列。
        async with factory() as s:
            runs = (await s.execute(select(WorkflowTriggerRun))).scalars().all()
            for run in runs:
                row_dump = json.dumps(
                    {
                        "status": run.status,
                        "error": run.error,
                        "replay_key": run.replay_key,
                        "execution_id": run.execution_id,
                    }
                )
                assert secret not in row_dump
                assert "TOP-SECRET-BODY-VALUE" not in row_dump
    finally:
        await engine.dispose()

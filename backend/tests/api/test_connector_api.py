"""URL/网站连接器 API 测试（批次二十）：门控/组织/KB/RBAC/上限/审计/run-now。"""

from __future__ import annotations

from types import SimpleNamespace

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

import app.models  # noqa: F401  # 注册全部表供 create_all
import app.services.connector_service as cs_mod
from app.core.config import settings
from app.core.database import Base, get_db
from app.core.security import get_current_user
from app.models.knowledge_base import KnowledgeBase
from app.models.knowledge_source import KnowledgeSource, KnowledgeSourceItem
from app.models.organization import Organization
from app.models.rbac import (
    Permission,
    PermissionType,
    Role,
    user_organization_role_association,
)
from app.models.user import User
from app.services.audit_service import audit_service
from app.services.connector_service import connector_service

ORG1 = 1
ORG2 = 2
ADMIN = 1
MEMBER = 3
OPERATOR = 4
USER2 = 2
KB1 = "kb-1"
KB2 = "kb-2"


@pytest_asyncio.fixture
async def api(monkeypatch):
    # 进程内锁状态是模块级单例：逐用例清空，避免顺序依赖。
    cs_mod._active_sources.clear()
    cs_mod._claimed_lock_tokens.clear()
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
                User(
                    id=ADMIN,
                    username="admin",
                    email="admin@example.com",
                    hashed_password="x",
                    organization_id=ORG1,
                    role="user",
                    is_superuser=True,
                    is_active=True,
                ),
                User(
                    id=USER2,
                    username="u2",
                    email="u2@example.com",
                    hashed_password="x",
                    organization_id=ORG2,
                    role="user",
                    is_active=True,
                ),
                User(
                    id=MEMBER,
                    username="member",
                    email="member@example.com",
                    hashed_password="x",
                    organization_id=ORG1,
                    role="user",
                    is_superuser=False,
                    is_active=True,
                ),
                User(
                    id=OPERATOR,
                    username="operator",
                    email="operator@example.com",
                    hashed_password="x",
                    organization_id=ORG1,
                    role="user",
                    is_superuser=False,
                    is_active=True,
                ),
                Organization(id=ORG1, name="Org1", owner_id=ADMIN),
                Organization(id=ORG2, name="Org2", owner_id=USER2),
                KnowledgeBase(id=KB1, organization_id=ORG1, name="KB1", created_by=ADMIN),
                KnowledgeBase(id=KB2, organization_id=ORG2, name="KB2", created_by=USER2),
            ]
        )
        # m18：非管理员但拥有基础知识库管理权限的操作员（org 角色非 OrgAdmin）。
        operator_perm = Permission(name=PermissionType.MANAGE_KNOWLEDGE_BASE.value)
        operator_role = Role(
            name="ConnectorOperator",
            description="test-only operator role",
            is_system_role=False,
            permissions=[operator_perm],
        )
        db.add_all([operator_perm, operator_role])
        await db.flush()
        await db.execute(
            user_organization_role_association.insert().values(
                user_id=OPERATOR, organization_id=ORG1, role_id=operator_role.id
            )
        )
        await db.commit()

    admin = SimpleNamespace(
        id=ADMIN,
        username="admin",
        organization_id=ORG1,
        is_superuser=True,
        is_active=True,
        role="user",
    )
    member = SimpleNamespace(
        id=MEMBER,
        username="member",
        organization_id=ORG1,
        is_superuser=False,
        is_active=True,
        role="user",
    )
    operator = SimpleNamespace(
        id=OPERATOR,
        username="operator",
        organization_id=ORG1,
        is_superuser=False,
        is_active=True,
        role="user",
    )
    restricted_admin = SimpleNamespace(
        id=ADMIN,
        username="admin",
        organization_id=ORG1,
        is_superuser=True,
        is_active=True,
        role="user",
        api_key_scopes=["chat:read"],
    )
    actor = {"user": admin}

    async def _override_db():
        async with factory() as session:
            yield session

    from app.main import app

    app.dependency_overrides[get_db] = _override_db
    app.dependency_overrides[get_current_user] = lambda: actor["user"]

    audit_calls: list[dict] = []

    async def fake_audit(**kwargs):
        audit_calls.append(kwargs)

    monkeypatch.setattr(audit_service, "log_activity", fake_audit)
    monkeypatch.setattr(settings, "CONNECTOR_ENABLED", True)
    monkeypatch.setattr(settings, "CONNECTOR_MAX_URLS_PER_SOURCE", 20)

    background: list[str] = []
    monkeypatch.setattr(
        connector_service,
        "start_background_sync",
        lambda source_id, status_already_running=False: background.append(source_id),
    )

    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        yield SimpleNamespace(
            client=client,
            factory=factory,
            actor=actor,
            admin=admin,
            member=member,
            operator=operator,
            restricted_admin=restricted_admin,
            audits=audit_calls,
            background=background,
            app=app,
        )
    app.dependency_overrides.clear()
    cs_mod._active_sources.clear()
    cs_mod._claimed_lock_tokens.clear()
    await engine.dispose()


def _payload(**overrides) -> dict:
    data = {
        "name": "Docs",
        "knowledge_base_id": KB1,
        "urls": ["https://example.com/docs"],
        "interval_minutes": 60,
        "enabled": True,
    }
    data.update(overrides)
    return data


async def _create(api, **overrides):
    return await api.client.post("/api/v1/knowledge-sources/", json=_payload(**overrides))


# ── 功能门控 ───────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_disabled_feature_returns_404(api, monkeypatch):
    monkeypatch.setattr(settings, "CONNECTOR_ENABLED", False)
    response = await api.client.get("/api/v1/knowledge-sources/")
    assert response.status_code == 404


# ── RBAC / 组织 / KB ───────────────────────────────────────────────


@pytest.mark.asyncio
async def test_member_without_permission_forbidden(api):
    api.actor["user"] = api.member
    response = await api.client.get("/api/v1/knowledge-sources/")
    assert response.status_code == 403, response.text


@pytest.mark.asyncio
async def test_m18_create_and_update_require_org_admin(api):
    """非管理员即使有 MANAGE_KNOWLEDGE_BASE 基础权限也必须 403。"""
    from app.core.security import is_org_admin
    from app.services.permission_service import permission_service

    async with api.factory() as db:
        permissions = await permission_service.get_user_permissions(
            db, OPERATOR, organization_id=ORG1
        )
        assert PermissionType.MANAGE_KNOWLEDGE_BASE.value in permissions
        assert await is_org_admin(db, api.operator, ORG1) is False

    api.actor["user"] = api.operator
    assert (await _create(api)).status_code == 403

    api.actor["user"] = api.admin
    created = await _create(api)
    assert created.status_code == 201, created.text
    source_id = created.json()["id"]

    api.actor["user"] = api.operator
    updated = await api.client.put(
        f"/api/v1/knowledge-sources/{source_id}", json={"name": "Hijack"}
    )
    assert updated.status_code == 403, updated.text


@pytest.mark.asyncio
async def test_m19_list_and_get_require_read_scope(api):
    """受限 dm_ key 缺 knowledge:read scope 时列表/详情一律 403。"""
    created = await _create(api)
    assert created.status_code == 201
    source_id = created.json()["id"]

    api.actor["user"] = api.restricted_admin
    assert (await api.client.get("/api/v1/knowledge-sources/")).status_code == 403
    assert (await api.client.get(f"/api/v1/knowledge-sources/{source_id}")).status_code == 403


@pytest.mark.asyncio
async def test_cross_org_source_is_404(api):
    async with api.factory() as db:
        foreign = await connector_service.create_source(
            db,
            ORG2,
            name="Foreign",
            knowledge_base_id=KB2,
            urls=["https://example.com/"],
            interval_minutes=60,
            enabled=True,
            created_by=USER2,
        )
    assert (await api.client.get(f"/api/v1/knowledge-sources/{foreign.id}")).status_code == 404
    assert (
        await api.client.put(f"/api/v1/knowledge-sources/{foreign.id}", json={"name": "x"})
    ).status_code == 404
    assert (await api.client.delete(f"/api/v1/knowledge-sources/{foreign.id}")).status_code == 404
    assert (
        await api.client.post(f"/api/v1/knowledge-sources/{foreign.id}/run-now")
    ).status_code == 404


@pytest.mark.asyncio
async def test_create_with_cross_org_kb_is_404(api):
    response = await _create(api, knowledge_base_id=KB2)
    assert response.status_code == 404, response.text


# ── 创建/更新/删除/审计 ───────────────────────────────────────────


@pytest.mark.asyncio
async def test_create_list_update_delete_with_audit(api):
    response = await _create(api)
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["urls"] == ["https://example.com/docs"]
    assert body["item_count"] == 1
    source_id = body["id"]

    listing = await api.client.get("/api/v1/knowledge-sources/")
    assert listing.status_code == 200
    assert listing.json()["total"] == 1

    updated = await api.client.put(
        f"/api/v1/knowledge-sources/{source_id}",
        json={"name": "Renamed", "enabled": False},
    )
    assert updated.status_code == 200
    assert updated.json()["name"] == "Renamed"
    assert updated.json()["enabled"] is False

    deleted = await api.client.delete(f"/api/v1/knowledge-sources/{source_id}")
    assert deleted.status_code == 200
    assert (await api.client.get("/api/v1/knowledge-sources/")).json()["total"] == 0

    actions = [call["action"] for call in api.audits]
    assert {"create_knowledge_source", "update_knowledge_source", "delete_knowledge_source"} <= set(
        actions
    )
    # 审计不得回显 URL（db 是 AsyncSession，序列化时排除）
    import json

    serializable = [{k: v for k, v in call.items() if k != "db"} for call in api.audits]
    assert "example.com" not in json.dumps(serializable, ensure_ascii=False, default=str)


# ── 上限 / 间隔 / URL 安全 ────────────────────────────────────────


@pytest.mark.asyncio
async def test_url_count_limit(api, monkeypatch):
    monkeypatch.setattr(settings, "CONNECTOR_MAX_URLS_PER_SOURCE", 1)
    response = await _create(api, urls=["https://a.example.com/", "https://b.example.com/"])
    assert response.status_code == 400
    assert "上限" in response.text


@pytest.mark.asyncio
async def test_interval_below_minimum_rejected(api):
    response = await _create(api, interval_minutes=14)
    assert response.status_code == 422


@pytest.mark.asyncio
async def test_private_url_rejected_at_create(api):
    response = await _create(api, urls=["http://169.254.169.254/latest/meta-data/"])
    assert response.status_code == 400
    assert "blocked_host" in response.text or "拒绝出站" in response.text


# ── run-now / 暂停 ────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_run_now_accepted_and_audited(api):
    created = (await _create(api)).json()
    response = await api.client.post(f"/api/v1/knowledge-sources/{created['id']}/run-now")
    assert response.status_code == 202, response.text
    assert response.json()["accepted"] is True
    assert api.background == [created["id"]]
    assert any(call["action"] == "run_knowledge_source" for call in api.audits)


@pytest.mark.asyncio
async def test_run_now_on_paused_source_conflicts(api):
    created = (await _create(api, enabled=False)).json()
    response = await api.client.post(f"/api/v1/knowledge-sources/{created['id']}/run-now")
    assert response.status_code == 400 or response.status_code == 409


@pytest.mark.asyncio
async def test_m30_run_now_blocked_when_creator_disabled(api):
    created = await _create(api)
    assert created.status_code == 201
    source_id = created.json()["id"]

    async with api.factory() as db:
        creator = await db.get(User, ADMIN)
        creator.is_active = False
        await db.commit()

    response = await api.client.post(f"/api/v1/knowledge-sources/{source_id}/run-now")
    assert response.status_code == 409, response.text
    assert api.background == [], "创建者停用后不得启动后台同步"
    async with api.factory() as db:
        source = await db.get(KnowledgeSource, source_id)
        assert source.enabled is False
        assert source.last_status == "failed"
        assert "创建者已停用" in (source.last_error or "")


# ── 批次二十二：运营上限 / 原子锁 / retry_count ─────────────────────


@pytest.mark.asyncio
async def test_org_source_quota_returns_422(api, monkeypatch):
    monkeypatch.setattr(settings, "CONNECTOR_MAX_SOURCES_PER_ORG", 1)
    assert (await _create(api)).status_code == 201
    response = await _create(api)
    assert response.status_code == 422, response.text
    assert "上限" in response.text


@pytest.mark.asyncio
async def test_url_over_configured_length_returns_422(api, monkeypatch):
    monkeypatch.setattr(settings, "CONNECTOR_MAX_URL_LENGTH", 64)
    response = await _create(api, urls=["https://example.com/" + "a" * 60])
    assert response.status_code == 422, response.text


@pytest.mark.asyncio
async def test_default_url_length_1000_accepted_and_2049_rejected(api):
    long_ok = "https://example.com/" + "a" * 980
    assert len(long_ok) == 1000
    created = await _create(api, urls=[long_ok])
    assert created.status_code == 201, created.text
    assert created.json()["urls"] == [long_ok]

    over = "https://example.com/" + "a" * 2029
    assert len(over) == 2049
    response = await _create(api, urls=[over])
    assert response.status_code == 422, response.text


@pytest.mark.asyncio
async def test_interval_above_configured_max_returns_422(api, monkeypatch):
    # schema 静态上限仍是 10080；动态配置收紧到 90 后服务层必须 422。
    monkeypatch.setattr(settings, "CONNECTOR_MAX_INTERVAL_MINUTES", 90)
    response = await _create(api, interval_minutes=91)
    assert response.status_code == 422, response.text


@pytest.mark.asyncio
async def test_interval_below_dynamic_min_returns_422(api, monkeypatch):
    # schema 静态下限 15 放行 20；动态下限抬到 30 后服务层必须 422。
    monkeypatch.setattr(settings, "CONNECTOR_MIN_INTERVAL_MINUTES", 30)
    response = await _create(api, interval_minutes=20)
    assert response.status_code == 422, response.text
    assert response.json()["error_code"] == "UNPROCESSABLE_ENTITY"


@pytest.mark.asyncio
async def test_update_url_over_length_returns_422(api, monkeypatch):
    created = (await _create(api)).json()
    monkeypatch.setattr(settings, "CONNECTOR_MAX_URL_LENGTH", 64)
    overlong = "https://example.com/" + "a" * 60
    response = await api.client.put(
        f"/api/v1/knowledge-sources/{created['id']}", json={"urls": [overlong]}
    )
    assert response.status_code == 422, response.text
    detail = await api.client.get(f"/api/v1/knowledge-sources/{created['id']}")
    assert detail.json()["urls"] == ["https://example.com/docs"]


@pytest.mark.asyncio
async def test_duplicate_run_now_returns_409_with_error_code(api):
    created = (await _create(api)).json()
    first = await api.client.post(f"/api/v1/knowledge-sources/{created['id']}/run-now")
    assert first.status_code == 202, first.text
    try:
        second = await api.client.post(f"/api/v1/knowledge-sources/{created['id']}/run-now")
        assert second.status_code == 409, second.text
        assert second.json()["error_code"] == "CONNECTOR_SYNC_IN_PROGRESS"
        assert api.background == [created["id"]]
    finally:
        # 后台同步被 fixture 替换为记录桩，锁不会自然释放；清掉进程内令牌表。
        cs_mod._claimed_lock_tokens.clear()


@pytest.mark.asyncio
async def test_item_response_exposes_retry_count_and_errors(api):
    created = (await _create(api)).json()
    async with api.factory() as db:
        item = (
            await db.execute(
                select(KnowledgeSourceItem).where(KnowledgeSourceItem.source_id == created["id"])
            )
        ).scalar_one()
        item.retry_count = 2
        item.error = "fetch_error: timeout"
        source = await db.get(KnowledgeSource, created["id"])
        source.last_error = "2 个 URL 同步失败"
        await db.commit()

    detail = await api.client.get(f"/api/v1/knowledge-sources/{created['id']}")
    assert detail.status_code == 200
    body = detail.json()
    assert body["items"][0]["retry_count"] == 2
    assert body["items"][0]["error"] == "fetch_error: timeout"
    assert body["last_error"] == "2 个 URL 同步失败"


# ── 批次二十七：失败告警开关 ────────────────────────────────────────


@pytest.mark.asyncio
async def test_alert_on_failure_default_create_update_and_response(api):
    """默认开；创建/更新透传；列表/详情响应一致；更新其它字段不重置开关。"""
    created = await _create(api)
    assert created.status_code == 201, created.text
    body = created.json()
    assert body["alert_on_failure"] is True
    source_id = body["id"]

    created_off = await _create(api, name="Off", alert_on_failure=False)
    assert created_off.status_code == 201, created_off.text
    off_id = created_off.json()["id"]
    assert created_off.json()["alert_on_failure"] is False

    listing = await api.client.get("/api/v1/knowledge-sources/")
    flags = {row["id"]: row["alert_on_failure"] for row in listing.json()["data"]}
    assert flags == {source_id: True, off_id: False}

    detail = await api.client.get(f"/api/v1/knowledge-sources/{off_id}")
    assert detail.status_code == 200
    assert detail.json()["alert_on_failure"] is False

    updated = await api.client.put(
        f"/api/v1/knowledge-sources/{source_id}", json={"alert_on_failure": False}
    )
    assert updated.status_code == 200, updated.text
    assert updated.json()["alert_on_failure"] is False

    renamed = await api.client.put(
        f"/api/v1/knowledge-sources/{source_id}", json={"name": "Renamed"}
    )
    assert renamed.status_code == 200
    assert renamed.json()["alert_on_failure"] is False

    async with api.factory() as db:
        stored = await db.get(KnowledgeSource, source_id)
        assert stored.alert_on_failure is False
        stored_off = await db.get(KnowledgeSource, off_id)
        assert stored_off.alert_on_failure is False


# ── 批次三十八：失败项一键重试 ──────────────────────────────────────


def _error_item(source_id: str, url: str) -> KnowledgeSourceItem:
    import hashlib

    return KnowledgeSourceItem(
        source_id=source_id,
        normalized_url=url,
        url_hash=hashlib.sha256(url.encode()).hexdigest(),
        status="error",
        retry_count=2,
        error="fetch_error: timeout",
    )


async def _mark_error(api, source_id: str, url: str, **values) -> None:
    async with api.factory() as db:
        item = (
            await db.execute(
                select(KnowledgeSourceItem).where(
                    KnowledgeSourceItem.source_id == source_id,
                    KnowledgeSourceItem.normalized_url == url,
                )
            )
        ).scalar_one()
        item.status = "error"
        item.retry_count = 2
        item.error = "fetch_error: timeout"
        for key, value in values.items():
            setattr(item, key, value)
        await db.commit()


@pytest.mark.asyncio
async def test_retry_failed_resets_items_and_queues_once(api):
    created = (await _create(api, urls=["https://example.com/a", "https://example.com/b"])).json()
    source_id = created["id"]
    await _mark_error(api, source_id, "https://example.com/a")

    response = await api.client.post(f"/api/v1/knowledge-sources/{source_id}/retry-failed")
    assert response.status_code == 200, response.text
    assert response.json() == {"reset_count": 1, "queued": True}
    assert api.background == [source_id]

    async with api.factory() as db:
        reset = (
            await db.execute(
                select(KnowledgeSourceItem).where(
                    KnowledgeSourceItem.source_id == source_id,
                    KnowledgeSourceItem.normalized_url == "https://example.com/a",
                )
            )
        ).scalar_one()
        untouched = (
            await db.execute(
                select(KnowledgeSourceItem).where(
                    KnowledgeSourceItem.source_id == source_id,
                    KnowledgeSourceItem.normalized_url == "https://example.com/b",
                )
            )
        ).scalar_one()
    assert reset.status == "active" and reset.retry_count == 0 and reset.error is None
    assert untouched.status == "active" and untouched.retry_count == 0

    retry_audits = [c for c in api.audits if c["action"] == "connector_failed_items_retry"]
    assert len(retry_audits) == 1
    assert retry_audits[0]["target_id"] == source_id
    assert retry_audits[0]["user_id"] == ADMIN
    serializable = [{k: v for k, v in call.items() if k != "db"} for call in api.audits]
    import json

    dumped = json.dumps(serializable, ensure_ascii=False, default=str)
    assert "example.com" not in dumped
    assert "timeout" not in dumped


@pytest.mark.asyncio
async def test_retry_failed_cross_org_and_missing_are_404(api):
    async with api.factory() as db:
        foreign = await connector_service.create_source(
            db,
            ORG2,
            name="Foreign",
            knowledge_base_id=KB2,
            urls=["https://example.com/foreign"],
            interval_minutes=60,
            enabled=True,
            created_by=USER2,
        )
    await _mark_error(api, foreign.id, "https://example.com/foreign")

    response = await api.client.post(f"/api/v1/knowledge-sources/{foreign.id}/retry-failed")
    assert response.status_code == 404, response.text
    missing = await api.client.post("/api/v1/knowledge-sources/does-not-exist/retry-failed")
    assert missing.status_code == 404
    assert api.background == []
    assert not [c for c in api.audits if c["action"] == "connector_failed_items_retry"]

    async with api.factory() as db:
        item = (
            await db.execute(
                select(KnowledgeSourceItem).where(KnowledgeSourceItem.source_id == foreign.id)
            )
        ).scalar_one()
    assert item.status == "error" and item.retry_count == 2


@pytest.mark.asyncio
async def test_retry_failed_requires_gate_scope_and_org_admin(api, monkeypatch):
    created = (await _create(api)).json()
    source_id = created["id"]
    await _mark_error(api, source_id, "https://example.com/docs")

    monkeypatch.setattr(settings, "CONNECTOR_ENABLED", False)
    assert (
        await api.client.post(f"/api/v1/knowledge-sources/{source_id}/retry-failed")
    ).status_code == 404
    monkeypatch.setattr(settings, "CONNECTOR_ENABLED", True)

    api.actor["user"] = api.member
    assert (
        await api.client.post(f"/api/v1/knowledge-sources/{source_id}/retry-failed")
    ).status_code == 403
    api.actor["user"] = api.operator
    assert (
        await api.client.post(f"/api/v1/knowledge-sources/{source_id}/retry-failed")
    ).status_code == 403
    api.actor["user"] = api.restricted_admin
    assert (
        await api.client.post(f"/api/v1/knowledge-sources/{source_id}/retry-failed")
    ).status_code == 403

    # 权限失败不得产生任何重置/排队/审计。
    assert api.background == []
    assert not [c for c in api.audits if c["action"] == "connector_failed_items_retry"]
    async with api.factory() as db:
        item = (
            await db.execute(
                select(KnowledgeSourceItem).where(KnowledgeSourceItem.source_id == source_id)
            )
        ).scalar_one()
    assert item.status == "error" and item.retry_count == 2


@pytest.mark.asyncio
async def test_retry_failed_without_errors_is_noop(api):
    created = (await _create(api)).json()
    response = await api.client.post(f"/api/v1/knowledge-sources/{created['id']}/retry-failed")
    assert response.status_code == 200, response.text
    assert response.json() == {"reset_count": 0, "queued": False}
    assert api.background == []
    assert not [c for c in api.audits if c["action"] == "connector_failed_items_retry"]


@pytest.mark.asyncio
async def test_retry_failed_sync_running_keeps_reset_and_reports_not_queued(api):
    created = (await _create(api)).json()
    source_id = created["id"]
    await _mark_error(api, source_id, "https://example.com/docs")
    cs_mod._active_sources.add(source_id)
    try:
        response = await api.client.post(f"/api/v1/knowledge-sources/{source_id}/retry-failed")
    finally:
        cs_mod._active_sources.discard(source_id)
    assert response.status_code == 200, response.text
    assert response.json() == {"reset_count": 1, "queued": False}
    assert api.background == []
    async with api.factory() as db:
        item = (
            await db.execute(
                select(KnowledgeSourceItem).where(KnowledgeSourceItem.source_id == source_id)
            )
        ).scalar_one()
    assert item.status == "active" and item.retry_count == 0
    assert len([c for c in api.audits if c["action"] == "connector_failed_items_retry"]) == 1


@pytest.mark.asyncio
async def test_retry_failed_caps_at_500_per_call(api):
    created = (await _create(api)).json()
    source_id = created["id"]
    async with api.factory() as db:
        db.add_all([_error_item(source_id, f"https://example.com/err-{i}") for i in range(1, 503)])
        await db.commit()

    first = await api.client.post(f"/api/v1/knowledge-sources/{source_id}/retry-failed")
    assert first.status_code == 200, first.text
    assert first.json()["reset_count"] == 500
    assert first.json()["queued"] is True

    cs_mod._claimed_lock_tokens.clear()
    second = await api.client.post(f"/api/v1/knowledge-sources/{source_id}/retry-failed")
    assert second.status_code == 200, second.text
    assert second.json()["reset_count"] == 2

    async with api.factory() as db:
        remaining = (
            (
                await db.execute(
                    select(KnowledgeSourceItem).where(
                        KnowledgeSourceItem.source_id == source_id,
                        KnowledgeSourceItem.status == "error",
                    )
                )
            )
            .scalars()
            .all()
        )
    assert remaining == []

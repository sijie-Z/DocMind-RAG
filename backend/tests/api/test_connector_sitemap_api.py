"""批次二十三：sitemap 数据源 API（互斥校验/类型不可变/响应字段/租户）。"""

from __future__ import annotations

import json
from types import SimpleNamespace

import httpx
import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

import app.models  # noqa: F401  # 注册全部表供 create_all
import app.services.connector_service as cs_mod
from app.core.config import settings
from app.core.database import Base, get_db
from app.core.security import get_current_user
from app.models.knowledge_base import KnowledgeBase
from app.models.knowledge_source import KnowledgeSourceItem
from app.models.organization import Organization
from app.models.user import User
from app.services.audit_service import audit_service
from app.services.connector_service import connector_service

ORG1 = 1
ORG2 = 2
ADMIN = 1
USER2 = 2
KB1 = "kb-1"
KB2 = "kb-2"
SITEMAP_URL = "https://example.com/sitemap.xml"


@pytest_asyncio.fixture
async def api(monkeypatch):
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
                Organization(id=ORG1, name="Org1", owner_id=ADMIN),
                Organization(id=ORG2, name="Org2", owner_id=USER2),
                KnowledgeBase(id=KB1, organization_id=ORG1, name="KB1", created_by=ADMIN),
                KnowledgeBase(id=KB2, organization_id=ORG2, name="KB2", created_by=USER2),
            ]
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

    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        yield SimpleNamespace(
            client=client,
            factory=factory,
            actor=actor,
            audits=audit_calls,
            app=app,
        )
    app.dependency_overrides.clear()
    cs_mod._active_sources.clear()
    cs_mod._claimed_lock_tokens.clear()
    await engine.dispose()


def _sitemap_payload(**overrides) -> dict:
    data = {
        "name": "Site",
        "knowledge_base_id": KB1,
        "source_type": "sitemap",
        "sitemap_url": SITEMAP_URL,
        "urls": [],
        "interval_minutes": 60,
        "enabled": True,
    }
    data.update(overrides)
    return data


async def _create(api, **overrides):
    return await api.client.post("/api/v1/knowledge-sources/", json=_sitemap_payload(**overrides))


@pytest.mark.asyncio
async def test_create_sitemap_source_and_response_shape(api):
    response = await _create(api)
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["source_type"] == "sitemap"
    assert body["sitemap_url"] == SITEMAP_URL
    assert body["urls"] == []
    assert body["item_count"] == 0 and body["items"] == []

    listing = await api.client.get("/api/v1/knowledge-sources/")
    assert listing.status_code == 200
    assert listing.json()["data"][0]["source_type"] == "sitemap"
    assert any(call["action"] == "create_knowledge_source" for call in api.audits)
    serializable = [{k: v for k, v in call.items() if k != "db"} for call in api.audits]
    assert "example.com" not in json.dumps(serializable, ensure_ascii=False, default=str)


@pytest.mark.asyncio
async def test_url_source_response_exposes_null_sitemap(api):
    response = await api.client.post(
        "/api/v1/knowledge-sources/",
        json={
            "name": "URLs",
            "knowledge_base_id": KB1,
            "urls": ["https://example.com/docs"],
        },
    )
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["source_type"] == "url"
    assert body["sitemap_url"] is None


@pytest.mark.asyncio
async def test_sitemap_mutual_exclusion_returns_422(api):
    with_urls = await _create(api, urls=["https://example.com/docs"])
    assert with_urls.status_code == 422, with_urls.text

    missing_sitemap = await _create(api, sitemap_url=None)
    assert missing_sitemap.status_code == 422, missing_sitemap.text

    empty_sitemap = await _create(api, sitemap_url="   ")
    assert empty_sitemap.status_code == 422, empty_sitemap.text


@pytest.mark.asyncio
async def test_url_source_with_sitemap_url_returns_422(api):
    response = await api.client.post(
        "/api/v1/knowledge-sources/",
        json={
            "name": "URLs",
            "knowledge_base_id": KB1,
            "urls": ["https://example.com/docs"],
            "sitemap_url": SITEMAP_URL,
        },
    )
    assert response.status_code == 422, response.text


@pytest.mark.asyncio
async def test_invalid_sitemap_url_returns_422_without_echo(api):
    sensitive = "ftp://example.com/secret?token=SUPER_SECRET_VALUE"
    response = await _create(api, sitemap_url=sensitive)
    assert response.status_code == 422, response.text
    assert "SUPER_SECRET_VALUE" not in response.text

    overlong = "https://example.com/" + "a" * 3000
    response2 = await _create(api, sitemap_url=overlong)
    assert response2.status_code == 422, response2.text
    assert "aaaa" not in response2.text


@pytest.mark.asyncio
async def test_update_type_immutable_and_mutex_via_api(api):
    created = (await _create(api)).json()
    source_id = created["id"]

    type_change = await api.client.put(
        f"/api/v1/knowledge-sources/{source_id}", json={"source_type": "url"}
    )
    assert type_change.status_code == 422, type_change.text

    urls_update = await api.client.put(
        f"/api/v1/knowledge-sources/{source_id}",
        json={"urls": ["https://example.com/docs"]},
    )
    assert urls_update.status_code == 422, urls_update.text

    renamed = await api.client.put(
        f"/api/v1/knowledge-sources/{source_id}", json={"name": "Renamed"}
    )
    assert renamed.status_code == 200
    assert renamed.json()["sitemap_url"] == SITEMAP_URL

    # 前端 sitemap 编辑表单会带 urls: []（显式空数组），必须视为合法 no-op。
    empty_urls = await api.client.put(
        f"/api/v1/knowledge-sources/{source_id}", json={"name": "Renamed2", "urls": []}
    )
    assert empty_urls.status_code == 200, empty_urls.text
    assert empty_urls.json()["urls"] == []
    assert empty_urls.json()["sitemap_url"] == SITEMAP_URL

    changed = await api.client.put(
        f"/api/v1/knowledge-sources/{source_id}",
        json={"sitemap_url": "https://example.com/new-sitemap.xml"},
    )
    assert changed.status_code == 200
    assert changed.json()["sitemap_url"] == "https://example.com/new-sitemap.xml"


@pytest.mark.asyncio
async def test_update_url_source_cannot_gain_sitemap_url(api):
    created = (
        await api.client.post(
            "/api/v1/knowledge-sources/",
            json={
                "name": "URLs",
                "knowledge_base_id": KB1,
                "urls": ["https://example.com/docs"],
            },
        )
    ).json()
    response = await api.client.put(
        f"/api/v1/knowledge-sources/{created['id']}", json={"sitemap_url": SITEMAP_URL}
    )
    assert response.status_code == 422, response.text


@pytest.mark.asyncio
async def test_error_count_excludes_not_found_items(api):
    """error_count 只统计 error；not_found/not_in_sitemap 下线不是错误。

    2 个 not_found + 1 个 error：旧实现（status != active）会得 2，
    只有「仅统计 ITEM_ERROR」的实现才会得 1——该组合能区分两种实现。
    """
    created = (await _create(api)).json()
    source_id = created["id"]
    async with api.factory() as db:
        db.add_all(
            [
                KnowledgeSourceItem(
                    source_id=source_id,
                    normalized_url="https://example.com/gone-a",
                    url_hash="a" * 64,
                    status="not_found",
                    error="not_in_sitemap",
                    retry_count=0,
                ),
                KnowledgeSourceItem(
                    source_id=source_id,
                    normalized_url="https://example.com/gone-b",
                    url_hash="c" * 64,
                    status="not_found",
                    error="not_in_sitemap",
                    retry_count=0,
                ),
                KnowledgeSourceItem(
                    source_id=source_id,
                    normalized_url="https://example.com/broken",
                    url_hash="b" * 64,
                    status="error",
                    error="fetch_error: timeout",
                    retry_count=1,
                ),
            ]
        )
        await db.commit()

    detail = await api.client.get(f"/api/v1/knowledge-sources/{source_id}")
    assert detail.status_code == 200
    body = detail.json()
    assert body["item_count"] == 3
    assert body["error_count"] == 1


@pytest.mark.asyncio
async def test_cross_org_sitemap_source_is_404(api):
    async with api.factory() as db:
        foreign = await connector_service.create_source(
            db,
            ORG2,
            name="Foreign",
            knowledge_base_id=KB2,
            urls=[],
            interval_minutes=60,
            enabled=True,
            created_by=USER2,
            source_type="sitemap",
            sitemap_url=SITEMAP_URL,
        )
    assert (await api.client.get(f"/api/v1/knowledge-sources/{foreign.id}")).status_code == 404
    assert (
        await api.client.put(f"/api/v1/knowledge-sources/{foreign.id}", json={"name": "x"})
    ).status_code == 404
    assert (await api.client.delete(f"/api/v1/knowledge-sources/{foreign.id}")).status_code == 404

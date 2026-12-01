"""批次二十九：Notion 连接器 API（响应保密 / 更新语义 / 互斥 / 跨组织）。"""

from __future__ import annotations

from types import SimpleNamespace

import httpx
import pytest
import pytest_asyncio
from cryptography.fernet import Fernet
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

import app.models  # noqa: F401  # 注册全部表供 create_all
import app.services.connector_service as cs_mod
from app.core.config import settings
from app.core.database import Base, get_db
from app.core.security import get_current_user
from app.models.knowledge_base import KnowledgeBase
from app.models.organization import Organization
from app.models.user import User
from app.services.audit_service import audit_service
from app.services.connector_service import connector_service

ORG1 = 1
ORG2 = 2
ADMIN = 1
ADMIN2 = 2
KB1 = "kb-1"
KB2 = "kb-2"
TOKEN = "ntn_API_TEST_SECRET_TOKEN_VALUE"
FERNET_KEY = Fernet.generate_key().decode()
ROOT = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
ROOT_DASHED = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
CHILD = "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"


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
                    id=ADMIN2,
                    username="admin2",
                    email="admin2@example.com",
                    hashed_password="x",
                    organization_id=ORG2,
                    role="user",
                    is_superuser=True,
                    is_active=True,
                ),
                Organization(id=ORG1, name="Org1", owner_id=ADMIN),
                Organization(id=ORG2, name="Org2", owner_id=ADMIN2),
                KnowledgeBase(id=KB1, organization_id=ORG1, name="KB1", created_by=ADMIN),
                KnowledgeBase(id=KB2, organization_id=ORG2, name="KB2", created_by=ADMIN2),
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
    admin2 = SimpleNamespace(
        id=ADMIN2,
        username="admin2",
        organization_id=ORG2,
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
    monkeypatch.setattr(settings, "WEBHOOK_ENCRYPTION_KEY", FERNET_KEY)

    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        yield SimpleNamespace(
            client=client,
            factory=factory,
            actor=actor,
            admin=admin,
            admin2=admin2,
            audits=audit_calls,
        )
    app.dependency_overrides.clear()
    cs_mod._active_sources.clear()
    cs_mod._claimed_lock_tokens.clear()
    await engine.dispose()


def _payload(**overrides) -> dict:
    data = {
        "name": "Notion docs",
        "knowledge_base_id": KB1,
        "urls": [],
        "source_type": "notion",
        "notion_page_ids": [ROOT_DASHED],
        "notion_token": TOKEN,
        "interval_minutes": 60,
        "enabled": True,
    }
    data.update(overrides)
    return data


@pytest.mark.asyncio
async def test_create_and_read_never_echo_or_expose_token(api):
    response = await api.client.post("/api/v1/knowledge-sources/", json=_payload())
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["source_type"] == "notion"
    assert body["notion_page_ids"] == [ROOT]
    assert body["has_notion_token"] is True
    assert body["urls"] == []
    assert "notion_token" not in body
    assert "notion_token_ciphertext" not in body
    assert TOKEN not in response.text
    source_id = body["id"]

    detail = await api.client.get(f"/api/v1/knowledge-sources/{source_id}")
    assert detail.status_code == 200
    assert TOKEN not in detail.text
    assert detail.json()["has_notion_token"] is True

    listed = await api.client.get("/api/v1/knowledge-sources/")
    assert listed.status_code == 200
    assert TOKEN not in listed.text
    assert listed.json()["data"][0]["has_notion_token"] is True

    assert all(TOKEN not in str(call.get("detail", "")) for call in api.audits)


@pytest.mark.asyncio
async def test_update_blank_token_keeps_and_clear_switch_removes(api):
    created = await api.client.post("/api/v1/knowledge-sources/", json=_payload())
    assert created.status_code == 201, created.text
    source_id = created.json()["id"]

    kept = await api.client.put(
        f"/api/v1/knowledge-sources/{source_id}",
        json={"notion_token": ""},
    )
    assert kept.status_code == 200, kept.text
    assert kept.json()["has_notion_token"] is True

    cleared = await api.client.put(
        f"/api/v1/knowledge-sources/{source_id}",
        json={"clear_notion_token": True},
    )
    assert cleared.status_code == 200, cleared.text
    assert cleared.json()["has_notion_token"] is False

    async with api.factory() as db:
        source = await connector_service.get_source(db, ORG1, source_id)
        assert source.notion_token_ciphertext is None


@pytest.mark.asyncio
async def test_invalid_page_ids_and_missing_token_are_422_without_echo(api):
    for bad in (
        "not-a-page-id",
        "g" * 32,
        "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaab"[:-1],  # 35 位
        123,
    ):
        response = await api.client.post(
            "/api/v1/knowledge-sources/", json=_payload(notion_page_ids=[bad])
        )
        assert response.status_code == 422, response.text
        assert TOKEN not in response.text

    too_many = await api.client.post(
        "/api/v1/knowledge-sources/",
        json=_payload(notion_page_ids=[f"{i:032x}" for i in range(21)]),
    )
    assert too_many.status_code == 422, too_many.text

    missing_token = await api.client.post(
        "/api/v1/knowledge-sources/", json=_payload(notion_token=None)
    )
    assert missing_token.status_code == 422, missing_token.text
    assert TOKEN not in missing_token.text

    bad_token = await api.client.post(
        "/api/v1/knowledge-sources/", json=_payload(notion_token="bad token with space")
    )
    assert bad_token.status_code == 422, bad_token.text
    assert "bad token with space" not in bad_token.text

    long_token = "x" * 600
    oversized = await api.client.post(
        "/api/v1/knowledge-sources/", json=_payload(notion_token=long_token)
    )
    assert oversized.status_code == 422, oversized.text
    assert long_token not in oversized.text


@pytest.mark.asyncio
async def test_token_without_encryption_key_is_422(api, monkeypatch):
    monkeypatch.setattr(settings, "WEBHOOK_ENCRYPTION_KEY", "")
    rejected = await api.client.post("/api/v1/knowledge-sources/", json=_payload())
    assert rejected.status_code == 422, rejected.text
    assert TOKEN not in rejected.text


@pytest.mark.asyncio
async def test_cross_field_exclusivity_and_type_immutable(api):
    url_with_notion = await api.client.post(
        "/api/v1/knowledge-sources/",
        json={
            "name": "URL",
            "knowledge_base_id": KB1,
            "urls": ["https://example.com/"],
            "source_type": "url",
            "notion_page_ids": [ROOT],
            "interval_minutes": 60,
            "enabled": True,
        },
    )
    assert url_with_notion.status_code == 422, url_with_notion.text

    notion_with_urls = await api.client.post(
        "/api/v1/knowledge-sources/",
        json=_payload(urls=["https://example.com/"]),
    )
    assert notion_with_urls.status_code == 422, notion_with_urls.text

    notion_with_github = await api.client.post(
        "/api/v1/knowledge-sources/",
        json=_payload(github_repo="acme/docs"),
    )
    assert notion_with_github.status_code == 422, notion_with_github.text

    created = await api.client.post("/api/v1/knowledge-sources/", json=_payload())
    assert created.status_code == 201, created.text
    source_id = created.json()["id"]

    immutable = await api.client.put(
        f"/api/v1/knowledge-sources/{source_id}", json={"source_type": "url"}
    )
    assert immutable.status_code == 422, immutable.text

    github_source = await api.client.post(
        "/api/v1/knowledge-sources/",
        json={
            "name": "GH",
            "knowledge_base_id": KB1,
            "urls": [],
            "source_type": "github",
            "github_repo": "acme/docs",
            "interval_minutes": 60,
            "enabled": True,
        },
    )
    assert github_source.status_code == 201, github_source.text
    with_notion = await api.client.put(
        f"/api/v1/knowledge-sources/{github_source.json()['id']}",
        json={"notion_page_ids": [ROOT]},
    )
    assert with_notion.status_code == 422, with_notion.text


@pytest.mark.asyncio
async def test_update_page_ids_normalizes_and_returns_list(api):
    created = await api.client.post("/api/v1/knowledge-sources/", json=_payload())
    assert created.status_code == 201, created.text
    source_id = created.json()["id"]

    updated = await api.client.put(
        f"/api/v1/knowledge-sources/{source_id}",
        json={"notion_page_ids": [CHILD.upper(), ROOT_DASHED, CHILD]},
    )
    assert updated.status_code == 200, updated.text
    assert updated.json()["notion_page_ids"] == [CHILD, ROOT]
    assert updated.json()["has_notion_token"] is True


@pytest.mark.asyncio
async def test_cross_org_notion_source_is_404(api):
    created = await api.client.post("/api/v1/knowledge-sources/", json=_payload())
    assert created.status_code == 201, created.text
    source_id = created.json()["id"]

    api.actor["user"] = api.admin2
    assert (await api.client.get(f"/api/v1/knowledge-sources/{source_id}")).status_code == 404
    updated = await api.client.put(
        f"/api/v1/knowledge-sources/{source_id}", json={"notion_page_ids": [ROOT]}
    )
    assert updated.status_code == 404, updated.text
    assert (await api.client.delete(f"/api/v1/knowledge-sources/{source_id}")).status_code == 404

    async with api.factory() as db:
        source = await connector_service.get_source(db, ORG1, source_id)
        assert source.notion_page_ids == [ROOT]

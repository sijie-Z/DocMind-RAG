"""批次三十：S3 连接器 API（响应保密 / 更新语义 / 互斥 / SSRF / 跨组织）。"""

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
from app.services.webhook_service import decrypt_secret

ORG1 = 1
ORG2 = 2
ADMIN = 1
ADMIN2 = 2
KB1 = "kb-1"
KB2 = "kb-2"
ACCESS = "S3_API_TEST_ACCESS_KEY_VALUE"
SECRET = "S3_API_TEST_SECRET_KEY_VALUE"
FERNET_KEY = Fernet.generate_key().decode()
ENDPOINT = "https://8.8.8.8:9000"
BUCKET = "docs-bucket"
PREFIX = "docs/"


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
        "name": "S3 docs",
        "knowledge_base_id": KB1,
        "urls": [],
        "source_type": "s3",
        "s3_endpoint": ENDPOINT,
        "s3_bucket": BUCKET,
        "s3_prefix": PREFIX,
        "s3_region": "us-east-1",
        "s3_access_key": ACCESS,
        "s3_secret_key": SECRET,
        "interval_minutes": 60,
        "enabled": True,
    }
    data.update(overrides)
    return data


@pytest.mark.asyncio
async def test_create_and_read_never_echo_or_expose_credentials(api):
    response = await api.client.post("/api/v1/knowledge-sources/", json=_payload())
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["source_type"] == "s3"
    assert body["s3_endpoint"] == ENDPOINT
    assert body["s3_bucket"] == BUCKET
    assert body["s3_prefix"] == PREFIX
    assert body["s3_region"] == "us-east-1"
    assert body["has_s3_credentials"] is True
    assert body["urls"] == []
    assert "s3_access_key" not in body
    assert "s3_secret_key" not in body
    assert "s3_access_key_ciphertext" not in body
    assert "s3_secret_key_ciphertext" not in body
    assert ACCESS not in response.text
    assert SECRET not in response.text
    source_id = body["id"]

    detail = await api.client.get(f"/api/v1/knowledge-sources/{source_id}")
    assert detail.status_code == 200
    assert ACCESS not in detail.text and SECRET not in detail.text
    assert detail.json()["has_s3_credentials"] is True

    listed = await api.client.get("/api/v1/knowledge-sources/")
    assert listed.status_code == 200
    assert ACCESS not in listed.text and SECRET not in listed.text
    assert listed.json()["data"][0]["has_s3_credentials"] is True

    assert all(ACCESS not in str(call.get("detail", "")) for call in api.audits)
    assert all(SECRET not in str(call.get("detail", "")) for call in api.audits)


@pytest.mark.asyncio
async def test_update_blank_credentials_keep_and_clear_switch_removes(api):
    created = await api.client.post("/api/v1/knowledge-sources/", json=_payload())
    assert created.status_code == 201, created.text
    source_id = created.json()["id"]

    kept = await api.client.put(
        f"/api/v1/knowledge-sources/{source_id}",
        json={"s3_access_key": "", "s3_secret_key": ""},
    )
    assert kept.status_code == 200, kept.text
    assert kept.json()["has_s3_credentials"] is True

    cleared = await api.client.put(
        f"/api/v1/knowledge-sources/{source_id}",
        json={"clear_s3_credentials": True},
    )
    assert cleared.status_code == 200, cleared.text
    assert cleared.json()["has_s3_credentials"] is False

    async with api.factory() as db:
        source = await connector_service.get_source(db, ORG1, source_id)
        assert source.s3_access_key_ciphertext is None
        assert source.s3_secret_key_ciphertext is None


@pytest.mark.asyncio
async def test_partial_credentials_or_clear_plus_new_are_422_without_echo(api):
    created = await api.client.post("/api/v1/knowledge-sources/", json=_payload())
    assert created.status_code == 201, created.text
    source_id = created.json()["id"]

    partial = await api.client.put(
        f"/api/v1/knowledge-sources/{source_id}",
        json={"s3_access_key": "ONLY_ONE_SIDE"},
    )
    assert partial.status_code == 422, partial.text
    assert "ONLY_ONE_SIDE" not in partial.text

    both = await api.client.put(
        f"/api/v1/knowledge-sources/{source_id}",
        json={
            "s3_access_key": "NEW_ACCESS",
            "s3_secret_key": "NEW_SECRET",
            "clear_s3_credentials": True,
        },
    )
    assert both.status_code == 422, both.text
    assert "NEW_SECRET" not in both.text

    missing_create = await api.client.post(
        "/api/v1/knowledge-sources/", json=_payload(s3_secret_key=None)
    )
    assert missing_create.status_code == 422, missing_create.text
    assert ACCESS not in missing_create.text


@pytest.mark.asyncio
async def test_invalid_fields_are_422_without_echo(api):
    for bad in (
        {"s3_bucket": "Bad_Bucket"},
        {"s3_bucket": "ab"},
        {"s3_prefix": "/docs"},
        {"s3_region": "r" * 65},
    ):
        response = await api.client.post("/api/v1/knowledge-sources/", json=_payload(**bad))
        assert response.status_code == 422, response.text

    for bad_endpoint in (
        "https://user:pass@8.8.8.8:9000",
        "https://8.8.8.8:9000?x=1",
        "https://8.8.8.8:9000#frag",
        "https://8.8.8.8:9000/api",
    ):
        response = await api.client.post(
            "/api/v1/knowledge-sources/", json=_payload(s3_endpoint=bad_endpoint)
        )
        assert response.status_code == 422, response.text
        assert "user:pass" not in response.text


@pytest.mark.asyncio
async def test_overlong_endpoint_422_never_echoes_userinfo(api):
    """schema 不再对 endpoint 设 max_length；服务层 422 文案必须通用、不回显输入。"""
    secret_endpoint = "https://user:supersecret@" + "a" * 600
    created = await api.client.post(
        "/api/v1/knowledge-sources/", json=_payload(s3_endpoint=secret_endpoint)
    )
    assert created.status_code == 422, created.text
    assert "supersecret" not in created.text
    assert "user:" not in created.text
    assert "a" * 100 not in created.text

    ok = await api.client.post("/api/v1/knowledge-sources/", json=_payload())
    assert ok.status_code == 201, ok.text
    updated = await api.client.put(
        f"/api/v1/knowledge-sources/{ok.json()['id']}",
        json={"s3_endpoint": secret_endpoint},
    )
    assert updated.status_code == 422, updated.text
    assert "supersecret" not in updated.text
    assert "a" * 100 not in updated.text


@pytest.mark.asyncio
async def test_create_preserves_secret_key_exactly(api):
    spaced_secret = "  spaced secret value  "
    response = await api.client.post(
        "/api/v1/knowledge-sources/",
        json=_payload(s3_access_key="  AK  ", s3_secret_key=spaced_secret),
    )
    assert response.status_code == 201, response.text
    async with api.factory() as db:
        source = await connector_service.get_source(db, ORG1, response.json()["id"])
        assert decrypt_secret(source.s3_access_key_ciphertext) == "AK"
        assert decrypt_secret(source.s3_secret_key_ciphertext) == spaced_secret


@pytest.mark.asyncio
async def test_credentials_without_encryption_key_is_422(api, monkeypatch):
    monkeypatch.setattr(settings, "WEBHOOK_ENCRYPTION_KEY", "")
    rejected = await api.client.post("/api/v1/knowledge-sources/", json=_payload())
    assert rejected.status_code == 422, rejected.text
    assert ACCESS not in rejected.text and SECRET not in rejected.text


@pytest.mark.asyncio
async def test_endpoint_ssrf_policy_via_api(api, monkeypatch):
    private = await api.client.post(
        "/api/v1/knowledge-sources/", json=_payload(s3_endpoint="http://10.0.0.5:9000")
    )
    assert private.status_code == 422, private.text
    assert "10.0.0.5" not in private.text

    metadata = await api.client.post(
        "/api/v1/knowledge-sources/",
        json=_payload(s3_endpoint="http://169.254.169.254:80"),
    )
    assert metadata.status_code == 422, metadata.text
    assert "169.254.169.254" not in metadata.text

    monkeypatch.setattr(settings, "CONNECTOR_S3_ALLOW_PRIVATE_ENDPOINTS", True)
    allowed = await api.client.post(
        "/api/v1/knowledge-sources/", json=_payload(s3_endpoint="http://10.0.0.5:9000")
    )
    assert allowed.status_code == 201, allowed.text
    assert allowed.json()["s3_endpoint"] == "http://10.0.0.5:9000"


@pytest.mark.asyncio
async def test_cross_field_exclusivity_and_type_immutable(api):
    url_with_s3 = await api.client.post(
        "/api/v1/knowledge-sources/",
        json={
            "name": "URL",
            "knowledge_base_id": KB1,
            "urls": ["https://example.com/"],
            "source_type": "url",
            "s3_bucket": BUCKET,
            "interval_minutes": 60,
            "enabled": True,
        },
    )
    assert url_with_s3.status_code == 422, url_with_s3.text

    s3_with_urls = await api.client.post(
        "/api/v1/knowledge-sources/", json=_payload(urls=["https://example.com/"])
    )
    assert s3_with_urls.status_code == 422, s3_with_urls.text

    s3_with_sitemap = await api.client.post(
        "/api/v1/knowledge-sources/",
        json=_payload(sitemap_url="https://example.com/sitemap.xml"),
    )
    assert s3_with_sitemap.status_code == 422, s3_with_sitemap.text

    s3_with_notion = await api.client.post(
        "/api/v1/knowledge-sources/", json=_payload(notion_page_ids=["a" * 32])
    )
    assert s3_with_notion.status_code == 422, s3_with_notion.text

    created = await api.client.post("/api/v1/knowledge-sources/", json=_payload())
    assert created.status_code == 201, created.text
    source_id = created.json()["id"]

    immutable = await api.client.put(
        f"/api/v1/knowledge-sources/{source_id}", json={"source_type": "url"}
    )
    assert immutable.status_code == 422, immutable.text

    notion_source = await api.client.post(
        "/api/v1/knowledge-sources/",
        json={
            "name": "Notion",
            "knowledge_base_id": KB1,
            "urls": [],
            "source_type": "notion",
            "notion_page_ids": ["a" * 32],
            "notion_token": "ntn_TEST_TOKEN",
            "interval_minutes": 60,
            "enabled": True,
        },
    )
    assert notion_source.status_code == 201, notion_source.text
    with_s3 = await api.client.put(
        f"/api/v1/knowledge-sources/{notion_source.json()['id']}",
        json={"s3_bucket": BUCKET},
    )
    assert with_s3.status_code == 422, with_s3.text


@pytest.mark.asyncio
async def test_update_prefix_and_region_explicit_null_clears(api):
    created = await api.client.post("/api/v1/knowledge-sources/", json=_payload())
    assert created.status_code == 201, created.text
    source_id = created.json()["id"]

    cleared = await api.client.put(
        f"/api/v1/knowledge-sources/{source_id}",
        json={"s3_prefix": None, "s3_region": None},
    )
    assert cleared.status_code == 200, cleared.text
    assert cleared.json()["s3_prefix"] is None
    assert cleared.json()["s3_region"] is None

    kept = await api.client.put(
        f"/api/v1/knowledge-sources/{source_id}",
        json={"name": "renamed"},
    )
    assert kept.status_code == 200, kept.text
    assert kept.json()["s3_prefix"] is None
    assert kept.json()["s3_bucket"] == BUCKET


@pytest.mark.asyncio
async def test_cross_org_s3_source_is_404(api):
    created = await api.client.post("/api/v1/knowledge-sources/", json=_payload())
    assert created.status_code == 201, created.text
    source_id = created.json()["id"]

    api.actor["user"] = api.admin2
    assert (await api.client.get(f"/api/v1/knowledge-sources/{source_id}")).status_code == 404
    updated = await api.client.put(
        f"/api/v1/knowledge-sources/{source_id}", json={"s3_bucket": "other-bucket"}
    )
    assert updated.status_code == 404, updated.text
    assert (await api.client.delete(f"/api/v1/knowledge-sources/{source_id}")).status_code == 404

    async with api.factory() as db:
        source = await connector_service.get_source(db, ORG1, source_id)
        assert source.s3_bucket == BUCKET

"""批次二十四：同步运行历史只读 API（分页/组织校验/门控/响应形状）。"""

from __future__ import annotations

from datetime import datetime, timedelta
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
from app.models.knowledge_source import KnowledgeSourceSyncRun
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

    async def fake_audit(**kwargs):
        return None

    monkeypatch.setattr(audit_service, "log_activity", fake_audit)
    monkeypatch.setattr(settings, "CONNECTOR_ENABLED", True)

    from app.main import app

    app.dependency_overrides[get_db] = _override_db
    app.dependency_overrides[get_current_user] = lambda: actor["user"]

    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        yield SimpleNamespace(client=client, factory=factory, actor=actor, app=app)
    app.dependency_overrides.clear()
    cs_mod._active_sources.clear()
    cs_mod._claimed_lock_tokens.clear()
    await engine.dispose()


async def _create_source(api, *, org_id: int = ORG1, kb_id: str = KB1, name: str = "Src") -> str:
    if org_id == ORG1:
        response = await api.client.post(
            "/api/v1/knowledge-sources/",
            json={"name": name, "knowledge_base_id": kb_id, "urls": ["https://example.com/a"]},
        )
        assert response.status_code == 201, response.text
        return response.json()["id"]
    async with api.factory() as db:
        source = await connector_service.create_source(
            db,
            org_id,
            name=name,
            knowledge_base_id=kb_id,
            urls=["https://example.com/a"],
            interval_minutes=60,
            enabled=True,
            created_by=USER2,
        )
        return source.id


async def _insert_run(
    api,
    source_id: str,
    *,
    organization_id: int = ORG1,
    started_at: datetime,
    status: str = "success",
    trigger: str = "scheduled",
    ok: int = 0,
    unchanged: int = 0,
    failed: int = 0,
    pruned: int = 0,
    error_code: str | None = None,
    error_summary: str | None = None,
    finished_at: datetime | None = None,
) -> int:
    async with api.factory() as db:
        run = KnowledgeSourceSyncRun(
            source_id=source_id,
            organization_id=organization_id,
            trigger=trigger,
            status=status,
            started_at=started_at,
            finished_at=finished_at,
            ok=ok,
            unchanged=unchanged,
            failed=failed,
            pruned=pruned,
            error_code=error_code,
            error_summary=error_summary,
        )
        db.add(run)
        await db.commit()
        return int(run.id)


def _runs_url(source_id: str, **params) -> str:
    query = "&".join(f"{key}={value}" for key, value in params.items())
    return f"/api/v1/knowledge-sources/{source_id}/runs" + (f"?{query}" if query else "")


@pytest.mark.asyncio
async def test_empty_run_history_returns_empty_page(api):
    source_id = await _create_source(api)
    response = await api.client.get(_runs_url(source_id))
    assert response.status_code == 200, response.text
    assert response.json() == {"data": [], "total": 0, "page": 1, "page_size": 20}


@pytest.mark.asyncio
async def test_runs_are_paginated_desc_with_id_tiebreak(api):
    source_id = await _create_source(api)
    base = datetime(2026, 1, 1, 10, 0, 0)
    ids = []
    for offset_minutes in (0, 60, 60, 120, 180):
        ids.append(
            await _insert_run(
                api, source_id, started_at=base + timedelta(minutes=offset_minutes), ok=1
            )
        )
    id1, id2, id3, id4, id5 = ids

    first = (await api.client.get(_runs_url(source_id, page=1, page_size=2))).json()
    assert first["total"] == 5 and first["page"] == 1 and first["page_size"] == 2
    assert [run["id"] for run in first["data"]] == [id5, id4]

    second = (await api.client.get(_runs_url(source_id, page=2, page_size=2))).json()
    # 同一 started_at 时按 id DESC 兜底（id3 晚于 id2 插入）。
    assert [run["id"] for run in second["data"]] == [id3, id2]

    third = (await api.client.get(_runs_url(source_id, page=3, page_size=2))).json()
    assert [run["id"] for run in third["data"]] == [id1]

    # 越界 page 合法：返回空 data，total 仍是真实总数。
    beyond = (await api.client.get(_runs_url(source_id, page=99, page_size=2))).json()
    assert beyond["data"] == [] and beyond["total"] == 5


@pytest.mark.asyncio
async def test_runs_response_shape_and_null_finished_at(api):
    source_id = await _create_source(api)
    run_id = await _insert_run(
        api,
        source_id,
        started_at=datetime(2026, 2, 1, 8, 30, 0),
        status="partial",
        trigger="manual",
        ok=2,
        unchanged=1,
        failed=1,
        pruned=3,
        error_code="http_404",
        error_summary="http_404",
    )
    body = (await api.client.get(_runs_url(source_id))).json()
    assert body["data"] == [
        {
            "id": run_id,
            "trigger": "manual",
            "status": "partial",
            "started_at": "2026-02-01T08:30:00",
            "finished_at": None,
            "ok": 2,
            "unchanged": 1,
            "failed": 1,
            "pruned": 3,
            "error_code": "http_404",
            "error_summary": "http_404",
        }
    ]


@pytest.mark.asyncio
async def test_runs_only_include_requested_source(api):
    source_a = await _create_source(api, name="A")
    source_b = await _create_source(api, name="B")
    await _insert_run(api, source_a, started_at=datetime(2026, 3, 1, 9, 0, 0), ok=1)
    await _insert_run(api, source_b, started_at=datetime(2026, 3, 1, 10, 0, 0), ok=1)
    body = (await api.client.get(_runs_url(source_a))).json()
    assert body["total"] == 1
    assert len(body["data"]) == 1


@pytest.mark.asyncio
async def test_cross_org_source_runs_are_404(api):
    foreign = await _create_source(api, org_id=ORG2, kb_id=KB2, name="Foreign")
    await _insert_run(
        api,
        foreign,
        organization_id=ORG2,
        started_at=datetime(2026, 4, 1, 9, 0, 0),
        ok=1,
    )
    response = await api.client.get(_runs_url(foreign))
    assert response.status_code == 404
    # 不存在的 source 同样 404（统一，不泄露存在性）。
    assert (await api.client.get(_runs_url("missing-source"))).status_code == 404


@pytest.mark.asyncio
async def test_runs_feature_gate_and_pagination_bounds(api, monkeypatch):
    source_id = await _create_source(api)
    monkeypatch.setattr(settings, "CONNECTOR_ENABLED", False)
    assert (await api.client.get(_runs_url(source_id))).status_code == 404
    monkeypatch.setattr(settings, "CONNECTOR_ENABLED", True)

    assert (await api.client.get(_runs_url(source_id, page=0))).status_code == 422
    assert (await api.client.get(_runs_url(source_id, page_size=0))).status_code == 422
    assert (await api.client.get(_runs_url(source_id, page_size=101))).status_code == 422
    # 上限 100 恰好合法。
    assert (await api.client.get(_runs_url(source_id, page_size=100))).status_code == 200

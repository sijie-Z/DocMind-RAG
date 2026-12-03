"""批次三十九：组织连接器健康概览 API 测试。

覆盖：
- totals 口径（sources/enabled/failing/error_items/running/due_soon）；
- sources 字段/排序/上限 100/truncated/last_error 有界；
- 组织隔离（跨组织非成员 404、超管按目标组织聚合、不泄露外组织源名）；
- 权限（VIEW_ORGANIZATION：组织管理员可读、普通成员 403）；
- 只读（不触发同步）、无敏感字段（无 URL/token/secret/知识库 id）；
- 无 N+1（固定两条 SELECT，与源/条目数量无关）。
"""

from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import event, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

import app.models  # noqa: F401  # 注册全部表供 create_all
from app.core.config import settings
from app.core.database import Base, get_db
from app.core.security import get_current_user
from app.core.time_utils import utcnow
from app.models.knowledge_base import KnowledgeBase
from app.models.knowledge_source import (
    ITEM_ACTIVE,
    ITEM_ERROR,
    SOURCE_FAILED,
    SOURCE_PARTIAL,
    SOURCE_RUNNING,
    SOURCE_SUCCESS,
    KnowledgeSource,
    KnowledgeSourceItem,
)
from app.models.organization import Organization
from app.models.rbac import (
    Permission,
    PermissionType,
    Role,
    user_organization_role_association,
)
from app.models.user import User
from app.services.connector_service import connector_service

ORG1 = 1
ORG2 = 2
ORG3 = 3
SUPERUSER = 1
ORG_ADMIN = 10
MEMBER = 11
FOREIGN_ADMIN = 12
KB1 = "kb-1"
KB2 = "kb-2"
BASE = "/api/v1/organizations/{org_id}/operations/connectors/overview"


def _user_row(uid: int, org: int | None, *, superuser: bool = False) -> User:
    return User(
        id=uid,
        username=f"user{uid}",
        email=f"user{uid}@example.com",
        hashed_password="x",
        organization_id=org,
        role="user",
        is_superuser=superuser,
        is_active=True,
    )


def _actor(uid: int, org: int | None, *, superuser: bool = False) -> SimpleNamespace:
    return SimpleNamespace(
        id=uid,
        username=f"user{uid}",
        organization_id=org,
        is_superuser=superuser,
        is_active=True,
        role="user",
    )


def _source(
    source_id: str,
    *,
    org_id: int = ORG1,
    name: str,
    source_type: str = "url",
    enabled: bool = True,
    last_status: str | None = None,
    last_error: str | None = None,
    last_synced_at=None,
    next_sync_at=None,
    created_by: int = SUPERUSER,
) -> KnowledgeSource:
    return KnowledgeSource(
        id=source_id,
        organization_id=org_id,
        knowledge_base_id=KB1 if org_id == ORG1 else KB2,
        name=name,
        source_type=source_type,
        urls=["https://secret.example.com/internal-path"],
        interval_minutes=60,
        enabled=enabled,
        created_by=created_by,
        last_status=last_status,
        last_error=last_error,
        last_synced_at=last_synced_at,
        next_sync_at=next_sync_at,
    )


def _item(
    source_id: str, idx: int, status: str, *, error: str | None = None
) -> KnowledgeSourceItem:
    return KnowledgeSourceItem(
        source_id=source_id,
        normalized_url=f"https://secret.example.com/{source_id}/{idx}",
        url_hash=f"{source_id}-{idx}".ljust(64, "0"),
        status=status,
        error=error,
    )


@pytest_asyncio.fixture
async def api(monkeypatch):
    # 与数据源家族一致：默认开启连接器；门控用例单独覆写为 False。
    monkeypatch.setattr(settings, "CONNECTOR_ENABLED", True)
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
                _user_row(SUPERUSER, ORG1, superuser=True),
                _user_row(ORG_ADMIN, ORG1),
                _user_row(MEMBER, ORG1),
                _user_row(FOREIGN_ADMIN, ORG2),
                Organization(id=ORG1, name="Org1", owner_id=SUPERUSER),
                Organization(id=ORG2, name="Org2", owner_id=FOREIGN_ADMIN),
                Organization(id=ORG3, name="Org3", owner_id=SUPERUSER),
                KnowledgeBase(id=KB1, organization_id=ORG1, name="KB1", created_by=SUPERUSER),
                KnowledgeBase(id=KB2, organization_id=ORG2, name="KB2", created_by=FOREIGN_ADMIN),
            ]
        )
        await db.flush()
        view_org = Permission(name=PermissionType.VIEW_ORGANIZATION.value)
        org_admin_role = Role(
            name="OrgAdmin",
            description="test org admin",
            is_system_role=False,
            permissions=[view_org],
        )
        db.add_all([view_org, org_admin_role])
        await db.flush()
        await db.execute(
            user_organization_role_association.insert(),
            [
                {"user_id": ORG_ADMIN, "organization_id": ORG1, "role_id": org_admin_role.id},
                {"user_id": FOREIGN_ADMIN, "organization_id": ORG2, "role_id": org_admin_role.id},
            ],
        )
        await db.commit()

    actor = {"user": _actor(SUPERUSER, ORG1, superuser=True)}

    async def _override_db():
        async with factory() as session:
            yield session

    from app.main import app

    app.dependency_overrides[get_db] = _override_db
    app.dependency_overrides[get_current_user] = lambda: actor["user"]
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        yield SimpleNamespace(
            client=client,
            factory=factory,
            engine=engine,
            actor=actor,
            admin=_actor(ORG_ADMIN, ORG1),
            member=_actor(MEMBER, ORG1),
            foreign_admin=_actor(FOREIGN_ADMIN, ORG2),
            superuser=_actor(SUPERUSER, ORG1, superuser=True),
            restricted_admin=SimpleNamespace(
                id=SUPERUSER,
                username="user1",
                organization_id=ORG1,
                is_superuser=True,
                is_active=True,
                role="user",
                api_key_scopes=["chat:read"],
            ),
        )
    app.dependency_overrides.clear()
    await engine.dispose()


async def _seed_health_data(api) -> None:
    """ORG1: 2 个失败源（failed / partial+error item）、1 运行中、1 健康停用、1 从未同步。

    ORG2: 一个名字可辨识的失败源，用于组织隔离断言。
    """
    now = utcnow()
    async with api.factory() as db:
        db.add_all(
            [
                _source(
                    "src-fail",
                    name="Failing Docs",
                    last_status=SOURCE_FAILED,
                    last_error="boom: " + "x" * 300,
                    last_synced_at=now - timedelta(hours=2),
                    # 已过期未跑也应计入 due_soon（<= now+1h 含过去）。
                    next_sync_at=now - timedelta(minutes=5),
                ),
                _source(
                    "src-partial",
                    name="Partial GH",
                    source_type="github",
                    last_status=SOURCE_PARTIAL,
                    last_error="1 个条目同步失败（timeout）",
                    last_synced_at=now - timedelta(hours=1),
                    next_sync_at=now + timedelta(hours=2),
                ),
                _source(
                    "src-run",
                    name="Running Sitemap",
                    source_type="sitemap",
                    last_status=SOURCE_RUNNING,
                    last_synced_at=now - timedelta(hours=3),
                    next_sync_at=now + timedelta(minutes=10),
                ),
                _source(
                    "src-ok",
                    name="Healthy Notion",
                    source_type="notion",
                    enabled=False,
                    last_status=SOURCE_SUCCESS,
                    last_synced_at=now - timedelta(minutes=30),
                ),
                _source(
                    "src-never",
                    name="Never Synced S3",
                    source_type="s3",
                    last_status=None,
                    last_synced_at=None,
                ),
                _source(
                    "src-foreign",
                    org_id=ORG2,
                    name="Foreign Secret Docs",
                    last_status=SOURCE_FAILED,
                    last_error="foreign failure",
                    last_synced_at=now - timedelta(minutes=5),
                    created_by=FOREIGN_ADMIN,
                ),
            ]
        )
        db.add_all(
            [
                _item("src-fail", 1, ITEM_ERROR, error="timeout"),
                _item("src-fail", 2, ITEM_ERROR, error="http_500"),
                _item("src-fail", 3, ITEM_ACTIVE),
                _item("src-partial", 1, ITEM_ERROR, error="timeout"),
                _item("src-partial", 2, ITEM_ACTIVE),
                _item("src-ok", 1, ITEM_ACTIVE),
                _item("src-foreign", 1, ITEM_ERROR, error="foreign failure"),
            ]
        )
        await db.commit()


# ── totals / sources / 字段口径 ─────────────────────────────────────


@pytest.mark.asyncio
async def test_overview_totals_fields_order_and_bounds(api):
    await _seed_health_data(api)
    response = await api.client.get(BASE.format(org_id=ORG1))
    assert response.status_code == 200, response.text
    body = response.json()

    assert body["truncated"] is False
    assert body["totals"] == {
        "sources": 5,
        "enabled": 4,
        "failing": 2,
        "error_items": 3,
        "running": 1,
        "due_soon": 2,
    }

    names = [source["name"] for source in body["sources"]]
    # failing 优先；组内按最近同步倒序（null 最后），再按名称。
    assert names == [
        "Partial GH",
        "Failing Docs",
        "Healthy Notion",
        "Running Sitemap",
        "Never Synced S3",
    ]

    by_name = {source["name"]: source for source in body["sources"]}
    failing = by_name["Failing Docs"]
    assert failing["id"] == "src-fail"
    assert failing["source_type"] == "url"
    assert failing["enabled"] is True
    assert failing["last_status"] == SOURCE_FAILED
    assert failing["item_count"] == 3
    assert failing["error_count"] == 2
    assert failing["running"] is False
    assert failing["last_synced_at"] is not None
    assert failing["next_sync_at"] is not None
    # 源侧 last_error 有 300+ 字符，出参必须截断到 <=200。
    assert failing["last_error"] is not None
    assert len(failing["last_error"]) <= 200

    # partial 但仍有 error item：failing 口径必须包含它（不只是 last_status=failed）。
    partial = by_name["Partial GH"]
    assert partial["last_status"] == SOURCE_PARTIAL
    assert partial["error_count"] == 1

    running = by_name["Running Sitemap"]
    assert running["running"] is True
    assert running["last_status"] == SOURCE_RUNNING

    healthy = by_name["Healthy Notion"]
    assert healthy["enabled"] is False
    assert healthy["running"] is False


@pytest.mark.asyncio
async def test_overview_response_has_no_sensitive_fields(api):
    await _seed_health_data(api)
    response = await api.client.get(BASE.format(org_id=ORG1))
    assert response.status_code == 200, response.text
    body = response.json()

    assert set(body.keys()) == {"totals", "sources", "truncated"}
    source_keys = {
        "id",
        "name",
        "source_type",
        "enabled",
        "last_status",
        "last_error",
        "last_synced_at",
        "next_sync_at",
        "item_count",
        "error_count",
        "running",
    }
    for source in body["sources"]:
        assert set(source.keys()) == source_keys
    # 不泄露 URL/凭据/知识库 id（DB 里故意放了 secret 路径）。
    raw = response.text
    assert "https://" not in raw
    assert "secret.example.com" not in raw
    assert "token" not in raw.lower()
    assert "secret_key" not in raw
    assert KB1 not in raw


@pytest.mark.asyncio
async def test_overview_empty_organization_returns_honest_zeros(api):
    api.actor["user"] = api.superuser
    response = await api.client.get(BASE.format(org_id=ORG3))
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["sources"] == []
    assert body["truncated"] is False
    assert body["totals"] == {
        "sources": 0,
        "enabled": 0,
        "failing": 0,
        "error_items": 0,
        "running": 0,
        "due_soon": 0,
    }


# ── 功能门控 / scope / 权限 / 组织隔离 ──────────────────────────────


@pytest.mark.asyncio
async def test_disabled_feature_returns_404(api, monkeypatch):
    """与数据源家族一致：CONNECTOR_ENABLED=false 时端点一律 404。"""
    monkeypatch.setattr(settings, "CONNECTOR_ENABLED", False)
    response = await api.client.get(BASE.format(org_id=ORG1))
    assert response.status_code == 404, response.text


@pytest.mark.asyncio
async def test_overview_requires_knowledge_read_scope(api):
    """受限 dm_ key 缺 knowledge:read scope → 403（与 /knowledge-sources 读端点一致）。"""
    await _seed_health_data(api)
    api.actor["user"] = api.restricted_admin
    response = await api.client.get(BASE.format(org_id=ORG1))
    assert response.status_code == 403, response.text


@pytest.mark.asyncio
async def test_cross_org_non_member_gets_404(api):
    await _seed_health_data(api)

    # 普通成员（非管理员）跨组织：隔离优先 → 404，不泄露组织/源存在性。
    api.actor["user"] = api.member
    forbidden = await api.client.get(BASE.format(org_id=ORG2))
    assert forbidden.status_code == 404, forbidden.text
    assert "Foreign Secret Docs" not in forbidden.text

    # 他组织管理员同样 404。
    api.actor["user"] = api.foreign_admin
    response = await api.client.get(BASE.format(org_id=ORG1))
    assert response.status_code == 404, response.text
    assert "Failing Docs" not in response.text

    # 不存在的组织：超管也 404。
    api.actor["user"] = api.superuser
    missing = await api.client.get(BASE.format(org_id=9999))
    assert missing.status_code == 404, missing.text


@pytest.mark.asyncio
async def test_superuser_aggregation_is_scoped_to_target_org(api):
    await _seed_health_data(api)
    api.actor["user"] = api.superuser
    response = await api.client.get(BASE.format(org_id=ORG2))
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["totals"]["sources"] == 1
    assert [source["name"] for source in body["sources"]] == ["Foreign Secret Docs"]
    assert "Failing Docs" not in response.text


@pytest.mark.asyncio
async def test_overview_requires_view_organization_permission(api):
    await _seed_health_data(api)

    # 同组织普通成员：成员校验通过，但无 VIEW_ORGANIZATION → 403。
    api.actor["user"] = api.member
    response = await api.client.get(BASE.format(org_id=ORG1))
    assert response.status_code == 403, response.text

    # 组织管理员（per-org OrgAdmin 角色含 VIEW_ORGANIZATION）→ 200。
    api.actor["user"] = api.admin
    response = await api.client.get(BASE.format(org_id=ORG1))
    assert response.status_code == 200, response.text
    assert response.json()["totals"]["sources"] == 5


# ── 截断 / N+1 / 只读 ──────────────────────────────────────────────


@pytest.mark.asyncio
async def test_overview_caps_at_100_and_sets_truncated(api):
    now = utcnow()
    async with api.factory() as db:
        db.add_all(
            [
                _source(
                    f"bulk-{idx:03d}",
                    name=f"Bulk {idx:03d}",
                    last_status=SOURCE_SUCCESS,
                    last_synced_at=now - timedelta(minutes=idx + 1),
                )
                for idx in range(105)
            ]
        )
        await db.commit()

    response = await api.client.get(BASE.format(org_id=ORG1))
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["truncated"] is True
    assert len(body["sources"]) == 100
    # totals 仍按全组织聚合，不受 100 条展示上限影响。
    assert body["totals"]["sources"] == 105


@pytest.mark.asyncio
async def test_overview_uses_two_selects_regardless_of_source_count(api):
    async with api.factory() as db:
        db.add_all(
            [
                _source(
                    f"n1-{idx}",
                    name=f"N1 {idx}",
                    last_status=SOURCE_SUCCESS if idx % 2 else SOURCE_FAILED,
                )
                for idx in range(40)
            ]
        )
        db.add_all(
            [
                _item(f"n1-{idx}", j, ITEM_ERROR if j % 3 == 0 else ITEM_ACTIVE)
                for idx in range(40)
                for j in range(5)
            ]
        )
        await db.commit()

    statements: list[str] = []

    def _capture(conn, cursor, statement, parameters, context, executemany):
        if statement.lstrip().upper().startswith("SELECT"):
            statements.append(statement)

    event.listen(api.engine.sync_engine, "before_cursor_execute", _capture)
    try:
        async with api.factory() as db:
            overview = await connector_service.get_health_overview(db, ORG1)
    finally:
        event.remove(api.engine.sync_engine, "before_cursor_execute", _capture)

    assert overview["totals"]["sources"] == 40
    # 固定两条 SELECT：totals 聚合 + top-100 源列表；不随源/条目数量增长。
    assert len(statements) == 2, statements


@pytest.mark.asyncio
async def test_overview_is_read_only_and_never_triggers_sync(api, monkeypatch):
    await _seed_health_data(api)
    triggered: list[str] = []
    monkeypatch.setattr(
        connector_service,
        "start_background_sync",
        lambda *args, **kwargs: triggered.append(str(args[0]) if args else "?"),
    )

    async with api.factory() as db:
        before = (
            await db.execute(
                select(KnowledgeSource.id, KnowledgeSource.last_status, KnowledgeSource.last_error)
                .where(KnowledgeSource.organization_id == ORG1)
                .order_by(KnowledgeSource.id)
            )
        ).all()

    response = await api.client.get(BASE.format(org_id=ORG1))
    assert response.status_code == 200, response.text
    assert triggered == []

    async with api.factory() as db:
        after = (
            await db.execute(
                select(KnowledgeSource.id, KnowledgeSource.last_status, KnowledgeSource.last_error)
                .where(KnowledgeSource.organization_id == ORG1)
                .order_by(KnowledgeSource.id)
            )
        ).all()
    assert [tuple(row) for row in after] == [tuple(row) for row in before]

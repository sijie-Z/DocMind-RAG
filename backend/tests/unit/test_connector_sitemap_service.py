"""批次二十三：sitemap 数据源的创建互斥与发现/对账/裁剪同步测试。"""

from __future__ import annotations

from datetime import timedelta

import pytest
import pytest_asyncio
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

import app.models  # noqa: F401  # 注册全部表供 create_all
import app.services.connector_service as cs_mod
from app.core.database import Base
from app.exceptions import NotFoundError, UnprocessableEntityError
from app.models.document import Document
from app.models.knowledge_base import KnowledgeBase
from app.models.knowledge_source import KnowledgeSource, KnowledgeSourceItem
from app.models.organization import Organization
from app.models.user import User
from app.services.connector_fetch import (
    ConnectorFetchError,
    FetchResult,
    RawFetchResult,
    SITEMAP_CONTENT_TYPES,
)
from app.services.connector_service import connector_service

ORG1 = 1
ORG2 = 2
USER1 = 1
USER2 = 2
KB1 = "kb-1"
KB2 = "kb-2"
SITEMAP_URL = "https://example.com/sitemap.xml"
P1 = "https://example.com/p1"
P2 = "https://example.com/p2"
P3 = "https://example.com/p3"


def _urlset(*locs: str) -> bytes:
    body = "".join(f"<url><loc>{loc}</loc></url>" for loc in locs)
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
        f"{body}</urlset>"
    ).encode()


class FakeRawFetcher:
    def __init__(self, bodies: dict[str, object]) -> None:
        self.bodies = bodies
        self.calls: list[str] = []

    async def fetch_raw(self, url, *, allowed_content_types=SITEMAP_CONTENT_TYPES, max_bytes=None, accept=""):
        self.calls.append(url)
        body = self.bodies[url]
        if isinstance(body, Exception):
            raise body
        assert isinstance(body, bytes)
        return RawFetchResult(
            final_url=url,
            status_code=200,
            etag=None,
            last_modified=None,
            content_type="application/xml",
            body=body,
        )


class FakeFetcher:
    def __init__(self, results: dict[str, object]) -> None:
        self.results = results
        self.calls: list[tuple[str, str | None, str | None]] = []

    async def fetch(self, url: str, *, etag: str | None = None, last_modified: str | None = None) -> FetchResult:
        self.calls.append((url, etag, last_modified))
        result = self.results[url]
        if isinstance(result, Exception):
            raise result
        return result


def _ok(text: str, *, sha: str | None = None, etag: str | None = '"v1"') -> FetchResult:
    import hashlib

    digest = sha or hashlib.sha256(text.encode()).hexdigest()
    return FetchResult(
        final_url="https://example.com/page",
        status_code=200,
        etag=etag,
        last_modified="Wed, 21 Oct 2026 07:28:00 GMT",
        content_type="text/html",
        text=text,
        title="Page",
        sha256=digest,
    )


async def _noop_uploader(object_name: str, data: bytes, content_type: str) -> None:
    return None


async def _noop_processor(document_id: str, job_id: int) -> object:
    return True


class _TrackingSessionContext:
    def __init__(self, factory: TrackingSessionFactory) -> None:
        self._factory = factory
        self._ctx = None

    async def __aenter__(self):
        self._ctx = self._factory.maker()
        session = await self._ctx.__aenter__()
        self._factory.open += 1
        return session

    async def __aexit__(self, *args):
        try:
            return await self._ctx.__aexit__(*args)
        finally:
            self._factory.open -= 1


class TrackingSessionFactory:
    """记录当前打开会话数，用于断言发现/抓取期间不持有 DB 会话。"""

    def __init__(self, maker) -> None:
        self.maker = maker
        self.open = 0

    def __call__(self):
        return _TrackingSessionContext(self)


@pytest_asyncio.fixture
async def factory(monkeypatch):
    cs_mod._claimed_lock_tokens.clear()
    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as db:
        db.add_all(
            [
                User(
                    id=USER1,
                    username="u1",
                    email="u1@example.com",
                    hashed_password="x",
                    organization_id=ORG1,
                    role="user",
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
                Organization(id=ORG1, name="Org1", owner_id=USER1),
                Organization(id=ORG2, name="Org2", owner_id=USER2),
                KnowledgeBase(id=KB1, organization_id=ORG1, name="KB1", created_by=USER1),
                KnowledgeBase(id=KB2, organization_id=ORG2, name="KB2", created_by=USER2),
            ]
        )
        await db.commit()
    monkeypatch.setattr(cs_mod, "AsyncSessionLocal", maker)
    yield maker
    cs_mod._claimed_lock_tokens.clear()
    await engine.dispose()


@pytest_asyncio.fixture
async def audits(monkeypatch):
    calls: list[dict] = []

    async def fake_audit(**kwargs):
        calls.append(kwargs)

    from app.services.audit_service import audit_service

    monkeypatch.setattr(audit_service, "log_activity", fake_audit)
    return calls


async def _create_sitemap_source(factory, *, sitemap_url: str = SITEMAP_URL, **kwargs) -> KnowledgeSource:
    async with factory() as db:
        return await connector_service.create_source(
            db,
            kwargs.pop("org_id", ORG1),
            name=kwargs.pop("name", "Site"),
            knowledge_base_id=kwargs.pop("kb_id", KB1),
            urls=kwargs.pop("urls", []),
            interval_minutes=kwargs.pop("interval", 60),
            enabled=kwargs.pop("enabled", True),
            created_by=kwargs.pop("created_by", USER1),
            source_type="sitemap",
            sitemap_url=sitemap_url,
            **kwargs,
        )


async def _create_url_source(factory, urls: list[str] | None = None) -> KnowledgeSource:
    async with factory() as db:
        return await connector_service.create_source(
            db,
            ORG1,
            name="URLs",
            knowledge_base_id=KB1,
            urls=urls or [P1],
            interval_minutes=60,
            enabled=True,
            created_by=USER1,
        )


async def _items(factory, source_id: str) -> dict[str, KnowledgeSourceItem]:
    async with factory() as db:
        rows = (
            (
                await db.execute(
                    select(KnowledgeSourceItem).where(KnowledgeSourceItem.source_id == source_id)
                )
            )
            .scalars()
            .all()
        )
        return {row.normalized_url: row for row in rows}


async def _source(factory, source_id: str) -> KnowledgeSource:
    async with factory() as db:
        return await db.get(KnowledgeSource, source_id)


async def _sync(source, *, pages: FakeFetcher, sitemap: FakeRawFetcher, **kwargs):
    return await connector_service.sync_source(
        source.id,
        fetcher=pages,
        sitemap_fetcher=sitemap,
        uploader=_noop_uploader,
        processor=_noop_processor,
        **kwargs,
    )


# ── 创建/更新互斥 ──────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_create_sitemap_source_requires_empty_urls_and_valid_sitemap(factory):
    source = await _create_sitemap_source(factory)
    assert source.source_type == "sitemap"
    assert source.sitemap_url == SITEMAP_URL
    assert source.urls == []
    assert (await _items(factory, source.id)) == {}

    with pytest.raises(UnprocessableEntityError) as exc:
        await _create_sitemap_source(factory, urls=[P1])
    assert exc.value.status_code == 422

    with pytest.raises(UnprocessableEntityError):
        await _create_sitemap_source(factory, sitemap_url=None)

    with pytest.raises(UnprocessableEntityError):
        await _create_sitemap_source(factory, sitemap_url="http://169.254.169.254/sitemap.xml")

    with pytest.raises(UnprocessableEntityError):
        await _create_sitemap_source(factory, sitemap_url="ftp://example.com/sitemap.xml")


@pytest.mark.asyncio
async def test_create_sitemap_error_never_echoes_url(factory):
    sensitive = "https://example.com/secret?token=SUPER_SECRET_VALUE"
    # 用非法 scheme 保证进入服务层校验，且错误信息不得回显原始 URL。
    with pytest.raises(UnprocessableEntityError) as exc:
        await _create_sitemap_source(factory, sitemap_url=f"ftp://{sensitive[8:]}")
    assert "SUPER_SECRET_VALUE" not in str(exc.value)
    # 超长同样不回显。
    with pytest.raises(UnprocessableEntityError) as exc2:
        await _create_sitemap_source(factory, sitemap_url="https://example.com/" + "a" * 3000)
    assert "aaaa" not in str(exc2.value)


@pytest.mark.asyncio
async def test_create_url_source_rejects_sitemap_url_and_unknown_type(factory):
    async with factory() as db:
        with pytest.raises(UnprocessableEntityError):
            await connector_service.create_source(
                db,
                ORG1,
                name="Bad",
                knowledge_base_id=KB1,
                urls=[P1],
                interval_minutes=60,
                enabled=True,
                created_by=USER1,
                sitemap_url=SITEMAP_URL,
            )
    async with factory() as db:
        with pytest.raises(UnprocessableEntityError):
            await connector_service.create_source(
                db,
                ORG1,
                name="Bad",
                knowledge_base_id=KB1,
                urls=[P1],
                interval_minutes=60,
                enabled=True,
                created_by=USER1,
                source_type="rss",
            )


@pytest.mark.asyncio
async def test_update_is_type_immutable_and_mutex(factory):
    sitemap_source = await _create_sitemap_source(factory)
    url_source = await _create_url_source(factory)

    async with factory() as db:
        with pytest.raises(UnprocessableEntityError):
            await connector_service.update_source(
                db, ORG1, sitemap_source.id, source_type="url"
            )
        with pytest.raises(UnprocessableEntityError):
            await connector_service.update_source(db, ORG1, url_source.id, source_type="sitemap")
        with pytest.raises(UnprocessableEntityError):
            await connector_service.update_source(
                db, ORG1, sitemap_source.id, urls=["https://example.com/x"]
            )
        with pytest.raises(UnprocessableEntityError):
            await connector_service.update_source(
                db, ORG1, url_source.id, sitemap_url=SITEMAP_URL
            )
        with pytest.raises(UnprocessableEntityError):
            # 显式 null 也不合法：sitemap 源必须有入口。
            await connector_service.update_source(db, ORG1, sitemap_source.id, sitemap_url=None)

    async with factory() as db:
        updated = await connector_service.update_source(
            db, ORG1, sitemap_source.id, sitemap_url="https://example.com/new-sitemap.xml"
        )
        assert updated.sitemap_url == "https://example.com/new-sitemap.xml"
        assert updated.source_type == "sitemap"
        # 同类型显式传入是允许的 no-op。
        same = await connector_service.update_source(
            db, ORG1, sitemap_source.id, source_type="sitemap", name="Renamed"
        )
        assert same.source_type == "sitemap" and same.name == "Renamed"
        # 未提供 sitemap_url 时保持原值。
        assert same.sitemap_url == "https://example.com/new-sitemap.xml"
        # 前端编辑表单会显式携带 urls: []：对 sitemap 源是合法 no-op。
        empty = await connector_service.update_source(db, ORG1, sitemap_source.id, urls=[])
        assert empty.urls == []
        assert empty.sitemap_url == "https://example.com/new-sitemap.xml"


@pytest.mark.asyncio
async def test_cross_org_sitemap_source_not_visible(factory):
    source = await _create_sitemap_source(factory, org_id=ORG2, kb_id=KB2, created_by=USER2)
    async with factory() as db:
        with pytest.raises(NotFoundError):
            await connector_service.get_source(db, ORG1, source.id)


# ── 发现成功：插入 / 增量 / 裁剪 / 恢复 ───────────────────────────


@pytest.mark.asyncio
async def test_first_discovery_inserts_items_and_documents(factory, audits):
    source = await _create_sitemap_source(factory)
    pages = FakeFetcher({P1: _ok("page one"), P2: _ok("page two")})
    sitemap = FakeRawFetcher({SITEMAP_URL: _urlset(P1, P2)})

    outcome = await _sync(source, pages=pages, sitemap=sitemap)
    assert outcome.status == "success"
    assert outcome.ok == 2 and outcome.unchanged == 0 and outcome.failed == 0
    assert outcome.pruned == 0

    items = await _items(factory, source.id)
    assert set(items) == {P1, P2}
    assert all(item.status == "active" and item.document_id for item in items.values())
    async with factory() as db:
        assert (await db.execute(select(func.count(Document.id)))).scalar() == 2
    assert any("下线 0" in str(call.get("detail", "")) for call in audits)


@pytest.mark.asyncio
async def test_second_discovery_unchanged(factory, audits):
    source = await _create_sitemap_source(factory)
    pages = FakeFetcher({P1: _ok("page one"), P2: _ok("page two")})
    sitemap = FakeRawFetcher({SITEMAP_URL: _urlset(P1, P2)})
    await _sync(source, pages=pages, sitemap=sitemap)
    second = await _sync(source, pages=pages, sitemap=sitemap)
    assert second.ok == 2 and second.unchanged == 2 and second.pruned == 0
    async with factory() as db:
        assert (await db.execute(select(func.count(Document.id)))).scalar() == 2


@pytest.mark.asyncio
async def test_removed_page_is_pruned_without_fetch_and_keeps_cursor(factory, audits):
    source = await _create_sitemap_source(factory)
    pages = FakeFetcher({P1: _ok("page one"), P2: _ok("page two")})
    sitemap = FakeRawFetcher({SITEMAP_URL: _urlset(P1, P2)})
    await _sync(source, pages=pages, sitemap=sitemap)
    before = await _items(factory, source.id)
    p2_before = before[P2]
    p2_doc_id = p2_before.document_id
    p2_sha = p2_before.content_sha256
    p2_etag = p2_before.etag

    pages2 = FakeFetcher({P1: _ok("page one")})  # P2 若被抓取会 KeyError
    sitemap2 = FakeRawFetcher({SITEMAP_URL: _urlset(P1)})
    outcome = await _sync(source, pages=pages2, sitemap=sitemap2)
    assert outcome.pruned == 1
    assert outcome.failed == 0
    assert outcome.ok == 1 and outcome.unchanged == 1
    assert [call[0] for call in pages2.calls] == [P1]

    after = await _items(factory, source.id)
    p2 = after[P2]
    assert p2.status == "not_found"
    assert p2.error == "not_in_sitemap"
    assert p2.retry_count == 0
    assert p2.document_id == p2_doc_id
    assert p2.content_sha256 == p2_sha
    assert p2.etag == p2_etag
    # 文档不因下线而删除。
    async with factory() as db:
        assert (await db.execute(select(func.count(Document.id)))).scalar() == 2

    # 再次发现仍不含 P2：已处于裁剪态，不重复计数；仍不抓取。
    pages3 = FakeFetcher({P1: _ok("page one")})
    outcome3 = await _sync(source, pages=pages3, sitemap=sitemap2)
    assert outcome3.pruned == 0
    assert [call[0] for call in pages3.calls] == [P1]
    assert (await _items(factory, source.id))[P2].status == "not_found"


@pytest.mark.asyncio
async def test_restored_page_becomes_active_with_incremental_cursor(factory, audits):
    source = await _create_sitemap_source(factory)
    pages = FakeFetcher({P1: _ok("page one"), P2: _ok("page two")})
    sitemap_two = FakeRawFetcher({SITEMAP_URL: _urlset(P1, P2)})
    await _sync(source, pages=pages, sitemap=sitemap_two)
    old_p2_doc = (await _items(factory, source.id))[P2].document_id

    sitemap_one = FakeRawFetcher({SITEMAP_URL: _urlset(P1)})
    await _sync(source, pages=FakeFetcher({P1: _ok("page one")}), sitemap=sitemap_one)
    assert (await _items(factory, source.id))[P2].status == "not_found"

    # 恢复：同内容 → unchanged，item 回到 active，复用原文档（不新建）。
    restored = await _sync(source, pages=pages, sitemap=sitemap_two)
    assert restored.unchanged == 2 and restored.ok == 2
    item = (await _items(factory, source.id))[P2]
    assert item.status == "active"
    assert item.error is None
    assert item.retry_count == 0
    assert item.document_id == old_p2_doc
    async with factory() as db:
        assert (await db.execute(select(func.count(Document.id)))).scalar() == 2


# ── 发现失败：任何失败都不得裁剪/插入 ──────────────────────────────


async def _seed_two_pages(factory) -> tuple[KnowledgeSource, FakeFetcher, FakeRawFetcher]:
    source = await _create_sitemap_source(factory)
    pages = FakeFetcher({P1: _ok("page one"), P2: _ok("page two")})
    sitemap = FakeRawFetcher({SITEMAP_URL: _urlset(P1, P2)})
    await _sync(source, pages=pages, sitemap=sitemap)
    return source, pages, sitemap


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure",
    [
        ConnectorFetchError("http_404", "目标返回 404", status_code=404, not_found=True),
        ConnectorFetchError("timeout", "抓取总时长超限"),
        ConnectorFetchError("sitemap_parse", "sitemap XML 解析失败"),
        ConnectorFetchError("sitemap_empty", "sitemap 未发现有效页面"),
    ],
)
async def test_discovery_failure_leaves_items_untouched(factory, audits, failure):
    source, _pages, _sitemap = await _seed_two_pages(factory)
    before = {
        url: (item.status, item.document_id, item.content_sha256, item.retry_count)
        for url, item in (await _items(factory, source.id)).items()
    }
    failing = FakeRawFetcher({SITEMAP_URL: failure})
    never = FakeFetcher({})  # 任何页面抓取都视为违规

    outcome = await _sync(source, pages=never, sitemap=failing)
    assert outcome.status == "failed"
    assert outcome.skipped_reason == "discovery_failed"
    assert outcome.failed == 0 and outcome.ok == 0 and outcome.unchanged == 0
    assert outcome.pruned == 0
    assert failure.code in outcome.errors
    assert never.calls == []

    after = {
        url: (item.status, item.document_id, item.content_sha256, item.retry_count)
        for url, item in (await _items(factory, source.id)).items()
    }
    assert after == before
    stored = await _source(factory, source.id)
    assert stored.last_status == "failed"
    assert failure.code in (stored.last_error or "")
    assert stored.next_sync_at is not None


@pytest.mark.asyncio
async def test_too_many_pages_failure_does_not_prune(factory, audits, monkeypatch):
    from app.core.config import settings

    source, _pages, _sitemap = await _seed_two_pages(factory)
    before = {
        url: item.status for url, item in (await _items(factory, source.id)).items()
    }
    monkeypatch.setattr(settings, "CONNECTOR_SITEMAP_MAX_PAGES", 2)
    sitemap = FakeRawFetcher({SITEMAP_URL: _urlset(P1, P2, P3)})
    never = FakeFetcher({})

    outcome = await _sync(source, pages=never, sitemap=sitemap)
    assert outcome.status == "failed"
    assert "sitemap_too_many_pages" in outcome.errors
    assert outcome.pruned == 0
    assert never.calls == []
    assert {url: item.status for url, item in (await _items(factory, source.id)).items()} == before


@pytest.mark.asyncio
async def test_empty_sitemap_failure_does_not_prune_everything(factory, audits):
    source, _pages, _sitemap = await _seed_two_pages(factory)
    empty = FakeRawFetcher({SITEMAP_URL: _urlset()})
    outcome = await _sync(source, pages=FakeFetcher({}), sitemap=empty)
    assert outcome.status == "failed"
    assert "sitemap_empty" in outcome.errors
    items = await _items(factory, source.id)
    assert {item.status for item in items.values()} == {"active"}


@pytest.mark.asyncio
async def test_lock_lost_during_discovery_skips_without_changes(factory, audits):
    source = await _create_sitemap_source(factory)
    stolen: list[str] = []

    class StealingRawFetcher(FakeRawFetcher):
        async def fetch_raw(self, url, **kwargs):
            token = await cs_mod.claim_source(
                source.id,
                ttl_seconds=60,
                now=cs_mod.utcnow() + timedelta(days=1),
                session_factory=factory,
            )
            assert token is not None
            stolen.append(token)
            return await super().fetch_raw(url, **kwargs)

    sitemap = StealingRawFetcher({SITEMAP_URL: _urlset(P1)})
    outcome = await _sync(source, pages=FakeFetcher({}), sitemap=sitemap)
    assert outcome.status == "skipped" and outcome.skipped_reason == "lock_lost"
    assert (await _items(factory, source.id)) == {}
    stored = await _source(factory, source.id)
    assert stored.sync_lock_token == stolen[0]


@pytest.mark.asyncio
async def test_discovery_and_fetches_run_without_open_db_session(factory, audits, monkeypatch):
    source = await _create_sitemap_source(factory)
    tracker = TrackingSessionFactory(factory)
    monkeypatch.setattr(cs_mod, "AsyncSessionLocal", tracker)

    class SessionAwareRawFetcher(FakeRawFetcher):
        async def fetch_raw(self, url, **kwargs):
            assert tracker.open == 0, f"sitemap 发现期间持有 {tracker.open} 个 DB 会话"
            return await super().fetch_raw(url, **kwargs)

    class SessionAwareFetcher(FakeFetcher):
        async def fetch(self, url, *, etag=None, last_modified=None):
            assert tracker.open == 0, f"页面抓取期间持有 {tracker.open} 个 DB 会话"
            return await super().fetch(url, etag=etag, last_modified=last_modified)

    outcome = await _sync(
        source,
        pages=SessionAwareFetcher({P1: _ok("page one")}),
        sitemap=SessionAwareRawFetcher({SITEMAP_URL: _urlset(P1)}),
    )
    assert outcome.ok == 1
    assert tracker.open == 0


# ── 对账事务：IntegrityError 回滚重试一次 ───────────────────────────


class _FlakyCommitSession:
    def __init__(self, session, *, fail: bool) -> None:
        self._session = session
        self._fail = fail

    def __getattr__(self, name):
        return getattr(self._session, name)

    async def commit(self):
        if self._fail:
            from sqlalchemy.exc import IntegrityError

            raise IntegrityError("INSERT", {}, Exception("Duplicate entry"))
        return await self._session.commit()


class _FlakyCommitContext:
    def __init__(self, factory: FlakyCommitFactory) -> None:
        self._factory = factory
        self._ctx = None

    async def __aenter__(self):
        self._ctx = self._factory.maker()
        session = await self._ctx.__aenter__()
        self._factory.calls += 1
        return _FlakyCommitSession(session, fail=self._factory.calls <= self._factory.fail_first)

    async def __aexit__(self, *args):
        return await self._ctx.__aexit__(*args)


class FlakyCommitFactory:
    def __init__(self, maker, *, fail_first: int) -> None:
        self.maker = maker
        self.fail_first = fail_first
        self.calls = 0

    def __call__(self):
        return _FlakyCommitContext(self)


@pytest.mark.asyncio
async def test_reconcile_retries_once_after_integrity_error(factory, monkeypatch):
    source = await _create_sitemap_source(factory)
    token = await cs_mod.claim_source(source.id, ttl_seconds=300, session_factory=factory)
    assert token
    flaky = FlakyCommitFactory(factory, fail_first=1)
    monkeypatch.setattr(cs_mod, "AsyncSessionLocal", flaky)

    result = await connector_service._reconcile_sitemap_items(
        source.id, token, [P1, P2], expected_sitemap_url=SITEMAP_URL
    )
    assert result.error_code is None and result.skipped_reason is None
    assert [snapshot.normalized_url for snapshot in result.snapshots] == [P1, P2]
    assert flaky.calls == 2
    assert set(await _items(factory, source.id)) == {P1, P2}


@pytest.mark.asyncio
async def test_reconcile_persistent_integrity_error_leaves_items_unchanged(factory, monkeypatch):
    source = await _create_sitemap_source(factory)
    token = await cs_mod.claim_source(source.id, ttl_seconds=300, session_factory=factory)
    assert token
    flaky = FlakyCommitFactory(factory, fail_first=2)
    monkeypatch.setattr(cs_mod, "AsyncSessionLocal", flaky)

    result = await connector_service._reconcile_sitemap_items(
        source.id, token, [P1], expected_sitemap_url=SITEMAP_URL
    )
    assert result.error_code == "sitemap_reconcile_conflict"
    assert result.snapshots == []
    assert flaky.calls == 2
    assert (await _items(factory, source.id)) == {}


@pytest.mark.asyncio
async def test_reconcile_rejects_stale_sitemap_url(factory):
    source = await _create_sitemap_source(factory)
    token = await cs_mod.claim_source(source.id, ttl_seconds=300, session_factory=factory)
    assert token
    result = await connector_service._reconcile_sitemap_items(
        source.id, token, [P1], expected_sitemap_url="https://example.com/old.xml"
    )
    assert result.skipped_reason == "source_changed"
    assert (await _items(factory, source.id)) == {}
    # 并发修改导致本轮不应用时必须落可观测失败终态，不能停在 running。
    stored = await _source(factory, source.id)
    assert stored.last_status == "failed"
    assert stored.last_status != "running"
    assert "发现期间被修改" in (stored.last_error or "")


@pytest.mark.asyncio
async def test_removed_item_already_not_found_via_404_not_counted_as_pruned(factory, audits):
    """active → 404(not_found/http_404) → 从 sitemap 移除：不算新增裁剪。"""
    source = await _create_sitemap_source(factory)
    pages = FakeFetcher({P1: _ok("page one"), P2: _ok("page two")})
    sitemap_two = FakeRawFetcher({SITEMAP_URL: _urlset(P1, P2)})
    await _sync(source, pages=pages, sitemap=sitemap_two)

    not_found = ConnectorFetchError("http_404", "目标返回 404", status_code=404, not_found=True)
    second = await _sync(
        source,
        pages=FakeFetcher({P1: _ok("page one"), P2: not_found}),
        sitemap=FakeRawFetcher({SITEMAP_URL: _urlset(P1, P2)}),
    )
    assert second.failed == 1
    p2 = (await _items(factory, source.id))[P2]
    assert p2.status == "not_found" and "http_404" in (p2.error or "")

    pages_third = FakeFetcher({P1: _ok("page one")})
    third = await _sync(
        source,
        pages=pages_third,
        sitemap=FakeRawFetcher({SITEMAP_URL: _urlset(P1)}),
    )
    assert third.pruned == 0
    assert [call[0] for call in pages_third.calls] == [P1]
    p2 = (await _items(factory, source.id))[P2]
    assert p2.status == "not_found"
    assert p2.error == "not_in_sitemap"


@pytest.mark.asyncio
async def test_pruned_items_not_counted_in_ok_unchanged_failed(factory, audits):
    """一次同步里同时出现「未变化 / 失败 / 下线」：三种计数互不串味。"""
    source = await _create_sitemap_source(factory)
    pages = FakeFetcher({P1: _ok("page one"), P2: _ok("page two")})
    sitemap_two = FakeRawFetcher({SITEMAP_URL: _urlset(P1, P2)})
    await _sync(source, pages=pages, sitemap=sitemap_two)

    not_found = ConnectorFetchError("http_404", "目标返回 404", status_code=404, not_found=True)
    pages_mixed = FakeFetcher({P1: _ok("page one"), P3: not_found})
    sitemap_mixed = FakeRawFetcher({SITEMAP_URL: _urlset(P1, P3)})
    outcome = await _sync(source, pages=pages_mixed, sitemap=sitemap_mixed)

    assert outcome.pruned == 1  # P2 下线，不进入 ok/unchanged/failed
    assert outcome.ok == 1 and outcome.unchanged == 1  # P1 未变化
    assert outcome.failed == 1  # P3 抓取失败
    assert outcome.status == "partial"
    assert [call[0] for call in pages_mixed.calls] == [P1, P3]  # P2 本轮不抓取

    items = await _items(factory, source.id)
    assert items[P2].status == "not_found" and items[P2].error == "not_in_sitemap"
    assert items[P3].status == "not_found" and items[P3].error == "http_404: 目标返回 404"
    assert items[P1].status == "active"


@pytest.mark.asyncio
async def test_url_source_sync_never_uses_sitemap_fetcher(factory, audits):
    source = await _create_url_source(factory, urls=[P1])
    pages = FakeFetcher({P1: _ok("page one")})
    sitemap = FakeRawFetcher({})  # 调用即 KeyError

    outcome = await connector_service.sync_source(
        source.id,
        fetcher=pages,
        sitemap_fetcher=sitemap,
        uploader=_noop_uploader,
        processor=_noop_processor,
    )
    assert outcome.ok == 1
    assert sitemap.calls == []


@pytest.mark.asyncio
async def test_prune_keeps_item_hash_unique_and_no_duplicate_insert(factory, audits):
    """重复 URL 的 sitemap 只产生一条 item（url_hash 唯一键）。"""
    source = await _create_sitemap_source(factory)
    sitemap = FakeRawFetcher({SITEMAP_URL: _urlset(P1, P1, P1)})
    pages = FakeFetcher({P1: _ok("page one")})
    outcome = await _sync(source, pages=pages, sitemap=sitemap)
    assert outcome.ok == 1
    assert len(pages.calls) == 1
    async with factory() as db:
        assert (
            await db.execute(
                select(func.count(KnowledgeSourceItem.id)).where(
                    KnowledgeSourceItem.source_id == source.id
                )
            )
        ).scalar() == 1


# ── 审计不含 URL ────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_sitemap_sync_audit_never_contains_urls(factory, audits):
    source = await _create_sitemap_source(factory)
    await _sync(
        source,
        pages=FakeFetcher({P1: _ok("page one")}),
        sitemap=FakeRawFetcher({SITEMAP_URL: _urlset(P1)}),
    )
    for call in audits:
        serialized = " ".join(f"{key}={value}" for key, value in call.items() if key != "db")
        assert "example.com" not in serialized

"""URL/网站连接器服务测试（批次二十）：增量、去重、404、暂停/停用、领取。"""

from __future__ import annotations

import asyncio
from datetime import timedelta

import pytest
import pytest_asyncio
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

import app.models  # noqa: F401  # 注册全部表供 create_all
import app.services.connector_service as cs_mod
from app.core.database import Base
from app.exceptions import ConflictError, NotFoundError, ValidationError
from app.models.document import Document, DocumentStatus, DocumentType
from app.models.knowledge_base import KnowledgeBase
from app.models.knowledge_job import KnowledgeProcessingJob
from app.models.knowledge_source import KnowledgeSource, KnowledgeSourceItem
from app.models.organization import Organization
from app.models.user import User
from app.services.connector_fetch import ConnectorFetchError, FetchResult
from app.services.connector_service import claim_due_sources, connector_service

ORG1 = 1
ORG2 = 2
USER1 = 1
USER2 = 2
KB1 = "kb-1"
KB2 = "kb-2"
KB3 = "kb-3"


class FakeFetcher:
    def __init__(self, results: dict[str, object]) -> None:
        self.results = results
        self.calls: list[tuple[str, str | None, str | None]] = []

    async def fetch(
        self, url: str, *, etag: str | None = None, last_modified: str | None = None
    ) -> FetchResult:
        self.calls.append((url, etag, last_modified))
        result = self.results[url]
        if isinstance(result, Exception):
            raise result
        return result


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
    """记录当前打开会话数，用于断言抓取/上传期间不持有 DB 会话。"""

    def __init__(self, maker) -> None:
        self.maker = maker
        self.open = 0

    def __call__(self):
        return _TrackingSessionContext(self)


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


def _not_modified() -> FetchResult:
    return FetchResult(
        final_url="https://example.com/page",
        status_code=304,
        etag='"v1"',
        last_modified="Wed, 21 Oct 2026 07:28:00 GMT",
        content_type=None,
        text=None,
        title=None,
        sha256=None,
        not_modified=True,
    )


@pytest_asyncio.fixture
async def factory(monkeypatch):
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
                KnowledgeBase(id=KB3, organization_id=ORG1, name="KB3", created_by=USER1),
                KnowledgeBase(id=KB2, organization_id=ORG2, name="KB2", created_by=USER2),
            ]
        )
        await db.commit()
    monkeypatch.setattr(cs_mod, "AsyncSessionLocal", maker)
    yield maker
    await engine.dispose()


@pytest_asyncio.fixture
async def audits(monkeypatch):
    calls: list[dict] = []

    async def fake_audit(**kwargs):
        calls.append(kwargs)

    from app.services.audit_service import audit_service

    monkeypatch.setattr(audit_service, "log_activity", fake_audit)
    return calls


async def _create_source(
    factory,
    *,
    urls: list[str] | None = None,
    enabled: bool = True,
    interval: int = 60,
    created_by: int = USER1,
    kb_id: str = KB1,
    org_id: int = ORG1,
) -> KnowledgeSource:
    async with factory() as db:
        return await connector_service.create_source(
            db,
            org_id,
            name="Source",
            knowledge_base_id=kb_id,
            urls=urls or ["https://example.com/page"],
            interval_minutes=interval,
            enabled=enabled,
            created_by=created_by,
        )


# ── CRUD / 校验 ────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_create_dedupes_normalizes_and_sets_next_sync(factory):
    source = await _create_source(
        factory,
        urls=[
            "https://example.com/a#frag",
            "HTTPS://EXAMPLE.COM:443/a",
            "https://example.com/b",
        ],
    )
    assert source.urls == ["https://example.com/a", "https://example.com/b"]
    assert source.next_sync_at is not None
    async with factory() as db:
        items = (
            (
                await db.execute(
                    select(KnowledgeSourceItem).where(KnowledgeSourceItem.source_id == source.id)
                )
            )
            .scalars()
            .all()
        )
        assert {item.normalized_url for item in items} == set(source.urls)


@pytest.mark.asyncio
async def test_create_rejects_too_many_urls_and_short_interval(factory, monkeypatch):
    from app.core.config import settings

    monkeypatch.setattr(settings, "CONNECTOR_MAX_URLS_PER_SOURCE", 2)
    with pytest.raises(ValidationError):
        await _create_source(
            factory,
            urls=["https://a.example.com/", "https://b.example.com/", "https://c.example.com/"],
        )
    with pytest.raises(ValidationError):
        await _create_source(factory, interval=10)


@pytest.mark.asyncio
async def test_create_rejects_cross_org_knowledge_base(factory):
    with pytest.raises(NotFoundError):
        await _create_source(factory, kb_id=KB2, org_id=ORG1)


@pytest.mark.asyncio
async def test_get_source_is_org_scoped(factory):
    source = await _create_source(factory)
    async with factory() as db:
        with pytest.raises(NotFoundError):
            await connector_service.get_source(db, ORG2, source.id)


@pytest.mark.asyncio
async def test_update_urls_syncs_items_and_pause_clears_schedule(factory):
    source = await _create_source(factory, urls=["https://example.com/a", "https://example.com/b"])
    async with factory() as db:
        updated = await connector_service.update_source(
            db,
            ORG1,
            source.id,
            urls=["https://example.com/b", "https://example.com/c"],
            enabled=False,
        )
        assert updated.urls == ["https://example.com/b", "https://example.com/c"]
        assert updated.enabled is False and updated.next_sync_at is None
        items = (
            (
                await db.execute(
                    select(KnowledgeSourceItem.normalized_url).where(
                        KnowledgeSourceItem.source_id == source.id
                    )
                )
            )
            .scalars()
            .all()
        )
        assert set(items) == {"https://example.com/b", "https://example.com/c"}


# ── 同步/增量 ─────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_sync_success_creates_document_and_job_after_fetch(factory, audits):
    source = await _create_source(factory)
    uploads: list[tuple[str, bytes, str]] = []
    processed: list[tuple[str, int]] = []

    async def uploader(object_name, data, content_type):
        uploads.append((object_name, data, content_type))

    async def processor(document_id, job_id):
        processed.append((document_id, job_id))

    fetcher = FakeFetcher({"https://example.com/page": _ok("Hello connector")})
    outcome = await connector_service.sync_source(
        source.id, fetcher=fetcher, uploader=uploader, processor=processor, advance_schedule=False
    )
    assert outcome.status == "success" and outcome.ok == 1 and outcome.failed == 0
    assert len(uploads) == 1 and uploads[0][1] == b"Hello connector"
    # 文档处理是后台 task；让事件循环跑一轮再断言。
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert len(processed) == 1

    async with factory() as db:
        docs = (await db.execute(select(Document))).scalars().all()
        jobs = (await db.execute(select(KnowledgeProcessingJob))).scalars().all()
        item = (await db.execute(select(KnowledgeSourceItem))).scalar_one()
        assert len(docs) == 1 and len(jobs) == 1
        doc = docs[0]
        assert doc.organization_id == ORG1 and doc.knowledge_base_id == KB1
        assert doc.uploaded_by == USER1
        assert doc.file_type == DocumentType.TXT
        assert doc.status == DocumentStatus.PENDING
        assert doc.file_path.startswith(f"connector/{ORG1}/")
        assert jobs[0].trigger_type == "connector"
        assert jobs[0].local_fallback is True
        assert item.document_id == doc.id
        assert item.content_sha256

    assert audits and audits[-1]["action"] == "connector_sync"
    assert "example.com" not in (audits[-1]["detail"] or "")


@pytest.mark.asyncio
async def test_repeat_sync_same_sha_creates_no_new_document(factory, audits):
    source = await _create_source(factory)
    result = _ok("Stable content")
    fetcher = FakeFetcher({"https://example.com/page": result})
    await connector_service.sync_source(
        source.id, fetcher=fetcher, uploader=_noop_uploader, processor=_noop_processor
    )
    second = await connector_service.sync_source(
        source.id, fetcher=fetcher, uploader=_noop_uploader, processor=_noop_processor
    )
    assert second.unchanged == 1 and second.ok == 1
    async with factory() as db:
        count = (await db.execute(select(func.count(Document.id)))).scalar()
        assert count == 1


@pytest.mark.asyncio
async def test_etag_304_creates_no_document(factory, audits):
    source = await _create_source(factory)
    await connector_service.sync_source(
        source.id,
        fetcher=FakeFetcher({"https://example.com/page": _ok("v1")}),
        uploader=_noop_uploader,
        processor=_noop_processor,
    )
    fetcher = FakeFetcher({"https://example.com/page": _not_modified()})
    outcome = await connector_service.sync_source(
        source.id, fetcher=fetcher, uploader=_noop_uploader, processor=_noop_processor
    )
    assert outcome.unchanged == 1
    assert fetcher.calls[0][1] == '"v1"'  # 条件 GET 带上了上轮 ETag
    assert fetcher.calls[0][2] == "Wed, 21 Oct 2026 07:28:00 GMT"
    async with factory() as db:
        assert (await db.execute(select(func.count(Document.id)))).scalar() == 1


@pytest.mark.asyncio
async def test_304_without_existing_document_fails_and_clears_cursor(factory, audits):
    """无条件首次抓取却 304：记错并清游标，避免该 URL 永远没有文档。"""
    source = await _create_source(factory)
    async with factory() as db:
        item = (await db.execute(select(KnowledgeSourceItem))).scalar_one()
        item.etag = '"stale"'
        await db.commit()
    outcome = await connector_service.sync_source(
        source.id,
        fetcher=FakeFetcher({"https://example.com/page": _not_modified()}),
        uploader=_noop_uploader,
        processor=_noop_processor,
    )
    assert outcome.failed == 1
    async with factory() as db:
        item = (await db.execute(select(KnowledgeSourceItem))).scalar_one()
        assert item.status == "error" and "unexpected_304" in (item.error or "")
        assert item.etag is None and item.last_modified is None


@pytest.mark.asyncio
async def test_m26_sync_audit_never_contains_extracted_body(factory, audits):
    """同步审计只记计数/状态，绝不写抽取正文。"""
    marker = "SECRET_CONNECTOR_BODY_MARKER_9f3"
    source = await _create_source(factory)
    await connector_service.sync_source(
        source.id,
        fetcher=FakeFetcher({"https://example.com/page": _ok(f"before {marker} after")}),
        uploader=_noop_uploader,
        processor=_noop_processor,
    )
    assert audits
    for call in audits:
        serialized = " ".join(f"{key}={value}" for key, value in call.items() if key != "db")
        assert marker not in serialized


@pytest.mark.asyncio
async def test_m09_extracted_text_over_limit_rejected_before_document(factory, audits, monkeypatch):
    """抽取后的正文仍受 CONNECTOR_MAX_BYTES 约束：超限拒绝且不建文档/不落对象。"""
    from app.core.config import settings

    monkeypatch.setattr(settings, "CONNECTOR_MAX_BYTES", 10)
    source = await _create_source(factory)
    uploads: list[tuple[str, bytes, str]] = []

    async def uploader(object_name, data, content_type):
        uploads.append((object_name, data, content_type))

    outcome = await connector_service.sync_source(
        source.id,
        fetcher=FakeFetcher({"https://example.com/page": _ok("X" * 64)}),
        uploader=uploader,
        processor=_noop_processor,
    )
    assert outcome.failed == 1
    assert uploads == []
    async with factory() as db:
        assert (await db.execute(select(func.count(Document.id)))).scalar() == 0
        assert (await db.execute(select(func.count(KnowledgeProcessingJob.id)))).scalar() == 0
        item = (await db.execute(select(KnowledgeSourceItem))).scalar_one()
        assert item.status == "error"
        assert "too_large" in (item.error or "")


@pytest.mark.asyncio
async def test_create_and_update_catch_integrity_error_as_conflict(factory, audits, monkeypatch):
    """唯一键并发冲突（1062→IntegrityError）必须映射为 409，而不是 500。"""
    from sqlalchemy.exc import IntegrityError
    from sqlalchemy.ext.asyncio import AsyncSession

    async def _boom(_self):
        raise IntegrityError("INSERT", {}, Exception("Duplicate entry"))

    source = await _create_source(factory)
    monkeypatch.setattr(AsyncSession, "commit", _boom)
    with pytest.raises(ConflictError):
        await _create_source(factory)
    with pytest.raises(ConflictError):
        async with factory() as db:
            await connector_service.update_source(
                db, ORG1, source.id, urls=["https://example.com/new"]
            )


@pytest.mark.asyncio
async def test_kb_change_forces_refetch_and_new_document(factory, audits):
    """source 改挂 KB3 后，同内容不得命中 unchanged；新库必须拿到新文档。"""
    source = await _create_source(factory)
    fetcher = FakeFetcher({"https://example.com/page": _ok("Same content")})
    await connector_service.sync_source(
        source.id, fetcher=fetcher, uploader=_noop_uploader, processor=_noop_processor
    )
    async with factory() as db:
        old_doc_id = (await db.execute(select(Document.id))).scalar_one()
        await connector_service.update_source(db, ORG1, source.id, knowledge_base_id=KB3)

    outcome = await connector_service.sync_source(
        source.id, fetcher=fetcher, uploader=_noop_uploader, processor=_noop_processor
    )
    assert outcome.ok == 1 and outcome.unchanged == 0
    async with factory() as db:
        docs = (await db.execute(select(Document))).scalars().all()
        item = (await db.execute(select(KnowledgeSourceItem))).scalar_one()
        assert len(docs) == 2
        new_doc = next(doc for doc in docs if doc.id != old_doc_id)
        assert new_doc.knowledge_base_id == KB3
        assert item.document_id == new_doc.id
        assert item.etag and item.content_sha256


@pytest.mark.asyncio
async def test_changed_content_creates_exactly_one_new_version(factory, audits):
    source = await _create_source(factory)
    await connector_service.sync_source(
        source.id,
        fetcher=FakeFetcher({"https://example.com/page": _ok("v1")}),
        uploader=_noop_uploader,
        processor=_noop_processor,
    )
    async with factory() as db:
        first_doc_id = (await db.execute(select(Document.id))).scalar_one()
    second = await connector_service.sync_source(
        source.id,
        fetcher=FakeFetcher({"https://example.com/page": _ok("v2 changed")}),
        uploader=_noop_uploader,
        processor=_noop_processor,
    )
    assert second.ok == 1 and second.unchanged == 0
    async with factory() as db:
        docs = (await db.execute(select(Document))).scalars().all()
        item = (await db.execute(select(KnowledgeSourceItem))).scalar_one()
        assert len(docs) == 2
        # item 指向新版本，旧版本保留
        assert item.document_id != first_doc_id
        assert item.document_id in {doc.id for doc in docs}


@pytest.mark.asyncio
async def test_404_keeps_old_document_and_marks_item_error(factory, audits):
    source = await _create_source(factory)
    await connector_service.sync_source(
        source.id,
        fetcher=FakeFetcher({"https://example.com/page": _ok("v1")}),
        uploader=_noop_uploader,
        processor=_noop_processor,
    )
    not_found = ConnectorFetchError("http_404", "目标返回 404", status_code=404, not_found=True)
    outcome = await connector_service.sync_source(
        source.id,
        fetcher=FakeFetcher({"https://example.com/page": not_found}),
        uploader=_noop_uploader,
        processor=_noop_processor,
    )
    assert outcome.failed == 1 and outcome.status == "failed"
    async with factory() as db:
        item = (await db.execute(select(KnowledgeSourceItem))).scalar_one()
        src = await db.get(KnowledgeSource, source.id)
        assert item.status == "not_found" and item.error
        assert item.document_id is not None
        assert src.last_status == "failed" and src.last_error
        assert (await db.execute(select(func.count(Document.id)))).scalar() == 1


@pytest.mark.asyncio
async def test_upload_failure_leaves_no_document(factory, audits):
    source = await _create_source(factory)

    async def broken_uploader(object_name, data, content_type):
        raise RuntimeError("minio down")

    outcome = await connector_service.sync_source(
        source.id,
        fetcher=FakeFetcher({"https://example.com/page": _ok("v1")}),
        uploader=broken_uploader,
        processor=_noop_processor,
    )
    assert outcome.failed == 1
    async with factory() as db:
        assert (await db.execute(select(func.count(Document.id)))).scalar() == 0
        assert (await db.execute(select(func.count(KnowledgeProcessingJob.id)))).scalar() == 0
        item = (await db.execute(select(KnowledgeSourceItem))).scalar_one()
        assert item.status == "error" and item.document_id is None


@pytest.mark.asyncio
async def test_e2e_document_creation_with_fake_uploader_and_processor(factory, audits):
    """链路：抓取 → fake 上传 → 真实 Document/Job 行 → fake processor 收到同一对 id。

    真实 MinIO/ES 未跑：uploader 与 processor 为测试替身；DB 为真实 SQLite 行。
    """
    source = await _create_source(factory)
    uploads: list[tuple[str, bytes]] = []
    processed: list[tuple[str, int, str, str]] = []

    async def uploader(object_name, data, content_type):
        uploads.append((object_name, data))

    async def processor(document_id, job_id):
        async with factory() as db:
            doc = await db.get(Document, document_id)
            job = await db.get(KnowledgeProcessingJob, job_id)
            assert doc is not None and job is not None
            processed.append((document_id, job_id, doc.knowledge_base_id, job.trigger_type))

    outcome = await connector_service.sync_source(
        source.id,
        fetcher=FakeFetcher({"https://example.com/page": _ok("E2E body")}),
        uploader=uploader,
        processor=processor,
    )
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert outcome.ok == 1
    assert uploads and uploads[0][1] == b"E2E body"
    async with factory() as db:
        doc = (await db.execute(select(Document))).scalar_one()
        job = (await db.execute(select(KnowledgeProcessingJob))).scalar_one()
    assert processed == [(doc.id, job.id, KB1, "connector")]


@pytest.mark.asyncio
async def test_fetch_and_upload_run_without_open_db_session(factory, audits, monkeypatch):
    """抓取/上传阶段不得持有 DB 会话；落库阶段才短事务打开。"""
    source = await _create_source(factory)
    tracker = TrackingSessionFactory(factory)
    monkeypatch.setattr(cs_mod, "AsyncSessionLocal", tracker)

    class SessionAwareFetcher(FakeFetcher):
        async def fetch(self, url, *, etag=None, last_modified=None):
            assert tracker.open == 0, f"抓取期间持有 {tracker.open} 个 DB 会话"
            return await super().fetch(url, etag=etag, last_modified=last_modified)

    async def uploader(object_name, data, content_type):
        assert tracker.open == 0, f"上传期间持有 {tracker.open} 个 DB 会话"

    outcome = await connector_service.sync_source(
        source.id,
        fetcher=SessionAwareFetcher({"https://example.com/page": _ok("no-db-body")}),
        uploader=uploader,
        processor=_noop_processor,
    )
    assert outcome.ok == 1
    assert tracker.open == 0


# ── 暂停/停用 ─────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_disabled_source_is_not_synced(factory, audits):
    source = await _create_source(factory, enabled=False)
    fetcher = FakeFetcher({"https://example.com/page": _ok("v1")})
    outcome = await connector_service.sync_source(
        source.id, fetcher=fetcher, uploader=_noop_uploader, processor=_noop_processor
    )
    assert outcome.status == "skipped" and outcome.skipped_reason == "disabled"
    assert fetcher.calls == []


@pytest.mark.asyncio
async def test_creator_inactive_stops_and_disables_source(factory, audits):
    source = await _create_source(factory)
    async with factory() as db:
        user = await db.get(User, USER1)
        user.is_active = False
        await db.commit()
    fetcher = FakeFetcher({"https://example.com/page": _ok("v1")})
    outcome = await connector_service.sync_source(
        source.id, fetcher=fetcher, uploader=_noop_uploader, processor=_noop_processor
    )
    assert outcome.status == "skipped" and outcome.skipped_reason == "creator_inactive"
    assert fetcher.calls == []
    async with factory() as db:
        src = await db.get(KnowledgeSource, source.id)
        assert src.enabled is False and src.next_sync_at is None
        assert src.last_status == "failed" and "创建者已停用" in (src.last_error or "")


@pytest.mark.asyncio
async def test_claim_due_excludes_disabled_and_inactive_creator(factory):
    due_time = cs_mod.utcnow() - timedelta(minutes=1)
    active = await _create_source(factory)
    disabled = await _create_source(factory, enabled=False)
    inactive = await _create_source(factory, created_by=USER2, kb_id=KB2, org_id=ORG2)
    async with factory() as db:
        for source in (active, disabled, inactive):
            src = await db.get(KnowledgeSource, source.id)
            src.next_sync_at = due_time
        user2 = await db.get(User, USER2)
        user2.is_active = False
        await db.commit()

    claimed = await claim_due_sources(cs_mod.utcnow(), limit=10, session_factory=factory)
    assert claimed == [active.id]
    async with factory() as db:
        got_active = await db.get(KnowledgeSource, active.id)
        got_disabled = await db.get(KnowledgeSource, disabled.id)
        got_inactive = await db.get(KnowledgeSource, inactive.id)
        assert got_active.next_sync_at is not None and got_active.next_sync_at > cs_mod.utcnow()
        # 已暂停的源不参与领取；其 next_sync 由暂停语义负责（此处直接改库未清，
        # 断言它没有被领取/推进即可）。
        assert got_disabled.next_sync_at == due_time
        assert got_inactive.enabled is False and got_inactive.next_sync_at is None
        assert got_inactive.last_status == "failed"


# ── 测试替身 ──────────────────────────────────────────────────────


async def _noop_uploader(object_name: str, data: bytes, content_type: str) -> None:
    return None


async def _noop_processor(document_id: str, job_id: int) -> object:
    return True

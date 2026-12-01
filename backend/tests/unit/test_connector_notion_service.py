"""批次二十九：Notion 数据源服务层（创建/更新校验、发现对账、增量、保密）。

SQLite in-memory + fake Notion 客户端；不发起真实网络。
"""

from __future__ import annotations

import hashlib

import pytest
import pytest_asyncio
from cryptography.fernet import Fernet
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

import app.models  # noqa: F401  # 注册全部表供 create_all
import app.services.connector_service as cs_mod
from app.core.config import settings
from app.core.database import Base
from app.exceptions import NotFoundError, UnprocessableEntityError
from app.models.document import Document
from app.models.knowledge_base import KnowledgeBase
from app.models.knowledge_source import KnowledgeSource, KnowledgeSourceItem
from app.models.organization import Organization
from app.models.user import User
from app.services.connector_fetch import ConnectorFetchError
from app.services.connector_notion import NotionPage, notion_item_url
from app.services.connector_service import connector_service
from app.services.webhook_service import decrypt_secret, encrypt_secret

ORG1 = 1
ORG2 = 2
USER1 = 1
USER2 = 2
KB1 = "kb-1"
KB2 = "kb-2"
TOKEN = "ntn_SERVICE_TEST_SECRET_TOKEN"
FERNET_KEY = Fernet.generate_key().decode()

ROOT = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
CHILD = "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
GRAND = "cccccccccccccccccccccccccccccccc"
OTHER = "dddddddddddddddddddddddddddddddd"

T1 = "2026-12-01T00:00:00.000Z"
T2 = "2026-12-01T01:00:00.000Z"


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _page(page_id: str, title: str = "Doc", last_edited_time: str = T1) -> NotionPage:
    return NotionPage(page_id=page_id, title=title, last_edited_time=last_edited_time)


def _child_block(page_id: str, title: str = "Child") -> dict:
    return {
        "object": "block",
        "id": page_id,
        "type": "child_page",
        "child_page": {"title": title},
        "has_children": True,
    }


def _container_block(block_id: str, block_type: str = "toggle") -> dict:
    return {
        "object": "block",
        "id": block_id,
        "type": block_type,
        block_type: {"rich_text": []},
        "has_children": True,
    }


class FakeNotionClient:
    def __init__(
        self,
        pages: dict[str, NotionPage] | None = None,
        children: dict[str, list[dict]] | None = None,
        contents: dict[str, str] | None = None,
        *,
        page_error: Exception | None = None,
        text_errors: dict[str, Exception] | None = None,
        on_get_page=None,
    ) -> None:
        self.pages = dict(pages or {})
        self.children = {key: list(value) for key, value in (children or {}).items()}
        self.contents = dict(contents or {})
        self.page_error = page_error
        self.text_errors = dict(text_errors or {})
        self.on_get_page = on_get_page
        self.page_calls: list[str] = []
        self.child_calls: list[str] = []
        self.text_calls: list[str] = []

    async def get_page(self, page_id: str) -> NotionPage:
        self.page_calls.append(page_id)
        if self.on_get_page is not None:
            await self.on_get_page()
        if self.page_error is not None:
            raise self.page_error
        page = self.pages.get(page_id)
        if page is None:
            raise ConnectorFetchError("notion_not_found", "不存在", not_found=True)
        return page

    async def list_children(self, block_id: str) -> list[dict]:
        self.child_calls.append(block_id)
        return list(self.children.get(block_id, []))

    async def get_page_text(self, page_id: str) -> str:
        self.text_calls.append(page_id)
        error = self.text_errors.get(page_id)
        if isinstance(error, Exception):
            raise error
        return self.contents[page_id]


async def _noop_uploader(object_name: str, data: bytes, content_type: str) -> None:
    return None


async def _noop_processor(document_id: str, job_id: int) -> object:
    return True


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
    monkeypatch.setattr(settings, "WEBHOOK_ENCRYPTION_KEY", FERNET_KEY)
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


_UNSET_PAGE_IDS = object()


async def _create(
    factory,
    *,
    page_ids: list[str] | None | object = _UNSET_PAGE_IDS,
    token: str | None = TOKEN,
    urls: list[str] | None = None,
    sitemap_url: str | None = None,
    org_id: int = ORG1,
    kb_id: str = KB1,
    created_by: int = USER1,
    source_type: str = "notion",
) -> KnowledgeSource:
    async with factory() as db:
        return await connector_service.create_source(
            db,
            org_id,
            name="Notion docs",
            knowledge_base_id=kb_id,
            urls=urls or [],
            interval_minutes=60,
            enabled=True,
            created_by=created_by,
            source_type=source_type,
            sitemap_url=sitemap_url,
            notion_page_ids=([ROOT] if page_ids is _UNSET_PAGE_IDS else page_ids),
            notion_token=token,
        )


async def _source(factory, source_id: str) -> KnowledgeSource:
    async with factory() as db:
        return await db.get(KnowledgeSource, source_id)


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


def _url(page_id: str) -> str:
    return notion_item_url(page_id)


async def _sync(source, client: FakeNotionClient, **kwargs):
    return await connector_service.sync_source(
        source.id,
        notion_client=client,
        uploader=_noop_uploader,
        processor=_noop_processor,
        **kwargs,
    )


def _tree(
    *page_ids: str, title: str = "Doc"
) -> tuple[dict[str, NotionPage], dict[str, list[dict]]]:
    pages = {page_id: _page(page_id, title=f"{title}-{page_id[:4]}") for page_id in page_ids}
    children: dict[str, list[dict]] = {page_id: [] for page_id in page_ids}
    return pages, children


# ── 创建 / 更新校验 ────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_create_notion_source_encrypts_token_and_normalizes_page_ids(factory):
    dashed_root = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
    source = await _create(factory, page_ids=[dashed_root.upper(), CHILD, ROOT])
    assert source.source_type == "notion"
    assert source.notion_page_ids == [ROOT, CHILD]
    assert source.urls == []
    assert source.items == []
    assert source.notion_token_ciphertext
    assert TOKEN not in source.notion_token_ciphertext
    assert decrypt_secret(source.notion_token_ciphertext) == TOKEN


@pytest.mark.asyncio
async def test_create_notion_requires_page_ids_and_token_and_rejects_cross_fields(factory):
    with pytest.raises(UnprocessableEntityError):
        await _create(factory, page_ids=[])
    with pytest.raises(UnprocessableEntityError):
        await _create(factory, page_ids=["not-a-page-id"])
    with pytest.raises(UnprocessableEntityError):
        await _create(factory, page_ids=[f"{i:032x}" for i in range(21)])
    with pytest.raises(UnprocessableEntityError):
        await _create(factory, token=None)
    with pytest.raises(UnprocessableEntityError):
        await _create(factory, token="bad token with space")
    with pytest.raises(UnprocessableEntityError):
        await _create(factory, urls=["https://example.com/"])
    with pytest.raises(UnprocessableEntityError):
        await _create(factory, sitemap_url="https://example.com/sitemap.xml")

    # url/sitemap/github 源不得携带 notion 字段（互斥）。
    with pytest.raises(UnprocessableEntityError):
        await _create(
            factory,
            source_type="url",
            page_ids=[ROOT],
            token=None,
            urls=["https://example.com/"],
        )
    async with factory() as db:
        with pytest.raises(UnprocessableEntityError):
            await connector_service.create_source(
                db,
                ORG1,
                name="URL",
                knowledge_base_id=KB1,
                urls=["https://example.com/"],
                interval_minutes=60,
                enabled=True,
                created_by=USER1,
                source_type="url",
                notion_page_ids=[ROOT],
                notion_token=TOKEN,
            )


@pytest.mark.asyncio
async def test_create_notion_token_without_key_is_422_without_echo(factory, monkeypatch):
    monkeypatch.setattr(settings, "WEBHOOK_ENCRYPTION_KEY", "")
    with pytest.raises(UnprocessableEntityError) as exc:
        await _create(factory)
    assert TOKEN not in str(exc.value)


@pytest.mark.asyncio
async def test_update_notion_token_blank_keeps_clear_removes_and_page_ids_clear_cursors(factory):
    source = await _create(factory)
    original = source.notion_token_ciphertext
    async with factory() as db:
        db.add(
            KnowledgeSourceItem(
                source_id=source.id,
                normalized_url=_url(ROOT),
                url_hash=cs_mod.url_hash(_url(ROOT)),
                etag=T1,
                content_sha256="content",
                document_id="doc-1",
                status="active",
            )
        )
        await db.commit()

    async with factory() as db:
        updated = await connector_service.update_source(db, ORG1, source.id, notion_token="")
    assert updated.notion_token_ciphertext == original

    async with factory() as db:
        updated = await connector_service.update_source(
            db, ORG1, source.id, notion_token="ntn_NEW_TOKEN"
        )
    assert decrypt_secret(updated.notion_token_ciphertext) == "ntn_NEW_TOKEN"
    # 令牌轮换不改变页面内容：不强制重抓（计划口径）。
    item = (await _items(factory, source.id))[_url(ROOT)]
    assert item.etag == T1 and item.document_id == "doc-1"

    async with factory() as db:
        await connector_service.update_source(db, ORG1, source.id, notion_page_ids=[ROOT, CHILD])
    item = (await _items(factory, source.id))[_url(ROOT)]
    # 根页面集合变化：清空增量游标强制重抓（旧页面由下一次发现裁剪）。
    assert item.etag is None
    assert item.content_sha256 is None
    assert item.document_id is None
    assert item.status == "active"

    async with factory() as db:
        updated = await connector_service.update_source(
            db, ORG1, source.id, clear_notion_token=True
        )
    assert updated.notion_token_ciphertext is None

    async with factory() as db:
        with pytest.raises(UnprocessableEntityError):
            await connector_service.update_source(
                db, ORG1, source.id, notion_token="ntn_X", clear_notion_token=True
            )
    with pytest.raises(UnprocessableEntityError):
        async with factory() as db:
            await connector_service.update_source(db, ORG1, source.id, source_type="url")


@pytest.mark.asyncio
async def test_notion_fields_forbidden_on_other_types_and_cross_org_invisible(factory):
    source = await _create(factory)
    url_source = await _create(
        factory, source_type="url", page_ids=None, token=None, urls=["https://example.com/"]
    )
    with pytest.raises(UnprocessableEntityError):
        async with factory() as db:
            await connector_service.update_source(db, ORG1, url_source.id, notion_page_ids=[ROOT])
    with pytest.raises(UnprocessableEntityError):
        async with factory() as db:
            await connector_service.update_source(
                db, ORG1, source.id, urls=["https://example.com/"]
            )

    async with factory() as db:
        with pytest.raises(NotFoundError):
            await connector_service.get_source(db, ORG2, source.id)
        with pytest.raises(NotFoundError):
            await connector_service.update_source(db, ORG2, source.id, notion_page_ids=[OTHER])
    async with factory() as db:
        listed, total = await connector_service.list_sources(db, ORG2)
    assert total == 0 and listed == []
    assert (await _source(factory, source.id)).notion_page_ids == [ROOT]


# ── 发现 / 对账 / 增量 ─────────────────────────────────────────────


@pytest.mark.asyncio
async def test_first_sync_discovers_child_pages_and_creates_documents(factory, audits):
    pages, children = _tree(ROOT, CHILD, title="Page")
    children[ROOT] = [_child_block(CHILD)]
    client = FakeNotionClient(pages, children, contents={ROOT: "Root text", CHILD: "Child text"})
    source = await _create(factory)
    outcome = await _sync(source, client)

    assert outcome.status == "success"
    assert (outcome.ok, outcome.unchanged, outcome.failed, outcome.pruned) == (2, 0, 0, 0)
    assert sorted(client.text_calls) == [ROOT, CHILD]
    assert set(client.page_calls) == {ROOT, CHILD}

    items = await _items(factory, source.id)
    assert set(items) == {_url(ROOT), _url(CHILD)}
    assert items[_url(ROOT)].etag == T1
    assert items[_url(ROOT)].document_id
    assert items[_url(ROOT)].content_sha256 == _sha("Root text")
    assert items[_url(CHILD)].content_sha256 == _sha("Child text")

    async with factory() as db:
        docs = (await db.execute(select(Document))).scalars().all()
    assert len(docs) == 2
    assert {doc.title for doc in docs} == {"Page-aaaa", "Page-bbbb"}
    assert not any(TOKEN in call.get("detail", "") for call in audits)


@pytest.mark.asyncio
async def test_first_sync_discovers_child_page_inside_toggle(factory):
    """子页面藏在 toggle 容器内也必须被发现（Notion 只返回直接子块）。"""
    toggle_id = "11111111111111111111111111111111"
    pages, children = _tree(ROOT, CHILD)
    children[ROOT] = [_container_block(toggle_id, "toggle")]
    children[toggle_id] = [_child_block(CHILD)]
    client = FakeNotionClient(pages, children, {ROOT: "r", CHILD: "c"})
    source = await _create(factory)
    outcome = await _sync(source, client)
    assert outcome.status == "success"
    assert outcome.ok == 2
    assert set(await _items(factory, source.id)) == {_url(ROOT), _url(CHILD)}
    assert sorted(client.text_calls) == [ROOT, CHILD]


@pytest.mark.asyncio
async def test_notion_discovery_renews_sync_lease(factory, monkeypatch):
    pages, children = _tree(ROOT)
    source = await _create(factory)
    real_renew = cs_mod.renew_source_lock
    calls: list[str] = []

    async def recording_renew(source_id, token, **kwargs):
        calls.append(source_id)
        return await real_renew(source_id, token, **kwargs)

    monkeypatch.setattr(cs_mod, "renew_source_lock", recording_renew)
    outcome = await _sync(source, FakeNotionClient(pages, children, {ROOT: "r"}))
    assert outcome.status == "success"
    # 发现前 + 发现成功后各续租一次（阶段 2 未触发额外续租）。
    assert calls == [source.id, source.id]


@pytest.mark.asyncio
async def test_notion_discovery_lock_lost_after_bfs_aborts_without_changes(factory):
    pages, children = _tree(ROOT)
    source = await _create(factory)
    await _sync(source, FakeNotionClient(pages, children, {ROOT: "v1"}))
    before = await _items(factory, source.id)

    async def steal_lock() -> None:
        async with factory() as db:
            row = await db.get(KnowledgeSource, source.id)
            row.sync_lock_token = "other-process-token"
            await db.commit()

    client = FakeNotionClient(pages, children, {ROOT: "v2"}, on_get_page=steal_lock)
    outcome = await _sync(source, client)
    assert outcome.status == "skipped"
    assert outcome.skipped_reason == "lock_lost"
    assert client.text_calls == []
    after = await _items(factory, source.id)
    assert set(after) == set(before)
    assert after[_url(ROOT)].etag == before[_url(ROOT)].etag
    assert after[_url(ROOT)].document_id == before[_url(ROOT)].document_id


@pytest.mark.asyncio
async def test_second_sync_unchanged_skips_text_download(factory):
    pages, children = _tree(ROOT, CHILD)
    children[ROOT] = [_child_block(CHILD)]
    contents = {ROOT: "Root text", CHILD: "Child text"}
    source = await _create(factory)
    await _sync(source, FakeNotionClient(pages, children, contents))

    client = FakeNotionClient(pages, children, contents)
    outcome = await _sync(source, client)
    assert outcome.status == "success"
    assert outcome.unchanged == 2
    assert client.text_calls == []


@pytest.mark.asyncio
async def test_last_edited_time_change_refetches_one_page(factory):
    pages, children = _tree(ROOT, CHILD)
    children[ROOT] = [_child_block(CHILD)]
    source = await _create(factory)
    await _sync(source, FakeNotionClient(pages, children, {ROOT: "v1", CHILD: "c1"}))
    before = (await _items(factory, source.id))[_url(CHILD)]

    changed_pages = dict(pages)
    changed_pages[CHILD] = _page(CHILD, title="Child", last_edited_time=T2)
    client = FakeNotionClient(changed_pages, children, {ROOT: "v1", CHILD: "c2"})
    outcome = await _sync(source, client)
    # unchanged 也计入 ok（与既有连接器口径一致）。
    assert outcome.ok == 2 and outcome.unchanged == 1 and outcome.failed == 0
    assert client.text_calls == [CHILD]
    item = (await _items(factory, source.id))[_url(CHILD)]
    assert item.etag == T2
    assert item.document_id != before.document_id
    assert item.content_sha256 == _sha("c2")


@pytest.mark.asyncio
async def test_removed_page_not_in_notion_preserves_document_and_regression(factory):
    pages, children = _tree(ROOT, CHILD)
    children[ROOT] = [_child_block(CHILD)]
    source = await _create(factory)
    await _sync(source, FakeNotionClient(pages, children, {ROOT: "r", CHILD: "c"}))
    before = (await _items(factory, source.id))[_url(CHILD)]

    removed_client = FakeNotionClient({ROOT: pages[ROOT]}, {ROOT: []}, {ROOT: "r"})
    outcome = await _sync(source, removed_client)
    assert outcome.pruned == 1
    assert (outcome.ok, outcome.unchanged, outcome.failed) == (1, 1, 0)
    assert removed_client.text_calls == []
    item = (await _items(factory, source.id))[_url(CHILD)]
    assert item.status == "not_found" and item.error == "not_in_notion"
    assert item.document_id == before.document_id
    assert item.etag == T1 and item.content_sha256 == before.content_sha256

    regression_client = FakeNotionClient(pages, children, {ROOT: "r", CHILD: "c"})
    outcome = await _sync(source, regression_client)
    assert outcome.unchanged == 2
    assert regression_client.text_calls == []
    item = (await _items(factory, source.id))[_url(CHILD)]
    assert item.status == "active" and item.error is None


@pytest.mark.asyncio
async def test_discovery_failure_changes_nothing(factory):
    pages, children = _tree(ROOT, CHILD)
    children[ROOT] = [_child_block(CHILD)]
    source = await _create(factory)
    await _sync(source, FakeNotionClient(pages, children, {ROOT: "r", CHILD: "c"}))
    before = await _items(factory, source.id)

    for code in ("notion_rate_limited", "notion_too_many_pages", "notion_too_many_blocks"):
        failing = FakeNotionClient(page_error=ConnectorFetchError(code, "失败"))
        outcome = await _sync(source, failing)
        assert outcome.status == "failed"
        assert outcome.skipped_reason == "discovery_failed"
        assert outcome.errors == [code]
        assert failing.text_calls == []
        after = await _items(factory, source.id)
        assert set(after) == set(before)
        for url, item in after.items():
            assert item.status == "active" and item.etag == before[url].etag
        updated_source = await _source(factory, source.id)
        assert f"notion_discovery_failed: {code}" in (updated_source.last_error or "")

    empty = FakeNotionClient(page_error=ConnectorFetchError("notion_empty", "空"))
    outcome = await _sync(source, empty)
    assert outcome.status == "failed" and outcome.errors == ["notion_empty"]
    assert set(await _items(factory, source.id)) == set(before)


@pytest.mark.asyncio
async def test_per_page_failure_isolated(factory):
    pages, children = _tree(ROOT, CHILD)
    children[ROOT] = [_child_block(CHILD)]
    source = await _create(factory)
    await _sync(source, FakeNotionClient(pages, children, {ROOT: "r", CHILD: "c1"}))

    changed_pages = dict(pages)
    changed_pages[CHILD] = _page(CHILD, last_edited_time=T2)
    client = FakeNotionClient(
        changed_pages,
        children,
        {ROOT: "r", CHILD: "c2"},
        text_errors={CHILD: ConnectorFetchError("notion_auth", "认证失败")},
    )
    outcome = await _sync(source, client)
    assert outcome.status == "partial"
    assert (outcome.ok, outcome.failed) == (1, 1)
    items = await _items(factory, source.id)
    assert items[_url(CHILD)].retry_count == 1
    assert "notion_auth" in (items[_url(CHILD)].error or "")
    assert items[_url(ROOT)].retry_count == 0


@pytest.mark.asyncio
async def test_token_decrypt_failure_is_discovery_failure(factory, monkeypatch):
    pages, children = _tree(ROOT)
    source = await _create(factory)
    await _sync(source, FakeNotionClient(pages, children, {ROOT: "r"}))
    before = await _items(factory, source.id)

    monkeypatch.setattr(settings, "WEBHOOK_ENCRYPTION_KEY", Fernet.generate_key().decode())
    outcome = await connector_service.sync_source(
        source.id, uploader=_noop_uploader, processor=_noop_processor
    )
    assert outcome.status == "failed"
    assert outcome.errors == ["notion_token_error"]
    after = await _items(factory, source.id)
    assert set(after) == set(before)


@pytest.mark.asyncio
async def test_page_ids_or_token_change_during_discovery_skips_and_keeps_items(factory):
    pages, children = _tree(ROOT)
    source = await _create(factory)
    await _sync(source, FakeNotionClient(pages, children, {ROOT: "v1"}))
    before = await _items(factory, source.id)

    async def change_page_ids() -> None:
        async with factory() as db:
            row = await db.get(KnowledgeSource, source.id)
            row.notion_page_ids = [OTHER]
            await db.commit()

    client = FakeNotionClient(
        {OTHER: _page(OTHER), ROOT: pages[ROOT]},
        {OTHER: [], ROOT: []},
        {OTHER: "new", ROOT: "v2"},
        on_get_page=change_page_ids,
    )
    outcome = await _sync(source, client)
    assert outcome.status == "skipped"
    assert outcome.skipped_reason == "source_changed"
    assert client.text_calls == []
    after = await _items(factory, source.id)
    assert set(after) == set(before)
    assert after[_url(ROOT)].etag == before[_url(ROOT)].etag
    assert after[_url(ROOT)].document_id == before[_url(ROOT)].document_id

    # 令牌在发现期间轮换：同样 source_changed，不得用旧令牌继续抓取。
    async def rotate_token() -> None:
        async with factory() as db:
            row = await db.get(KnowledgeSource, source.id)
            row.notion_token_ciphertext = encrypt_secret("ntn_ROTATED")
            await db.commit()

    rotate_client = FakeNotionClient(
        {OTHER: _page(OTHER), ROOT: pages[ROOT]},
        {OTHER: [], ROOT: []},
        {OTHER: "new", ROOT: "v2"},
        on_get_page=rotate_token,
    )
    outcome2 = await _sync(source, rotate_client)
    assert outcome2.status == "skipped"
    assert outcome2.skipped_reason == "source_changed"
    assert rotate_client.text_calls == []
    assert set(await _items(factory, source.id)) == set(before)


@pytest.mark.asyncio
async def test_token_clear_during_discovery_skips_and_keeps_items(factory):
    """发现期间清除令牌：指纹变为 None → source_changed，不裁剪/不抓取。"""
    pages, children = _tree(ROOT)
    source = await _create(factory)
    await _sync(source, FakeNotionClient(pages, children, {ROOT: "v1"}))
    before = await _items(factory, source.id)

    async def clear_token() -> None:
        async with factory() as db:
            row = await db.get(KnowledgeSource, source.id)
            row.notion_token_ciphertext = None
            await db.commit()

    client = FakeNotionClient(pages, children, {ROOT: "v2"}, on_get_page=clear_token)
    outcome = await _sync(source, client)
    assert outcome.status == "skipped"
    assert outcome.skipped_reason == "source_changed"
    assert client.text_calls == []
    after = await _items(factory, source.id)
    assert set(after) == set(before)
    assert after[_url(ROOT)].etag == before[_url(ROOT)].etag
    assert after[_url(ROOT)].document_id == before[_url(ROOT)].document_id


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
    source = await _create(factory)
    token = await cs_mod.claim_source(source.id, ttl_seconds=300, session_factory=factory)
    assert token
    flaky = FlakyCommitFactory(factory, fail_first=1)
    monkeypatch.setattr(cs_mod, "AsyncSessionLocal", flaky)

    result = await connector_service._reconcile_notion_items(
        source.id,
        token,
        [_page(ROOT)],
        expected_page_ids=[ROOT],
        expected_token_fingerprint=cs_mod.notion_token_fingerprint(
            (await _source(factory, source.id)).notion_token_ciphertext
        ),
    )
    assert result.error_code is None and result.skipped_reason is None
    assert [snapshot.normalized_url for snapshot in result.snapshots] == [_url(ROOT)]
    assert flaky.calls == 2
    assert set(await _items(factory, source.id)) == {_url(ROOT)}

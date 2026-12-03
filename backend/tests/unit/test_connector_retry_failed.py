"""批次三十八：连接器失败项一键重置服务测试。

覆盖：只重置 error（active/not_found 不动）、游标保留、retry_count/error 清零、
updated_at 刷新、500 上限（含调用方传更大 limit）、跨组织 404、源隔离、
0 失败项 no-op、审计一次且不含 URL/错误文本。
"""

from __future__ import annotations

import hashlib

import pytest
import pytest_asyncio
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

import app.models  # noqa: F401  # 注册全部表供 create_all
from app.core.database import Base
from app.exceptions import NotFoundError
from app.models.knowledge_base import KnowledgeBase
from app.models.knowledge_source import (
    ITEM_ACTIVE,
    ITEM_ERROR,
    ITEM_NOT_FOUND,
    KnowledgeSourceItem,
)
from app.models.organization import Organization
from app.models.user import User
from app.services.audit_service import audit_service
from app.services.connector_service import (
    MAX_RETRY_FAILED_ITEMS,
    connector_service,
)

ORG1 = 1
ORG2 = 2
USER1 = 1
USER2 = 2
KB1 = "kb-1"
KB2 = "kb-2"


def _hash(url: str) -> str:
    return hashlib.sha256(url.encode()).hexdigest()


@pytest_asyncio.fixture
async def factory():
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
    yield maker
    await engine.dispose()


@pytest_asyncio.fixture
async def audits(monkeypatch):
    calls: list[dict] = []

    async def fake_audit(**kwargs):
        calls.append(kwargs)

    monkeypatch.setattr(audit_service, "log_activity", fake_audit)
    return calls


async def _create_source(
    factory,
    *,
    urls: list[str] | None = None,
    org_id: int = ORG1,
    kb_id: str = KB1,
    created_by: int = USER1,
):
    async with factory() as db:
        return await connector_service.create_source(
            db,
            org_id,
            name="Source",
            knowledge_base_id=kb_id,
            urls=urls or ["https://example.com/page"],
            interval_minutes=60,
            enabled=True,
            created_by=created_by,
        )


def _item(
    source_id: str,
    url: str,
    *,
    status: str,
    retry_count: int = 0,
    error: str | None = None,
    document_id: str | None = None,
    etag: str | None = None,
    last_modified: str | None = None,
    content_sha256: str | None = None,
) -> KnowledgeSourceItem:
    return KnowledgeSourceItem(
        source_id=source_id,
        normalized_url=url,
        url_hash=_hash(url),
        status=status,
        retry_count=retry_count,
        error=error,
        document_id=document_id,
        etag=etag,
        last_modified=last_modified,
        content_sha256=content_sha256,
    )


@pytest.mark.asyncio
async def test_resets_only_error_items_and_preserves_cursors(factory, audits):
    source = await _create_source(
        factory,
        urls=[
            "https://example.com/error",
            "https://example.com/active",
            "https://example.com/gone",
        ],
    )
    async with factory() as db:
        error_item = (
            await db.execute(
                select(KnowledgeSourceItem).where(
                    KnowledgeSourceItem.source_id == source.id,
                    KnowledgeSourceItem.normalized_url == "https://example.com/error",
                )
            )
        ).scalar_one()
        error_item.status = ITEM_ERROR
        error_item.retry_count = 3
        error_item.error = "fetch_error: timeout"
        error_item.document_id = "doc-1"
        error_item.etag = '"v1"'
        error_item.last_modified = "Wed, 21 Oct 2026 07:28:00 GMT"
        error_item.content_sha256 = "abc123"
        await db.flush()
        active_item = (
            await db.execute(
                select(KnowledgeSourceItem).where(
                    KnowledgeSourceItem.source_id == source.id,
                    KnowledgeSourceItem.normalized_url == "https://example.com/active",
                )
            )
        ).scalar_one()
        active_item.document_id = "doc-2"
        active_item.etag = '"v2"'
        gone_item = (
            await db.execute(
                select(KnowledgeSourceItem).where(
                    KnowledgeSourceItem.source_id == source.id,
                    KnowledgeSourceItem.normalized_url == "https://example.com/gone",
                )
            )
        ).scalar_one()
        gone_item.status = ITEM_NOT_FOUND
        gone_item.error = "not_in_sitemap"
        await db.commit()

    async with factory() as db:
        count = await connector_service.retry_failed_items(db, ORG1, source.id, USER1)
    assert count == 1

    async with factory() as db:
        items = {
            item.normalized_url: item
            for item in (
                await db.execute(
                    select(KnowledgeSourceItem).where(KnowledgeSourceItem.source_id == source.id)
                )
            ).scalars()
        }
    reset = items["https://example.com/error"]
    assert reset.status == ITEM_ACTIVE
    assert reset.retry_count == 0
    assert reset.error is None
    # 增量游标与文档关联必须保留：下一轮仍按游标增量抓取。
    assert reset.document_id == "doc-1"
    assert reset.etag == '"v1"'
    assert reset.last_modified == "Wed, 21 Oct 2026 07:28:00 GMT"
    assert reset.content_sha256 == "abc123"
    assert reset.updated_at is not None
    # active / not_found 不得被触碰。
    assert items["https://example.com/active"].status == ITEM_ACTIVE
    assert items["https://example.com/active"].etag == '"v2"'
    assert items["https://example.com/gone"].status == ITEM_NOT_FOUND
    assert items["https://example.com/gone"].error == "not_in_sitemap"

    assert len(audits) == 1
    audit = audits[0]
    assert audit["action"] == "connector_failed_items_retry"
    assert audit["user_id"] == USER1
    assert audit["target_id"] == source.id
    assert "重置 1 项" in (audit["detail"] or "")
    assert f"组织 {ORG1}" in (audit["detail"] or "")
    assert "example.com" not in (audit["detail"] or "")
    assert "timeout" not in (audit["detail"] or "")


@pytest.mark.asyncio
async def test_zero_failed_items_is_noop_and_unaudited(factory, audits):
    source = await _create_source(factory)
    async with factory() as db:
        before = (
            await db.execute(
                select(KnowledgeSourceItem).where(KnowledgeSourceItem.source_id == source.id)
            )
        ).scalar_one()
        assert before.status == ITEM_ACTIVE
        assert before.updated_at is None

    async with factory() as db:
        assert await connector_service.retry_failed_items(db, ORG1, source.id, USER1) == 0
    assert audits == []

    async with factory() as db:
        after = (
            await db.execute(
                select(KnowledgeSourceItem).where(KnowledgeSourceItem.source_id == source.id)
            )
        ).scalar_one()
    assert after.status == ITEM_ACTIVE
    assert after.updated_at is None


@pytest.mark.asyncio
async def test_cap_500_per_call_even_with_larger_limit(factory, audits):
    source = await _create_source(factory)
    async with factory() as db:
        db.add_all(
            [
                _item(source.id, f"https://example.com/err-{i}", status=ITEM_ERROR, retry_count=2)
                for i in range(1, MAX_RETRY_FAILED_ITEMS + 3)
            ]
        )
        await db.commit()

    async with factory() as db:
        reset = await connector_service.retry_failed_items(db, ORG1, source.id, USER1, limit=10_000)
    assert reset == MAX_RETRY_FAILED_ITEMS == 500

    async with factory() as db:
        remaining = (
            await db.execute(
                select(func.count(KnowledgeSourceItem.id)).where(
                    KnowledgeSourceItem.source_id == source.id,
                    KnowledgeSourceItem.status == ITEM_ERROR,
                )
            )
        ).scalar()
    assert remaining == 2

    # 第二次调用把剩余失败项重置完，确认分批语义。
    async with factory() as db:
        assert await connector_service.retry_failed_items(db, ORG1, source.id, USER1) == 2
    async with factory() as db:
        remaining = (
            await db.execute(
                select(func.count(KnowledgeSourceItem.id)).where(
                    KnowledgeSourceItem.source_id == source.id,
                    KnowledgeSourceItem.status == ITEM_ERROR,
                )
            )
        ).scalar()
    assert remaining == 0
    assert len(audits) == 2


@pytest.mark.asyncio
async def test_cross_org_retry_is_404_and_changes_nothing(factory, audits):
    foreign = await _create_source(
        factory,
        urls=["https://example.com/foreign"],
        org_id=ORG2,
        kb_id=KB2,
        created_by=USER2,
    )
    async with factory() as db:
        item = (
            await db.execute(
                select(KnowledgeSourceItem).where(KnowledgeSourceItem.source_id == foreign.id)
            )
        ).scalar_one()
        item.status = ITEM_ERROR
        item.retry_count = 2
        item.error = "fetch_error: timeout"
        await db.commit()

    async with factory() as db:
        with pytest.raises(NotFoundError):
            await connector_service.retry_failed_items(db, ORG1, foreign.id, USER1)
    assert audits == []

    async with factory() as db:
        item = (
            await db.execute(
                select(KnowledgeSourceItem).where(KnowledgeSourceItem.source_id == foreign.id)
            )
        ).scalar_one()
    assert item.status == ITEM_ERROR
    assert item.retry_count == 2
    assert item.error == "fetch_error: timeout"


@pytest.mark.asyncio
async def test_retry_does_not_touch_other_sources(factory, audits):
    source_a = await _create_source(factory, urls=["https://example.com/a"])
    source_b = await _create_source(factory, urls=["https://example.com/b"])
    async with factory() as db:
        for url in ("https://example.com/a", "https://example.com/b"):
            item = (
                await db.execute(
                    select(KnowledgeSourceItem).where(KnowledgeSourceItem.normalized_url == url)
                )
            ).scalar_one()
            item.status = ITEM_ERROR
            item.retry_count = 1
            item.error = "fetch_error: boom"
        await db.commit()

    async with factory() as db:
        assert await connector_service.retry_failed_items(db, ORG1, source_a.id, USER1) == 1

    async with factory() as db:
        item_b = (
            await db.execute(
                select(KnowledgeSourceItem).where(KnowledgeSourceItem.source_id == source_b.id)
            )
        ).scalar_one()
    assert item_b.status == ITEM_ERROR
    assert item_b.retry_count == 1

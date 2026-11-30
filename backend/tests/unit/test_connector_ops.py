"""批次二十二：连接器运营加固（配额/长度/间隔/原子同步锁/retry_count）。

覆盖任务书验收点：

- 每组织数据源上限、URL 长度上限、间隔动态上限 → 422；
- 原子 claim：并发只有一个成功、锁 TTL 过期可重领、按 token 释放；
- 调度领取被 run-now 锁占用时跳过且不推进 next_sync_at；
- 同步成功/异常都在 finally 释放锁；
- item 失败 retry_count +1（抓取/上传），成功归零并清 last_error。
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

import app.models  # noqa: F401  # 注册全部表供 create_all
import app.services.connector_service as cs_mod
from app.core.database import Base
from app.exceptions import ConflictError, UnprocessableEntityError
from app.models.document import Document
from app.models.knowledge_base import KnowledgeBase
from app.models.knowledge_source import KnowledgeSource, KnowledgeSourceItem
from app.models.organization import Organization
from app.models.user import User
from app.services.connector_fetch import ConnectorFetchError, FetchResult
from app.services.connector_service import (
    claim_due_sources,
    claim_source,
    connector_service,
    release_source_lock,
    renew_source_lock,
)

ORG1 = 1
ORG2 = 2
USER1 = 1
USER2 = 2
USER3 = 3
KB1 = "kb-1"
KB2 = "kb-2"
KB3 = "kb-3"
URL = "https://example.com/page"


class FakeFetcher:
    def __init__(self, results: dict[str, object]) -> None:
        self.results = results
        self.calls: list[str] = []

    async def fetch(
        self, url: str, *, etag: str | None = None, last_modified: str | None = None
    ) -> FetchResult:
        self.calls.append(url)
        result = self.results[url]
        if isinstance(result, Exception):
            raise result
        return result


def _ok(text: str) -> FetchResult:
    import hashlib

    return FetchResult(
        final_url=URL,
        status_code=200,
        etag='"v1"',
        last_modified="Wed, 21 Oct 2026 07:28:00 GMT",
        content_type="text/html",
        text=text,
        title="Page",
        sha256=hashlib.sha256(text.encode()).hexdigest(),
    )


def _not_modified() -> FetchResult:
    return FetchResult(
        final_url=URL,
        status_code=304,
        etag='"v1"',
        last_modified="Wed, 21 Oct 2026 07:28:00 GMT",
        content_type=None,
        text=None,
        title=None,
        sha256=None,
        not_modified=True,
    )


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
                User(
                    id=USER3,
                    username="u3",
                    email="u3@example.com",
                    hashed_password="x",
                    organization_id=ORG1,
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
            urls=urls or [URL],
            interval_minutes=interval,
            enabled=enabled,
            created_by=created_by,
        )


async def _get_source(factory, source_id: str) -> KnowledgeSource:
    async with factory() as db:
        return await db.get(KnowledgeSource, source_id)


async def _get_item(factory, source_id: str) -> KnowledgeSourceItem:
    async with factory() as db:
        return (
            await db.execute(
                select(KnowledgeSourceItem).where(KnowledgeSourceItem.source_id == source_id)
            )
        ).scalar_one()


# ── 限额 / 校验 ─────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_org_source_quota_returns_422(factory, monkeypatch):
    from app.core.config import settings

    monkeypatch.setattr(settings, "CONNECTOR_MAX_SOURCES_PER_ORG", 2)
    # 上限按组织统计：跨 KB、含暂停、跨创建者都计数（三种错误实现都会漏计）。
    await _create_source(factory, urls=["https://example.com/a"], kb_id=KB1)
    await _create_source(
        factory,
        urls=["https://example.com/b"],
        kb_id=KB3,
        enabled=False,
        created_by=USER3,
    )
    with pytest.raises(UnprocessableEntityError) as exc:
        await _create_source(factory, urls=["https://example.com/c"])
    assert exc.value.status_code == 422
    assert "上限" in exc.value.message
    # 拒绝时不得留下第 3 行。
    async with factory() as db:
        count = (
            (
                await db.execute(
                    select(KnowledgeSource).where(KnowledgeSource.organization_id == ORG1)
                )
            )
            .scalars()
            .all()
        )
        assert len(count) == 2
    # 配额按组织隔离：其它组织仍可创建。
    await _create_source(
        factory,
        urls=["https://example.com/other"],
        org_id=ORG2,
        kb_id=KB2,
        created_by=USER2,
    )


@pytest.mark.asyncio
async def test_serial_creates_never_exceed_quota(factory, monkeypatch):
    """SQLite 串行语义：限额 1 时第二次创建必须 422，且只留下 1 行。"""
    from app.core.config import settings

    monkeypatch.setattr(settings, "CONNECTOR_MAX_SOURCES_PER_ORG", 1)
    await _create_source(factory, urls=["https://example.com/first"])
    with pytest.raises(UnprocessableEntityError) as exc:
        await _create_source(factory, urls=["https://example.com/second"])
    assert exc.value.status_code == 422
    async with factory() as db:
        rows = (
            (
                await db.execute(
                    select(KnowledgeSource).where(KnowledgeSource.organization_id == ORG1)
                )
            )
            .scalars()
            .all()
        )
        assert len(rows) == 1
        assert rows[0].urls == ["https://example.com/first"]


@pytest.mark.asyncio
async def test_url_over_configured_length_returns_422(factory, monkeypatch):
    from app.core.config import settings

    monkeypatch.setattr(settings, "CONNECTOR_MAX_URL_LENGTH", 64)
    overlong = "https://example.com/" + "a" * 60
    assert len(overlong) > 64
    with pytest.raises(UnprocessableEntityError) as exc:
        await _create_source(factory, urls=[overlong])
    assert exc.value.status_code == 422
    # 上限内仍可创建。
    await _create_source(factory, urls=["https://example.com/short"])


@pytest.mark.asyncio
async def test_url_raw_length_checked_even_when_normalized_is_short(factory, monkeypatch):
    """原始 URL 超限、归一化后不超限：只有原始长度检查能拦住。"""
    from app.core.config import settings

    monkeypatch.setattr(settings, "CONNECTOR_MAX_URL_LENGTH", 64)
    raw_overlong = "https://example.com/x#" + "a" * 50
    assert len(raw_overlong) > 64
    assert len("https://example.com/x") <= 64  # fragment 会被归一化丢弃
    with pytest.raises(UnprocessableEntityError):
        await _create_source(factory, urls=[raw_overlong])


@pytest.mark.asyncio
async def test_url_normalized_length_checked(factory, monkeypatch):
    """原始长度恰好在上限、归一化补 '/' 后超限：只有归一化长度检查能拦住。"""
    from app.core.config import settings

    monkeypatch.setattr(settings, "CONNECTOR_MAX_URL_LENGTH", 19)
    raw = "https://example.com"  # len=19，归一化为 https://example.com/ (20)
    assert len(raw) == 19
    with pytest.raises(UnprocessableEntityError):
        await _create_source(factory, urls=[raw])


@pytest.mark.asyncio
async def test_url_exact_length_limit_is_accepted(factory, monkeypatch):
    """边界：恰好等于上限必须放行（> 而不是 >=）。"""
    from app.core.config import settings

    monkeypatch.setattr(settings, "CONNECTOR_MAX_URL_LENGTH", 64)
    exact = "https://example.com/" + "a" * 44
    assert len(exact) == 64
    source = await _create_source(factory, urls=[exact])
    assert source.urls == [exact]


@pytest.mark.asyncio
async def test_multi_url_overlong_not_first_still_rejected(factory, monkeypatch):
    from app.core.config import settings

    monkeypatch.setattr(settings, "CONNECTOR_MAX_URL_LENGTH", 64)
    overlong = "https://example.com/" + "a" * 60
    with pytest.raises(UnprocessableEntityError):
        await _create_source(factory, urls=["https://ok.example.com/", overlong])
    async with factory() as db:
        assert (await db.execute(select(KnowledgeSource))).scalars().all() == []


@pytest.mark.asyncio
async def test_update_rejects_overlong_url_and_keeps_old(factory, monkeypatch):
    from app.core.config import settings

    source = await _create_source(factory, urls=["https://example.com/original"])
    monkeypatch.setattr(settings, "CONNECTOR_MAX_URL_LENGTH", 64)
    overlong = "https://example.com/" + "a" * 60
    async with factory() as db:
        with pytest.raises(UnprocessableEntityError):
            await connector_service.update_source(db, ORG1, source.id, urls=[overlong])
    stored = await _get_source(factory, source.id)
    assert stored.urls == ["https://example.com/original"]


@pytest.mark.asyncio
async def test_interval_above_configured_max_returns_422(factory, monkeypatch):
    from app.core.config import settings

    monkeypatch.setattr(settings, "CONNECTOR_MAX_INTERVAL_MINUTES", 90)
    with pytest.raises(UnprocessableEntityError) as exc:
        await _create_source(factory, interval=91)
    assert exc.value.status_code == 422
    source = await _create_source(factory, interval=90)
    async with factory() as db:
        with pytest.raises(UnprocessableEntityError):
            await connector_service.update_source(db, ORG1, source.id, interval_minutes=91)


@pytest.mark.asyncio
async def test_interval_below_configured_min_returns_422(factory, monkeypatch):
    """schema 静态下限 15 之上再收紧配置：服务层也必须 422（而非 400）。"""
    from app.core.config import settings

    monkeypatch.setattr(settings, "CONNECTOR_MIN_INTERVAL_MINUTES", 30)
    with pytest.raises(UnprocessableEntityError) as exc:
        await _create_source(factory, interval=20)
    assert exc.value.status_code == 422
    # 恰好等于动态下限放行。
    await _create_source(factory, interval=30)


@pytest.mark.asyncio
async def test_update_valid_interval_persists(factory):
    source = await _create_source(factory, interval=60)
    async with factory() as db:
        updated = await connector_service.update_source(db, ORG1, source.id, interval_minutes=30)
        assert updated.interval_minutes == 30
    stored = await _get_source(factory, source.id)
    assert stored.interval_minutes == 30


@pytest.mark.asyncio
async def test_default_url_limit_allows_1000_and_exact_2048(factory):
    """存储宽度/parser 上限已与默认配置 2048 统一：1000 与恰好 2048 均可用。"""
    long_ok = "https://example.com/" + "a" * 980
    assert len(long_ok) == 1000
    source = await _create_source(factory, urls=[long_ok])
    assert source.urls == [long_ok]

    exact = "https://example.com/" + "a" * 2028
    assert len(exact) == 2048
    source2 = await _create_source(factory, urls=[exact])
    assert source2.urls == [exact]


@pytest.mark.asyncio
async def test_default_url_limit_rejects_2049(factory):
    over = "https://example.com/" + "a" * 2029
    assert len(over) == 2049
    with pytest.raises(UnprocessableEntityError) as exc:
        await _create_source(factory, urls=[over])
    assert exc.value.status_code == 422


# ── 原子 claim / 锁 TTL / 释放 ──────────────────────────────────────


@pytest.mark.asyncio
async def test_concurrent_claims_only_one_wins(tmp_path):
    db_path = tmp_path / "connector-claim.db"
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{db_path.as_posix()}",
        connect_args={"timeout": 30},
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
                Organization(id=ORG1, name="Org1", owner_id=USER1),
                KnowledgeBase(id=KB1, organization_id=ORG1, name="KB1", created_by=USER1),
            ]
        )
        await db.flush()
        db.add(
            KnowledgeSource(
                id="src-concurrent",
                organization_id=ORG1,
                knowledge_base_id=KB1,
                name="S",
                urls=[URL],
                interval_minutes=60,
                enabled=True,
                created_by=USER1,
            )
        )
        await db.commit()

    async def _claim():
        return await claim_source("src-concurrent", ttl_seconds=300, session_factory=maker)

    results = await asyncio.gather(_claim(), _claim())
    assert sum(token is not None for token in results) == 1
    winner = next(token for token in results if token is not None)
    async with maker() as db:
        source = await db.get(KnowledgeSource, "src-concurrent")
        assert source.sync_lock_token == winner
    await engine.dispose()


@pytest.mark.asyncio
async def test_claim_expires_and_matching_token_releases(factory):
    source = await _create_source(factory)
    t0 = datetime(2026, 1, 1, 12, 0, 0)
    token1 = await claim_source(source.id, ttl_seconds=60, now=t0, session_factory=factory)
    assert token1
    stored = await _get_source(factory, source.id)
    # 租约 = claim 时刻 + TTL（naive UTC，不受宿主本地时区影响）。
    assert stored.sync_lock_until == t0 + timedelta(seconds=60)
    # 租约内第二个 claim 失败（run-now 冲突/调度 skip 的依据）。
    assert (
        await claim_source(
            source.id,
            ttl_seconds=60,
            now=t0 + timedelta(seconds=59),
            session_factory=factory,
        )
        is None
    )
    # TTL 到期可重领，且新 token 与原 token 不同。
    token2 = await claim_source(
        source.id, ttl_seconds=60, now=t0 + timedelta(seconds=60), session_factory=factory
    )
    assert token2 and token2 != token1
    # 过期进程晚到的释放不得清掉新持有者的锁。
    assert await release_source_lock(source.id, token1, session_factory=factory) is False
    stored = await _get_source(factory, source.id)
    assert stored.sync_lock_token == token2
    assert stored.sync_lock_until == t0 + timedelta(seconds=120)
    assert await release_source_lock(source.id, token2, session_factory=factory) is True
    stored = await _get_source(factory, source.id)
    assert stored.sync_lock_token is None and stored.sync_lock_until is None


@pytest.mark.asyncio
async def test_claim_uses_configured_ttl(factory, monkeypatch):
    from app.core.config import settings

    monkeypatch.setattr(settings, "CONNECTOR_SYNC_LOCK_SECONDS", 45)
    source = await _create_source(factory)
    now = datetime(2026, 2, 1, 8, 0, 0)
    token = await claim_source(source.id, now=now, session_factory=factory)
    assert token
    stored = await _get_source(factory, source.id)
    assert stored.sync_lock_until == now + timedelta(seconds=45)


@pytest.mark.asyncio
async def test_renew_source_lock_only_extends_for_owner(factory):
    source = await _create_source(factory)
    t0 = datetime(2026, 3, 1, 10, 0, 0)
    token = await claim_source(source.id, ttl_seconds=60, now=t0, session_factory=factory)
    assert token
    # 非持有者不能续租（也不能借续租改写租约）。
    assert (
        await renew_source_lock(
            source.id,
            "not-owner",
            ttl_seconds=60,
            now=t0 + timedelta(seconds=30),
            session_factory=factory,
        )
        is False
    )
    stored = await _get_source(factory, source.id)
    assert stored.sync_lock_until == t0 + timedelta(seconds=60)
    # 持有者续租：从续租时刻重新计算 TTL。
    assert (
        await renew_source_lock(
            source.id,
            token,
            ttl_seconds=60,
            now=t0 + timedelta(seconds=30),
            session_factory=factory,
        )
        is True
    )
    stored = await _get_source(factory, source.id)
    assert stored.sync_lock_until == t0 + timedelta(seconds=90)


@pytest.mark.asyncio
async def test_sync_releases_lock_after_success(factory, audits):
    source = await _create_source(factory)
    outcome = await connector_service.sync_source(
        source.id,
        fetcher=FakeFetcher({URL: _ok("body")}),
        uploader=_noop_uploader,
        processor=_noop_processor,
    )
    assert outcome.ok == 1
    stored = await _get_source(factory, source.id)
    assert stored.sync_lock_token is None and stored.sync_lock_until is None
    assert stored.last_sync_started_at is not None
    assert stored.last_status == "success"


@pytest.mark.asyncio
async def test_sync_skips_when_lock_held_by_another_run(factory, audits):
    source = await _create_source(factory)
    holder = await claim_source(source.id, ttl_seconds=300, session_factory=factory)
    assert holder
    fetcher = FakeFetcher({URL: _ok("body")})
    outcome = await connector_service.sync_source(
        source.id,
        fetcher=fetcher,
        uploader=_noop_uploader,
        processor=_noop_processor,
    )
    assert outcome.status == "skipped" and outcome.skipped_reason == "locked"
    assert fetcher.calls == []
    stored = await _get_source(factory, source.id)
    assert stored.sync_lock_token == holder


@pytest.mark.asyncio
async def test_sync_discards_results_when_lock_stolen_mid_fetch(factory, audits):
    """抓取期间租约被重领：阶段 3 必须放弃落库（不得生成重复文档）。"""
    source = await _create_source(factory)
    stolen_tokens: list[str] = []

    class StealingFetcher(FakeFetcher):
        async def fetch(self, url, *, etag=None, last_modified=None):
            result = await super().fetch(url, etag=etag, last_modified=last_modified)
            stolen = await claim_source(
                source.id,
                ttl_seconds=60,
                now=cs_mod.utcnow() + timedelta(days=1),
                session_factory=factory,
            )
            assert stolen is not None
            stolen_tokens.append(stolen)
            return result

    outcome = await connector_service.sync_source(
        source.id,
        fetcher=StealingFetcher({URL: _ok("stolen body")}),
        uploader=_noop_uploader,
        processor=_noop_processor,
    )
    assert outcome.status == "skipped" and outcome.skipped_reason == "lock_lost"
    async with factory() as db:
        assert (await db.execute(select(Document))).scalars().all() == []
    stored = await _get_source(factory, source.id)
    # 旧持有者的 finally 释放不得清掉新持有者的锁。
    assert stored.sync_lock_token == stolen_tokens[0]


@pytest.mark.asyncio
async def test_sync_renews_lease_for_long_run(factory, audits, monkeypatch):
    """stage 2 按 TTL/3 续租：超过一次租约的合法长跑不会被判为丢锁。"""
    source = await _create_source(factory)
    calls: list[str] = []
    real_renew = cs_mod.renew_source_lock

    async def spy(source_id, token, **kwargs):
        calls.append(token)
        return await real_renew(source_id, token, **kwargs)

    monkeypatch.setattr(cs_mod, "renew_source_lock", spy)
    start = cs_mod.utcnow() - timedelta(seconds=301)  # 已超过 300s 租约
    outcome = await connector_service.sync_source(
        source.id,
        fetcher=FakeFetcher({URL: _ok("long body")}),
        uploader=_noop_uploader,
        processor=_noop_processor,
        now=start,
    )
    assert outcome.ok == 1 and outcome.status == "success"
    assert calls, "抓取循环必须先续租再继续"
    stored = await _get_source(factory, source.id)
    assert stored.sync_lock_token is None  # 正常结束后释放


@pytest.mark.asyncio
async def test_disabled_direct_sync_does_not_leave_running(factory, audits):
    source = await _create_source(factory, enabled=False)
    outcome = await connector_service.sync_source(
        source.id,
        fetcher=FakeFetcher({URL: _ok("body")}),
        uploader=_noop_uploader,
        processor=_noop_processor,
    )
    assert outcome.skipped_reason == "disabled"
    stored = await _get_source(factory, source.id)
    assert stored.last_status == "failed"
    assert "暂停" in (stored.last_error or "")


@pytest.mark.asyncio
async def test_sync_releases_lock_on_unexpected_error(factory, audits, monkeypatch):
    source = await _create_source(factory)

    async def boom(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(connector_service, "_sync_source_locked", boom)
    with pytest.raises(RuntimeError):
        await connector_service.sync_source(
            source.id,
            fetcher=FakeFetcher({URL: _ok("body")}),
            uploader=_noop_uploader,
            processor=_noop_processor,
        )
    stored = await _get_source(factory, source.id)
    assert stored.sync_lock_token is None and stored.sync_lock_until is None
    assert stored.last_status == "failed"


@pytest.mark.asyncio
async def test_claim_due_skips_locked_source_without_advancing(factory):
    source = await _create_source(factory)
    due = cs_mod.utcnow() - timedelta(minutes=1)
    async with factory() as db:
        src = await db.get(KnowledgeSource, source.id)
        src.next_sync_at = due
        await db.commit()
    # 模拟 run-now 已持有锁：调度本轮不得领取、也不得推进 next_sync_at。
    holder = await claim_source(source.id, ttl_seconds=300, session_factory=factory)
    assert holder
    assert await claim_due_sources(cs_mod.utcnow(), limit=10, session_factory=factory) == []
    stored = await _get_source(factory, source.id)
    assert stored.next_sync_at == due
    # 释放后下一轮正常领取。
    assert await release_source_lock(source.id, holder, session_factory=factory) is True
    claimed = await claim_due_sources(cs_mod.utcnow(), limit=10, session_factory=factory)
    assert claimed == [source.id]
    stored = await _get_source(factory, source.id)
    assert stored.next_sync_at > due
    assert stored.sync_lock_token is not None


@pytest.mark.asyncio
async def test_claim_due_reclaims_expired_lock(factory):
    """崩溃遗留的过期锁（last_status=running）必须被调度重领，而非永远跳过。"""
    source = await _create_source(factory)
    due = cs_mod.utcnow() - timedelta(minutes=1)
    async with factory() as db:
        src = await db.get(KnowledgeSource, source.id)
        src.next_sync_at = due
        src.sync_lock_token = "crashed-token"
        src.sync_lock_until = cs_mod.utcnow() - timedelta(seconds=1)
        src.last_status = "running"
        src.last_error = "stale"
        await db.commit()
    claimed = await claim_due_sources(cs_mod.utcnow(), limit=10, session_factory=factory)
    assert claimed == [source.id]
    stored = await _get_source(factory, source.id)
    assert stored.sync_lock_token not in (None, "crashed-token")
    assert stored.last_status == "running"
    assert stored.last_error is None


@pytest.mark.asyncio
async def test_claim_due_filters_locked_rows_before_limit(factory):
    """锁未过期的行必须在 LIMIT 之前被过滤，否则会饿死后面的到期源。"""
    locked = await _create_source(factory, urls=["https://example.com/locked"])
    free = await _create_source(factory, urls=["https://example.com/free"])
    now = cs_mod.utcnow()
    async with factory() as db:
        src_locked = await db.get(KnowledgeSource, locked.id)
        src_locked.next_sync_at = now - timedelta(minutes=5)  # 更早到期，排在最前
        src_free = await db.get(KnowledgeSource, free.id)
        src_free.next_sync_at = now - timedelta(minutes=1)
        await db.commit()
    holder = await claim_source(locked.id, ttl_seconds=300, session_factory=factory)
    assert holder
    claimed = await claim_due_sources(now, limit=1, session_factory=factory)
    assert claimed == [free.id]


@pytest.mark.asyncio
async def test_run_now_lock_makes_scheduler_skip(factory, audits, monkeypatch):
    source = await _create_source(factory)
    async with factory() as db:
        src = await db.get(KnowledgeSource, source.id)
        src.next_sync_at = cs_mod.utcnow() - timedelta(minutes=1)
        await db.commit()
    monkeypatch.setattr(
        connector_service,
        "start_background_sync",
        lambda source_id, status_already_running=False: None,
    )
    async with factory() as db:
        await connector_service.queue_manual_sync(db, ORG1, source.id)
    # run-now 持有锁：调度本轮不得领取。
    assert await claim_due_sources(cs_mod.utcnow(), limit=5, session_factory=factory) == []


@pytest.mark.asyncio
async def test_scheduler_lock_makes_run_now_conflict(factory, audits, monkeypatch):
    source = await _create_source(factory)
    async with factory() as db:
        src = await db.get(KnowledgeSource, source.id)
        src.next_sync_at = cs_mod.utcnow() - timedelta(minutes=1)
        await db.commit()
    assert await claim_due_sources(cs_mod.utcnow(), limit=1, session_factory=factory) == [source.id]
    with pytest.raises(ConflictError) as exc:
        async with factory() as db:
            await connector_service.queue_manual_sync(db, ORG1, source.id)
    assert exc.value.error_code == "CONNECTOR_SYNC_IN_PROGRESS"


@pytest.mark.asyncio
async def test_scheduler_claimed_lock_is_consumed_by_sync_and_released(factory, audits):
    """调度 claim 后把 token 交给同进程 sync_source：不得二次 claim 卡在 locked。"""
    source = await _create_source(factory)
    async with factory() as db:
        src = await db.get(KnowledgeSource, source.id)
        src.next_sync_at = cs_mod.utcnow() - timedelta(minutes=1)
        await db.commit()
    claimed = await claim_due_sources(cs_mod.utcnow(), limit=1, session_factory=factory)
    assert claimed == [source.id]
    outcome = await connector_service.sync_source(
        source.id,
        fetcher=FakeFetcher({URL: _ok("scheduled body")}),
        uploader=_noop_uploader,
        processor=_noop_processor,
        advance_schedule=False,
    )
    assert outcome.ok == 1 and outcome.status == "success"
    stored = await _get_source(factory, source.id)
    assert stored.sync_lock_token is None and stored.sync_lock_until is None
    assert stored.last_status == "success"


# ── run-now 重复 ────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_second_run_now_conflicts_with_409(factory, audits, monkeypatch):
    source = await _create_source(factory)
    started: list[str] = []
    monkeypatch.setattr(
        connector_service,
        "start_background_sync",
        lambda source_id, status_already_running=False: started.append(source_id),
    )
    async with factory() as db:
        await connector_service.queue_manual_sync(db, ORG1, source.id)
    # run-now 写入 DB 的 token 必须与交给后台任务的一致（删掉 map 写入会漏锁）。
    stored = await _get_source(factory, source.id)
    assert cs_mod._claimed_lock_tokens.get(source.id) == stored.sync_lock_token
    with pytest.raises(ConflictError) as exc:
        async with factory() as db:
            await connector_service.queue_manual_sync(db, ORG1, source.id)
    assert exc.value.status_code == 409
    assert exc.value.error_code == "CONNECTOR_SYNC_IN_PROGRESS"
    assert started == [source.id]


@pytest.mark.asyncio
async def test_run_now_reclaims_after_lock_ttl_expired(factory, audits, monkeypatch):
    """模拟崩溃遗留的过期锁：run-now 必须能重新领取，而不是永久 409。"""
    source = await _create_source(factory)
    started: list[str] = []
    monkeypatch.setattr(
        connector_service,
        "start_background_sync",
        lambda source_id, status_already_running=False: started.append(source_id),
    )
    async with factory() as db:
        src = await db.get(KnowledgeSource, source.id)
        src.sync_lock_token = "stale-token"
        src.sync_lock_until = cs_mod.utcnow() - timedelta(seconds=1)
        src.last_status = "running"  # 崩溃时 claim 已写 running
        src.last_error = "stale error"
        await db.commit()
    before = cs_mod.utcnow()
    async with factory() as db:
        await connector_service.queue_manual_sync(db, ORG1, source.id)
    after = cs_mod.utcnow()
    assert started == [source.id]
    stored = await _get_source(factory, source.id)
    new_token = cs_mod._claimed_lock_tokens.get(source.id)
    assert new_token is not None and new_token != "stale-token"
    assert stored.sync_lock_token == new_token
    # 默认 TTL=300s；租约从本轮 claim 时刻起算。
    assert (
        before + timedelta(seconds=295) <= stored.sync_lock_until <= after + timedelta(seconds=305)
    )
    assert stored.last_status == "running"
    assert stored.last_error is None


@pytest.mark.asyncio
async def test_run_now_releases_lock_when_background_start_fails(factory, audits, monkeypatch):
    source = await _create_source(factory)

    def boom(source_id, status_already_running=False):
        raise RuntimeError("no event loop")

    monkeypatch.setattr(connector_service, "start_background_sync", boom)
    with pytest.raises(RuntimeError):
        async with factory() as db:
            await connector_service.queue_manual_sync(db, ORG1, source.id)
    stored = await _get_source(factory, source.id)
    assert stored.sync_lock_token is None and stored.sync_lock_until is None
    assert source.id not in cs_mod._claimed_lock_tokens


# ── retry_count ─────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_retry_count_increments_on_failure_and_resets_on_success(factory, audits):
    source = await _create_source(factory)
    not_found = ConnectorFetchError("http_404", "目标返回 404", status_code=404, not_found=True)
    await connector_service.sync_source(
        source.id,
        fetcher=FakeFetcher({URL: not_found}),
        uploader=_noop_uploader,
        processor=_noop_processor,
    )
    item = await _get_item(factory, source.id)
    assert item.retry_count == 1 and item.status == "not_found" and item.error

    await connector_service.sync_source(
        source.id,
        fetcher=FakeFetcher({URL: not_found}),
        uploader=_noop_uploader,
        processor=_noop_processor,
    )
    item = await _get_item(factory, source.id)
    assert item.retry_count == 2

    outcome = await connector_service.sync_source(
        source.id,
        fetcher=FakeFetcher({URL: _ok("recovered")}),
        uploader=_noop_uploader,
        processor=_noop_processor,
    )
    assert outcome.ok == 1
    item = await _get_item(factory, source.id)
    assert item.retry_count == 0
    assert item.error is None
    assert item.status == "active"
    stored = await _get_source(factory, source.id)
    assert stored.last_status == "success"
    assert stored.last_error is None


@pytest.mark.asyncio
async def test_retry_count_resets_on_unchanged_after_failure(factory, audits):
    """304/未变化成功分支同样归零：失败 → 304 不能保留旧 retry_count。"""
    source = await _create_source(factory)
    await connector_service.sync_source(
        source.id,
        fetcher=FakeFetcher({URL: _ok("v1")}),
        uploader=_noop_uploader,
        processor=_noop_processor,
    )
    not_found = ConnectorFetchError("http_404", "目标返回 404", status_code=404, not_found=True)
    await connector_service.sync_source(
        source.id,
        fetcher=FakeFetcher({URL: not_found}),
        uploader=_noop_uploader,
        processor=_noop_processor,
    )
    assert (await _get_item(factory, source.id)).retry_count == 1
    outcome = await connector_service.sync_source(
        source.id,
        fetcher=FakeFetcher({URL: _not_modified()}),
        uploader=_noop_uploader,
        processor=_noop_processor,
    )
    assert outcome.unchanged == 1
    item = await _get_item(factory, source.id)
    assert item.retry_count == 0
    assert item.status == "active"
    assert item.error is None
    stored = await _get_source(factory, source.id)
    assert stored.last_status == "success"
    assert stored.last_error is None


@pytest.mark.asyncio
async def test_document_prepare_failure_increments_retry_count(factory, audits):
    source = await _create_source(factory)

    async def broken_uploader(object_name, data, content_type):
        raise RuntimeError("minio down")

    outcome = await connector_service.sync_source(
        source.id,
        fetcher=FakeFetcher({URL: _ok("body")}),
        uploader=broken_uploader,
        processor=_noop_processor,
    )
    assert outcome.failed == 1
    item = await _get_item(factory, source.id)
    assert item.retry_count == 1
    assert item.status == "error"
    assert "document_error" in (item.error or "")

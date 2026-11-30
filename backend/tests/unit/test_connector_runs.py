"""批次二十四：连接器同步运行历史写路径测试。

覆盖任务书验收点：

- success/partial/failed/skipped 各写一条终态记录，计数/状态映射自 SyncOutcome；
- claim 之前就返回的 locked/in_progress 不产生运行记录；
- 未预期异常：记录 failed 后仍抛出；
- 崩溃遗留 running：下一次运行开始时标为 failed/interrupted；
- 失锁旧运行（status 已非 running）不会被收尾覆盖；
- 保留策略：每源最近 N 条，按 id 列表删除最旧行，不删当前行/其它源；
- trigger：调度/默认 scheduled、手动 manual、未知值回落 scheduled；
- error_summary 只放有界去重错误码，不含 URL/正文；error_code 截断到列宽；
- 运行记录写失败绝不影响同步结果。
"""

from __future__ import annotations

import asyncio
import hashlib
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
import pytest_asyncio
from sqlalchemy import event as sa_event
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

import app.models  # noqa: F401  # 注册全部表供 create_all
import app.services.connector_service as cs_mod
from app.core.database import Base
from app.models.knowledge_base import KnowledgeBase
from app.models.knowledge_source import (
    RUN_ERROR_INTERRUPTED,
    KnowledgeSource,
    KnowledgeSourceSyncRun,
)
from app.models.organization import Organization
from app.models.user import User
from app.services.connector_fetch import (
    SITEMAP_CONTENT_TYPES,
    ConnectorFetchError,
    FetchResult,
    RawFetchResult,
)
from app.services.connector_service import SyncOutcome, connector_service

ORG1 = 1
USER1 = 1
KB1 = "kb-1"
URL = "https://example.com/page"
SECRET_URL = "https://example.com/secret?token=SUPER_SECRET"
SITEMAP_URL = "https://example.com/sitemap.xml"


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


class MutatingRawFetcher:
    """发现返回前并发修改 source 的 sitemap_url：触发 source_changed 跳过。"""

    def __init__(self, body: bytes, maker, source_id: str, new_url: str) -> None:
        self.body = body
        self.maker = maker
        self.source_id = source_id
        self.new_url = new_url

    async def fetch_raw(
        self, url, *, allowed_content_types=SITEMAP_CONTENT_TYPES, max_bytes=None, accept=""
    ) -> RawFetchResult:
        async with self.maker() as db:
            source = await db.get(KnowledgeSource, self.source_id)
            source.sitemap_url = self.new_url
            await db.commit()
        return RawFetchResult(
            final_url=url,
            status_code=200,
            etag=None,
            last_modified=None,
            content_type="application/xml",
            body=self.body,
        )


def _ok(text: str) -> FetchResult:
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


def _urlset(*locs: str) -> bytes:
    body = "".join(f"<url><loc>{loc}</loc></url>" for loc in locs)
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
        f"{body}</urlset>"
    ).encode()


async def _noop_uploader(object_name: str, data: bytes, content_type: str) -> None:
    return None


async def _noop_processor(document_id: str, job_id: int) -> object:
    return True


@pytest_asyncio.fixture
async def env(monkeypatch):
    cs_mod._active_sources.clear()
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
                Organization(id=ORG1, name="Org1", owner_id=USER1),
                KnowledgeBase(id=KB1, organization_id=ORG1, name="KB1", created_by=USER1),
            ]
        )
        await db.commit()

    async def fake_audit(**kwargs):
        return None

    from app.services.audit_service import audit_service

    monkeypatch.setattr(audit_service, "log_activity", fake_audit)
    monkeypatch.setattr(cs_mod, "AsyncSessionLocal", maker)
    yield SimpleNamespace(maker=maker, engine=engine)
    cs_mod._active_sources.clear()
    cs_mod._claimed_lock_tokens.clear()
    await engine.dispose()


async def _create_source(env, *, urls: list[str] | None = None, **kwargs) -> KnowledgeSource:
    async with env.maker() as db:
        return await connector_service.create_source(
            db,
            ORG1,
            name="Source",
            knowledge_base_id=KB1,
            urls=urls if urls is not None else [URL],
            interval_minutes=60,
            enabled=kwargs.pop("enabled", True),
            created_by=USER1,
            **kwargs,
        )


async def _runs(env, source_id: str) -> list[KnowledgeSourceSyncRun]:
    async with env.maker() as db:
        return list(
            (
                await db.execute(
                    select(KnowledgeSourceSyncRun)
                    .where(KnowledgeSourceSyncRun.source_id == source_id)
                    .order_by(KnowledgeSourceSyncRun.id)
                )
            )
            .scalars()
            .all()
        )


async def _sync(env, source: KnowledgeSource, fetcher, **kwargs) -> SyncOutcome:
    return await connector_service.sync_source(
        source.id,
        fetcher=fetcher,
        uploader=_noop_uploader,
        processor=_noop_processor,
        **kwargs,
    )


# ── 终态映射 ────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_success_run_recorded_with_counts_and_scheduled_trigger(env):
    source = await _create_source(env)
    outcome = await _sync(env, source, FakeFetcher({URL: _ok("body")}))
    assert outcome.status == "success"
    runs = await _runs(env, source.id)
    assert len(runs) == 1
    run = runs[0]
    assert run.status == "success"
    assert run.trigger == "scheduled"
    assert (run.ok, run.unchanged, run.failed, run.pruned) == (1, 0, 0, 0)
    assert run.started_at is not None and run.finished_at is not None
    assert run.finished_at >= run.started_at
    assert run.error_code is None and run.error_summary is None


@pytest.mark.asyncio
async def test_partial_run_maps_counts_and_first_error_without_urls(env):
    source = await _create_source(env, urls=[URL, SECRET_URL])
    not_found = ConnectorFetchError("http_404", "目标返回 404", status_code=404, not_found=True)
    outcome = await _sync(
        env,
        source,
        FakeFetcher({URL: _ok("body"), SECRET_URL: not_found}),
    )
    assert outcome.status == "partial"
    run = (await _runs(env, source.id))[0]
    assert run.status == "partial"
    assert (run.ok, run.unchanged, run.failed, run.pruned) == (1, 0, 1, 0)
    assert run.error_code == "http_404"
    assert run.error_summary == "http_404"
    # 运行历史绝不落 URL/查询串/正文。
    assert "example.com" not in (run.error_summary or "")
    assert "SUPER_SECRET" not in (run.error_summary or "")
    assert "SUPER_SECRET" not in (run.error_code or "")


@pytest.mark.asyncio
async def test_failed_run_when_all_items_fail(env):
    source = await _create_source(env)
    error = ConnectorFetchError("http_500", "服务端错误", status_code=500)
    outcome = await _sync(env, source, FakeFetcher({URL: error}))
    assert outcome.status == "failed"
    run = (await _runs(env, source.id))[0]
    assert run.status == "failed"
    assert (run.ok, run.failed) == (0, 1)
    assert run.error_code == "http_500"


@pytest.mark.asyncio
async def test_unchanged_count_recorded(env):
    source = await _create_source(env)
    await _sync(env, source, FakeFetcher({URL: _ok("v1")}))
    outcome = await _sync(env, source, FakeFetcher({URL: _not_modified()}))
    assert outcome.unchanged == 1
    runs = await _runs(env, source.id)
    assert len(runs) == 2
    assert (runs[-1].ok, runs[-1].unchanged) == (1, 1)


@pytest.mark.asyncio
async def test_skipped_disabled_records_terminal_skipped_run(env):
    source = await _create_source(env, enabled=False)
    outcome = await _sync(env, source, FakeFetcher({URL: _ok("body")}))
    assert outcome.status == "skipped" and outcome.skipped_reason == "disabled"
    run = (await _runs(env, source.id))[0]
    assert run.status == "skipped"
    assert run.error_code == "disabled"
    assert (run.ok, run.unchanged, run.failed, run.pruned) == (0, 0, 0, 0)
    assert run.finished_at is not None


@pytest.mark.asyncio
async def test_creator_inactive_records_skipped_run(env):
    source = await _create_source(env)
    async with env.maker() as db:
        user = await db.get(User, USER1)
        user.is_active = False
        await db.commit()
    outcome = await _sync(env, source, FakeFetcher({URL: _ok("body")}))
    assert outcome.status == "skipped" and outcome.skipped_reason == "creator_inactive"
    run = (await _runs(env, source.id))[0]
    assert run.status == "skipped"
    assert run.error_code == "creator_inactive"


@pytest.mark.asyncio
async def test_sitemap_source_changed_records_skipped_run(env):
    source = await _create_source(
        env, urls=[], source_type="sitemap", sitemap_url=SITEMAP_URL
    )
    raw = MutatingRawFetcher(
        _urlset("https://example.com/p1"),
        env.maker,
        source.id,
        "https://example.com/other-sitemap.xml",
    )
    outcome = await _sync(env, source, FakeFetcher({}), sitemap_fetcher=raw)
    assert outcome.status == "skipped" and outcome.skipped_reason == "source_changed"
    run = (await _runs(env, source.id))[0]
    assert run.status == "skipped"
    assert run.error_code == "source_changed"


@pytest.mark.asyncio
async def test_lock_lost_records_skipped_run(env):
    source = await _create_source(env)
    stolen_tokens: list[str] = []

    class StealingFetcher(FakeFetcher):
        async def fetch(self, url, *, etag=None, last_modified=None):
            result = await super().fetch(url, etag=etag, last_modified=last_modified)
            stolen = await cs_mod.claim_source(
                source.id,
                ttl_seconds=60,
                now=cs_mod.utcnow() + timedelta(days=1),
                session_factory=env.maker,
            )
            assert stolen is not None
            stolen_tokens.append(stolen)
            return result

    outcome = await _sync(env, source, StealingFetcher({URL: _ok("stolen")}))
    assert outcome.status == "skipped" and outcome.skipped_reason == "lock_lost"
    run = (await _runs(env, source.id))[0]
    assert run.status == "skipped"
    assert run.error_code == "lock_lost"


# ── 提前返回不产生运行记录 ──────────────────────────────────────────


@pytest.mark.asyncio
async def test_no_run_row_for_locked_early_return(env):
    source = await _create_source(env)
    holder = await cs_mod.claim_source(source.id, ttl_seconds=300, session_factory=env.maker)
    assert holder
    outcome = await _sync(env, source, FakeFetcher({URL: _ok("body")}))
    assert outcome.skipped_reason == "locked"
    assert await _runs(env, source.id) == []


@pytest.mark.asyncio
async def test_no_run_row_for_in_progress_early_return(env):
    source = await _create_source(env)
    cs_mod._active_sources.add(source.id)
    try:
        outcome = await _sync(env, source, FakeFetcher({URL: _ok("body")}))
    finally:
        cs_mod._active_sources.discard(source.id)
    assert outcome.skipped_reason == "in_progress"
    assert await _runs(env, source.id) == []


@pytest.mark.asyncio
async def test_cancellation_during_run_start_releases_lock_and_active(env, monkeypatch):
    """CancelledError 发生在写运行记录期间：finally 必须释放 _active_sources 与 DB 锁。"""
    source = await _create_source(env)

    async def cancelled_start(*args, **kwargs):
        raise asyncio.CancelledError()

    monkeypatch.setattr(connector_service, "_record_run_start", cancelled_start)
    task = asyncio.create_task(_sync(env, source, FakeFetcher({URL: _ok("body")})))
    with pytest.raises(asyncio.CancelledError):
        await task
    assert source.id not in cs_mod._active_sources
    stored = await _get_source(env, source.id)
    assert stored.sync_lock_token is None and stored.sync_lock_until is None
    assert await _runs(env, source.id) == []


# ── 异常 / 中断 / 抢占 ─────────────────────────────────────────────


@pytest.mark.asyncio
async def test_unexpected_exception_records_failed_then_reraises(env, monkeypatch):
    source = await _create_source(env)

    async def boom(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(connector_service, "_sync_source_locked", boom)
    with pytest.raises(RuntimeError):
        await _sync(env, source, FakeFetcher({URL: _ok("body")}))
    run = (await _runs(env, source.id))[0]
    assert run.status == "failed"
    assert run.error_code == "sync_exception"
    assert run.error_summary is None
    assert run.finished_at is not None
    # 原始异常文本绝不进入运行记录。
    assert "boom" not in (run.error_code or "")
    stored = await _get_source(env, source.id)
    assert stored.last_status == "failed"


async def _get_source(env, source_id: str) -> KnowledgeSource:
    async with env.maker() as db:
        return await db.get(KnowledgeSource, source_id)


@pytest.mark.asyncio
async def test_start_marks_stale_running_rows_interrupted(env):
    source = await _create_source(env)
    stale_started = datetime(2026, 1, 1, 10, 0, 0)
    async with env.maker() as db:
        db.add(
            KnowledgeSourceSyncRun(
                source_id=source.id,
                organization_id=ORG1,
                trigger="scheduled",
                status="running",
                started_at=stale_started,
            )
        )
        await db.commit()
    await _sync(env, source, FakeFetcher({URL: _ok("body")}))
    runs = await _runs(env, source.id)
    assert len(runs) == 2
    stale, fresh = runs
    assert stale.status == "failed"
    assert stale.error_code == RUN_ERROR_INTERRUPTED
    assert stale.finished_at is not None
    assert fresh.status == "success"


@pytest.mark.asyncio
async def test_finish_does_not_overwrite_new_running_row(env):
    """失锁旧运行收尾时 WHERE status='running'：不得覆盖新持有者的行。"""
    source = await _create_source(env)
    old_id = await connector_service._start_sync_run(source.id, trigger="scheduled")
    assert old_id is not None
    # 新持有者开始：旧行被标 interrupted，并插入新的 running 行。
    new_id = await connector_service._start_sync_run(source.id, trigger="scheduled")
    assert new_id is not None and new_id != old_id
    # 旧运行晚到的收尾（例如 lock_lost 后同步核心才返回）。
    await connector_service._finish_sync_run(
        source.id,
        old_id,
        outcome=SyncOutcome(source_id=source.id, status="success", ok=1),
    )
    runs = {run.id: run for run in await _runs(env, source.id)}
    assert runs[old_id].status == "failed"
    assert runs[old_id].error_code == RUN_ERROR_INTERRUPTED
    assert runs[old_id].ok == 0, "旧运行不得把计数写到自己已收尾的行"
    assert runs[new_id].status == "running"
    assert runs[new_id].finished_at is None


# ── 保留策略 ────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_retention_keeps_newest_n_per_source(env, monkeypatch):
    monkeypatch.setattr(cs_mod.settings, "CONNECTOR_SYNC_RUN_RETENTION", 3)
    source = await _create_source(env)
    other = await _create_source(env, urls=["https://example.com/other"])
    run_ids: list[int] = []
    for index in range(5):
        await _sync(env, source, FakeFetcher({URL: _ok(f"v{index}")}))
        runs = await _runs(env, source.id)
        run_ids.append(max(run.id for run in runs))
    # 其它源的历史不受影响。
    await _sync(env, other, FakeFetcher({"https://example.com/other": _ok("x")}))
    runs = await _runs(env, source.id)
    assert len(runs) == 3
    assert [run.id for run in runs] == run_ids[-3:]
    assert len(await _runs(env, other.id)) == 1


@pytest.mark.asyncio
async def test_retention_never_deletes_current_run(env, monkeypatch):
    monkeypatch.setattr(cs_mod.settings, "CONNECTOR_SYNC_RUN_RETENTION", 1)
    source = await _create_source(env)
    for index in range(3):
        await _sync(env, source, FakeFetcher({URL: _ok(f"v{index}")}))
    runs = await _runs(env, source.id)
    assert len(runs) == 1
    assert runs[0].status == "success"
    assert runs[0].finished_at is not None


@pytest.mark.asyncio
async def test_start_only_runs_are_capped_by_retention(env, monkeypatch):
    """崩溃循环只写 running 行、从不收尾时，start 时也必须按 N 清理。"""
    monkeypatch.setattr(cs_mod.settings, "CONNECTOR_SYNC_RUN_RETENTION", 3)
    source = await _create_source(env)
    run_ids: list[int] = []
    for _ in range(10):
        run_id = await connector_service._start_sync_run(source.id, trigger="scheduled")
        assert run_id is not None
        run_ids.append(run_id)
    runs = await _runs(env, source.id)
    assert len(runs) == 3
    assert [run.id for run in runs] == run_ids[-3:]
    assert runs[-1].status == "running"


# ── trigger 闭集 ───────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_manual_trigger_recorded_and_unknown_falls_back_to_scheduled(env):
    source = await _create_source(env)
    await _sync(env, source, FakeFetcher({URL: _ok("v1")}), trigger="manual")
    await _sync(env, source, FakeFetcher({URL: _ok("v2")}), trigger="bogus")
    runs = await _runs(env, source.id)
    assert [run.trigger for run in runs] == ["manual", "scheduled"]


@pytest.mark.asyncio
async def test_start_background_sync_defaults_to_manual_trigger(env, monkeypatch):
    captured: list[dict] = []

    async def fake_sync(source_id, **kwargs):
        captured.append({"source_id": source_id, **kwargs})
        return

    class FakeTask:
        def add_done_callback(self, callback):
            return None

    coros = []

    def fake_create_task(coro):
        coros.append(coro)
        return FakeTask()

    monkeypatch.setattr(connector_service, "sync_source", fake_sync)
    monkeypatch.setattr(cs_mod.asyncio, "create_task", fake_create_task)
    connector_service.start_background_sync("src-x")
    assert len(coros) == 1
    await coros[0]
    assert captured[0]["trigger"] == "manual"
    assert captured[0]["advance_schedule"] is False


@pytest.mark.asyncio
async def test_scheduler_claimed_sync_defaults_to_scheduled(env):
    """调度领取后消费 token 的同步（不传 trigger）默认记 scheduled。"""
    source = await _create_source(env)
    async with env.maker() as db:
        src = await db.get(KnowledgeSource, source.id)
        src.next_sync_at = cs_mod.utcnow() - timedelta(minutes=1)
        await db.commit()
    claimed = await cs_mod.claim_due_sources(
        cs_mod.utcnow(), limit=1, session_factory=env.maker
    )
    assert claimed == [source.id]
    outcome = await _sync(
        env,
        source,
        FakeFetcher({URL: _ok("scheduled body")}),
        advance_schedule=False,
    )
    assert outcome.status == "success"
    run = (await _runs(env, source.id))[0]
    assert run.trigger == "scheduled"


# ── 有界错误汇总 / 截断 ─────────────────────────────────────────────


@pytest.mark.asyncio
async def test_error_summary_is_bounded_unique_codes_and_error_code_truncated(env):
    source = await _create_source(env)
    run_id = await connector_service._start_sync_run(
        source.id, trigger="scheduled", started=datetime(2026, 1, 1, 12, 0, 0)
    )
    assert run_id is not None
    long_code = "c" * 200
    errors = [long_code, "http_404", "http_404"] + [f"err_{i:02d}" for i in range(12)]
    outcome = SyncOutcome(
        source_id=source.id,
        status="failed",
        ok=0,
        unchanged=0,
        failed=len(errors),
        pruned=2,
        errors=errors,
    )
    await connector_service._finish_sync_run(source.id, run_id, outcome=outcome)
    run = (await _runs(env, source.id))[0]
    assert run.error_code == long_code[:64]
    assert run.error_summary is not None
    assert len(run.error_summary) <= 500
    # 只含有界去重后的错误码（最多 10 项），不含任何 URL。
    assert "example.com" not in run.error_summary
    expected = sorted({long_code, "http_404", *[f"err_{i:02d}" for i in range(12)]})[:10]
    assert run.error_summary == ", ".join(expected)[:500]
    assert (run.failed, run.pruned) == (len(errors), 2)
    assert run.status == "failed"


# ── 运行记录失败不影响同步 ─────────────────────────────────────────


@pytest.mark.asyncio
async def test_run_start_failure_does_not_break_sync(env):
    source = await _create_source(env)

    def raise_on_run_insert(conn, cursor, statement, parameters, context, executemany):
        if "knowledge_source_sync_runs" in statement and statement.lstrip().upper().startswith(
            "INSERT"
        ):
            raise RuntimeError("run table unavailable")

    sa_event.listen(env.engine.sync_engine, "before_cursor_execute", raise_on_run_insert)
    outcome = await _sync(env, source, FakeFetcher({URL: _ok("still works")}))
    assert outcome.status == "success" and outcome.ok == 1
    stored = await _get_source(env, source.id)
    assert stored.last_status == "success"
    # 运行记录写失败：一行也没有，但同步结果与 source 状态完好。
    assert await _runs(env, source.id) == []


@pytest.mark.asyncio
async def test_run_finish_failure_does_not_break_sync(env, monkeypatch):
    source = await _create_source(env)

    async def broken_finish(*args, **kwargs):
        raise RuntimeError("run table unavailable")

    # 收尾助手自身抛错也必须被哨兵包装吞掉，绝不改变同步返回值。
    monkeypatch.setattr(connector_service, "_finish_sync_run", broken_finish)
    outcome = await _sync(env, source, FakeFetcher({URL: _ok("still works")}))
    assert outcome.status == "success" and outcome.ok == 1
    runs = await _runs(env, source.id)
    # 收尾失败留下诚实 running 行（下一轮开始会被标 interrupted），同步不受影响。
    assert len(runs) == 1 and runs[0].status == "running"


@pytest.mark.asyncio
async def test_exception_path_survives_run_recording_failure(env, monkeypatch):
    source = await _create_source(env)

    async def boom(*args, **kwargs):
        raise RuntimeError("sync boom")

    async def broken_finish(*args, **kwargs):
        raise RuntimeError("record boom")

    monkeypatch.setattr(connector_service, "_sync_source_locked", boom)
    # 让收尾助手本身抛（绕过其内部吞异常），证明同步的原始异常仍会抛出。
    monkeypatch.setattr(connector_service, "_finish_sync_run", broken_finish)
    with pytest.raises(RuntimeError, match="sync boom"):
        await _sync(env, source, FakeFetcher({URL: _ok("body")}))
    # 收尾失败不阻止锁释放与失败状态写入。
    stored = await _get_source(env, source.id)
    assert stored.last_status == "failed"
    assert stored.sync_lock_token is None

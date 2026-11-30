"""批次二十七：连接器同步失败告警测试。

覆盖验收点：

- 仅终态 failed 触发（含全部页面失败、sitemap 发现失败、未预期异常收尾）；
  success / partial / skipped 一律不触发；
- 每源 alert_on_failure 开关（默认开）；关闭后不告警；
- 冷却窗口（CONNECTOR_ALERT_COOLDOWN_MINUTES）内不重复、过后再告警；
- 条件 UPDATE 抢占：不同运行先后 failed 收尾时冷却窗口内只告警一次；
- 重复 finalize 同一运行（rowcount=0）不重复告警；
- 收件人：owner + active OrgAdmin，去重、排除 inactive/非管理员、按 id 排序、
  上限 CONNECTOR_ALERT_MAX_RECIPIENTS；
- 通知标题/正文有界，不含 URL/查询串/正文/邮箱；审计 connector_alert 只含
  源 id/收件人数/错误码；
- 告警失败（通知抛异常）不影响同步结果与运行记录，且告警入口自身不外抛。
"""

from __future__ import annotations

import hashlib
from datetime import timedelta

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

import app.models  # noqa: F401  # 注册全部表供 create_all
import app.services.connector_alert_service as ca_mod
import app.services.connector_service as cs_mod
from app.core.config import settings
from app.core.database import Base
from app.core.time_utils import utcnow
from app.models.knowledge_base import KnowledgeBase
from app.models.knowledge_source import KnowledgeSource, KnowledgeSourceSyncRun
from app.models.notification import Notification
from app.models.organization import Organization
from app.models.rbac import (
    ORG_ADMIN_ROLE_NAME,
    Role,
    user_organization_role_association,
)
from app.models.user import User
from app.services import notification_service
from app.services.audit_service import audit_service
from app.services.connector_alert_service import ALERT_TITLE_PREFIX, notify_sync_failure
from app.services.connector_fetch import (
    SITEMAP_CONTENT_TYPES,
    ConnectorFetchError,
    FetchResult,
)
from app.services.connector_service import SyncOutcome, connector_service

ORG1 = 1
OWNER = 1
ADMIN2 = 2
ADMIN_INACTIVE = 3
MEMBER = 4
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


class FailingRawFetcher:
    """sitemap 发现阶段直接失败（ConnectorFetchError）。"""

    def __init__(self, error: Exception) -> None:
        self.error = error

    async def fetch_raw(
        self, url, *, allowed_content_types=SITEMAP_CONTENT_TYPES, max_bytes=None, accept=""
    ):
        raise self.error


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
                    id=OWNER,
                    username="owner",
                    email="owner@example.com",
                    hashed_password="x",
                    organization_id=ORG1,
                    role="user",
                    is_active=True,
                ),
                User(
                    id=ADMIN2,
                    username="admin2",
                    email="admin2@example.com",
                    hashed_password="x",
                    organization_id=ORG1,
                    role="user",
                    is_active=True,
                ),
                User(
                    id=ADMIN_INACTIVE,
                    username="inactive-admin",
                    email="inactive@example.com",
                    hashed_password="x",
                    organization_id=ORG1,
                    role="user",
                    is_active=False,
                ),
                User(
                    id=MEMBER,
                    username="member",
                    email="member@example.com",
                    hashed_password="x",
                    organization_id=ORG1,
                    role="user",
                    is_active=True,
                ),
                Organization(id=ORG1, name="Org1", owner_id=OWNER),
                KnowledgeBase(id=KB1, organization_id=ORG1, name="KB1", created_by=OWNER),
            ]
        )
        await db.flush()
        admin_role = Role(
            name=ORG_ADMIN_ROLE_NAME,
            description="test org admin",
            is_system_role=False,
        )
        db.add(admin_role)
        await db.flush()
        for user_id in (OWNER, ADMIN2, ADMIN_INACTIVE):
            await db.execute(
                user_organization_role_association.insert().values(
                    user_id=user_id, organization_id=ORG1, role_id=admin_role.id
                )
            )
        await db.commit()

    audit_calls: list[dict] = []

    async def fake_audit(**kwargs):
        audit_calls.append(kwargs)

    monkeypatch.setattr(audit_service, "log_activity", fake_audit)
    monkeypatch.setattr(cs_mod, "AsyncSessionLocal", maker)
    monkeypatch.setattr(ca_mod, "AsyncSessionLocal", maker)
    yield {"maker": maker, "engine": engine, "audits": audit_calls}
    cs_mod._active_sources.clear()
    cs_mod._claimed_lock_tokens.clear()
    await engine.dispose()


async def _create_source(
    env,
    *,
    name: str = "Source",
    urls: list[str] | None = None,
    created_by: int = OWNER,
    alert_on_failure: bool = True,
    **kwargs,
) -> KnowledgeSource:
    async with env["maker"]() as db:
        return await connector_service.create_source(
            db,
            ORG1,
            name=name,
            knowledge_base_id=KB1,
            urls=urls if urls is not None else [URL],
            interval_minutes=60,
            enabled=kwargs.pop("enabled", True),
            created_by=created_by,
            alert_on_failure=alert_on_failure,
            **kwargs,
        )


async def _sync(env, source: KnowledgeSource, fetcher, **kwargs) -> SyncOutcome:
    return await connector_service.sync_source(
        source.id,
        fetcher=fetcher,
        uploader=_noop_uploader,
        processor=_noop_processor,
        **kwargs,
    )


async def _notifications(env) -> list[Notification]:
    async with env["maker"]() as db:
        return list(
            (await db.execute(select(Notification).order_by(Notification.user_id))).scalars().all()
        )


def _alert_audits(env) -> list[dict]:
    return [call for call in env["audits"] if call.get("action") == "connector_alert"]


def _server_error() -> ConnectorFetchError:
    return ConnectorFetchError("http_500", "服务端错误", status_code=500)


# ── 触发条件 ────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_failed_run_alerts_owner_and_active_admins_once(env):
    source = await _create_source(env)
    outcome = await _sync(env, source, FakeFetcher({URL: _server_error()}))
    assert outcome.status == "failed"

    notes = await _notifications(env)
    # owner 同时是 OrgAdmin：去重；inactive admin 与普通成员排除。
    assert [note.user_id for note in notes] == [OWNER, ADMIN2]
    for note in notes:
        assert note.title == f"{ALERT_TITLE_PREFIX}Source"
        assert note.type == "system"
        assert note.target_route == "KnowledgeSources"
        assert note.target_id == source.id
        assert "url" in note.content
        assert "http_500" in note.content
        assert "example.com" not in note.content and "example.com" not in note.title
        assert "SUPER_SECRET" not in note.content and "SUPER_SECRET" not in note.title
        assert "@" not in note.title and "@" not in note.content

    audits = _alert_audits(env)
    assert len(audits) == 1
    audit = audits[0]
    assert audit["target_type"] == "knowledge_source"
    assert audit["target_id"] == source.id
    assert "收件人 2" in audit["detail"]
    assert "http_500" in audit["detail"]
    assert "example.com" not in audit["detail"]
    assert "@" not in audit["detail"]

    async with env["maker"]() as db:
        stored = await db.get(KnowledgeSource, source.id)
        assert stored.last_alert_at is not None


@pytest.mark.asyncio
async def test_success_partial_and_skipped_do_not_alert(env):
    ok_source = await _create_source(env, name="OK")
    outcome = await _sync(env, ok_source, FakeFetcher({URL: _ok("body")}))
    assert outcome.status == "success"

    partial_source = await _create_source(env, name="Partial", urls=[URL, SECRET_URL])
    outcome = await _sync(
        env,
        partial_source,
        FakeFetcher({URL: _ok("body"), SECRET_URL: _server_error()}),
    )
    assert outcome.status == "partial"

    skipped_source = await _create_source(env, name="Skipped", enabled=False)
    outcome = await _sync(env, skipped_source, FakeFetcher({URL: _ok("body")}))
    assert outcome.status == "skipped"

    assert await _notifications(env) == []
    assert _alert_audits(env) == []
    async with env["maker"]() as db:
        for source_id in (ok_source.id, partial_source.id, skipped_source.id):
            stored = await db.get(KnowledgeSource, source_id)
            assert stored.last_alert_at is None


@pytest.mark.asyncio
async def test_sitemap_discovery_failure_alerts_with_stable_error_code(env):
    source = await _create_source(
        env, name="Site", urls=[], source_type="sitemap", sitemap_url=SITEMAP_URL
    )
    raw = FailingRawFetcher(
        ConnectorFetchError("sitemap_http_500", "sitemap 拉取失败", status_code=500)
    )
    outcome = await _sync(env, source, FakeFetcher({}), sitemap_fetcher=raw)
    assert outcome.status == "failed"

    notes = await _notifications(env)
    assert [note.user_id for note in notes] == [OWNER, ADMIN2]
    assert "sitemap_http_500" in notes[0].content
    assert "sitemap" in notes[0].content
    assert "example.com" not in notes[0].content
    assert len(_alert_audits(env)) == 1


@pytest.mark.asyncio
async def test_unexpected_exception_path_alerts_with_sync_exception(env, monkeypatch):
    source = await _create_source(env)

    async def boom(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(connector_service, "_sync_source_locked", boom)
    # 未预期异常：SyncOutcome 不产生，但运行行按 failed 收尾 → 告警。
    with pytest.raises(RuntimeError):
        await _sync(env, source, FakeFetcher({}))
    notes = await _notifications(env)
    assert [note.user_id for note in notes] == [OWNER, ADMIN2]
    assert "sync_exception" in notes[0].content


@pytest.mark.asyncio
async def test_alert_switch_off_suppresses_notification(env):
    source = await _create_source(env, alert_on_failure=False)
    outcome = await _sync(env, source, FakeFetcher({URL: _server_error()}))
    assert outcome.status == "failed"
    assert await _notifications(env) == []
    assert _alert_audits(env) == []
    async with env["maker"]() as db:
        stored = await db.get(KnowledgeSource, source.id)
        assert stored.alert_on_failure is False
        assert stored.last_alert_at is None


# ── 冷却 / 抢占 / 重复 finalize ─────────────────────────────────────


@pytest.mark.asyncio
async def test_cooldown_suppresses_then_allows_after_window(env):
    source = await _create_source(env)
    assert (await _sync(env, source, FakeFetcher({URL: _server_error()}))).status == "failed"
    assert len(await _notifications(env)) == 2

    # 冷却窗口内再次失败：运行记录照常，但不重复通知。
    assert (await _sync(env, source, FakeFetcher({URL: _server_error()}))).status == "failed"
    assert len(await _notifications(env)) == 2

    # 回拨 last_alert_at 到冷却窗口之外；同时把既存通知的创建时间拨老，避免
    # notification_service 自身「同一 title+user 1 分钟内去重」干扰本用例。
    async with env["maker"]() as db:
        stored = await db.get(KnowledgeSource, source.id)
        stored.last_alert_at = utcnow() - timedelta(minutes=61)
        for note in (await db.execute(select(Notification))).scalars().all():
            note.created_at = utcnow() - timedelta(minutes=2)
        await db.commit()
    assert (await _sync(env, source, FakeFetcher({URL: _server_error()}))).status == "failed"
    assert len(await _notifications(env)) == 4
    assert len(_alert_audits(env)) == 2


@pytest.mark.asyncio
async def test_two_failed_finalizes_alert_once_within_cooldown(env):
    """两个运行先后收尾为 failed：条件 UPDATE 只让第一个抢占成功。"""
    source = await _create_source(env)
    async with env["maker"]() as db:
        runs = [
            KnowledgeSourceSyncRun(
                source_id=source.id,
                organization_id=ORG1,
                trigger="scheduled",
                status="running",
                started_at=utcnow(),
            )
            for _ in range(2)
        ]
        db.add_all(runs)
        await db.commit()
        run_ids = [run.id for run in runs]

    outcome = SyncOutcome(source_id=source.id, status="failed", failed=1, errors=["http_500"])
    for run_id in run_ids:
        await connector_service._record_run_finish(source.id, run_id, outcome=outcome)

    assert len(await _notifications(env)) == 2
    assert len(_alert_audits(env)) == 1
    async with env["maker"]() as db:
        finalized = list(
            (
                await db.execute(
                    select(KnowledgeSourceSyncRun.status).where(
                        KnowledgeSourceSyncRun.id.in_(run_ids)
                    )
                )
            )
            .scalars()
            .all()
        )
        assert finalized == ["failed", "failed"]


@pytest.mark.asyncio
async def test_duplicate_finalize_of_same_run_does_not_alert_twice(env, monkeypatch):
    monkeypatch.setattr(settings, "CONNECTOR_ALERT_COOLDOWN_MINUTES", 0)
    source = await _create_source(env)
    assert (await _sync(env, source, FakeFetcher({URL: _server_error()}))).status == "failed"
    assert len(await _notifications(env)) == 2

    async with env["maker"]() as db:
        run_id = (
            await db.execute(
                select(KnowledgeSourceSyncRun.id).where(
                    KnowledgeSourceSyncRun.source_id == source.id
                )
            )
        ).scalar_one()
    outcome = SyncOutcome(source_id=source.id, status="failed", failed=1, errors=["http_500"])
    await connector_service._record_run_finish(source.id, run_id, outcome=outcome)

    assert len(await _notifications(env)) == 2
    assert len(_alert_audits(env)) == 1


# ── 收件人 ──────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_recipients_are_capped_sorted_and_active(env):
    async with env["maker"]() as db:
        admin_role = (
            await db.execute(select(Role).where(Role.name == ORG_ADMIN_ROLE_NAME))
        ).scalar_one()
        extra_ids = list(range(10, 35))  # 25 个 active OrgAdmin
        db.add_all(
            [
                User(
                    id=user_id,
                    username=f"extra{user_id}",
                    email=f"extra{user_id}@example.com",
                    hashed_password="x",
                    organization_id=ORG1,
                    role="user",
                    is_active=True,
                )
                for user_id in extra_ids
            ]
        )
        await db.flush()
        for user_id in extra_ids:
            await db.execute(
                user_organization_role_association.insert().values(
                    user_id=user_id, organization_id=ORG1, role_id=admin_role.id
                )
            )
        await db.commit()

    source = await _create_source(env)
    assert (await _sync(env, source, FakeFetcher({URL: _server_error()}))).status == "failed"

    notes = await _notifications(env)
    expected = sorted({OWNER, ADMIN2, *extra_ids})[:20]
    assert [note.user_id for note in notes] == expected
    assert ADMIN_INACTIVE not in [note.user_id for note in notes]
    assert MEMBER not in [note.user_id for note in notes]


@pytest.mark.asyncio
async def test_no_active_recipients_no_claim_and_no_audit(env):
    source = await _create_source(env, created_by=MEMBER)
    async with env["maker"]() as db:
        for user_id in (OWNER, ADMIN2):
            user = await db.get(User, user_id)
            user.is_active = False
        await db.commit()

    outcome = await _sync(env, source, FakeFetcher({URL: _server_error()}))
    assert outcome.status == "failed"
    assert await _notifications(env) == []
    assert _alert_audits(env) == []
    async with env["maker"]() as db:
        stored = await db.get(KnowledgeSource, source.id)
        assert stored.last_alert_at is None


# ── 旁路语义 / 有界内容 ─────────────────────────────────────────────


@pytest.mark.asyncio
async def test_notification_failure_never_breaks_sync_or_alert_entry(env, monkeypatch):
    async def exploding_create(*args, **kwargs):
        raise RuntimeError("notification backend down")

    monkeypatch.setattr(notification_service, "create_notification", exploding_create)
    source = await _create_source(env)
    outcome = await _sync(env, source, FakeFetcher({URL: _server_error()}))
    assert outcome.status == "failed"

    async with env["maker"]() as db:
        run = (
            await db.execute(
                select(KnowledgeSourceSyncRun).where(KnowledgeSourceSyncRun.source_id == source.id)
            )
        ).scalar_one()
        assert run.status == "failed"
        stored = await db.get(KnowledgeSource, source.id)
        assert stored.last_status == "failed"

    # 旁路入口自身不外抛：新源直接调用也只返回 0。
    second = await _create_source(env, name="Second")
    assert (
        await notify_sync_failure(second.id, error_code="http_500", session_factory=env["maker"])
        == 0
    )


@pytest.mark.asyncio
async def test_title_and_content_are_bounded_without_urls(env):
    long_name = "N" * 200
    source = await _create_source(env, name=long_name, urls=[SECRET_URL])
    outcome = await _sync(env, source, FakeFetcher({SECRET_URL: _server_error()}))
    assert outcome.status == "failed"

    notes = await _notifications(env)
    assert notes
    for note in notes:
        assert len(note.title) <= 255
        assert note.title.startswith(ALERT_TITLE_PREFIX)
        assert len(note.content) <= 1200
        assert "SUPER_SECRET" not in note.content
        assert "example.com" not in note.content
        assert "token=" not in note.content
        assert "@" not in note.content


@pytest.mark.asyncio
async def test_internal_alert_failure_is_swallowed(env, monkeypatch):
    """告警内部步骤（源/收件人查询）异常必须在入口吞掉，绝不外抛。"""
    source = await _create_source(env)

    async def boom(*args, **kwargs):
        raise RuntimeError("lookup failed")

    monkeypatch.setattr(ca_mod, "_load_source", boom)
    assert (
        await notify_sync_failure(source.id, error_code="http_500", session_factory=env["maker"])
        == 0
    )

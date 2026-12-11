"""批次六十七 P1：预算闸门快照缓存（硬停正确性 + 查询数护栏）。

审计结论：每个 LLM/变体调用都执行 settings SELECT + 月度 SUM + 告警键查询，
200 次 playground 调用在 20k 用量行时至少 4.4s 串行闸门时间。修复引入
短 TTL 进程内快照，并要求：

- 200 次连续检查的 DB 查询数是有界的（缓存命中零查询）；
- settings 更新后立即失效（改配额后下一次检查立刻 429）；
- token usage 落库后立即失效（record_token_usage 写路径）；
- 超限稳态下告警键查询也只发生一次（60s TTL 缓存）。

删除任一缓存/失效接线都会让本文件对应用例 RED。
"""

from __future__ import annotations

import time
from datetime import UTC, datetime
from decimal import Decimal

import pytest
from sqlalchemy import event, insert
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

import app.models  # noqa: F401 — 注册全部表
from app.api.v1.endpoints.token_usage import record_token_usage
from app.core.database import Base
from app.exceptions import QuotaExceededError
from app.models.organization import Organization
from app.models.organization_settings import OrganizationSettings
from app.models.token_usage import TokenUsageRecord
from app.models.user import User
from app.services.organization_settings_service import (
    QUOTA_SNAPSHOT_TTL_SECONDS,
    MonthlyUsage,
)
from app.services.organization_settings_service import (
    organization_settings_service as settings_service,
)

ORG = 1
USER = 1

pytestmark = pytest.mark.asyncio


@pytest.fixture
async def db_factory(monkeypatch):
    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as session:
        session.add(Organization(id=ORG, name="org-a", owner_id=USER))
        session.add(
            User(
                id=USER,
                username="u1",
                email="u1@example.com",
                hashed_password="x",
                organization_id=ORG,
                is_active=True,
            )
        )
        await session.commit()
    # record_token_usage 内部从 app.core.database 取独立 session factory；
    # 指到同一个内存库，才能验证「用量写入 → 快照失效」的真实接线。
    monkeypatch.setattr("app.core.database.AsyncSessionLocal", factory)
    yield factory
    await engine.dispose()


async def _set_budget(
    factory, *, token_quota: int | None, thresholds: list[int] | None = None
) -> None:
    async with factory() as session:
        session.add(
            OrganizationSettings(
                organization_id=ORG,
                monthly_token_quota=token_quota,
                budget_warning_thresholds=thresholds,
                budget_alert_enabled=bool(thresholds),
                budget_alert_recipients=[USER],
            )
        )
        await session.commit()
    settings_service.invalidate_quota_cache(ORG)


async def _add_usage(factory, tokens: int, *, rows: int = 1) -> None:
    async with factory() as session:
        record = {
            "user_id": USER,
            "organization_id": ORG,
            "model": "m",
            "source": "rag_chat",
            "input_tokens": tokens,
            "output_tokens": 0,
            "created_at": datetime.now(UTC),
        }
        for start in range(0, rows, 500):
            batch = [dict(record) for _ in range(min(500, rows - start))]
            await session.execute(insert(TokenUsageRecord), batch)
        await session.commit()
    settings_service.invalidate_quota_snapshot(ORG)


def _capture(engine):
    statements: list[str] = []

    def _before(conn, cursor, statement, parameters, context, executemany):  # noqa: ANN001
        statements.append(statement)

    event.listen(engine.sync_engine, "before_cursor_execute", _before)
    return statements, lambda: event.remove(engine.sync_engine, "before_cursor_execute", _before)


async def _assert_quota_raises(factory, expected_used: int) -> None:
    async with factory() as session:
        with pytest.raises(QuotaExceededError) as excinfo:
            await settings_service.ensure_monthly_quota(session, ORG)
    assert excinfo.value.detail["used"] == expected_used


async def test_200_gate_checks_use_bounded_db_queries(db_factory):
    # 配额远高于用量：每次检查都通过，不会触发告警查询。
    await _set_budget(db_factory, token_quota=10_000_000_000)
    await _add_usage(db_factory, tokens=10, rows=20_000)  # 20k 行、200k token

    engine = db_factory.kw["bind"]  # async_sessionmaker -> engine
    statements, detach = _capture(engine)
    started = time.perf_counter()
    try:
        async with db_factory() as session:
            for _ in range(200):
                await settings_service.ensure_monthly_quota(session, ORG, user=None)
    finally:
        elapsed = time.perf_counter() - started
        detach()

    # 未缓存时是 2 查询/次 = 400 次；带 TTL 快照只需 1–2 次刷新。
    assert len(statements) <= 8, (
        f"200 次预算检查触发了 {len(statements)} 条 SQL；快照缓存未生效：\n"
        + "\n".join(statements[:10])
    )
    # 计时仅作报告参考；20k 行 SUM 单次约数毫秒，200 次未缓存会到秒级。
    assert elapsed < 2.0, f"200 次预算检查耗时 {elapsed:.3f}s，疑似缓存失效"
    # TTL 常量本身也是契约的一部分（太短会让审批/playground 回到每调用一查）。
    assert QUOTA_SNAPSHOT_TTL_SECONDS >= 1.0


async def test_settings_update_invalidates_quota_snapshot(db_factory):
    await _set_budget(db_factory, token_quota=1000)
    await _add_usage(db_factory, tokens=500)
    async with db_factory() as session:
        await settings_service.ensure_monthly_quota(session, ORG)  # 缓存 500/1000

    # 生产写路径：update_settings 必须失效快照，下一次检查立即看到新配额。
    async with db_factory() as session:
        await settings_service.update_settings(session, ORG, {"monthly_token_quota": 400})

    await _assert_quota_raises(db_factory, expected_used=500)


async def test_record_token_usage_updates_quota_snapshot(db_factory):
    await _set_budget(db_factory, token_quota=1000)
    await _add_usage(db_factory, tokens=500)
    async with db_factory() as session:
        await settings_service.ensure_monthly_quota(session, ORG)  # 缓存 500/1000

    # 生产用量写路径：独立 session 落库后必须把增量并入快照（否则 TTL 内允许超限）。
    await record_token_usage(None, USER, ORG, "m", "rag_chat", 600, 0)

    await _assert_quota_raises(db_factory, expected_used=1100)


async def test_stale_refresh_cannot_overwrite_invalidated_snapshot(db_factory, monkeypatch):
    """刷新在途时被失效：旧读值不得写回缓存（否则 TTL 内可超限放行）。"""
    await _set_budget(db_factory, token_quota=1000)
    calls = {"n": 0}

    async def _flaky_usage(db, organization_id):  # noqa: ANN001
        calls["n"] += 1
        if calls["n"] == 1:
            # 模拟另一次用量写入在本次刷新读库后完成并失效。
            from app.services.organization_settings_service import invalidate_quota_snapshot

            invalidate_quota_snapshot(ORG)
            return MonthlyUsage(tokens=500, cost_usd=Decimal("0"))
        return MonthlyUsage(tokens=1100, cost_usd=Decimal("0"))

    monkeypatch.setattr(settings_service, "get_monthly_usage_summary", _flaky_usage)

    async with db_factory() as session:
        with pytest.raises(QuotaExceededError) as excinfo:
            await settings_service.ensure_monthly_quota(session, ORG)
    assert excinfo.value.detail["used"] == 1100
    assert calls["n"] >= 2, "代次变化后必须重读，而不是把旧快照写回缓存"


async def test_interleaved_checks_and_usage_writes_keep_gate_cached(db_factory):
    """200 次闸门 + 200 次记账不得退化成 ~400 次 SELECT（增量更新快照）。"""
    await _set_budget(db_factory, token_quota=10_000_000_000)
    engine = db_factory.kw["bind"]
    statements, detach = _capture(engine)
    started = time.perf_counter()
    try:
        for _ in range(200):
            await settings_service.ensure_monthly_quota_cached(db_factory, ORG)
            await record_token_usage(None, USER, ORG, "m", "rag_chat", 1, 0)
    finally:
        elapsed = time.perf_counter() - started
        detach()

    selects = [sql for sql in statements if sql.lstrip().lower().startswith("select")]
    # 1 次快照刷新 = settings SELECT + 月度 SUM；TTL 若在循环中过期会多一轮。
    assert len(selects) <= 8, (
        f"200 次闸门 + 200 次记账触发了 {len(selects)} 条 SELECT；"
        "usage 增量/失效策略未生效：" + "\n".join(selects[:10])
    )
    assert elapsed < 10.0, f"200 次闸门+记账耗时 {elapsed:.2f}s"


async def test_existing_alert_keys_are_cached_per_org_period(db_factory):
    await _set_budget(db_factory, token_quota=100, thresholds=[80, 100])
    await _add_usage(db_factory, tokens=100)

    async with db_factory() as session:
        with pytest.raises(QuotaExceededError):
            await settings_service.ensure_monthly_quota(session, ORG)  # 派发 80/100 告警

    engine = db_factory.kw["bind"]
    statements, detach = _capture(engine)
    try:
        for _ in range(3):
            async with db_factory() as session:
                with pytest.raises(QuotaExceededError):
                    await settings_service.ensure_monthly_quota(session, ORG)
    finally:
        detach()

    alert_selects = [sql for sql in statements if "from budget_alerts" in sql.lower()]
    assert alert_selects == [], (
        "超限稳态下不得每次调用都查询 budget_alerts（告警键应走 60s TTL 缓存）：\n"
        + "\n".join(alert_selects)
    )


async def test_snapshot_ttl_expiry_refreshes_from_db(db_factory, monkeypatch):
    """TTL 过期后必须重新读库（跨进程/带外写入的最终兜底）。"""
    await _set_budget(db_factory, token_quota=1000)
    await _add_usage(db_factory, tokens=500)
    async with db_factory() as session:
        await settings_service.ensure_monthly_quota(session, ORG)

    # 绕过失效接线直接写库，模拟其它进程/带外写入，再把 TTL 视为已过期。
    async with db_factory() as session:
        session.add(
            TokenUsageRecord(
                user_id=USER,
                organization_id=ORG,
                model="m",
                source="rag_chat",
                input_tokens=600,
                output_tokens=0,
                created_at=datetime.now(UTC),
            )
        )
        await session.commit()

    import app.services.organization_settings_service as oss

    monkeypatch.setattr(
        oss,
        "_QUOTA_SNAPSHOTS",
        {
            ORG: oss.QuotaSnapshot(
                expires_at=0.0,
                token_quota=1000,
                cost_quota=None,
                usage=oss.MonthlyUsage(tokens=500, cost_usd=Decimal("0")),
                policy=None,
            )
        },
    )
    await _assert_quota_raises(db_factory, expected_used=1100)

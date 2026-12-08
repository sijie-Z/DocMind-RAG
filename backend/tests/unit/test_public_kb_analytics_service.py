"""公开知识库聚合分析服务（批次四十六）判别用例。

变异点（每个用例标题即变异点）：
- 写入不做原子 upsert（先读后写）→ 并发用例丢更新；
- 不做 90 天清理 → 保留用例红；
- get_series 不补零 / 不 clamp → 序列用例红；
- 统计失败向外抛 → 隔离用例红；
- 负值/布尔不归一 → 计数用例红。
"""

from __future__ import annotations

import asyncio
from datetime import timedelta

import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import app.models  # noqa: F401
from app.core.database import Base
from app.models.organization import Organization
from app.models.public_kb import KbPublication, KbPublicationDailyStats
from app.services import public_kb_analytics_service as analytics

PUB = "pub-1"
OTHER_PUB = "pub-2"


@pytest.fixture
async def maker(tmp_path):
    """真实 SQLite 文件 + WAL：并发 upsert 用例需要多连接串行写。"""
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{tmp_path / 'public-kb-analytics.db'}",
        connect_args={"timeout": 30},
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        await conn.execute(text("PRAGMA journal_mode=WAL"))
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as db:
        db.add(Organization(id=1, name="Org", owner_id=1))
        await db.flush()
        db.add_all(
            [
                KbPublication(
                    id=PUB,
                    organization_id=1,
                    knowledge_base_id="kb-1",
                    token_hash="a" * 64,
                    title="Public A",
                    created_by=1,
                ),
                KbPublication(
                    id=OTHER_PUB,
                    organization_id=1,
                    knowledge_base_id="kb-2",
                    token_hash="b" * 64,
                    title="Public B",
                    created_by=1,
                ),
            ]
        )
        await db.commit()
    yield factory
    await engine.dispose()


async def _rows(factory) -> list[KbPublicationDailyStats]:
    async with factory() as db:
        return (
            (
                await db.execute(
                    select(KbPublicationDailyStats).order_by(
                        KbPublicationDailyStats.publication_id, KbPublicationDailyStats.day
                    )
                )
            )
            .scalars()
            .all()
        )


async def test_record_view_and_chat_accumulate(maker):
    await analytics.record_view(PUB, session_factory=maker)
    await analytics.record_view(PUB, session_factory=maker)
    await analytics.record_chat(PUB, messages=2, tokens=19, session_factory=maker)
    await analytics.record_chat(PUB, messages=2, tokens=5, session_factory=maker)
    # 负值/布尔归一为 0，绝不能反向扣减。
    await analytics.record_chat(PUB, messages=-4, tokens=-1, session_factory=maker)

    rows = await _rows(maker)
    assert len(rows) == 1
    row = rows[0]
    assert row.publication_id == PUB
    assert row.day == analytics.utc_day()
    assert row.views == 2
    assert row.chat_requests == 3
    assert row.chat_messages == 4
    assert row.tokens == 24


async def test_concurrent_upsert_has_no_lost_updates(maker):
    """20 个并发 view + 10 个并发 chat 必须精确累加，不能互相覆盖。"""
    await asyncio.gather(*(analytics.record_view(PUB, session_factory=maker) for _ in range(20)))
    await asyncio.gather(
        *(
            analytics.record_chat(PUB, messages=2, tokens=1, session_factory=maker)
            for _ in range(10)
        )
    )
    rows = await _rows(maker)
    assert len(rows) == 1
    assert rows[0].views == 20
    assert rows[0].chat_requests == 10
    assert rows[0].chat_messages == 20
    assert rows[0].tokens == 10


async def test_retention_keeps_last_90_days_only(maker):
    today = analytics.utc_day()
    async with maker() as db:
        for offset in (0, 1, 89, 90, 120):
            db.add(
                KbPublicationDailyStats(
                    publication_id=PUB,
                    day=today - timedelta(days=offset),
                    views=1,
                )
            )
        # 其它发布的旧行不受本发布清理影响（按发布收敛）。
        db.add(
            KbPublicationDailyStats(
                publication_id=OTHER_PUB,
                day=today - timedelta(days=120),
                views=7,
            )
        )
        await db.commit()

    await analytics.record_view(PUB, session_factory=maker)

    rows = await _rows(maker)
    kept = {row.day for row in rows if row.publication_id == PUB}
    assert today in kept
    assert today - timedelta(days=89) in kept
    assert today - timedelta(days=90) not in kept
    assert today - timedelta(days=120) not in kept
    other = {row.day for row in rows if row.publication_id == OTHER_PUB}
    assert today - timedelta(days=120) in other, "清理不得跨发布删除"


async def test_get_series_zero_fills_and_sums_window(maker):
    today = analytics.utc_day()
    async with maker() as db:
        db.add_all(
            [
                KbPublicationDailyStats(
                    publication_id=PUB,
                    day=today - timedelta(days=2),
                    views=5,
                    chat_requests=2,
                    chat_messages=4,
                    tokens=100,
                ),
                KbPublicationDailyStats(
                    publication_id=PUB,
                    day=today,
                    views=1,
                ),
                # 窗口外（40 天前）：不得进入 30 天序列/totals。
                KbPublicationDailyStats(
                    publication_id=PUB,
                    day=today - timedelta(days=40),
                    views=99,
                ),
                # 其它发布同日：不得混入。
                KbPublicationDailyStats(
                    publication_id=OTHER_PUB,
                    day=today,
                    views=77,
                ),
            ]
        )
        await db.commit()

    async with maker() as db:
        data = await analytics.get_series(db, publication_id=PUB, days=30)

    assert data["days"] == 30
    assert len(data["series"]) == 30
    assert data["series"][-1]["day"] == today.isoformat()
    assert data["series"][0]["day"] == (today - timedelta(days=29)).isoformat()
    assert data["series"][-2] == {
        "day": (today - timedelta(days=1)).isoformat(),
        "views": 0,
        "chat_requests": 0,
        "chat_messages": 0,
        "tokens": 0,
    }
    assert data["series"][-3] == {
        "day": (today - timedelta(days=2)).isoformat(),
        "views": 5,
        "chat_requests": 2,
        "chat_messages": 4,
        "tokens": 100,
    }
    assert data["totals"] == {
        "views": 6,
        "chat_requests": 2,
        "chat_messages": 4,
        "tokens": 100,
    }


async def test_get_series_clamps_days(maker):
    async with maker() as db:
        cases = [
            (100_000, 90),
            (91, 90),
            (90, 90),
            (30, 30),
            (0, 1),
            (-7, 1),
            (None, 30),
            ("bad", 30),
            (True, 30),
        ]
        for value, expected in cases:
            data = await analytics.get_series(db, publication_id=PUB, days=value)  # type: ignore[arg-type]
            assert data["days"] == expected, f"days={value!r}"
            assert len(data["series"]) == expected


async def test_record_failure_never_raises(maker):
    """统计写失败只记日志：公开请求路径不会看到异常。"""

    class _BrokenFactory:
        def __call__(self):
            raise RuntimeError("db down")

    broken = _BrokenFactory()
    await analytics.record_view(PUB, session_factory=broken)  # type: ignore[arg-type]
    await analytics.record_chat(
        PUB,
        messages=2,
        tokens=1,
        session_factory=broken,  # type: ignore[arg-type]
    )
    # 空 publication_id 直接跳过（无副作用）。
    await analytics.record_view("", session_factory=maker)

    async with maker() as db:
        data = await analytics.get_series(db, publication_id=PUB)
    assert data["totals"]["views"] == 0
    assert len(await _rows(maker)) == 0

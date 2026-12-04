"""公开知识库访问/聊天聚合分析（批次四十六）。

设计口径：

- **只存聚合计数，不存个人数据**：``kb_publication_daily_stats`` 每行是一个
  发布在一个 UTC 自然日的 views / chat_requests / chat_messages / tokens；
  没有 IP、User-Agent、访客标识、query、回答或 token 明文列，也没有明细表。
- **写入与公开请求隔离**：``record_view`` / ``record_chat`` 使用独立 session
  提交，异常只记 warning（仅异常类型），绝不向公开端点抛出——统计失败不能
  影响匿名访问。调用方仍应再包一层，防止服务被替换/猴补后异常外溢。
- **并发安全**：写入走原子 upsert（MySQL ``ON DUPLICATE KEY UPDATE`` /
  SQLite ``ON CONFLICT DO UPDATE``），并发请求对同一 (publication, day) 行
  做 ``col = col + n``，不存在「先读后写」覆盖。
- **有界保留**：只保留最近 ``RETENTION_DAYS=90`` 天（含今天）；每次成功写入
  顺带删除该发布更早的行。清理按发布收敛，不扫全表、不删除其它发布的数据。
- **UTC 日**：日界固定为 UTC 00:00，与公开聊天日预算的统计窗口一致；服务
  响应中的 ``day`` 为 ``YYYY-MM-DD``。
"""

from __future__ import annotations

import logging
from datetime import UTC, date, datetime, timedelta
from typing import Any

from sqlalchemy import delete, select, update
from sqlalchemy.dialects.mysql import insert as mysql_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.models.public_kb import KbPublicationDailyStats

logger = logging.getLogger(__name__)

# 只保留最近 90 天（含当天）：早于 today-89 的聚合行在写入时清理。
RETENTION_DAYS = 90
DEFAULT_SERIES_DAYS = 30
MAX_SERIES_DAYS = 90
MIN_SERIES_DAYS = 1
# 一次成功问答交换 = 访客消息 1 条 + 助手回答 1 条（公开聊天不持久化会话，
# 该值只用于聚合口径，不来自客户端 history，避免被伪造放大）。
CHAT_MESSAGES_PER_REQUEST = 2

_COUNTER_COLUMNS = ("views", "chat_requests", "chat_messages", "tokens")


def _non_negative_int(value: Any) -> int:
    """把外部/DB 值归一为非负整数；bool、None、坏字符串一律按 0。"""
    if isinstance(value, bool):
        return 0
    try:
        number = int(value)
    except (TypeError, ValueError, OverflowError):
        return 0
    return max(0, number)


def utc_day(now: datetime | None = None) -> date:
    """当前（或给定时刻的）UTC 自然日；naive 时间按 UTC 解释。"""
    if now is None:
        return datetime.now(UTC).date()
    if now.tzinfo is None:
        now = now.replace(tzinfo=UTC)
    return now.astimezone(UTC).date()


def clamp_days(value: Any) -> int:
    """把 days 收敛到 [1, 90]；缺省/非法值回落到 30。

    这是 API 的**唯一**上界：请求传 100000 也不会放大查询/响应规模。
    """
    if value is None or isinstance(value, bool):
        return DEFAULT_SERIES_DAYS
    try:
        parsed = int(value)
    except (TypeError, ValueError, OverflowError):
        return DEFAULT_SERIES_DAYS
    return max(MIN_SERIES_DAYS, min(parsed, MAX_SERIES_DAYS))


async def _upsert_increments(
    session: AsyncSession,
    *,
    publication_id: str,
    day: date,
    views: int,
    chat_requests: int,
    chat_messages: int,
    tokens: int,
) -> None:
    """原子累加一行；MySQL/SQLite 用方言 upsert，其它方言走尽力回退。"""
    values = {
        "publication_id": publication_id,
        "day": day,
        "views": views,
        "chat_requests": chat_requests,
        "chat_messages": chat_messages,
        "tokens": tokens,
    }
    table = KbPublicationDailyStats
    dialect = session.get_bind().dialect.name

    if dialect == "mysql":
        stmt = mysql_insert(table).values(**values)
        stmt = stmt.on_duplicate_key_update(
            views=table.views + stmt.inserted.views,
            chat_requests=table.chat_requests + stmt.inserted.chat_requests,
            chat_messages=table.chat_messages + stmt.inserted.chat_messages,
            tokens=table.tokens + stmt.inserted.tokens,
        )
        await session.execute(stmt)
        return

    if dialect == "sqlite":
        stmt = sqlite_insert(table).values(**values)
        stmt = stmt.on_conflict_do_update(
            index_elements=["publication_id", "day"],
            set_={
                "views": table.views + stmt.excluded.views,
                "chat_requests": table.chat_requests + stmt.excluded.chat_requests,
                "chat_messages": table.chat_messages + stmt.excluded.chat_messages,
                "tokens": table.tokens + stmt.excluded.tokens,
            },
        )
        await session.execute(stmt)
        return

    # 其它方言（目前产品只支持 MySQL/SQLite）：先原子 UPDATE；行不存在时用
    # savepoint 插入，并与唯一键竞争失败后重试 UPDATE。仅作兼容兜底。
    result = await session.execute(
        update(table)
        .where(table.publication_id == publication_id, table.day == day)
        .values(
            views=table.views + views,
            chat_requests=table.chat_requests + chat_requests,
            chat_messages=table.chat_messages + chat_messages,
            tokens=table.tokens + tokens,
        )
    )
    if result.rowcount:
        return
    try:
        async with session.begin_nested():
            session.add(table(**values))
            await session.flush()
    except IntegrityError:
        await session.execute(
            update(table)
            .where(table.publication_id == publication_id, table.day == day)
            .values(
                views=table.views + views,
                chat_requests=table.chat_requests + chat_requests,
                chat_messages=table.chat_messages + chat_messages,
                tokens=table.tokens + tokens,
            )
        )


async def _cleanup_old_rows(session: AsyncSession, *, publication_id: str, day: date) -> None:
    """删除该发布早于保留窗口的聚合行（有界：按发布 + 按日）。"""
    cutoff = day - timedelta(days=RETENTION_DAYS - 1)
    await session.execute(
        delete(KbPublicationDailyStats).where(
            KbPublicationDailyStats.publication_id == publication_id,
            KbPublicationDailyStats.day < cutoff,
        )
    )


async def _record(
    *,
    publication_id: str,
    views: int = 0,
    chat_requests: int = 0,
    chat_messages: int = 0,
    tokens: int = 0,
    session_factory: async_sessionmaker[AsyncSession] | None = None,
) -> None:
    """独立事务写入 + 保留清理；任何失败都只记日志，不向外抛出。"""
    if not publication_id:
        return
    try:
        # 延迟导入：测试通过 monkeypatch app.core.database.AsyncSessionLocal
        # 把记账指向测试库（与 record_token_usage 的既有做法一致）。
        from app.core.database import AsyncSessionLocal

        factory = session_factory or AsyncSessionLocal
        async with factory() as session:
            day = utc_day()
            await _upsert_increments(
                session,
                publication_id=publication_id,
                day=day,
                views=_non_negative_int(views),
                chat_requests=_non_negative_int(chat_requests),
                chat_messages=_non_negative_int(chat_messages),
                tokens=_non_negative_int(tokens),
            )
            await _cleanup_old_rows(session, publication_id=publication_id, day=day)
            await session.commit()
    except Exception as e:  # noqa: BLE001 — 统计是旁路，绝不影响公开请求
        # 只记异常类型：不落 publication id、token、query 或访客信息。
        logger.warning("Record public kb analytics failed: %s", type(e).__name__)


async def record_view(
    publication_id: str,
    *,
    session_factory: async_sessionmaker[AsyncSession] | None = None,
) -> None:
    """公开元数据成功读取一次 → 当日 views +1（含 iframe/嵌入加载同口径）。"""
    await _record(publication_id=publication_id, views=1, session_factory=session_factory)


async def record_chat(
    publication_id: str,
    *,
    messages: int,
    tokens: int,
    session_factory: async_sessionmaker[AsyncSession] | None = None,
) -> None:
    """一次成功的公开聊天请求 → chat_requests +1、messages、tokens 累加。

    调用方只应在**成功完成**的路径调用（失败/限流/预算拒绝/功能关闭不计）；
    ``tokens`` 用本次请求的实际 usage（input + output），零上下文成功请求为 0。
    """
    await _record(
        publication_id=publication_id,
        chat_requests=1,
        chat_messages=_non_negative_int(messages),
        tokens=_non_negative_int(tokens),
        session_factory=session_factory,
    )


async def get_series(
    db: AsyncSession, *, publication_id: str, days: int = DEFAULT_SERIES_DAYS
) -> dict[str, Any]:
    """按日返回聚合序列（空日补零）+ 窗口 totals。

    返回 ``{"days": <clamp 后>, "totals": {...}, "series": [{day, ...}]}``；
    ``days`` 恒在 [1, 90]，``series`` 长度恒等于 ``days``，最后一天是今天
    （UTC）。不会返回其它发布的任何数据（查询按 publication_id 过滤）。
    """
    window = clamp_days(days)
    end = utc_day()
    start = end - timedelta(days=window - 1)
    rows = (
        (
            await db.execute(
                select(KbPublicationDailyStats).where(
                    KbPublicationDailyStats.publication_id == publication_id,
                    KbPublicationDailyStats.day >= start,
                    KbPublicationDailyStats.day <= end,
                )
            )
        )
        .scalars()
        .all()
    )
    by_day: dict[date, KbPublicationDailyStats] = {}
    for row in rows:
        key = row.day.date() if isinstance(row.day, datetime) else row.day
        by_day[key] = row

    totals = {column: 0 for column in _COUNTER_COLUMNS}
    series: list[dict[str, Any]] = []
    for offset in range(window):
        current = start + timedelta(days=offset)
        row = by_day.get(current)
        item: dict[str, Any] = {"day": current.isoformat()}
        for column in _COUNTER_COLUMNS:
            value = _non_negative_int(getattr(row, column, 0) if row is not None else 0)
            item[column] = value
            totals[column] += value
        series.append(item)
    return {"days": window, "totals": totals, "series": series}

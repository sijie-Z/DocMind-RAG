"""批次六十七 P1：审批收件箱大表分页/排序护栏。

审计结论：``status=all`` 在 20k 任务时 p50 671ms / p95 842ms，pending 侧
``_scan_pending_rows`` 无 LIMIT，会把整组织 JSON 快照拉回 Python 再 heapq 排序。
修复后所有列表路径（pending / decided / expired / cancelled / all）都必须是
SQL 排序 + LIMIT/OFFSET + COUNT。本文件用 1,200 行审批数据钉住：

- 单页行数受 page_size 约束（默认 50 / 上限 200）；
- 分页稳定：page1/page2 不重叠且按时间倒序；
- 每条带 ORDER BY 的页面查询都必须带 LIMIT（删除 LIMIT 会立刻 RED）。
"""

from __future__ import annotations

import time
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import event
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

import app.models  # noqa: F401 — 注册全部表
from app.core.database import Base
from app.models.agent_task import AgentTask, TaskStatus
from app.models.organization import Organization
from app.models.user import User
from app.services.approval_inbox_service import (
    DEFAULT_PAGE_SIZE,
    MAX_PAGE_SIZE,
    ApprovalScope,
    _scan_non_pending,
    list_approvals,
    pending_counts,
)

ORG = 1
PENDING_COUNT = 300
CANCELLED_COUNT = 100
TIMEOUT_COUNT = 100
EXPIRED_COUNT = 100
DECIDED_TASKS = 300
DECISIONS_PER_TASK = 2

pytestmark = pytest.mark.asyncio


def _pending_snapshot(*, hash_char: str, requested_at: float, expires_at: float | None):
    return {
        "run": {
            "pending_approval": {
                "tool_name": "execute_sql",
                "args_hash": hash_char * 16,
                "requested_at": requested_at,
                "expires_at": expires_at,
                "risk_level": "high",
                "reason_code": "high_risk_tool",
                "more_pending": 0,
                "tool_args": {"query": "select 1"},
            },
            "approval_decisions": [],
        }
    }


def _decided_snapshot(task_index: int, created_epoch: float):
    return {
        "run": {
            "approval_decisions": [
                {
                    "tool_name": "execute_sql",
                    "args_hash": f"a{task_index:04d}{index}",
                    "decision": "approve" if index == 0 else "deny",
                    "requested_at": created_epoch + index,
                    "decided_at": datetime.fromtimestamp(
                        created_epoch + index + 1, UTC
                    ).isoformat(),
                    "decided_by": 1,
                    "risk_level": "high",
                    "reason_code": "high_risk_tool",
                    "args_summary": ["query=[REDACTED]"],
                    "args_redacted": True,
                }
                for index in range(DECISIONS_PER_TASK)
            ],
        }
    }


@pytest.fixture
async def db():
    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    base = datetime(2026, 12, 1, tzinfo=UTC)
    base_epoch = base.timestamp()
    now = time.time()
    async with factory() as session:
        session.add_all(
            [
                Organization(id=ORG, name="org-a", owner_id=1),
                User(
                    id=1,
                    username="admin",
                    email="admin@example.com",
                    hashed_password="x",
                    organization_id=ORG,
                    is_active=True,
                ),
            ]
        )
        tasks: list[AgentTask] = []
        # 1) 正常 pending
        for index in range(PENDING_COUNT):
            tasks.append(
                AgentTask(
                    id=f"pend-{index:04d}",
                    user_id=1,
                    organization_id=ORG,
                    status=TaskStatus.WAITING_APPROVAL,
                    query="q",
                    context_snapshot=_pending_snapshot(
                        hash_char="1",
                        requested_at=base_epoch + index,
                        expires_at=now + 3600,
                    ),
                    created_at=base + timedelta(seconds=index),
                )
            )
        # 2) 显式取消的残留 pending
        for index in range(CANCELLED_COUNT):
            tasks.append(
                AgentTask(
                    id=f"canc-{index:04d}",
                    user_id=1,
                    organization_id=ORG,
                    status=TaskStatus.CANCELLED,
                    query="q",
                    context_snapshot=_pending_snapshot(
                        hash_char="2",
                        requested_at=base_epoch + 1000 + index,
                        expires_at=None,
                    ),
                    created_at=base + timedelta(seconds=1000 + index),
                )
            )
        # 3) 审批等待超时（FAILED + approval_timeout → expired）
        for index in range(TIMEOUT_COUNT):
            tasks.append(
                AgentTask(
                    id=f"time-{index:04d}",
                    user_id=1,
                    organization_id=ORG,
                    status=TaskStatus.FAILED,
                    query="q",
                    last_error_type="approval_timeout",
                    context_snapshot=_pending_snapshot(
                        hash_char="3",
                        requested_at=base_epoch + 2000 + index,
                        expires_at=None,
                    ),
                    created_at=base + timedelta(seconds=2000 + index),
                )
            )
        # 4) waiting_approval 但 expires_at 已过（→ expired）
        for index in range(EXPIRED_COUNT):
            tasks.append(
                AgentTask(
                    id=f"expd-{index:04d}",
                    user_id=1,
                    organization_id=ORG,
                    status=TaskStatus.WAITING_APPROVAL,
                    query="q",
                    context_snapshot=_pending_snapshot(
                        hash_char="4",
                        requested_at=base_epoch + 3000 + index,
                        expires_at=now - 60,
                    ),
                    created_at=base + timedelta(seconds=3000 + index),
                )
            )
        # 5) 已决账本
        for index in range(DECIDED_TASKS):
            tasks.append(
                AgentTask(
                    id=f"deci-{index:04d}",
                    user_id=1,
                    organization_id=ORG,
                    status=TaskStatus.COMPLETED,
                    query="q",
                    context_snapshot=_decided_snapshot(index, base_epoch + 4000 + index),
                    created_at=base + timedelta(seconds=4000 + index),
                )
            )
        session.add_all(tasks)
        await session.commit()
        session.info["sync_engine"] = engine.sync_engine
        yield session
    await engine.dispose()


def _capture(sync_engine):
    statements: list[str] = []

    def _before(conn, cursor, statement, parameters, context, executemany):  # noqa: ANN001
        statements.append(statement)

    event.listen(sync_engine, "before_cursor_execute", _before)
    return statements, lambda: event.remove(sync_engine, "before_cursor_execute", _before)


async def _fetch(
    db,
    *,
    status_filter: str,
    page: int = 1,
    page_size: int | None = None,
    cursor: str | None = None,
    session_id: str | None = None,
    task_id: str | None = None,
):
    kwargs = {}
    if page_size is not None:
        kwargs["page_size"] = page_size
    if cursor is not None:
        kwargs["cursor"] = cursor
    if session_id is not None:
        kwargs["session_id"] = session_id
    if task_id is not None:
        kwargs["task_id"] = task_id
    return await list_approvals(
        db,
        ApprovalScope(organization_id=ORG, user_id=None),
        actor_id=1,
        status_filter=status_filter,
        page=page,
        now=time.time(),
        **kwargs,
    )


def _assert_every_page_query_has_limit(statements: list[str]) -> None:
    page_queries = [sql for sql in statements if "order by" in sql.lower()]
    assert page_queries, "未捕获到任何页面查询"
    for sql in page_queries:
        assert "limit" in sql.lower(), f"审批页面查询缺少 LIMIT：\n{sql}"


async def test_all_status_is_bounded_and_stable(db):
    statements, detach = _capture(db.info["sync_engine"])
    try:
        first = await _fetch(db, status_filter="all")
        second = await _fetch(db, status_filter="all", page=2)
    finally:
        detach()

    expected_pending = PENDING_COUNT + CANCELLED_COUNT + TIMEOUT_COUNT + EXPIRED_COUNT
    expected_total = expected_pending + DECIDED_TASKS * DECISIONS_PER_TASK
    assert first["page_size"] == DEFAULT_PAGE_SIZE == 50
    assert len(first["approvals"]) == DEFAULT_PAGE_SIZE
    assert second["page_size"] == DEFAULT_PAGE_SIZE
    assert len(second["approvals"]) == DEFAULT_PAGE_SIZE
    assert first["total"] == expected_total
    assert first["total"] == second["total"]
    assert first["has_more"] is True

    first_ids = [item["approval_id"] for item in first["approvals"]]
    second_ids = [item["approval_id"] for item in second["approvals"]]
    assert set(first_ids).isdisjoint(second_ids), "分页不得重叠（稳定排序）"
    merged = first["approvals"] + second["approvals"]
    timestamps = [item["created_at"] for item in merged]
    assert timestamps == sorted(timestamps, reverse=True), "跨页必须按时间倒序"

    _assert_every_page_query_has_limit(statements)


async def test_status_filters_are_bounded(db):
    expectations = {
        "pending": PENDING_COUNT,
        "expired": TIMEOUT_COUNT + EXPIRED_COUNT,
        "cancelled": CANCELLED_COUNT,
        "decided": DECIDED_TASKS * DECISIONS_PER_TASK,
    }
    statements, detach = _capture(db.info["sync_engine"])
    try:
        for status_filter, expected_total in expectations.items():
            data = await _fetch(db, status_filter=status_filter)
            assert data["total"] == expected_total, status_filter
            assert len(data["approvals"]) <= DEFAULT_PAGE_SIZE
    finally:
        detach()

    _assert_every_page_query_has_limit(statements)


async def test_page_size_is_clamped_50_default_200_max(db):
    default_page = await _fetch(db, status_filter="all")
    assert default_page["page_size"] == 50 == DEFAULT_PAGE_SIZE

    huge = await _fetch(db, status_filter="all", page_size=999)
    assert huge["page_size"] == MAX_PAGE_SIZE == 200
    assert len(huge["approvals"]) == 200

    smallest = await _fetch(db, status_filter="all", page_size=1)
    assert smallest["page_size"] == 1
    assert len(smallest["approvals"]) == 1


# ── 批次六十七评审：游标稳定性 / COMPLETED 残留 / 畸形快照 / 回落过滤 ──────


def _base_epoch() -> float:
    return datetime(2026, 12, 1, tzinfo=UTC).timestamp()


async def test_cursor_pagination_is_stable_under_concurrent_insert(db):
    """游标翻页不因新插入（键更大）而重复/跳页；页码 offset 做不到。"""
    first = await _fetch(db, status_filter="pending")
    assert first["has_more"] is True
    assert first["next_cursor"], "有下一页时必须返回 next_cursor"
    first_ids = [item["approval_id"] for item in first["approvals"]]
    assert first_ids[0] == "pend-0299:1111111111111111"

    # 并发插入一条比所有既有行都新的 pending（若用 offset 会把第二页整体后移）。
    db.add(
        AgentTask(
            id="pend-new",
            user_id=1,
            organization_id=ORG,
            status=TaskStatus.WAITING_APPROVAL,
            query="q",
            context_snapshot=_pending_snapshot(
                hash_char="9",
                requested_at=_base_epoch() + 100_000,
                expires_at=time.time() + 3600,
            ),
            created_at=datetime(2026, 12, 10, tzinfo=UTC),
        )
    )
    await db.commit()

    second = await _fetch(db, status_filter="pending", cursor=first["next_cursor"])
    second_ids = [item["approval_id"] for item in second["approvals"]]
    assert len(second_ids) == 50
    assert set(first_ids).isdisjoint(second_ids), "游标页不得与上一页重叠"
    assert "pend-new:9999999999999999" not in second_ids
    # 原序列第 51–100 行（requested_at 降序）。
    assert second_ids[0] == "pend-0249:1111111111111111"
    assert second_ids[-1] == "pend-0200:1111111111111111"


async def test_cursor_all_view_is_stable_under_concurrent_insert(db):
    first = await _fetch(db, status_filter="all")
    first_ids = [item["approval_id"] for item in first["approvals"]]
    db.add(
        AgentTask(
            id="all-new",
            user_id=1,
            organization_id=ORG,
            status=TaskStatus.WAITING_APPROVAL,
            query="q",
            context_snapshot=_pending_snapshot(
                hash_char="8",
                requested_at=_base_epoch() + 200_000,
                expires_at=time.time() + 3600,
            ),
            created_at=datetime(2026, 12, 10, tzinfo=UTC),
        )
    )
    await db.commit()

    second = await _fetch(db, status_filter="all", cursor=first["next_cursor"])
    second_ids = [item["approval_id"] for item in second["approvals"]]
    assert len(second_ids) == 50
    assert set(first_ids).isdisjoint(second_ids)
    assert "all-new:8888888888888888" not in second_ids


async def test_completed_residual_pending_stays_in_expired_and_cancelled(db):
    """COMPLETED 上的残留 pending 旧口径在 expired/cancelled 可见，不得消失。"""
    now = time.time()
    db.add_all(
        [
            AgentTask(
                id="comp-expired",
                user_id=1,
                organization_id=ORG,
                status=TaskStatus.COMPLETED,
                query="q",
                last_error_type="approval_timeout",
                context_snapshot=_pending_snapshot(
                    hash_char="e",
                    requested_at=_base_epoch() + 50_000,
                    expires_at=None,
                ),
                created_at=datetime(2026, 12, 2, tzinfo=UTC),
            ),
            AgentTask(
                id="comp-cancelled",
                user_id=1,
                organization_id=ORG,
                status=TaskStatus.COMPLETED,
                query="q",
                context_snapshot=_pending_snapshot(
                    hash_char="f",
                    requested_at=_base_epoch() + 50_001,
                    expires_at=None,
                ),
                created_at=datetime(2026, 12, 2, tzinfo=UTC),
            ),
        ]
    )
    await db.commit()

    expired = await _fetch(db, status_filter="expired", page_size=MAX_PAGE_SIZE)
    expired_ids = {item["approval_id"] for item in expired["approvals"]}
    assert "comp-expired:eeeeeeeeeeeeeeee" in expired_ids
    assert "comp-cancelled:ffffffffffffffff" not in expired_ids

    cancelled = await _fetch(db, status_filter="cancelled", page_size=MAX_PAGE_SIZE)
    cancelled_ids = {item["approval_id"] for item in cancelled["approvals"]}
    assert "comp-cancelled:ffffffffffffffff" in cancelled_ids
    assert "comp-expired:eeeeeeeeeeeeeeee" not in cancelled_ids
    assert now > 0


async def test_malformed_pending_without_args_hash_count_matches_rows(db):
    """缺 args_hash 的 pending 不得计入 total（否则 total=1/rows=0）。"""
    now = time.time()
    db.add_all(
        [
            AgentTask(
                id="mal-valid",
                user_id=1,
                organization_id=ORG,
                status=TaskStatus.WAITING_APPROVAL,
                query="q",
                session_id="malformed-sess",
                context_snapshot=_pending_snapshot(
                    hash_char="a",
                    requested_at=_base_epoch() + 60_000,
                    expires_at=now + 3600,
                ),
                created_at=datetime(2026, 12, 3, tzinfo=UTC),
            ),
            AgentTask(
                id="mal-no-hash",
                user_id=1,
                organization_id=ORG,
                status=TaskStatus.WAITING_APPROVAL,
                query="q",
                session_id="malformed-sess",
                context_snapshot={"run": {"pending_approval": {"tool_name": "execute_sql"}}},
                created_at=datetime(2026, 12, 3, tzinfo=UTC),
            ),
            AgentTask(
                id="mal-empty-hash",
                user_id=1,
                organization_id=ORG,
                status=TaskStatus.WAITING_APPROVAL,
                query="q",
                session_id="malformed-sess",
                context_snapshot={
                    "run": {"pending_approval": {"tool_name": "execute_sql", "args_hash": ""}}
                },
                created_at=datetime(2026, 12, 3, tzinfo=UTC),
            ),
        ]
    )
    await db.commit()

    for status_filter in ("pending", "all"):
        data = await _fetch(db, status_filter=status_filter, session_id="malformed-sess")
        assert data["total"] == 1, status_filter
        assert len(data["approvals"]) == 1, status_filter
        assert data["approvals"][0]["approval_id"] == "mal-valid:aaaaaaaaaaaaaaaa", status_filter


async def test_unknown_dialect_fallback_filters_before_paging(db):
    """回落路径必须先过滤再取页；先 LIMIT 会把更老的命中行截掉（假阴性）。"""
    now = time.time()
    tasks = []
    for index in range(5):
        tasks.append(
            AgentTask(
                id=f"fb-other-{index}",
                user_id=1,
                organization_id=ORG,
                status=TaskStatus.CANCELLED,
                query="q",
                session_id="fallback-sess",
                context_snapshot={
                    "run": {
                        "pending_approval": {
                            "tool_name": "other",
                            "args_hash": f"b{index:015d}",
                            "requested_at": _base_epoch() + 70_000 + index,
                        }
                    }
                },
                created_at=datetime(2026, 12, 4, 0, 0, index, tzinfo=UTC),
            )
        )
    # 命中行故意更老：旧实现 LIMIT=5 时只会取到 5 条 newer 行，过滤后为空。
    tasks.append(
        AgentTask(
            id="fb-target",
            user_id=1,
            organization_id=ORG,
            status=TaskStatus.CANCELLED,
            query="q",
            session_id="fallback-sess",
            context_snapshot={
                "run": {
                    "pending_approval": {
                        "tool_name": "target",
                        "args_hash": "c" * 16,
                        "requested_at": _base_epoch() + 60_000,
                    }
                }
            },
            created_at=datetime(2026, 12, 1, tzinfo=UTC),
        )
    )
    db.add_all(tasks)
    await db.commit()

    total, rows = await _scan_non_pending(
        db,
        ApprovalScope(organization_id=ORG, user_id=None),
        status_filter="cancelled",
        tool_name="target",
        requester_id=None,
        task_id=None,
        session_id="fallback-sess",
        created_after=None,
        created_before=None,
        now_epoch=now,
        offset=0,
        page_size=5,
    )
    assert total == 1, "total 必须覆盖所有过滤命中行，而不是被截断的候选窗口"
    assert [row["approval_id"] for row in rows] == ["fb-target:cccccccccccccccc"]


async def test_page_beyond_cap_returns_use_cursor_error(db):
    """页码 API 保留到 offset 上限；超过上限必须 400 提示 cursor，不能静默 clamp。"""
    ok = await _fetch(db, status_filter="pending", page=100)  # 5000 // 50
    assert ok["page"] == 100
    with pytest.raises(ValueError, match="cursor"):
        await _fetch(db, status_filter="pending", page=101)
    with pytest.raises(ValueError, match="cursor"):
        # page_size=200 → 上限 25 页
        await _fetch(db, status_filter="pending", page=26, page_size=200)


async def test_cursor_total_is_full_filtered_total(db):
    """游标页的 total 必须是全量过滤总数（不随 cursor 递减），且等于页码模式。"""
    for status_filter in ("pending", "expired", "all"):
        first = await _fetch(db, status_filter=status_filter, page_size=10)
        assert first["total"] > 0, status_filter
        page_mode = await _fetch(db, status_filter=status_filter, page=1, page_size=10)
        assert first["total"] == page_mode["total"], status_filter
        assert first["next_cursor"], status_filter
        second = await _fetch(
            db, status_filter=status_filter, page_size=10, cursor=first["next_cursor"]
        )
        assert second["total"] == first["total"], (
            f"{status_filter}: cursor total 不得变成剩余数；"
            f"first={first['total']} second={second['total']}"
        )
        # all 不得把 decided 的全量 total 与 pending 的剩余 total 混加。
        if status_filter == "all":
            assert second["total"] > first["total"] // 2


async def test_pending_counts_ignore_malformed_pending(db):
    """角标计数必须与列表/total 同资格：缺 args_hash 的 pending 不得计入。"""
    scope = ApprovalScope(organization_id=ORG, user_id=None)
    now = time.time()
    before = await pending_counts(db, scope, now=now)
    db.add(
        AgentTask(
            id="counts-ghost",
            user_id=1,
            organization_id=ORG,
            status=TaskStatus.WAITING_APPROVAL,
            query="q",
            session_id="counts-mal",
            context_snapshot={
                "run": {
                    "pending_approval": {
                        "tool_name": "execute_sql",
                        "expires_at": now - 60,  # 看似过期但没有 args_hash
                    }
                }
            },
            created_at=datetime(2026, 12, 5, tzinfo=UTC),
        )
    )
    await db.commit()
    after = await pending_counts(db, scope, now=now)
    assert after == before, f"畸形 pending 产生了幽灵角标：{before} -> {after}"


async def test_duplicate_decisions_total_matches_distinct_rows(db):
    """同一 approval_id 的重复决策不得把 total 撑大（COUNT DISTINCT 与行一致）。"""
    decided_at = datetime(2026, 12, 6, 12, 0, tzinfo=UTC).isoformat()
    db.add(
        AgentTask(
            id="dup-dec",
            user_id=1,
            organization_id=ORG,
            status=TaskStatus.COMPLETED,
            query="q",
            session_id="dup-sess",
            context_snapshot={
                "run": {
                    "approval_decisions": [
                        {
                            "tool_name": "execute_sql",
                            "args_hash": "d" * 16,
                            "decision": "approve",
                            "requested_at": _base_epoch() + 90_000,
                            "decided_at": decided_at,
                            "decided_by": 1,
                        },
                        {
                            "tool_name": "execute_sql",
                            "args_hash": "d" * 16,
                            "decision": "deny",
                            "requested_at": _base_epoch() + 90_001,
                            "decided_at": decided_at,
                            "decided_by": 1,
                        },
                    ]
                }
            },
            created_at=datetime(2026, 12, 6, tzinfo=UTC),
        )
    )
    await db.commit()

    for status_filter in ("decided", "all"):
        data = await _fetch(db, status_filter=status_filter, task_id="dup-dec", page_size=50)
        assert data["total"] == 1, status_filter
        assert len(data["approvals"]) == 1, status_filter

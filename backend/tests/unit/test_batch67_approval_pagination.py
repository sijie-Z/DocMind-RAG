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
    list_approvals,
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


async def _fetch(db, *, status_filter: str, page: int = 1, page_size: int | None = None):
    kwargs = {}
    if page_size is not None:
        kwargs["page_size"] = page_size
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

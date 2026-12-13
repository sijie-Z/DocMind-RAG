"""批次七十七 F1：MySQL 审批游标分页（epoch 列必须是精确整数）。

MySQL ``FLOAT`` 只有 ~6 位有效数字，10 位 epoch 秒会被取整到小时级；游标页
因此重复/丢行。本测试在真实 MySQL 上建独立 schema（不删除，CI 容器临时），
用精确 BigInteger 列翻 5 页，断言无重复、无缺失，并显式检查列类型。

运行：``RUN_INTEGRATION=1`` 且 ``DATABASE_URL`` 指向可达 MySQL。
"""

from __future__ import annotations

import os
import uuid
from datetime import UTC, datetime

import pytest
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import app.models  # noqa: F401 — 注册全部表
from app.core.database import Base
from app.models.agent_task import AgentTask, AgentTaskApprovalDecision, TaskStatus
from app.models.organization import Organization
from app.models.user import User
from app.services.approval_inbox_service import ApprovalScope, list_approvals

pytestmark = pytest.mark.skipif(
    os.getenv("RUN_INTEGRATION") != "1",
    reason="需要真实 MySQL（设置 RUN_INTEGRATION=1）",
)

ORG = 1
USER = 1
DECIDED = 1_200
PENDING = 600
PAGE = 50

TABLES = [
    Organization.__table__,
    User.__table__,
    AgentTask.__table__,
    AgentTaskApprovalDecision.__table__,
]


@pytest.fixture
async def factory():
    raw_url = os.getenv("DATABASE_URL")
    if not raw_url:
        pytest.skip("DATABASE_URL 未设置")
    url = make_url(raw_url)
    if url.get_backend_name() != "mysql":
        pytest.skip("本测试只支持 MySQL")
    db_name = f"docmind_b77_page_{uuid.uuid4().hex[:8]}"
    admin = create_async_engine(url.set(database=None), isolation_level="AUTOCOMMIT")
    async with admin.connect() as conn:
        await conn.execute(
            text(f"CREATE DATABASE `{db_name}` CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci")
        )
    await admin.dispose()
    engine = create_async_engine(url.set(database=db_name))
    async with engine.begin() as conn:
        await conn.run_sync(lambda sync: Base.metadata.create_all(sync, tables=TABLES))
    maker = async_sessionmaker(engine, expire_on_commit=False)
    try:
        yield engine, maker
    finally:
        await engine.dispose()


async def _seed(factory) -> None:
    base = int(datetime(2026, 12, 1, tzinfo=UTC).timestamp())
    async with factory() as db:
        # organizations.owner_id → users.id；users.organization_id → organizations.id，
        # 先插用户（无组织）再插组织并回填组织归属，避免循环外键顺序失败。
        user = User(
            id=USER,
            username="u1",
            email="u1@example.com",
            hashed_password="x",
            organization_id=None,
            is_active=True,
        )
        db.add(user)
        await db.flush()
        db.add(Organization(id=ORG, name="org", owner_id=USER))
        await db.flush()
        user.organization_id = ORG
        await db.flush()
        decided_tasks: list[dict] = []
        pending_tasks: list[dict] = []
        decisions: list[dict] = []
        for index in range(DECIDED):
            task_id = f"d-{index:05d}"
            # 同一秒内大量行：排序必须靠 (task_id, args_hash) 尾键稳定。
            sort_epoch = base + index // 25
            decided_tasks.append(
                {
                    "id": task_id,
                    "user_id": USER,
                    "organization_id": ORG,
                    "status": TaskStatus.COMPLETED,
                    "query": "q",
                    "created_at": datetime.now(UTC),
                }
            )
            decisions.append(
                {
                    "organization_id": ORG,
                    "user_id": USER,
                    "task_id": task_id,
                    "args_hash": f"{index:016x}",
                    "tool_name": "execute_sql",
                    "decision": "approve",
                    "requested_at_epoch": sort_epoch,
                    "sort_epoch": sort_epoch,
                    "args_redacted": True,
                    "created_at": datetime.now(UTC).replace(tzinfo=None),
                    "updated_at": datetime.now(UTC).replace(tzinfo=None),
                }
            )
        now = datetime.now(UTC)
        for index in range(PENDING):
            task_id = f"p-{index:05d}"
            sort_epoch = base + index // 25
            pending_tasks.append(
                {
                    "id": task_id,
                    "user_id": USER,
                    "organization_id": ORG,
                    "status": TaskStatus.WAITING_APPROVAL,
                    "query": "q",
                    "context_snapshot": {
                        "run": {
                            "pending_approval": {
                                "tool_name": "execute_sql",
                                "args_hash": f"{index:016x}",
                                "requested_at": sort_epoch,
                            }
                        }
                    },
                    "approval_sort_epoch": sort_epoch,
                    "approval_args_hash": f"{index:016x}",
                    "created_at": now,
                }
            )
        # 分开插入：Core executemany 用首行键集合决定列；混插会丢掉
        # 只有 pending 行才有的 approval_* 列。
        for start in range(0, len(decided_tasks), 500):
            await db.execute(AgentTask.__table__.insert(), decided_tasks[start : start + 500])
        for start in range(0, len(pending_tasks), 500):
            await db.execute(AgentTask.__table__.insert(), pending_tasks[start : start + 500])
        for start in range(0, len(decisions), 500):
            await db.execute(
                AgentTaskApprovalDecision.__table__.insert(), decisions[start : start + 500]
            )
        await db.commit()


async def _assert_bigint_columns(engine) -> None:
    async with engine.connect() as conn:
        rows = (
            await conn.execute(
                text(
                    "SELECT table_name, column_name, data_type "
                    "FROM information_schema.columns "
                    "WHERE table_schema = database() AND ("
                    "(table_name='agent_task_approval_decisions' AND column_name IN "
                    "('requested_at_epoch','sort_epoch','expires_at_epoch')) OR "
                    "(table_name='agent_tasks' AND column_name IN "
                    "('approval_sort_epoch','approval_expires_epoch')))"
                )
            )
        ).all()
    assert len(rows) == 5
    for table, column, data_type in rows:
        assert data_type == "bigint", f"{table}.{column} 必须是 BIGINT，实际 {data_type}"


async def _walk(status_filter: str, expected_total: int, factory) -> list[str]:
    seen: list[str] = []
    cursor: str | None = None
    async with factory() as db:
        scope = ApprovalScope(organization_id=ORG, user_id=None)
        for page_index in range(5):
            data = await list_approvals(
                db,
                scope,
                actor_id=USER,
                status_filter=status_filter,
                page=1,
                page_size=PAGE,
                cursor=cursor,
                now=float(int(datetime.now(UTC).timestamp())),
            )
            assert data["total"] == expected_total
            ids = [item["approval_id"] for item in data["approvals"]]
            assert len(ids) == PAGE, f"page {page_index + 1} 行数 {len(ids)}"
            assert data["next_cursor"], f"page {page_index + 1} 缺少 next_cursor"
            seen.extend(ids)
            cursor = data["next_cursor"]
    assert len(seen) == len(set(seen)), "5 页出现重复行（FLOAT 取整/游标不稳定）"
    return seen


async def test_mysql_decided_and_pending_cursor_pages_are_exact(factory):
    engine, maker = factory
    await _seed(maker)
    await _assert_bigint_columns(engine)

    decided_ids = await _walk("decided", DECIDED, maker)
    assert len(decided_ids) == 5 * PAGE

    pending_ids = await _walk("pending", PENDING, maker)
    assert len(pending_ids) == 5 * PAGE

    all_ids = await _walk("all", DECIDED + PENDING, maker)
    assert len(all_ids) == 5 * PAGE

    # 翻过的 250 行必须正是全局排序的前 250 行（无缺失/无跳页）。
    expected = [f"d-{index:05d}:{index:016x}" for index in range(DECIDED)]
    expected.sort(key=lambda value: value, reverse=True)
    assert set(decided_ids) == set(expected[: 5 * PAGE])

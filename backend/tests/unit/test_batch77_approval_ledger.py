"""批次七十七 P1：审批决定账本规范化读路径。

审计：decided/all 每个请求仍对 20,000 行 JSON 决策账本执行两次展开
（COUNT DISTINCT + 页面 JSON_TABLE），p95 415–571ms。修复后：

- 规范化表 ``agent_task_approval_decisions`` 承载 COUNT/排序/分页；
- 页面 SQL 不出现 ``JSON_TABLE``/``json_each``/``json_extract``；
- 游标页复用首页 total，不再 COUNT；
- ``pending`` 去重走 ``(task_id,args_hash)`` 唯一索引；
- 20k 行 decided/all 的 service 级 p95 < 150ms。

变异点：删除 ``_scan_decisions_normalized`` 接线（回退 JSON 展开）→ SQL 形状
用例与性能用例 RED；删除迁移回填 → 迁移 085 用例 RED。
"""

from __future__ import annotations

import time
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import event, insert, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

import app.models  # noqa: F401 — 注册全部表
from app.core.database import Base
from app.models.agent_task import AgentTask, AgentTaskApprovalDecision, TaskStatus
from app.models.organization import Organization
from app.models.user import User
from app.services.approval_inbox_service import (
    ApprovalScope,
    list_approvals,
    pending_counts,
    record_approval_decision,
)

ORG = 1
pytestmark = pytest.mark.asyncio


def _decision_snapshot(*, args_hash: str, decision: str, requested_epoch: float) -> dict:
    return {
        "run": {
            "approval_decisions": [
                {
                    "tool_name": "execute_sql",
                    "args_hash": args_hash,
                    "decision": decision,
                    "requested_at": requested_epoch,
                    "decided_at": datetime.fromtimestamp(requested_epoch + 1, UTC).isoformat(),
                    "decided_by": 1,
                    "risk_level": "high",
                    "reason_code": "high_risk_tool",
                    "args_summary": ["query=[REDACTED]"],
                    "args_redacted": True,
                }
            ]
        }
    }


async def _factory():
    engine = create_async_engine(
        "sqlite+aiosqlite://",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    return engine, async_sessionmaker(engine, expire_on_commit=False)


async def _base_rows(factory) -> None:
    async with factory() as s:
        s.add_all(
            [
                Organization(id=ORG, name="org", owner_id=1),
                User(
                    id=1,
                    username="u1",
                    email="u1@example.com",
                    hashed_password="x",
                    organization_id=ORG,
                    is_active=True,
                ),
            ]
        )
        await s.commit()


async def _seed_ledger_rows(factory, count: int, *, base_epoch: float) -> None:
    async with factory() as s:
        tasks = [
            {
                "id": f"task-{index:06d}",
                "user_id": 1,
                "organization_id": ORG,
                "status": TaskStatus.COMPLETED,
                "query": "q",
                "created_at": datetime.fromtimestamp(base_epoch + index, UTC),
            }
            for index in range(count)
        ]
        decisions = [
            {
                "organization_id": ORG,
                "user_id": 1,
                "task_id": f"task-{index:06d}",
                "args_hash": f"{index:016x}",
                "tool_name": "execute_sql",
                "decision": "approve" if index % 2 == 0 else "deny",
                "requested_at_epoch": base_epoch + index,
                "sort_epoch": int(base_epoch + index),
                "decided_at": datetime.fromtimestamp(base_epoch + index + 1, UTC),
                "decided_by": 1,
                "args_summary": ["query=[REDACTED]"],
                "args_redacted": True,
                "created_at": datetime.now(UTC).replace(tzinfo=None),
                "updated_at": datetime.now(UTC).replace(tzinfo=None),
            }
            for index in range(count)
        ]
        for chunk_start in range(0, len(tasks), 2000):
            await s.execute(insert(AgentTask), tasks[chunk_start : chunk_start + 2000])
        for chunk_start in range(0, len(decisions), 2000):
            await s.execute(
                insert(AgentTaskApprovalDecision), decisions[chunk_start : chunk_start + 2000]
            )
        await s.commit()


async def _fetch(db, *, status_filter: str, cursor: str | None = None, page_size: int = 50):
    return await list_approvals(
        db,
        ApprovalScope(organization_id=ORG, user_id=None),
        actor_id=1,
        status_filter=status_filter,
        page=1,
        page_size=page_size,
        cursor=cursor,
        now=time.time(),
    )


def _capture(engine):
    statements: list[str] = []

    def _before(conn, cursor, statement, parameters, context, executemany):  # noqa: ANN001
        statements.append(statement)

    event.listen(engine.sync_engine, "before_cursor_execute", _before)
    return statements, lambda: event.remove(engine.sync_engine, "before_cursor_execute", _before)


async def test_decided_uses_normalized_ledger_without_json_expansion():
    engine, factory = await _factory()
    try:
        await _base_rows(factory)
        await _seed_ledger_rows(factory, 25, base_epoch=1_700_000_000.0)
        async with factory() as db:
            statements, detach = _capture(engine)
            try:
                first = await _fetch(db, status_filter="decided", page_size=10)
                second = await _fetch(
                    db, status_filter="decided", page_size=10, cursor=first["next_cursor"]
                )
            finally:
                detach()
        assert first["total"] == 25
        assert second["total"] == 25
        assert len(first["approvals"]) == 10 and len(second["approvals"]) == 10
        joined = "\n".join(statements).lower()
        assert "agent_task_approval_decisions" in joined
        for forbidden in ("json_table", "json_each"):
            assert forbidden not in joined, f"规范化路径仍展开 JSON：{forbidden}"
        # pending_counts 仍会读 pending 快照的 expires_at；这里只钉住「决定
        # 账本」不再被 SQL 展开。
        assert "$.run.approval_decisions" not in joined, "决定账本不得再走 JSON 展开"
        page_queries = [sql for sql in statements if "order by" in sql.lower()]
        assert page_queries and all("limit" in sql.lower() for sql in page_queries)
        ledger_queries = [
            sql for sql in statements if "from agent_task_approval_decisions" in sql.lower()
        ]
        assert len(ledger_queries) >= 2
    finally:
        await engine.dispose()


async def test_cursor_page_skips_decision_count():
    engine, factory = await _factory()
    try:
        await _base_rows(factory)
        await _seed_ledger_rows(factory, 120, base_epoch=1_700_000_000.0)
        async with factory() as db:
            first = await _fetch(db, status_filter="all", page_size=10)
            assert first["next_cursor"] and first["total"] == 120

            statements, detach = _capture(engine)
            try:
                second = await _fetch(
                    db, status_filter="all", page_size=10, cursor=first["next_cursor"]
                )
            finally:
                detach()
        assert second["total"] == first["total"], "游标页必须复用首页 total"
        count_queries = [
            sql for sql in statements if "count(agent_task_approval_decisions" in sql.lower()
        ]
        assert count_queries == [], f"游标页不得再 COUNT 决定账本：{count_queries}"
    finally:
        await engine.dispose()


async def test_pending_dedupe_uses_ledger_index():
    engine, factory = await _factory()
    try:
        await _base_rows(factory)
        now = time.time()
        async with factory() as s:
            s.add(
                AgentTask(
                    id="pending-decided",
                    user_id=1,
                    organization_id=ORG,
                    status=TaskStatus.WAITING_APPROVAL,
                    query="q",
                    context_snapshot={
                        "run": {
                            "pending_approval": {
                                "tool_name": "execute_sql",
                                "args_hash": "f" * 16,
                                "requested_at": now - 5,
                                "expires_at": now + 3600,
                            },
                            # JSON 真源里没有决定（历史/带外写入场景）：去重必须
                            # 依赖规范化账本的唯一索引。
                            "approval_decisions": [],
                        }
                    },
                    created_at=datetime.now(UTC),
                )
            )
            s.add(
                AgentTaskApprovalDecision(
                    organization_id=ORG,
                    user_id=1,
                    task_id="pending-decided",
                    args_hash="f" * 16,
                    tool_name="execute_sql",
                    decision="approve",
                    sort_epoch=int(now - 5),
                    args_redacted=True,
                    created_at=datetime.now(UTC).replace(tzinfo=None),
                    updated_at=datetime.now(UTC).replace(tzinfo=None),
                )
            )
            await s.commit()

        async with factory() as db:
            scope = ApprovalScope(organization_id=ORG, user_id=None)
            total, actionable = await pending_counts(db, scope, now=now)
            assert (total, actionable) == (0, 0)
            data = await list_approvals(
                db, scope, actor_id=1, status_filter="pending", page=1, now=now
            )
            assert data["total"] == 0 and data["approvals"] == []
    finally:
        await engine.dispose()


async def test_cursor_fingerprint_rejects_filter_change():
    """M14：游标绑定过滤条件；换 status/tool 必须 400，不能复用旧 total。"""
    engine, factory = await _factory()
    try:
        await _base_rows(factory)
        await _seed_ledger_rows(factory, 30, base_epoch=1_700_000_000.0)
        async with factory() as db:
            first = await _fetch(db, status_filter="decided", page_size=10)
            assert first["next_cursor"]
            with pytest.raises(ValueError, match="游标"):
                await list_approvals(
                    db,
                    ApprovalScope(organization_id=ORG, user_id=None),
                    actor_id=1,
                    status_filter="approved",
                    page=1,
                    page_size=10,
                    cursor=first["next_cursor"],
                )
            with pytest.raises(ValueError, match="游标"):
                await list_approvals(
                    db,
                    ApprovalScope(organization_id=ORG, user_id=None),
                    actor_id=1,
                    status_filter="decided",
                    page=1,
                    page_size=10,
                    tool_name="other_tool",
                    cursor=first["next_cursor"],
                )
    finally:
        await engine.dispose()


async def test_pending_count_view_totals_actionable_expired():
    """M15：pending_total（快照总数）与 pending_count（未过期可操作）分开。"""
    engine, factory = await _factory()
    try:
        await _base_rows(factory)
        now = time.time()
        async with factory() as s:
            for index, expires in enumerate((now + 3600, None, now - 60)):
                s.add(
                    AgentTask(
                        id=f"pc-{index}",
                        user_id=1,
                        organization_id=ORG,
                        status=TaskStatus.WAITING_APPROVAL,
                        query="q",
                        context_snapshot={
                            "run": {
                                "pending_approval": {
                                    "tool_name": "execute_sql",
                                    "args_hash": f"{index + 1:016x}",
                                    "requested_at": now - 10,
                                    "expires_at": expires,
                                }
                            }
                        },
                        approval_sort_epoch=int(now - 10),
                        approval_expires_epoch=(int(expires) if expires is not None else None),
                        approval_args_hash=f"{index + 1:016x}",
                        created_at=datetime.now(UTC),
                    )
                )
            # 缺 args_hash 的畸形行不得计入角标。
            s.add(
                AgentTask(
                    id="pc-malformed",
                    user_id=1,
                    organization_id=ORG,
                    status=TaskStatus.WAITING_APPROVAL,
                    query="q",
                    context_snapshot={"run": {"pending_approval": {"tool_name": "execute_sql"}}},
                    created_at=datetime.now(UTC),
                )
            )
            await s.commit()
        async with factory() as db:
            scope = ApprovalScope(organization_id=ORG, user_id=None)
            total, actionable = await pending_counts(db, scope, now=now)
            assert (total, actionable) == (3, 2)
            listing = await list_approvals(
                db, scope, actor_id=1, status_filter="pending", page=1, now=now
            )
            assert listing["pending_total"] == 3
            assert listing["pending_count"] == 2
            assert listing["total"] == 2, "过期 pending 不在 pending 视图"
    finally:
        await engine.dispose()


async def test_approval_cas_dual_writes_decision_ledger(monkeypatch):
    """M9：审批 CAS 成功的同一事务必须写规范化账本并清空 pending 列。"""
    from app.agent import checkpoint
    from tests.unit.test_batch56_approval_inbox import _FakeRedis, _seed_waiting

    engine, factory = await _factory()
    try:
        await _base_rows(factory)
        monkeypatch.setattr(checkpoint, "AsyncSessionLocal", factory)
        monkeypatch.setattr(checkpoint, "redis_client", _FakeRedis())
        task_id = await _seed_waiting(factory, owner_id=1, org_id=ORG)
        task, envelope, record = await checkpoint.apply_approval_decision(
            task_id=task_id,
            user_id=1,
            organization_id=ORG,
            decision="approve",
        )
        assert record["decision"] == "approve"
        assert task.approval_args_hash is None, "决定后 pending 列必须清空"
        async with factory() as db:
            rows = (
                (
                    await db.execute(
                        select(AgentTaskApprovalDecision).where(
                            AgentTaskApprovalDecision.task_id == task_id
                        )
                    )
                )
                .scalars()
                .all()
            )
        assert len(rows) == 1
        assert rows[0].decision == "approve"
        assert rows[0].organization_id == ORG
        assert rows[0].args_hash == record["args_hash"]
    finally:
        await engine.dispose()


async def test_checkpoint_writes_maintain_pending_columns(monkeypatch):
    """写路径：pending 快照落库时同步三列；审批完成（pending 移除）清空。"""
    from app.agent import checkpoint
    from app.agent.config import AgentConfig
    from app.agent.exec_context import ExecutionContext
    from app.agent.planner import Plan, PlanStep

    engine, factory = await _factory()
    try:
        await _base_rows(factory)
        monkeypatch.setattr(checkpoint, "AsyncSessionLocal", factory)
        task_id = await checkpoint.create_task(user_id=1, organization_id=ORG, query="q")
        ctx = ExecutionContext(query="q", task_id=task_id)
        plan = Plan(id="p1", goal="g", steps=[PlanStep(id="s1", description="d")])
        now = time.time()
        pending = {
            "tool_name": "execute_sql",
            "args_hash": "7" * 16,
            "requested_at": now,
            "expires_at": now + 3600,
        }
        assert await checkpoint.save_checkpoint(
            task_id=task_id,
            ctx=ctx,
            plan=plan,
            trigger="before_approval",
            config=AgentConfig(),
            run_state={"pending_approval": pending},
            session_id="sess",
        )
        async with factory() as db:
            task = await db.get(AgentTask, task_id)
            assert task.approval_args_hash == "7" * 16
            assert task.approval_sort_epoch == int(now)
            assert task.approval_expires_epoch == int(now + 3600)
        assert await checkpoint.save_checkpoint(
            task_id=task_id,
            ctx=ctx,
            plan=plan,
            trigger="after_execute_turn",
            config=AgentConfig(),
            run_state={},
            session_id="sess",
        )
        async with factory() as db:
            task = await db.get(AgentTask, task_id)
            assert task.approval_args_hash is None
            assert task.approval_sort_epoch is None
            assert task.approval_expires_epoch is None
    finally:
        await engine.dispose()


async def test_pending_list_uses_maintained_columns():
    """列路径：排序/过期/去重不再对 JSON 表达式做 per-row 过滤。"""
    engine, factory = await _factory()
    try:
        await _base_rows(factory)
        now = time.time()
        async with factory() as s:
            s.add(
                AgentTask(
                    id="pending-col",
                    user_id=1,
                    organization_id=ORG,
                    status=TaskStatus.WAITING_APPROVAL,
                    query="q",
                    context_snapshot={
                        "run": {
                            "pending_approval": {
                                "tool_name": "execute_sql",
                                "args_hash": "e" * 16,
                                "requested_at": now - 5,
                                "expires_at": now + 3600,
                            }
                        }
                    },
                    approval_sort_epoch=int(now - 5),
                    approval_expires_epoch=int(now + 3600),
                    approval_args_hash="e" * 16,
                    created_at=datetime.now(UTC),
                )
            )
            await s.commit()

        async with factory() as db:
            statements, detach = _capture(engine)
            try:
                data = await _fetch(db, status_filter="pending")
                all_data = await _fetch(db, status_filter="all")
            finally:
                detach()
        assert data["total"] == 1 and data["approvals"][0]["task_id"] == "pending-col"
        assert all_data["total"] == 1
        joined = "\n".join(statements).lower()
        assert "approval_sort_epoch" in joined
        assert "order by agent_tasks.approval_sort_epoch" in joined
        assert "$.run.pending_approval.requested_at" not in joined
        assert "$.run.pending_approval.expires_at" not in joined
        assert "not (exists" not in joined
    finally:
        await engine.dispose()


async def test_record_decision_upserts_latest_and_writes_projection():
    engine, factory = await _factory()
    try:
        await _base_rows(factory)
        now = time.time()
        async with factory() as s:
            task = AgentTask(
                id="upsert-task",
                user_id=1,
                organization_id=ORG,
                session_id="sess",
                status=TaskStatus.COMPLETED,
                query="q",
                created_at=datetime.now(UTC),
            )
            s.add(task)
            await s.commit()
            base = {
                "tool_name": "execute_sql",
                "args_hash": "9" * 16,
                "requested_at": now,
                "decided_at": "2026-01-01T00:00:00Z",
                "decided_by": 1,
                "args_summary": ["query=[REDACTED]"],
                "args_redacted": True,
            }
            await record_approval_decision(s, task=task, record={**base, "decision": "approve"})
            await record_approval_decision(
                s,
                task=task,
                record={**base, "decision": "deny", "decided_at": "2026-01-02T00:00:00Z"},
            )
            await s.commit()
        async with factory() as s:
            rows = (
                (
                    await s.execute(
                        select(AgentTaskApprovalDecision).where(
                            AgentTaskApprovalDecision.task_id == "upsert-task"
                        )
                    )
                )
                .scalars()
                .all()
            )
        assert len(rows) == 1
        assert rows[0].decision == "deny"
        assert rows[0].session_id == "sess"
    finally:
        await engine.dispose()


async def test_decided_and_all_p95_under_150ms_at_20k():
    """20,000 决定行：decided/all service 级 p95 目标 < 150ms。"""
    engine, factory = await _factory()
    try:
        await _base_rows(factory)
        base_epoch = (datetime.now(UTC) - timedelta(days=30)).timestamp()
        await _seed_ledger_rows(factory, 20_000, base_epoch=base_epoch)
        async with factory() as db:
            # 预热（索引/语句缓存）。
            await _fetch(db, status_filter="decided")
            await _fetch(db, status_filter="all")
            measured: dict[str, list[float]] = {"decided": [], "all": []}
            for _ in range(20):
                for status_filter in ("decided", "all"):
                    started = time.perf_counter()
                    await _fetch(db, status_filter=status_filter)
                    measured[status_filter].append((time.perf_counter() - started) * 1000)
        for status_filter, samples in measured.items():
            ordered = sorted(samples)
            p95 = ordered[int(len(ordered) * 0.95) - 1]
            assert p95 < 150.0, (
                f"{status_filter} p95={p95:.1f}ms 超过 150ms（samples={samples[:5]}…）"
            )
    finally:
        await engine.dispose()

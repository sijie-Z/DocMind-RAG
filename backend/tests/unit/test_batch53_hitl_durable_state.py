"""Batch 53 — HITL as a durable, non-terminal Run state (checkpoint layer).

Contracts under test:

- approval/plan-approval decisions are single-winner conditional UPDATEs
  (duplicate / cancel-vs-approve races produce exactly one transition);
- the decision binds to the pending action (args_hash / plan_id) and rejects
  stale retries with 409 TASK_APPROVAL_STALE;
- queue-mode decisions keep queue ownership, do not bump the crash-retry budget
  and release the inline lock before the worker can claim;
- cancel-vs-approve has one winner; a cancelled run is never resurrected;
- cross-organization access is 404.
"""

import asyncio
from unittest.mock import AsyncMock

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

import app.models  # noqa: F401 — register all tables for create_all
from app.agent import approval, checkpoint
from app.agent.config import AgentConfig
from app.agent.exec_context import ExecutionContext
from app.agent.planner import Plan, PlanStep
from app.core.database import Base
from app.models.agent_task import AgentTask, TaskStatus


@pytest.fixture
async def db_factory(tmp_path, monkeypatch):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'hitl53.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(checkpoint, "AsyncSessionLocal", factory)
    yield factory
    await engine.dispose()


class _FakeRedis:
    def __init__(self):
        self.store: dict[str, str] = {}

    def __bool__(self):
        return True

    async def set(self, key, value, nx=False, ex=None):
        if nx and key in self.store:
            return None
        self.store[key] = value
        return True

    async def setex(self, key, ttl, value):
        self.store[key] = value
        return True

    async def get(self, key):
        return self.store.get(key)

    async def delete(self, key):
        self.store.pop(key, None)
        return 1

    async def expire(self, key, ttl):
        return key in self.store


@pytest.fixture
def fake_redis(monkeypatch):
    r = _FakeRedis()
    monkeypatch.setattr(checkpoint, "redis_client", r)
    return r


def _pending(tool: str = "execute_python", args: dict | None = None, **extra) -> dict:
    args = args if args is not None else {"code": "print(1)"}
    request = approval.ApprovalRequest(
        tool_name=tool,
        tool_args=args,
        tool_call_id="tc-1",
        risk_level="high",
        reason="高风险工具执行前需人工审批",
        step_id="s1",
        plan_id="p1",
        **extra,
    )
    return request.to_dict()


async def _seed_waiting_approval(db_factory, *, pending: dict | None = None) -> str:
    task_id = await checkpoint.create_task(user_id=7, organization_id=1, query="跑个脚本")
    ctx = ExecutionContext(query="跑个脚本", task_id=task_id)
    plan = Plan(id="p1", goal="g", steps=[PlanStep(id="s1", description="一")])
    run_state = {"pending_approval": pending if pending is not None else _pending()}
    assert await checkpoint.save_checkpoint(
        task_id=task_id,
        ctx=ctx,
        plan=plan,
        trigger="before_approval",
        config=AgentConfig(),
        run_state=run_state,
        session_id="sess-1",
    )
    assert await checkpoint.mark_waiting_approval(task_id)
    return task_id


async def _seed_waiting_plan(db_factory) -> str:
    task_id = await checkpoint.create_task(user_id=7, organization_id=1, query="规划")
    ctx = ExecutionContext(query="规划", task_id=task_id)
    plan = Plan(id="p1", goal="g", steps=[PlanStep(id="s1", description="一")])
    envelope_state = {
        "pending_plan_approval": {
            "plan_id": "p1",
            "goal": "g",
            "steps": [{"id": "s1", "description": "一", "dependencies": [], "tool_hint": None}],
            "requested_at": 1_700_000_000.0,
        }
    }
    assert await checkpoint.save_checkpoint(
        task_id=task_id,
        ctx=ctx,
        plan=plan,
        trigger="after_planning",
        config=AgentConfig(),
        run_state=envelope_state,
        session_id="sess-1",
    )
    assert await checkpoint.mark_waiting_plan_approval(task_id)
    return task_id


async def _get_task(factory, task_id: str) -> AgentTask:
    async with factory() as db:
        return await db.get(AgentTask, task_id)


async def _pending_approval(task_id: str) -> dict | None:
    return await checkpoint.get_pending_approval(task_id)


# ── Approval decision: single winner + action binding ───────────────────────


async def test_approval_decision_duplicate_is_409_and_single_ledger(db_factory, fake_redis):
    task_id = await _seed_waiting_approval(db_factory)

    task, envelope, record = await checkpoint.apply_approval_decision(
        task_id=task_id, user_id=7, organization_id=1, decision="approve"
    )
    assert task.status == TaskStatus.RUNNING
    assert task.retry_count == 1  # inline semantics preserved
    decisions = envelope["run"]["approval_decisions"]
    assert len(decisions) == 1

    # A duplicate is a 409 either way: TASK_BUSY while the inline resume holds
    # its lock, or TASK_NOT_WAITING_APPROVAL once the state moved on.
    with pytest.raises((checkpoint.TaskBusyError, checkpoint.TaskNotWaitingApprovalError)):
        await checkpoint.apply_approval_decision(
            task_id=task_id, user_id=7, organization_id=1, decision="approve"
        )
    fresh = await _get_task(db_factory, task_id)
    assert fresh.status == TaskStatus.RUNNING
    assert fresh.retry_count == 1


async def test_approval_cas_is_last_line_with_bypassed_lock(db_factory, fake_redis, monkeypatch):
    """m2 guard: two overlapping decisions must not both win.

    The Redis resume lock is bypassed (degraded store) and the interleaving is
    deterministic: both decisions read WAITING_APPROVAL, decision B commits
    RUNNING, then decision A executes its CAS.  With the real code, A's
    ``WHERE status=WAITING_APPROVAL`` matches zero rows and raises 409.  If the
    CAS loses that predicate, A also succeeds -> double approval / double
    execution, so this test goes RED.
    """
    task_id = await _seed_waiting_approval(db_factory)

    # Degraded coordination store: the Redis fast-path lock never serializes.
    monkeypatch.setattr(checkpoint, "claim_task", AsyncMock(return_value=True))

    a_reached_cas = asyncio.Event()
    release_a = asyncio.Event()
    first_update = {"seen": False}
    original_execute = AsyncSession.execute

    async def coordinated_execute(self, statement, *args, **kwargs):
        is_update = bool(getattr(statement, "is_update", False))
        if is_update and not first_update["seen"]:
            first_update["seen"] = True
            # A has read WAITING + the pending snapshot and is about to CAS.
            # Release SQLite's read transaction (no writes yet) so B can commit
            # first; this emulates READ COMMITTED without a DB deadlock.
            await self.rollback()
            a_reached_cas.set()
            await asyncio.wait_for(release_a.wait(), timeout=10)
        return await original_execute(self, statement, *args, **kwargs)

    monkeypatch.setattr(AsyncSession, "execute", coordinated_execute)

    first = asyncio.create_task(
        checkpoint.apply_approval_decision(
            task_id=task_id, user_id=7, organization_id=1, decision="approve"
        )
    )
    await asyncio.wait_for(a_reached_cas.wait(), timeout=10)
    second = asyncio.create_task(
        checkpoint.apply_approval_decision(
            task_id=task_id,
            user_id=7,
            organization_id=1,
            decision="deny",
            note="second decision wins",
        )
    )
    second_task, second_envelope, second_record = await asyncio.wait_for(second, timeout=10)
    release_a.set()
    with pytest.raises(checkpoint.TaskNotWaitingApprovalError):
        await asyncio.wait_for(first, timeout=10)

    # Exactly one decision was committed; the late CAS lost without overwriting.
    fresh = await _get_task(db_factory, task_id)
    assert fresh.status == TaskStatus.RUNNING
    assert fresh.retry_count == 1, "the losing decision must not bump retry_count"
    assert second_record["decision"] == "deny"
    ledger = second_envelope["run"]["approval_decisions"]
    assert len(ledger) == 1 and ledger[0]["decision"] == "deny"
    assert await _pending_approval(task_id) is None
    assert second_task.status == TaskStatus.RUNNING


async def test_approval_decision_rejects_stale_action_fingerprint(db_factory, fake_redis):
    task_id = await _seed_waiting_approval(db_factory)
    pending = await _pending_approval(task_id)
    assert pending and pending.get("args_hash")

    with pytest.raises(checkpoint.TaskApprovalStaleError):
        await checkpoint.apply_approval_decision(
            task_id=task_id,
            user_id=7,
            organization_id=1,
            decision="approve",
            approval_id="definitely-not-the-current-hash",
        )
    fresh = await _get_task(db_factory, task_id)
    assert fresh.status == TaskStatus.WAITING_APPROVAL, "stale retry must not consume the decision"
    assert await _pending_approval(task_id) is not None

    # The correct fingerprint is accepted.
    task, _, _ = await checkpoint.apply_approval_decision(
        task_id=task_id,
        user_id=7,
        organization_id=1,
        decision="approve",
        approval_id=pending["args_hash"],
    )
    assert task.status == TaskStatus.RUNNING


async def test_approval_decision_cross_org_is_404(db_factory, fake_redis):
    task_id = await _seed_waiting_approval(db_factory)
    with pytest.raises(checkpoint.TaskNotFoundError):
        await checkpoint.apply_approval_decision(
            task_id=task_id, user_id=7, organization_id=2, decision="approve"
        )
    fresh = await _get_task(db_factory, task_id)
    assert fresh.status == TaskStatus.WAITING_APPROVAL


async def test_queue_approval_keeps_ownership_skips_retry_bump_and_releases_lock(
    db_factory, fake_redis, monkeypatch
):
    from unittest.mock import AsyncMock

    revoke = AsyncMock()
    monkeypatch.setattr(checkpoint, "revoke_runtime_ownership", revoke)
    task_id = await _seed_waiting_approval(db_factory)

    task, _, _ = await checkpoint.apply_approval_decision(
        task_id=task_id,
        user_id=7,
        organization_id=1,
        decision="approve",
        queue_resume=True,
    )
    assert task.status == TaskStatus.RUNNING
    assert task.retry_count == 0, "approval is not a crash retry"
    revoke.assert_not_awaited()
    # The decision took the fast-path lock and must hand it back: the worker's
    # ``inline_lock_exists`` gate would otherwise skip the continuation delivery.
    assert checkpoint._lock_key(task_id) not in fake_redis.store


# ── Cancel vs approval: one winner ─────────────────────────────────────────


async def test_cancel_wins_then_approval_is_refused(db_factory, fake_redis):
    task_id = await _seed_waiting_approval(db_factory)

    assert await checkpoint.cancel_waiting_task(task_id, error="用户取消") is True
    fresh = await _get_task(db_factory, task_id)
    assert fresh.status == TaskStatus.CANCELLED
    assert await checkpoint.cancel_waiting_task(task_id) is False

    with pytest.raises(checkpoint.TaskNotResumableError):
        await checkpoint.apply_approval_decision(
            task_id=task_id, user_id=7, organization_id=1, decision="approve"
        )
    fresh = await _get_task(db_factory, task_id)
    assert fresh.status == TaskStatus.CANCELLED, "cancelled run must never be resurrected"


async def test_approval_wins_then_cancel_cas_loses(db_factory, fake_redis):
    task_id = await _seed_waiting_approval(db_factory)

    task, _, _ = await checkpoint.apply_approval_decision(
        task_id=task_id, user_id=7, organization_id=1, decision="approve"
    )
    assert task.status == TaskStatus.RUNNING
    assert await checkpoint.cancel_waiting_task(task_id) is False
    fresh = await _get_task(db_factory, task_id)
    assert fresh.status == TaskStatus.RUNNING


# ── Plan approval: CAS + binding + terminal reject ─────────────────────────


async def test_plan_approval_stale_plan_id_is_rejected(db_factory, fake_redis):
    task_id = await _seed_waiting_plan(db_factory)
    with pytest.raises(checkpoint.TaskApprovalStaleError):
        await checkpoint.apply_plan_approval_decision(
            task_id=task_id, user_id=7, organization_id=1, decision="approve", plan_id="other"
        )
    fresh = await _get_task(db_factory, task_id)
    assert fresh.status == TaskStatus.WAITING_PLAN_APPROVAL


async def test_plan_approval_queue_resume_keeps_ownership(db_factory, fake_redis, monkeypatch):
    from unittest.mock import AsyncMock

    revoke = AsyncMock()
    monkeypatch.setattr(checkpoint, "revoke_runtime_ownership", revoke)
    task_id = await _seed_waiting_plan(db_factory)

    task, _, record = await checkpoint.apply_plan_approval_decision(
        task_id=task_id,
        user_id=7,
        organization_id=1,
        decision="approve",
        plan_id="p1",
        queue_resume=True,
    )
    assert task.status == TaskStatus.RUNNING
    assert task.retry_count == 0
    assert record["decision"] == "approve"
    revoke.assert_not_awaited()


async def test_plan_reject_terminal_is_cas_and_clears_pending(db_factory, fake_redis):
    task_id = await _seed_waiting_plan(db_factory)

    # First reject → replan marker, RUNNING.
    task, envelope, record = await checkpoint.apply_plan_approval_decision(
        task_id=task_id, user_id=7, organization_id=1, decision="reject", note="换思路"
    )
    assert task.status == TaskStatus.RUNNING
    assert record.get("replan") is True
    # Seed the second pause (as the replanning loop would): a fresh pending plan
    # plus the persisted rejection counter.
    ctx = ExecutionContext(query="规划", task_id=task_id)
    plan = Plan(id="p2", goal="g", steps=[PlanStep(id="s1", description="二")])
    assert await checkpoint.save_checkpoint(
        task_id=task_id,
        ctx=ctx,
        plan=plan,
        trigger="after_planning",
        config=AgentConfig(),
        run_state={
            "plan_approval_rejections": 1,
            "pending_plan_approval": {
                "plan_id": "p2",
                "goal": "g",
                "steps": [{"id": "s1", "description": "二", "dependencies": [], "tool_hint": None}],
                "requested_at": 1_700_000_000.0,
            },
        },
        session_id="sess-1",
    )
    assert await checkpoint.mark_waiting_plan_approval(task_id)

    task, envelope, record = await checkpoint.apply_plan_approval_decision(
        task_id=task_id, user_id=7, organization_id=1, decision="reject", note="还是不行"
    )
    assert record.get("terminal") is True
    fresh = await _get_task(db_factory, task_id)
    assert fresh.status == TaskStatus.REJECTED
    assert fresh.last_error_type == "plan_rejected"

    # A duplicate reject after the terminal CAS is refused.
    with pytest.raises(checkpoint.TaskNotResumableError):
        await checkpoint.apply_plan_approval_decision(
            task_id=task_id, user_id=7, organization_id=1, decision="reject"
        )


# ── prepare_queue_resume ───────────────────────────────────────────────────


async def test_prepare_queue_resume_rejects_waiting_states(db_factory, fake_redis):
    approval_task = await _seed_waiting_approval(db_factory)
    with pytest.raises(checkpoint.TaskWaitingApprovalError):
        await checkpoint.prepare_queue_resume(task_id=approval_task, user_id=7, organization_id=1)

    plan_task = await _seed_waiting_plan(db_factory)
    with pytest.raises(checkpoint.TaskWaitingPlanApprovalError):
        await checkpoint.prepare_queue_resume(task_id=plan_task, user_id=7, organization_id=1)


async def test_prepare_queue_resume_failed_to_running_without_retry_bump(db_factory, fake_redis):
    task_id = await checkpoint.create_task(user_id=7, organization_id=1, query="q")
    assert await checkpoint.mark_terminal(
        task_id, TaskStatus.FAILED, error="x", error_type="runtime_no_terminal_state"
    )

    task, payload = await checkpoint.prepare_queue_resume(
        task_id=task_id, user_id=7, organization_id=1
    )
    assert task.status == TaskStatus.RUNNING
    fresh = await _get_task(db_factory, task_id)
    assert fresh.status == TaskStatus.RUNNING
    assert fresh.retry_count == 0, "a human-initiated resume is not a crash retry"

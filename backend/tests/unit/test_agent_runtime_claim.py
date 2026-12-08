"""Batch 48 — conditional DB claims (CAS) for queue-mode runs."""

import uuid

import pytest
from sqlalchemy import select, update

from app.agent import checkpoint
from app.agent.runtime import claim as runtime_claim
from app.models.agent_task import AgentTask, TaskStatus
from tests.unit.agent_runtime_fakes import install_runtime_fakes, make_runtime_db


@pytest.fixture
async def env(tmp_path, monkeypatch):
    fake = await install_runtime_fakes(monkeypatch)
    factory, engine = await make_runtime_db(monkeypatch, tmp_path / "claim.db")
    yield fake, factory
    await engine.dispose()


async def _make_task(
    factory,
    *,
    status: TaskStatus = TaskStatus.PENDING,
    retry_count: int = 0,
    last_error_type: str | None = None,
) -> str:
    task_id = uuid.uuid4().hex[:12]
    async with factory() as db:
        task = AgentTask(
            id=task_id,
            user_id=1,
            organization_id=7,
            query="队列任务",
            status=status,
            retry_count=retry_count,
            last_error_type=last_error_type,
        )
        db.add(task)
        await db.commit()
    return task_id


async def _status(factory, task_id: str) -> TaskStatus:
    async with factory() as db:
        return (
            await db.execute(select(AgentTask.status).where(AgentTask.id == task_id))
        ).scalar_one()


async def test_pending_claim_transitions_to_running(env):
    _, factory = env
    task_id = await _make_task(factory)
    outcome = await runtime_claim.claim_for_execution(task_id, max_attempts=2)
    assert outcome.claimed is True
    assert outcome.resume is False
    assert await _status(factory, task_id) == TaskStatus.RUNNING


async def test_competing_write_between_read_and_update_is_rejected(env, monkeypatch):
    """The PENDING predicate in the claim UPDATE is load-bearing.

    Deterministic interleaving: another actor commits a state change between our
    read (PENDING) and our CAS UPDATE.  Mutating the claim to drop
    ``WHERE status = PENDING`` would let the CAS overwrite the competing state
    and report ``claimed=True`` — this test is RED under that mutation.
    """
    _, factory = env
    task_id = await _make_task(factory)
    original_load = runtime_claim._load_row
    injected = {"done": False}

    async def _load_then_compete(db, tid):
        row = await original_load(db, tid)
        if not injected["done"]:
            injected["done"] = True
            # Another actor (cancel/resume/terminal write) wins the row between
            # our read and our conditional update.  synchronize_session=False
            # keeps our in-memory row stale, exactly like a competing connection.
            await db.execute(
                update(AgentTask)
                .where(AgentTask.id == tid)
                .values(status=TaskStatus.CANCELLED)
                .execution_options(synchronize_session=False)
            )
            await db.commit()
        return row

    monkeypatch.setattr(runtime_claim, "_load_row", _load_then_compete)
    outcome = await runtime_claim.claim_for_execution(task_id, max_attempts=2)

    assert outcome.claimed is False
    assert outcome.task_state == "cancelled"
    assert await _status(factory, task_id) == TaskStatus.CANCELLED, (
        "a late CAS must never resurrect a task another actor just finished"
    )


async def test_stale_running_is_reclaimed_as_resume_with_retry_bump(env):
    _, factory = env
    task_id = await _make_task(factory, status=TaskStatus.RUNNING)
    outcome = await runtime_claim.claim_for_execution(task_id, max_attempts=2)
    assert outcome.claimed is True
    assert outcome.resume is True
    async with factory() as db:
        row = await db.get(AgentTask, task_id)
        assert row.status == TaskStatus.RUNNING
        assert row.retry_count == 1
        assert row.last_error_type == runtime_claim.LEASE_EXPIRED_ERROR_TYPE


async def test_retry_budget_exhaustion_stays_failed(env):
    _, factory = env
    task_id = await _make_task(factory, status=TaskStatus.RUNNING, retry_count=2)
    outcome = await runtime_claim.claim_for_execution(task_id, max_attempts=2)
    assert outcome.claimed is False
    assert outcome.reason == "retry_exhausted"
    assert await _status(factory, task_id) == TaskStatus.FAILED


async def test_lease_expired_failed_leftover_resumes(env):
    _, factory = env
    task_id = await _make_task(
        factory,
        status=TaskStatus.FAILED,
        retry_count=1,
        last_error_type=runtime_claim.LEASE_EXPIRED_ERROR_TYPE,
    )
    outcome = await runtime_claim.claim_for_execution(task_id, max_attempts=2)
    assert outcome.claimed is True
    assert outcome.resume is True
    assert await _status(factory, task_id) == TaskStatus.RUNNING


async def test_genuine_failure_is_not_auto_retried(env):
    _, factory = env
    task_id = await _make_task(
        factory, status=TaskStatus.FAILED, retry_count=0, last_error_type="llm_failure"
    )
    outcome = await runtime_claim.claim_for_execution(task_id, max_attempts=2)
    assert outcome.claimed is False
    assert outcome.reason == "failed_not_retryable"
    assert await _status(factory, task_id) == TaskStatus.FAILED


async def test_terminal_task_is_never_claimed(env):
    _, factory = env
    task_id = await _make_task(factory, status=TaskStatus.COMPLETED)
    outcome = await runtime_claim.claim_for_execution(task_id, max_attempts=2)
    assert outcome.claimed is False
    assert outcome.task_state == "completed"


async def test_waiting_approval_is_not_claimed(env):
    _, factory = env
    task_id = await _make_task(factory, status=TaskStatus.WAITING_APPROVAL)
    outcome = await runtime_claim.claim_for_execution(task_id, max_attempts=2)
    assert outcome.claimed is False
    assert outcome.task_state == "waiting_approval"


async def test_missing_row(env):
    _, _factory = env
    outcome = await runtime_claim.claim_for_execution("nope", max_attempts=2)
    assert outcome.claimed is False
    assert outcome.reason == "not_found"


async def test_create_pending_task_stays_pending_while_inline_create_runs(env):
    fake, factory = env
    task_id = await checkpoint.create_pending_task(
        user_id=1, organization_id=7, query="队列", session_id=None
    )
    assert task_id is not None
    assert await _status(factory, task_id) == TaskStatus.PENDING

    inline_id = await checkpoint.create_task(user_id=1, organization_id=7, query="内联")
    assert inline_id is not None
    assert await _status(factory, inline_id) == TaskStatus.RUNNING


async def test_create_pending_task_accepts_pre_generated_id(env):
    """Residual 1: Redis config/owner are written under this id before the DB row."""
    _, factory = env
    task_id = "pregen123456"
    created = await checkpoint.create_pending_task(
        user_id=1,
        organization_id=7,
        query="队列",
        session_id=None,
        task_id=task_id,
    )
    assert created == task_id
    assert await _status(factory, task_id) == TaskStatus.PENDING


async def test_read_task_state_and_org(env):
    _, factory = env
    task_id = await _make_task(factory)
    assert await runtime_claim.read_task_state(task_id) == "pending"
    assert await runtime_claim.read_task_org_id(task_id) == 7
    assert await runtime_claim.read_task_state("nope") is None

"""Batch 48 — Agent Runtime worker: lease, claim, fence, cancel, concurrency, seals.

The agent loop is a test double (``run_agent``) — worker semantics are what is
under test; real PER-loop behavior is covered by the existing agent suites plus
the opt-in live probe documented in the batch report.
"""

import asyncio
import json
import uuid
from datetime import datetime, timedelta
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from app.agent import checkpoint
from app.agent.config import AgentConfig
from app.agent.events import AgentEvent
from app.agent.exec_context import ExecutionContext
from app.agent.planner import Plan, PlanStep
from app.agent.runtime import claim as runtime_claim
from app.agent.runtime import keys, store
from app.agent.runtime.reconcile import reconcile_orphans
from app.core.config import settings
from app.models.agent_task import AgentTask, TaskStatus
from app.worker import agent_worker
from tests.unit.agent_runtime_fakes import install_runtime_fakes, make_runtime_db

CFG = {
    "query": "队列任务",
    "history": [],
    "session_id": None,
    "config": {"enable_thinking": False},
    "referenced_document_ids": [],
    "request_id": "req-42",
    "user_id": 1,
    "organization_id": 7,
}


@pytest.fixture
async def env(tmp_path, monkeypatch):
    fake = await install_runtime_fakes(monkeypatch)
    factory, engine = await make_runtime_db(monkeypatch, tmp_path / "worker.db")
    # Keep the worker liveness file inside the test basetemp (_scratch), not the
    # OS temp directory; the setting itself is exercised here.
    monkeypatch.setattr(
        settings, "AGENT_WORKER_HEARTBEAT_FILE", str(tmp_path / "agent_worker.heartbeat")
    )
    yield fake, factory
    await engine.dispose()


async def _make_task(factory, *, status=TaskStatus.PENDING, retry_count=0, org=7) -> str:
    task_id = uuid.uuid4().hex[:12]
    async with factory() as db:
        db.add(
            AgentTask(
                id=task_id,
                user_id=1,
                organization_id=org,
                query="队列任务",
                status=status,
                retry_count=retry_count,
            )
        )
        await db.commit()
    return task_id


async def _make_old_task(
    factory, *, status=TaskStatus.PENDING, age_seconds: int = 120, org=7
) -> str:
    """Row with an explicitly old created_at (ownership-TTL sweep tests)."""
    task_id = uuid.uuid4().hex[:12]
    async with factory() as db:
        db.add(
            AgentTask(
                id=task_id,
                user_id=1,
                organization_id=org,
                query="过期任务",
                status=status,
                created_at=datetime.utcnow() - timedelta(seconds=age_seconds),
            )
        )
        await db.commit()
    return task_id


async def _make_owned_task(factory, *, status=TaskStatus.PENDING, retry_count=0, org=7) -> str:
    """Queue-created run: explicit ownership marker (review B-1)."""
    task_id = await _make_task(factory, status=status, retry_count=retry_count, org=org)
    await store.mark_queue_owned(task_id)
    return task_id


async def _prepare_owned(factory, *, status=TaskStatus.PENDING, retry_count=0, org=7) -> str:
    task_id = await _make_owned_task(factory, status=status, retry_count=retry_count, org=org)
    await store.store_run_config(task_id, CFG)
    return task_id


async def _status(factory, task_id: str) -> TaskStatus:
    async with factory() as db:
        return (
            await db.execute(select(AgentTask.status).where(AgentTask.id == task_id))
        ).scalar_one()


async def _row(factory, task_id: str) -> AgentTask:
    async with factory() as db:
        return await db.get(AgentTask, task_id)


async def _stream(fake, task_id: str):
    raw = fake.streams.get(keys.events_key(task_id), [])
    return [(entry_id, fields, json.loads(fields["data"])) for entry_id, fields in raw]


async def _no_llm(_cfg):
    return None, None


def _success_agent(calls, *, final_answer="答案正文", delay: float = 0.0):
    async def run_agent(*, task_id, cfg, resume_payload, fence, llm_client=None, llm_model=None):
        calls.append({"task_id": task_id, "resume": resume_payload, "cfg": cfg, "fence": fence})
        yield AgentEvent(type="thinking", content="可用工具: 0 个", task_id=task_id)
        if delay:
            await asyncio.sleep(delay)
        yield AgentEvent(type="chunk", content=final_answer, task_id=task_id)
        # Mirrors AgentService.chat's terminal write (the worker does not do it).
        await checkpoint.mark_terminal(task_id, TaskStatus.COMPLETED)
        yield AgentEvent(
            type="done",
            task_state="completed",
            final_answer=final_answer,
            task_id=task_id,
        )

    return run_agent


def _no_terminal_agent(calls):
    async def run_agent(*, task_id, cfg, resume_payload, fence, llm_client=None, llm_model=None):
        calls.append(resume_payload)
        yield AgentEvent(type="chunk", content="没有终态", task_id=task_id)

    return run_agent


def _failing_agent(calls, exc=None):
    async def run_agent(*, task_id, cfg, resume_payload, fence, llm_client=None, llm_model=None):
        calls.append(resume_payload)
        yield AgentEvent(type="thinking", content="即将失败", task_id=task_id)
        raise exc or RuntimeError("boom")

    return run_agent


def _resume_agent(calls):
    async def run_agent(*, task_id, cfg, resume_payload, fence, llm_client=None, llm_model=None):
        calls.append(resume_payload)
        yield AgentEvent(type="chunk", content="续跑结果", task_id=task_id)
        await checkpoint.mark_terminal(task_id, TaskStatus.COMPLETED)

    return run_agent


# ── Happy path / duplicate delivery ─────────────────────────────────────────


async def test_happy_path_runs_once_and_seals_completed(env):
    fake, factory = env
    task_id = await _prepare_owned(factory)
    calls = []
    result = await agent_worker.execute_run(
        task_id,
        worker_id="w1",
        run_agent=_success_agent(calls),
        resolve_llm=_no_llm,
        semaphore=asyncio.Semaphore(1),
    )
    assert result.outcome == "sealed"
    assert result.task_state == "completed"
    assert await _status(factory, task_id) == TaskStatus.COMPLETED
    entries = await _stream(fake, task_id)
    assert entries[-1][2]["task_state"] == "completed"
    assert entries[-1][1]["terminal"] == "1"
    assert entries[-1][2]["final_answer"] == "答案正文"
    assert entries[-1][2]["task_id"] == task_id
    # Non-terminal events must actually reach the run stream (dropped-event guard).
    event_types = [data.get("type") for _entry_id, _fields, data in entries]
    assert "thinking" in event_types, "thinking event missing from the run stream"
    assert "chunk" in event_types, "chunk event missing from the run stream"
    assert event_types[-1] == "done"
    assert len(calls) == 1 and calls[0]["resume"] is None
    assert not await store.lease_owned(task_id, "w1")
    assert await store.org_slots_in_use(7) == 0


async def test_duplicate_delivery_does_not_double_run(env):
    fake, factory = env
    task_id = await _prepare_owned(factory)
    calls = []
    agent = _success_agent(calls)
    first = await agent_worker.process_delivery(
        "1-0",
        {"task_id": task_id, "claim_kind": "fresh"},
        worker_id="w1",
        run_agent=agent,
        resolve_llm=_no_llm,
    )
    second = await agent_worker.process_delivery(
        "2-0",
        {"task_id": task_id, "claim_kind": "fresh"},
        worker_id="w2",
        run_agent=agent,
        resolve_llm=_no_llm,
    )
    assert first.outcome == "sealed"
    # Terminal cleanup revoked ownership, so the duplicate is now "not ours";
    # either ordering must skip without a second execution.
    assert second.outcome in ("skipped", "skipped_unowned")
    assert len(calls) == 1, "duplicate delivery must not execute twice"
    assert await _status(factory, task_id) == TaskStatus.COMPLETED


async def test_lease_busy_skips_execution(env):
    _, factory = env
    task_id = await _prepare_owned(factory)
    assert await store.acquire_lease(task_id, "someone-else")
    calls = []
    result = await agent_worker.execute_run(
        task_id, worker_id="w1", run_agent=_success_agent(calls), resolve_llm=_no_llm
    )
    assert result.outcome == "skipped_lease"
    assert calls == []
    assert await _status(factory, task_id) == TaskStatus.PENDING


# ── Crash recovery ──────────────────────────────────────────────────────────


async def test_expired_lease_reclaims_stale_running_as_resume(env):
    fake, factory = env
    task_id = await _prepare_owned(factory, status=TaskStatus.RUNNING)
    async with factory() as db:
        task = await db.get(AgentTask, task_id)
        task.context_snapshot = {
            "v": 1,
            "ctx": {"query": "队列任务"},
            "plan": None,
            "session_id": "",
        }
        await db.commit()
    calls = []
    result = await agent_worker.execute_run(
        task_id, worker_id="recovery", run_agent=_resume_agent(calls), resolve_llm=_no_llm
    )
    assert result.task_state == "completed"
    assert calls and calls[0] is not None, "recovery must run the resume path"
    row = await _row(factory, task_id)
    assert row.status == TaskStatus.COMPLETED
    assert row.retry_count == 1


async def test_retry_exhausted_is_skipped_and_sealed_failed(env):
    fake, factory = env
    task_id = await _prepare_owned(factory, status=TaskStatus.RUNNING, retry_count=2)
    calls = []
    result = await agent_worker.execute_run(
        task_id, worker_id="w1", run_agent=_success_agent(calls), resolve_llm=_no_llm
    )
    assert result.outcome == "skipped"
    assert result.task_state == "failed"
    assert calls == []
    assert await _status(factory, task_id) == TaskStatus.FAILED
    entries = await _stream(fake, task_id)
    assert entries[-1][2]["task_state"] == "failed"
    assert entries[-1][1]["terminal"] == "1"


async def test_heartbeat_lost_lease_cancels_without_write(env, monkeypatch):
    _, factory = env
    task_id = await _prepare_owned(factory)
    monkeypatch.setattr(settings, "AGENT_RUNTIME_HEARTBEAT_SECONDS", 0.05)

    async def slow_agent(*, task_id, cfg, resume_payload, fence, llm_client=None, llm_model=None):
        while True:
            await asyncio.sleep(0.01)
            yield AgentEvent(type="thinking", content="still running", task_id=task_id)

    async def run():
        return await agent_worker.execute_run(
            task_id, worker_id="w1", run_agent=slow_agent, resolve_llm=_no_llm
        )

    task = asyncio.create_task(run())
    fake, _ = env
    # Wait for the lease, then simulate expiry/takeover by deleting it.
    for _ in range(200):
        if fake_lease_present(env):
            break
        await asyncio.sleep(0.01)
    fake.values.pop(keys.lease_key(task_id), None)
    result = await asyncio.wait_for(task, timeout=3)
    assert result.outcome == "lease_lost"
    assert await _status(factory, task_id) == TaskStatus.RUNNING, (
        "a stale worker must not write a terminal state"
    )


def fake_lease_present(env) -> bool:
    fake, _ = env
    return any(key.startswith("agent:run:") and key.endswith(":lease") for key in fake.values)


async def test_manual_resume_of_pending_run_with_checkpoint_uses_resume(env):
    """F1: PENDING + checkpoint (fork clone) must dispatch the resume path."""
    _fake, factory = env
    task_id = await _prepare_owned(factory)  # PENDING + config, no snapshot yet
    ctx = ExecutionContext(query="队列任务", task_id=task_id)
    plan = Plan(id="p1", goal="g", steps=[PlanStep(id="s1", description="一")])
    assert await checkpoint.save_checkpoint(
        task_id=task_id,
        ctx=ctx,
        plan=plan,
        trigger="after_planning",
        config=AgentConfig(),
        run_state={},
        session_id=None,
    )
    calls: list = []

    async def resume_agent(*, task_id, cfg, resume_payload, fence, llm_client=None, llm_model=None):
        calls.append(resume_payload)
        yield AgentEvent(type="chunk", content="续跑", task_id=task_id)
        await checkpoint.mark_terminal(task_id, TaskStatus.COMPLETED)
        yield AgentEvent(type="done", task_state="completed", task_id=task_id)

    result = await agent_worker.execute_run(
        task_id,
        claim_kind="manual_resume",
        worker_id="w-resume",
        run_agent=resume_agent,
        resolve_llm=_no_llm,
    )
    assert result.outcome == "sealed"
    assert calls and calls[0] is not None, "PENDING + checkpoint must resume, not fresh-run"
    assert calls[0].get("ctx", {}).get("query") == "队列任务"
    assert await _status(factory, task_id) == TaskStatus.COMPLETED


async def test_duplicate_delivery_on_paused_run_keeps_pause_and_ownership(env):
    """F2: a duplicate delivery must not non-pause-seal or revoke a paused run."""
    fake, factory = env
    task_id = await _prepare_owned(factory)

    async def paused_agent(*, task_id, cfg, resume_payload, fence, llm_client=None, llm_model=None):
        await checkpoint.mark_waiting_approval(task_id)
        yield AgentEvent(type="approval_required", content="need approval", task_id=task_id)

    result = await agent_worker.execute_run(
        task_id, worker_id="w1", run_agent=paused_agent, resolve_llm=_no_llm
    )
    assert result.outcome == "paused"
    before = await _stream(fake, task_id)
    assert before and before[-1][1].get("pause") == "1"

    calls = []
    duplicate = await agent_worker.execute_run(
        task_id,
        claim_kind="fresh",
        worker_id="w2",
        run_agent=_success_agent(calls),
        resolve_llm=_no_llm,
    )
    assert duplicate.outcome == "skipped"
    assert calls == [], "a paused run must not execute on a duplicate delivery"
    assert await store.is_queue_owned(task_id), "duplicate must not revoke ownership"
    assert await store.config_exists(task_id), "duplicate must not revoke the run config"
    after = await _stream(fake, task_id)
    assert len(after) == len(before), "duplicate must not append a non-pause terminal"
    assert after[-1][1].get("pause") == "1"
    assert after[-1][1].get("terminal") == "1"


async def test_stale_fence_rejects_terminal_and_checkpoint_writes(env):
    """A stale fence must reject legal writes, not just illegal transitions.

    The row is RUNNING so RUNNING→FAILED and a checkpoint write are both legal
    without the fence; removing the fence therefore accepts the stale write and
    this test goes RED (mutation guard).
    """
    _, factory = env
    task_id = await _make_task(factory, status=TaskStatus.RUNNING)
    ctx = ExecutionContext(query="stale fence", task_id=task_id)
    plan = Plan(id="p1", goal="g", steps=[PlanStep(id="s1", description="一")])

    async def never_owned():
        return False

    checkpoint.set_run_fence(task_id, never_owned)
    try:
        assert await checkpoint.mark_terminal(task_id, TaskStatus.FAILED) is False
        assert (
            await checkpoint.save_checkpoint(
                task_id=task_id,
                ctx=ctx,
                plan=plan,
                trigger="test",
                config=AgentConfig(),
            )
            is False
        )
    finally:
        checkpoint.clear_run_fence(task_id, never_owned)
    assert await _status(factory, task_id) == TaskStatus.RUNNING


# ── Cancel / failure / invalid config ──────────────────────────────────────


async def test_cancel_flag_before_claim_converges_cancelled(env):
    fake, factory = env
    task_id = await _prepare_owned(factory)
    assert await checkpoint.request_cancel(task_id)
    calls = []
    result = await agent_worker.execute_run(
        task_id, worker_id="w1", run_agent=_success_agent(calls), resolve_llm=_no_llm
    )
    assert result.outcome == "cancelled"
    assert calls == []
    assert await _status(factory, task_id) == TaskStatus.CANCELLED
    entries = await _stream(fake, task_id)
    assert entries[-1][2]["task_state"] == "cancelled"


async def test_worker_failure_is_terminal_and_sealed(env):
    fake, factory = env
    task_id = await _prepare_owned(factory)
    calls = []
    result = await agent_worker.execute_run(
        task_id, worker_id="w1", run_agent=_failing_agent(calls), resolve_llm=_no_llm
    )
    assert result.outcome == "failed"
    row = await _row(factory, task_id)
    assert row.status == TaskStatus.FAILED
    assert row.last_error_type == "RuntimeError"
    entries = await _stream(fake, task_id)
    assert any(entry[2].get("type") == "error" for entry in entries)
    assert entries[-1][2]["task_state"] == "failed"
    assert entries[-1][1]["terminal"] == "1"


async def test_service_leaving_running_is_marked_failed(env):
    fake, factory = env
    task_id = await _prepare_owned(factory)
    calls = []
    result = await agent_worker.execute_run(
        task_id, worker_id="w1", run_agent=_no_terminal_agent(calls), resolve_llm=_no_llm
    )
    assert result.task_state == "failed"
    row = await _row(factory, task_id)
    assert row.status == TaskStatus.FAILED
    assert row.last_error_type == "runtime_no_terminal_state"
    entries = await _stream(fake, task_id)
    assert entries[-1][2]["task_state"] == "failed"


async def test_runtime_unavailable_leaves_recoverable_state(env, monkeypatch):
    _, factory = env
    task_id = await _prepare_owned(factory)

    async def _boom(task_id, token, *, ttl_ms=None):
        raise store.RuntimeUnavailable("redis down")

    monkeypatch.setattr(store, "acquire_lease", _boom)
    calls = []
    result = await agent_worker.execute_run(
        task_id, worker_id="w1", run_agent=_success_agent(calls), resolve_llm=_no_llm
    )
    assert result.outcome == "runtime_unavailable"
    assert calls == []
    assert await _status(factory, task_id) == TaskStatus.PENDING, (
        "a coordination-store outage must not manufacture a terminal state"
    )


async def test_invalid_config_fails_safely(env):
    fake, factory = env
    task_id = await _make_owned_task(factory)  # marker present, config corrupt
    await fake.setex(keys.config_key(task_id), 60, "{not-json")
    calls = []
    result = await agent_worker.execute_run(
        task_id, worker_id="w1", run_agent=_success_agent(calls), resolve_llm=_no_llm
    )
    assert result.outcome == "failed"
    assert calls == []
    row = await _row(factory, task_id)
    assert row.status == TaskStatus.FAILED
    assert row.last_error_type == "runtime_config_invalid"
    entries = await _stream(fake, task_id)
    assert entries[-1][2]["task_state"] == "failed"


async def test_worker_skips_unowned_task_without_db_change(env):
    """Review B-1: a config without the queue marker is not ours (inline row)."""
    fake, factory = env
    task_id = await _make_task(factory)
    await store.store_run_config(task_id, CFG)  # config but no ownership marker
    calls = []
    result = await agent_worker.execute_run(
        task_id, worker_id="w1", run_agent=_success_agent(calls), resolve_llm=_no_llm
    )
    assert result.outcome == "skipped_unowned"
    assert calls == []
    assert await _status(factory, task_id) == TaskStatus.PENDING
    assert not await store.lease_owned(task_id, "w1")


async def test_worker_skips_owned_task_without_config_without_db_change(env):
    """Review B-1: marker without config is half-enqueued; skip, never FAILED."""
    fake, factory = env
    task_id = await _make_owned_task(factory)
    calls = []
    result = await agent_worker.execute_run(
        task_id, worker_id="w1", run_agent=_success_agent(calls), resolve_llm=_no_llm
    )
    assert result.outcome == "skipped_unowned"
    assert calls == []
    assert await _status(factory, task_id) == TaskStatus.PENDING
    assert fake.streams.get(keys.events_key(task_id)) in (None, [])


async def test_worker_skips_inline_locked_task(env):
    fake, factory = env
    task_id = await _prepare_owned(factory)
    await fake.setex(keys.inline_lock_key(task_id), 60, "1")
    calls = []
    result = await agent_worker.execute_run(
        task_id, worker_id="w1", run_agent=_success_agent(calls), resolve_llm=_no_llm
    )
    assert result.outcome == "skipped_inline"
    assert calls == []
    assert await _status(factory, task_id) == TaskStatus.PENDING


# ── Per-org concurrency ────────────────────────────────────────────────────


async def test_per_org_reject_policy_fails_honestly(env, monkeypatch):
    _, factory = env
    monkeypatch.setattr(settings, "AGENT_RUNTIME_ORG_CONCURRENCY", 1)
    monkeypatch.setattr(settings, "AGENT_RUNTIME_OVER_LIMIT_POLICY", "reject")
    task_id = await _prepare_owned(factory)
    assert await store.acquire_org_slot(7, 1)
    calls = []
    result = await agent_worker.execute_run(
        task_id, worker_id="w1", run_agent=_success_agent(calls), resolve_llm=_no_llm
    )
    await store.release_org_slot(7)
    assert result.outcome == "failed"
    assert calls == []
    row = await _row(factory, task_id)
    assert row.status == TaskStatus.FAILED
    assert row.last_error_type == "runtime_org_concurrency_limited"


async def test_per_org_wait_policy_requeues_without_claiming(env, monkeypatch):
    fake, factory = env
    monkeypatch.setattr(settings, "AGENT_RUNTIME_ORG_CONCURRENCY", 1)
    monkeypatch.setattr(settings, "AGENT_RUNTIME_OVER_LIMIT_POLICY", "wait")
    monkeypatch.setattr(settings, "AGENT_RUNTIME_ORG_WAIT_SECONDS", 0.05)
    task_id = await _prepare_owned(factory)
    assert await store.acquire_org_slot(7, 1)
    calls = []
    result = await agent_worker.execute_run(
        task_id,
        worker_id="w1",
        run_agent=_success_agent(calls),
        resolve_llm=_no_llm,
        requeue_delay=0,
    )
    await store.release_org_slot(7)
    assert result.outcome == "requeued"
    assert calls == []
    assert await _status(factory, task_id) == TaskStatus.PENDING
    queued = fake.streams[keys.queue_key()]
    assert [fields["task_id"] for _entry_id, fields in queued] == [task_id]
    assert queued[-1][1]["claim_kind"] == "fresh"


# ── Consumption loop / reconciliation ──────────────────────────────────────


async def test_run_worker_consumes_queued_task(env):
    fake, factory = env
    task_id = await _prepare_owned(factory)
    calls = []
    await agent_worker.run_worker(
        worker_id="loop-worker",
        run_agent=_success_agent(calls),
        resolve_llm=_no_llm,
        max_iterations=1,
        poll_block_ms=None,
        reconcile_seconds=999,
    )
    assert await _status(factory, task_id) == TaskStatus.COMPLETED
    assert len(calls) == 1


async def test_reconcile_orphans_requeues_owned_pending_and_unleased_running(env):
    fake, factory = env
    pending_id = await _prepare_owned(factory)
    orphan_id = await _prepare_owned(factory, status=TaskStatus.RUNNING)
    active_id = await _prepare_owned(factory, status=TaskStatus.RUNNING)
    assert await store.acquire_lease(active_id, "active-worker")
    unowned_id = await _make_task(factory)  # inline row, no marker
    locked_id = await _prepare_owned(factory)
    await fake.setex(keys.inline_lock_key(locked_id), 60, "1")
    no_config_id = await _make_owned_task(factory)  # marker only (half enqueue)

    counters = await reconcile_orphans()
    assert counters["pending"] == 1
    assert counters["running"] == 1
    assert counters["skipped_active"] == 1
    assert counters["skipped_unowned"] == 1
    assert counters["skipped_locked"] == 1
    assert counters["skipped_config"] == 1

    queued = fake.streams[keys.queue_key()]
    by_task = {fields["task_id"]: fields["claim_kind"] for _id, fields in queued}
    assert by_task[pending_id] == "fresh"
    assert by_task[orphan_id] == "resume"
    for absent in (active_id, unowned_id, locked_id, no_config_id):
        assert absent not in by_task


async def test_reconcile_skips_retry_exhausted_lease_leftover(env):
    fake, factory = env
    task_id = await _prepare_owned(factory, status=TaskStatus.FAILED, retry_count=2)
    async with factory() as db:
        row = await db.get(AgentTask, task_id)
        row.last_error_type = runtime_claim.LEASE_EXPIRED_ERROR_TYPE
        await db.commit()
    counters = await reconcile_orphans()
    assert counters["skipped_exhausted"] == 1
    assert fake.streams.get(keys.queue_key()) in (None, [])


async def test_reconcile_not_starved_by_old_failed_rows(env):
    """Review B-2: 205 older FAILED leftovers must not hide a newer orphan."""
    fake, factory = env
    for _ in range(205):
        old_id = await _prepare_owned(factory, status=TaskStatus.FAILED)
        async with factory() as db:
            row = await db.get(AgentTask, old_id)
            row.last_error_type = runtime_claim.LEASE_EXPIRED_ERROR_TYPE
            await db.commit()
    orphan_id = await _prepare_owned(factory)  # PENDING, created last

    counters = await reconcile_orphans(batch=50)
    assert counters["pending"] == 1
    assert counters["failed"] == 205, "FAILED scope must paginate past the batch size"
    queued = fake.streams[keys.queue_key()]
    by_task = {fields["task_id"]: fields["claim_kind"] for _id, fields in queued}
    assert by_task[orphan_id] == "fresh"


async def test_queue_run_resumed_inline_is_never_reclaimed(env, monkeypatch):
    """Review B-1: inline resume revokes ownership; worker/reconcile never touch it."""
    fake, factory = env
    task_id = await _prepare_owned(factory, status=TaskStatus.WAITING_APPROVAL)
    resumed = await checkpoint.begin_resume(task_id)
    assert resumed.status == TaskStatus.RUNNING
    assert not await store.is_queue_owned(task_id)
    assert not await store.config_exists(task_id)

    counters = await reconcile_orphans()
    assert counters["pending"] == 0 and counters["running"] == 0
    # begin_resume holds the checkpoint lock (inline owner) and revokes the queue
    # marker; either reason must skip the row.
    assert counters["skipped_locked"] >= 1 or counters["skipped_unowned"] >= 1
    assert fake.streams.get(keys.queue_key()) in (None, [])

    for attempts in (2, 3):
        monkeypatch.setattr(settings, "AGENT_RUNTIME_MAX_ATTEMPTS", attempts)
        calls = []
        result = await agent_worker.execute_run(
            task_id, worker_id=f"w{attempts}", run_agent=_success_agent(calls), resolve_llm=_no_llm
        )
        assert result.outcome == "skipped_unowned"
        assert calls == []
        assert await _status(factory, task_id) == TaskStatus.RUNNING
    row = await _row(factory, task_id)
    assert row.last_error_type is None


async def test_paused_final_commit_is_not_converted_to_failed(env, monkeypatch):
    """Loop invariant: unknown final-commit outcome keeps RUNNING (paused seal)."""
    fake, factory = env
    task_id = await _prepare_owned(factory)

    async def _unknown(_task_id: str):
        return None

    monkeypatch.setattr(checkpoint, "read_final_delivery_state", _unknown)
    calls = []
    result = await agent_worker.execute_run(
        task_id, worker_id="w1", run_agent=_no_terminal_agent(calls), resolve_llm=_no_llm
    )
    assert result.task_state == "paused"
    row = await _row(factory, task_id)
    assert row.status == TaskStatus.RUNNING
    assert row.last_error_type is None
    entries = await _stream(fake, task_id)
    assert entries[-1][2]["task_state"] == "paused"
    assert entries[-1][1]["terminal"] == "1"


async def test_hitl_pause_seal_keeps_ownership_and_marks_pause(env):
    """Batch 53: a HITL pause ends the episode but keeps the run claimable.

    The approval endpoint needs owner/config alive to re-arm the continuation;
    the pause frame is terminal for live followers and pause-marked so replay
    can cross it after approval.
    """
    fake, factory = env
    task_id = await _prepare_owned(factory)

    async def paused_agent(*, task_id, cfg, resume_payload, fence, llm_client=None, llm_model=None):
        await checkpoint.mark_waiting_approval(task_id)
        yield AgentEvent(type="approval_required", content="need approval", task_id=task_id)

    result = await agent_worker.execute_run(
        task_id, worker_id="w1", run_agent=paused_agent, resolve_llm=_no_llm
    )
    assert result.outcome == "paused"
    assert result.task_state == "waiting_approval"
    assert await _status(factory, task_id) == TaskStatus.WAITING_APPROVAL
    assert await store.is_queue_owned(task_id), "pause must keep queue ownership"
    assert await store.config_exists(task_id), "pause must keep the run config"
    entries = await _stream(fake, task_id)
    assert entries, "pause must publish an episode-ending frame"
    entry_id, fields, data = entries[-1]
    assert fields["terminal"] == "1"
    assert fields.get("pause") == "1"
    assert data["task_state"] == "waiting_approval"


async def test_approval_resume_delivery_claims_without_crash_budget(env):
    """Batch 53: explicit continuation of a RUNNING row is not a stale lease."""
    fake, factory = env
    task_id = await _prepare_owned(factory, status=TaskStatus.RUNNING, retry_count=0)
    calls = []

    result = await agent_worker.execute_run(
        task_id,
        claim_kind="approval_resume",
        worker_id="w1",
        run_agent=_resume_agent(calls),
        resolve_llm=_no_llm,
    )
    assert result.outcome == "sealed"
    assert calls, "approval resume must execute the resume path"
    row = await _row(factory, task_id)
    assert row.status == TaskStatus.COMPLETED
    assert row.retry_count == 0, "approval resume must not consume the retry budget"
    assert row.last_error is None


async def test_plain_resume_delivery_still_uses_retry_edge(env):
    _fake, factory = env
    task_id = await _prepare_owned(factory, status=TaskStatus.RUNNING, retry_count=0)
    calls = []

    result = await agent_worker.execute_run(
        task_id,
        claim_kind="resume",
        worker_id="w1",
        run_agent=_resume_agent(calls),
        resolve_llm=_no_llm,
    )
    assert result.outcome == "sealed"
    row = await _row(factory, task_id)
    assert row.status == TaskStatus.COMPLETED
    assert row.retry_count == 1
    assert row.last_error_type == runtime_claim.LEASE_EXPIRED_ERROR_TYPE


async def test_stale_worker_cannot_publish_terminal_after_lease_steal(env):
    fake, factory = env
    task_id = await _prepare_owned(factory)
    assert await store.acquire_lease(task_id, "new-owner")
    published = await agent_worker._seal(task_id, "completed", token="old-owner")
    assert published is False
    assert fake.streams.get(keys.events_key(task_id)) in (None, [])


async def test_org_wait_requeue_releases_lease_before_enqueue(env, monkeypatch):
    """Requeue-before-release would let the next worker skip as lease-busy."""
    fake, factory = env
    monkeypatch.setattr(settings, "AGENT_RUNTIME_ORG_CONCURRENCY", 1)
    monkeypatch.setattr(settings, "AGENT_RUNTIME_OVER_LIMIT_POLICY", "wait")
    monkeypatch.setattr(settings, "AGENT_RUNTIME_ORG_WAIT_SECONDS", 0.05)
    task_id = await _prepare_owned(factory)
    assert await store.acquire_org_slot(7, 1)
    observed: dict[str, bool] = {}
    original_enqueue = store.enqueue_run

    async def _enqueue(tid, *, claim_kind="fresh"):
        observed["lease_held"] = await store.lease_owned(tid, "w1:probe")
        return await original_enqueue(tid, claim_kind=claim_kind)

    monkeypatch.setattr(store, "enqueue_run", _enqueue)
    result = await agent_worker.execute_run(
        task_id,
        worker_id="w1",
        token="w1:probe",
        run_agent=_success_agent([]),
        resolve_llm=_no_llm,
        requeue_delay=0,
    )
    await store.release_org_slot(7)
    assert result.outcome == "requeued"
    assert observed["lease_held"] is False


async def test_terminal_cleanup_revokes_ownership_and_sets_event_ttl(env):
    fake, factory = env
    task_id = await _prepare_owned(factory)
    await agent_worker.execute_run(
        task_id, worker_id="w1", run_agent=_success_agent([]), resolve_llm=_no_llm
    )
    assert not await store.is_queue_owned(task_id)
    assert not await store.config_exists(task_id)
    assert fake.expires.get(keys.events_key(task_id), 0) > 0


# ── Reliability residuals (round 3) ────────────────────────────────────────


async def test_reconcile_recovers_running_crash_window_from_config_evidence(env):
    """Batch 53: RUNNING + config but no owner marker (decision/arm crash window)."""
    fake, factory = env
    task_id = await _make_task(factory, status=TaskStatus.RUNNING)
    await store.store_run_config(task_id, CFG)  # config written, arm interrupted
    counters = await reconcile_orphans()
    assert counters["recovered_ownership"] == 1
    assert counters["running"] == 1
    assert await store.is_queue_owned(task_id)
    queued = {fields["task_id"] for _entry, fields in fake.streams[keys.queue_key()]}
    assert task_id in queued


async def test_reconcile_recovers_pending_crash_window_from_config_evidence(env):
    """Residual 1: PENDING + config but no owner marker is recoverable."""
    fake, factory = env
    task_id = await _make_task(factory)  # no marker (legacy crash window)
    await store.store_run_config(task_id, CFG)
    counters = await reconcile_orphans()
    assert counters["recovered_ownership"] == 1
    assert counters["pending"] == 1
    assert await store.is_queue_owned(task_id)
    queued = {fields["task_id"] for _entry, fields in fake.streams[keys.queue_key()]}
    assert task_id in queued

    calls = []
    result = await agent_worker.execute_run(
        task_id, worker_id="w1", run_agent=_success_agent(calls), resolve_llm=_no_llm
    )
    assert result.outcome == "sealed"
    assert await _status(factory, task_id) == TaskStatus.COMPLETED


async def test_reconcile_converges_ready_running_to_completed(env, monkeypatch):
    """Residual 2: ready final snapshot is completed, never left RUNNING."""
    from app.agent import service as service_module

    fake, factory = env
    task_id = await _prepare_owned(factory, status=TaskStatus.RUNNING)

    async def _ready(_task_id: str):
        return True

    notify = AsyncMock()
    monkeypatch.setattr(checkpoint, "read_final_delivery_state", _ready)
    monkeypatch.setattr(service_module, "notify_task_terminal", notify)

    counters = await reconcile_orphans()
    assert counters["completed_ready"] == 1
    assert counters["running"] == 0
    assert await _status(factory, task_id) == TaskStatus.COMPLETED
    assert fake.streams.get(keys.queue_key()) in (None, [])
    entries = await _stream(fake, task_id)
    assert entries[-1][2]["task_state"] == "completed"
    assert entries[-1][1]["terminal"] == "1"
    notify.assert_awaited_once()
    assert notify.await_args.args[1] == TaskStatus.COMPLETED


async def test_reconcile_sweeps_expired_ownership(env, monkeypatch):
    """Residual 3: old PENDING/RUNNING rows with expired ownership fail honestly."""
    from app.agent import service as service_module

    fake, factory = env
    monkeypatch.setattr(settings, "AGENT_RUNTIME_CONFIG_TTL_SECONDS", 60)
    expired_pending = await _make_old_task(factory, status=TaskStatus.PENDING)
    expired_running = await _make_old_task(factory, status=TaskStatus.RUNNING)
    locked_old = await _make_old_task(factory, status=TaskStatus.PENDING)
    await fake.setex(keys.inline_lock_key(locked_old), 60, "1")
    notify = AsyncMock()
    monkeypatch.setattr(service_module, "notify_task_terminal", notify)

    counters = await reconcile_orphans()
    assert counters["ownership_expired"] == 2
    assert counters["sweep_skipped_locked"] == 1
    for task_id in (expired_pending, expired_running):
        row = await _row(factory, task_id)
        assert row.status == TaskStatus.FAILED
        assert row.last_error_type == "runtime_ownership_expired"
        entries = await _stream(fake, task_id)
        assert entries[-1][2]["task_state"] == "failed"
        assert entries[-1][1]["terminal"] == "1"
    assert await _status(factory, locked_old) == TaskStatus.PENDING
    assert notify.await_count == 2


async def test_worker_fails_expired_ownership_delivery(env, monkeypatch):
    """Residual 3 (delivery path): old unowned+configless delivery fails honestly."""
    fake, factory = env
    monkeypatch.setattr(settings, "AGENT_RUNTIME_CONFIG_TTL_SECONDS", 60)
    task_id = await _make_old_task(factory, status=TaskStatus.RUNNING)
    notify = AsyncMock()
    monkeypatch.setattr(agent_worker, "notify_task_terminal", notify)
    calls = []

    result = await agent_worker.execute_run(
        task_id, worker_id="w1", run_agent=_success_agent(calls), resolve_llm=_no_llm
    )
    assert result.outcome == "ownership_expired"
    assert calls == []
    row = await _row(factory, task_id)
    assert row.status == TaskStatus.FAILED
    assert row.last_error_type == "runtime_ownership_expired"
    entries = await _stream(fake, task_id)
    assert entries[-1][2]["task_state"] == "failed"
    assert entries[-1][1]["terminal"] == "1"
    notify.assert_awaited_once()


async def test_worker_does_not_fail_fresh_unowned_delivery(env):
    """A fresh unowned delivery (no marker/config) is skipped, not failed."""
    _, factory = env
    task_id = await _make_task(factory)
    calls = []
    result = await agent_worker.execute_run(
        task_id, worker_id="w1", run_agent=_success_agent(calls), resolve_llm=_no_llm
    )
    assert result.outcome == "skipped_unowned"
    assert calls == []
    assert await _status(factory, task_id) == TaskStatus.PENDING


async def test_ready_snapshot_worker_completes_and_notifies(env, monkeypatch):
    """Residual 4: ready-snapshot completion emits a terminal notification."""
    _, factory = env
    task_id = await _prepare_owned(factory)

    async def _ready(_task_id: str):
        return True

    notify = AsyncMock()
    monkeypatch.setattr(checkpoint, "read_final_delivery_state", _ready)
    monkeypatch.setattr(agent_worker, "notify_task_terminal", notify)

    calls = []
    result = await agent_worker.execute_run(
        task_id, worker_id="w1", run_agent=_no_terminal_agent(calls), resolve_llm=_no_llm
    )
    assert result.outcome == "sealed"
    assert result.task_state == "completed"
    assert await _status(factory, task_id) == TaskStatus.COMPLETED
    notify.assert_awaited_once()
    assert notify.await_args.args[1] == TaskStatus.COMPLETED


async def test_lease_lost_before_seal_is_not_reported_as_sealed(env):
    """Residual 4: a refused terminal publish must not claim "sealed"."""
    _, factory = env
    task_id = await _prepare_owned(factory)

    async def stealing_agent(
        *, task_id, cfg, resume_payload, fence, llm_client=None, llm_model=None
    ):
        yield AgentEvent(type="chunk", content="x", task_id=task_id)
        await checkpoint.mark_terminal(task_id, TaskStatus.COMPLETED)
        await store.release_lease(task_id, "w1:tok")
        assert await store.acquire_lease(task_id, "thief")

    result = await agent_worker.execute_run(
        task_id,
        worker_id="w1",
        token="w1:tok",
        run_agent=stealing_agent,
        resolve_llm=_no_llm,
    )
    assert result.outcome == "seal_refused"


# ── R-3 re-review: expiry sweep over-reach guards ──────────────────────────


async def test_sweep_skips_active_lease_even_if_old(env, monkeypatch):
    """R-3: a >TTL run still holding an active lease must not be failed."""
    from app.agent import service as service_module

    fake, factory = env
    monkeypatch.setattr(settings, "AGENT_RUNTIME_CONFIG_TTL_SECONDS", 60)
    task_id = await _make_old_task(factory, status=TaskStatus.RUNNING)
    assert await store.acquire_lease(task_id, "active-worker")
    notify = AsyncMock()
    monkeypatch.setattr(service_module, "notify_task_terminal", notify)

    counters = await reconcile_orphans()
    assert counters["ownership_expired"] == 0
    assert counters["sweep_skipped_lease"] == 1
    assert await _status(factory, task_id) == TaskStatus.RUNNING
    notify.assert_not_awaited()


async def test_worker_expiry_skips_active_lease(env, monkeypatch):
    """R-3: the worker delivery expiry branch also respects an active lease."""
    fake, factory = env
    monkeypatch.setattr(settings, "AGENT_RUNTIME_CONFIG_TTL_SECONDS", 60)
    task_id = await _make_old_task(factory, status=TaskStatus.RUNNING)
    assert await store.acquire_lease(task_id, "active-worker")
    result = await agent_worker.execute_run(
        task_id, worker_id="w1", run_agent=_success_agent([]), resolve_llm=_no_llm
    )
    assert result.outcome == "skipped_active_lease"
    assert await _status(factory, task_id) == TaskStatus.RUNNING


async def test_sweep_skips_fork_clone(env, monkeypatch):
    """R-3: issue #499 fork clones are legitimate PENDING rows without ownership."""
    from app.agent import service as service_module

    fake, factory = env
    monkeypatch.setattr(settings, "AGENT_RUNTIME_CONFIG_TTL_SECONDS", 60)
    task_id = await _make_old_task(factory, status=TaskStatus.PENDING)
    async with factory() as db:
        row = await db.get(AgentTask, task_id)
        row.context_snapshot = {
            "v": 1,
            "ctx": {"query": "fork"},
            "plan": None,
            "run": {"fork_origin": {"source_task_id": "src-task"}},
        }
        await db.commit()
    notify = AsyncMock()
    monkeypatch.setattr(service_module, "notify_task_terminal", notify)

    counters = await reconcile_orphans()
    assert counters["ownership_expired"] == 0
    assert counters["sweep_skipped_fork"] == 1
    assert await _status(factory, task_id) == TaskStatus.PENDING
    notify.assert_not_awaited()

    # A queue delivery for the same fork clone must also skip untouched.
    result = await agent_worker.execute_run(
        task_id, worker_id="w1", run_agent=_success_agent([]), resolve_llm=_no_llm
    )
    assert result.outcome == "skipped_unowned"
    assert await _status(factory, task_id) == TaskStatus.PENDING


async def test_worker_heartbeat_refreshes_ownership_ttl(env, monkeypatch):
    """R-3: a live run extends owner/config TTL instead of aging out."""
    fake, factory = env
    task_id = await _prepare_owned(factory)
    monkeypatch.setattr(settings, "AGENT_RUNTIME_HEARTBEAT_SECONDS", 0.05)
    monkeypatch.setattr(settings, "AGENT_RUNTIME_CONFIG_TTL_SECONDS", 3600)
    # Age the keys down: only the heartbeat can restore the long TTL.
    fake.expires[keys.owner_key(task_id)] = 1
    fake.expires[keys.config_key(task_id)] = 1
    observed: dict[str, int | None] = {}

    async def slow_agent(*, task_id, cfg, resume_payload, fence, llm_client=None, llm_model=None):
        for _ in range(3):
            await asyncio.sleep(0.08)
            observed["owner"] = fake.expires.get(keys.owner_key(task_id))
            observed["config"] = fake.expires.get(keys.config_key(task_id))
            yield AgentEvent(type="thinking", content="tick", task_id=task_id)
        await checkpoint.mark_terminal(task_id, TaskStatus.COMPLETED)

    result = await agent_worker.execute_run(
        task_id, worker_id="w1", run_agent=slow_agent, resolve_llm=_no_llm
    )
    assert result.outcome == "sealed"
    assert observed["owner"] == 3600
    assert observed["config"] == 3600


async def test_reconcile_failed_scope_requires_ownership(env):
    """R-3: unowned FAILED(lease_expired) rows are not re-enqueued."""
    fake, factory = env
    task_id = await _make_old_task(factory, status=TaskStatus.FAILED)
    async with factory() as db:
        row = await db.get(AgentTask, task_id)
        row.last_error_type = runtime_claim.LEASE_EXPIRED_ERROR_TYPE
        await db.commit()

    counters = await reconcile_orphans()
    assert counters["failed"] == 0
    assert counters["skipped_unowned"] == 1
    assert fake.streams.get(keys.queue_key()) in (None, [])
    assert await _status(factory, task_id) == TaskStatus.FAILED


# ── Graceful shutdown (batch 53 deployment contract) ───────────────────────


async def test_run_worker_stop_drains_inflight_before_exit(env, monkeypatch):
    """SIGTERM equivalent: stop claiming, finish the in-flight run, then exit."""
    fake, factory = env
    monkeypatch.setattr(agent_worker, "reconcile_orphans", AsyncMock(return_value={}))
    # 预算闸门有独立测试；graceful-shutdown 用例只关心 drain 语义，注入零延迟
    # 替身避免 CI 上 DB/首次连接抖动把 started 10s 等待拖红。
    monkeypatch.setattr(agent_worker, "enforce_organization_quota", AsyncMock())
    task_id = await _prepare_owned(factory)
    await store.enqueue_run(task_id)
    started = asyncio.Event()
    release = asyncio.Event()

    async def slow_agent(*, task_id, cfg, resume_payload, fence, llm_client=None, llm_model=None):
        started.set()
        yield AgentEvent(type="thinking", content="slow", task_id=task_id)
        await release.wait()
        await checkpoint.mark_terminal(task_id, TaskStatus.COMPLETED)
        yield AgentEvent(type="done", task_state="completed", task_id=task_id)

    stop_event = asyncio.Event()
    worker_task = asyncio.create_task(
        agent_worker.run_worker(
            worker_id="w-grace",
            stop_event=stop_event,
            run_agent=slow_agent,
            resolve_llm=_no_llm,
            poll_block_ms=10,
            reconcile_seconds=9999,
        )
    )
    # 批次六十七评审：CI 3.12（带 coverage）全量套件下曾出现 started >10s 的
    # 调度停顿（同一测试 isolated/邻接运行均通过）。本机实测 time-to-started：
    # isolated n=10 p50 154ms / p95 817ms；12 路 CPU 争用 p95 1.07s；带
    # coverage 的整测 call 1.26s；整套 worker 文件 47 passed。10s 对正常启动
    # 有约 10× 余量，但全量 CI 的 GC/调度毛刺仍可能越过；放宽到 30s 仍是有界
    # 等待——真正卡死会在 30s 内继续失败，且后续 drain/终态断言不会被掩盖。
    await asyncio.wait_for(started.wait(), timeout=30)
    stop_event.set()
    await asyncio.sleep(0.1)
    assert not worker_task.done(), "graceful stop must wait for the in-flight run"

    release.set()
    await asyncio.wait_for(worker_task, timeout=10)
    assert await _status(factory, task_id) == TaskStatus.COMPLETED


async def test_run_worker_stop_after_grace_releases_lease(env, monkeypatch):
    """The bounded grace cancels leftovers; the cancellation releases the lease."""
    monkeypatch.setattr(settings, "AGENT_WORKER_SHUTDOWN_GRACE_SECONDS", 0.2)
    fake, factory = env
    monkeypatch.setattr(agent_worker, "reconcile_orphans", AsyncMock(return_value={}))
    monkeypatch.setattr(agent_worker, "enforce_organization_quota", AsyncMock())
    task_id = await _prepare_owned(factory)
    await store.enqueue_run(task_id)
    started = asyncio.Event()
    never = asyncio.Event()

    async def stuck_agent(*, task_id, cfg, resume_payload, fence, llm_client=None, llm_model=None):
        started.set()
        yield AgentEvent(type="thinking", content="stuck", task_id=task_id)
        await never.wait()
        yield AgentEvent(type="done", task_state="completed", task_id=task_id)

    stop_event = asyncio.Event()
    worker_task = asyncio.create_task(
        agent_worker.run_worker(
            worker_id="w-grace-timeout",
            stop_event=stop_event,
            run_agent=stuck_agent,
            resolve_llm=_no_llm,
            poll_block_ms=10,
            reconcile_seconds=9999,
        )
    )
    # 批次六十九 PR #846：与上一条 graceful-shutdown 用例同一失效模式——CI 3.12
    # 全量套件（带 coverage）下 worker 调度/首次 DB 连接毛刺可越过 10s；本机
    # isolated 实测 started p95 < 1s，整套 worker 文件稳定通过。30s 仍是**有界**
    # 等待（真卡死会在 30s 内失败），不改变 grace/lease 断言语义。
    await asyncio.wait_for(started.wait(), timeout=30)
    stop_event.set()
    await asyncio.wait_for(worker_task, timeout=30)

    assert not await store.lease_exists(task_id), "cancelled run must release its lease"
    assert await _status(factory, task_id) == TaskStatus.RUNNING, (
        "an interrupted run stays recoverable (reconciled by the next worker)"
    )


# ── 批次六十一：worker 组织预算闸门 ────────────────────────────────────────


async def test_org_quota_exceeded_marks_failed_without_agent(env):
    """队列 worker：配额超限不得解析 LLM / 调用 run_agent，任务诚实 FAILED。"""
    from datetime import UTC, datetime

    from app.models.organization_settings import OrganizationSettings
    from app.models.token_usage import TokenUsageRecord

    fake, factory = env
    task_id = await _prepare_owned(factory)
    async with factory() as db:
        db.add_all(
            [
                OrganizationSettings(organization_id=7, monthly_token_quota=1),
                TokenUsageRecord(
                    user_id=1,
                    organization_id=7,
                    model="m",
                    source="rag_chat",
                    input_tokens=5,
                    output_tokens=0,
                    created_at=datetime.now(UTC),
                ),
            ]
        )
        await db.commit()

    calls: list = []
    result = await agent_worker.execute_run(
        task_id,
        worker_id="w1",
        run_agent=_success_agent(calls),
        resolve_llm=_no_llm,
        semaphore=asyncio.Semaphore(1),
    )
    assert result.outcome == "failed"
    assert result.task_state == "failed"
    assert calls == [], "配额拒绝必须先于 Agent/LLM 执行"
    row = await _row(factory, task_id)
    assert row.status == TaskStatus.FAILED
    assert row.last_error_type == "org_quota_exceeded"
    assert "配额" in (row.last_error or "")


# ── Phase 0：队列模式客户端断连不丢会话历史 + 管理员审批归属原任务所有者 ─────────


async def test_worker_persists_session_interaction_when_client_disconnected(env):
    """Phase 0 回归：queue 模式即使无 HTTP 跟随者（客户端断连），worker 完成也必须落库会话消息。

    变异点：删除 agent_worker.execute_run 中的 ``_persist_queue_session_interaction`` → 本用例红。
    """
    from app.models.chat import ChatMessage, ChatSession, MessageType

    _fake, factory = env
    session_id = "sess-worker-disconnect-1"
    cfg_with_session = {**CFG, "session_id": session_id, "query": "断连后也要保存"}
    task_id = await _make_owned_task(factory)
    await store.store_run_config(task_id, cfg_with_session)

    calls: list = []
    result = await agent_worker.execute_run(
        task_id,
        worker_id="w-persist",
        run_agent=_success_agent(calls, final_answer="后台已完成的权威回答"),
        resolve_llm=_no_llm,
        semaphore=asyncio.Semaphore(1),
    )

    assert result.outcome == "sealed"
    assert result.task_state == "completed"
    async with factory() as db:
        sess = await db.get(ChatSession, session_id)
        msgs = (
            (
                await db.execute(
                    select(ChatMessage)
                    .where(ChatMessage.session_id == session_id)
                    .order_by(ChatMessage.seq.asc())
                )
            )
            .scalars()
            .all()
        )
    assert sess is not None, "worker 完成时必须确保会话记录已创建"
    assert sess.user_id == 1
    assert sess.organization_id == 7
    assert [(m.message_type, m.content) for m in msgs] == [
        (MessageType.USER, "断连后也要保存"),
        (MessageType.ASSISTANT, "后台已完成的权威回答"),
    ]
    assert msgs[1].agent_task_id == task_id


async def test_queue_continuation_saves_under_task_owner_not_approving_admin(monkeypatch):
    """Phase 0 回归：组织管理员代审批 queue 续跑时，落库 user_id 必须是任务所有者而非审批管理员。

    变异点：``_queue_continuation_response`` 写死 ``current_user.id`` 而非 ``owner_user_id`` → 本用例红。
    """
    from datetime import UTC
    from types import SimpleNamespace

    import app.api.v1.endpoints.agent as agent_api
    from app.agent.runtime.follower import RunFrame

    saved_calls: list[dict] = []

    async def fake_save(session_id, user_id, query, org_id, assistant_response="", **kwargs):
        saved_calls.append(
            {
                "session_id": session_id,
                "user_id": user_id,
                "query": query,
                "organization_id": org_id,
                "assistant_response": assistant_response,
                **kwargs,
            }
        )
        return "msg-owner-1"

    async def fake_follow(task_id, **_kwargs):
        yield RunFrame(
            id="1-0",
            event="chunk",
            data={"type": "chunk", "content": "审批通过后的回答", "task_id": task_id},
        )
        yield RunFrame(
            id="2-0",
            event="done",
            data={
                "type": "done",
                "task_state": "completed",
                "final_answer": "审批通过后的回答",
                "task_id": task_id,
            },
            terminal=True,
        )

    monkeypatch.setattr(agent_api, "_save_session_interaction", fake_save)
    monkeypatch.setattr(agent_api.runtime_follower, "follow_run_events", fake_follow)
    monkeypatch.setattr(
        agent_api.runtime_claim, "read_task_state", AsyncMock(return_value="completed")
    )

    approving_admin = SimpleNamespace(
        id=99,
        is_superuser=True,
        organization_id=7,
        token_organization_id=None,
    )
    req = SimpleNamespace(headers={}, state=SimpleNamespace(request_id="req-admin-approve"))

    resp = agent_api._queue_continuation_response(
        task_id="task-owned-by-42",
        query="原用户问题",
        session_id="sess-owner-42",
        run_started_at=datetime.now(UTC),
        request=req,
        current_user=approving_admin,
        effective_org_id=7,
        last_event_id="0-0",
        owner_user_id=42,
    )

    chunks = [chunk async for chunk in resp.body_iterator]
    assert chunks, "应输出 SSE 帧"
    assert len(saved_calls) == 1
    assert saved_calls[0]["user_id"] == 42, "必须以任务所有者（42）落库，不能写成审批管理员（99）"
    assert saved_calls[0]["bypass_org"] is False, "代审批且未传超管所有者对象时不得开启 bypass_org"


# ── Phase 2C: worker 主动取消监听（区别于真实 lease_lost）────────────────────


def _fast_cancel_poll(monkeypatch, seconds: float = 0.05) -> None:
    orig_s = agent_worker._s
    monkeypatch.setattr(
        agent_worker,
        "_s",
        lambda name, default: (
            seconds if name == "AGENT_WORKER_CANCEL_POLL_SECONDS" else orig_s(name, default)
        ),
    )


async def test_worker_actively_cancels_inflight_run_and_seals_cancelled(env, monkeypatch):
    """变异点：
    - worker 不轮询取消旗 → 阻塞的 run_agent 永远不返回（超时红）；
    - 取消触发的 CancelledError 误报 lease_lost → outcome!='sealed' 或 DB 非 CANCELLED（红）。
    """
    import time

    from app.agent.active_runs import active_run_registry

    fake, factory = env
    task_id = await _prepare_owned(factory)
    started = asyncio.Event()
    never_set = asyncio.Event()

    async def blocking_agent(
        *, task_id, cfg, resume_payload, fence, llm_client=None, llm_model=None
    ):
        handle = active_run_registry.register(task_id)
        try:
            started.set()
            yield AgentEvent(type="thinking", content="开始执行", task_id=task_id)
            await never_set.wait()
        finally:
            active_run_registry.unregister(task_id, handle)

    _fast_cancel_poll(monkeypatch)
    notify_spy = AsyncMock()
    monkeypatch.setattr(agent_worker, "notify_task_terminal", notify_spy)

    worker_task = asyncio.create_task(
        agent_worker.execute_run(
            task_id,
            worker_id="w1",
            run_agent=blocking_agent,
            resolve_llm=_no_llm,
        )
    )
    assert await asyncio.wait_for(started.wait(), timeout=5)
    t0 = time.perf_counter()
    await checkpoint.request_cancel(task_id)
    result = await asyncio.wait_for(worker_task, timeout=2.0)
    elapsed = time.perf_counter() - t0

    # Design target is <200ms after poll; keep generous ceiling to avoid loaded-CI flakes.
    assert elapsed < 1.2, f"worker 主动取消应在 <1.2s 内收敛（实际 {elapsed:.3f}s）"
    assert result.outcome == "sealed"
    assert result.task_state == "cancelled"
    row = await _row(factory, task_id)
    assert row.status == TaskStatus.CANCELLED
    assert any(
        call.args == (task_id, TaskStatus.CANCELLED) for call in notify_spy.await_args_list
    ), "worker 取消终态成功后应发送通知"
    entries = await _stream(fake, task_id)
    assert entries[-1][2]["task_state"] == "cancelled"
    assert entries[-1][1]["terminal"] == "1"


async def test_worker_genuine_lease_loss_still_returns_lease_lost(env, monkeypatch):
    """对照变异点：把任意 cancelled 信号都当用户取消 → 真实租约丢失误写 CANCELLED（红）。"""
    _, factory = env
    task_id = await _prepare_owned(factory)
    started = asyncio.Event()
    never_set = asyncio.Event()

    async def blocking_agent(
        *, task_id, cfg, resume_payload, fence, llm_client=None, llm_model=None
    ):
        started.set()
        yield AgentEvent(type="thinking", content="开始执行", task_id=task_id)
        await never_set.wait()

    monkeypatch.setattr(settings, "AGENT_RUNTIME_HEARTBEAT_SECONDS", 0.05)
    monkeypatch.setattr(store, "renew_lease", AsyncMock(return_value=False))

    worker_task = asyncio.create_task(
        agent_worker.execute_run(
            task_id,
            worker_id="w1",
            run_agent=blocking_agent,
            resolve_llm=_no_llm,
        )
    )
    assert await asyncio.wait_for(started.wait(), timeout=5)
    result = await asyncio.wait_for(worker_task, timeout=2.0)

    assert result.outcome == "lease_lost"
    assert await _status(factory, task_id) != TaskStatus.CANCELLED


async def test_worker_cancel_when_agent_swallows_cancelled_error_still_seals_cancelled(
    env, monkeypatch
):
    """变异点：kind=='done' 分支忽略 cancel_triggered → 吞掉 CancelledError 的 agent 误封 COMPLETED。"""
    from app.agent.active_runs import active_run_registry

    fake, factory = env
    task_id = await _prepare_owned(factory)
    started = asyncio.Event()
    never_set = asyncio.Event()
    _fast_cancel_poll(monkeypatch)
    notify_spy = AsyncMock()
    monkeypatch.setattr(agent_worker, "notify_task_terminal", notify_spy)

    async def swallowing_agent(
        *, task_id, cfg, resume_payload, fence, llm_client=None, llm_model=None
    ):
        handle = active_run_registry.register(task_id)
        try:
            started.set()
            yield AgentEvent(type="thinking", content="运行中", task_id=task_id)
            try:
                await never_set.wait()
            except asyncio.CancelledError:
                return
        finally:
            active_run_registry.unregister(task_id, handle)

    worker_task = asyncio.create_task(
        agent_worker.execute_run(
            task_id, worker_id="w1", run_agent=swallowing_agent, resolve_llm=_no_llm
        )
    )
    assert await asyncio.wait_for(started.wait(), timeout=5)
    await checkpoint.request_cancel(task_id)
    result = await asyncio.wait_for(worker_task, timeout=2.0)

    assert result.outcome == "sealed"
    assert result.task_state == "cancelled"
    assert await _status(factory, task_id) == TaskStatus.CANCELLED
    assert any(call.args == (task_id, TaskStatus.CANCELLED) for call in notify_spy.await_args_list)
    entries = await _stream(fake, task_id)
    assert entries[-1][2]["task_state"] == "cancelled"


async def test_worker_cancel_with_lost_lease_returns_lease_lost_without_overwriting(
    env, monkeypatch
):
    """变异点：取消收尾未校验 store.lease_owned → 过期 worker 误把他人任务标为 CANCELLED。"""
    from app.agent.active_runs import active_run_registry

    fake, factory = env
    task_id = await _prepare_owned(factory)
    started = asyncio.Event()
    never_set = asyncio.Event()
    _fast_cancel_poll(monkeypatch)
    mark_spy = AsyncMock(wraps=checkpoint.mark_terminal)
    monkeypatch.setattr(checkpoint, "mark_terminal", mark_spy)

    async def blocking_agent(
        *, task_id, cfg, resume_payload, fence, llm_client=None, llm_model=None
    ):
        handle = active_run_registry.register(task_id)
        try:
            started.set()
            yield AgentEvent(type="thinking", content="运行中", task_id=task_id)
            await never_set.wait()
        finally:
            active_run_registry.unregister(task_id, handle)

    worker_task = asyncio.create_task(
        agent_worker.execute_run(
            task_id, worker_id="w1", run_agent=blocking_agent, resolve_llm=_no_llm
        )
    )
    assert await asyncio.wait_for(started.wait(), timeout=5)
    monkeypatch.setattr(store, "lease_owned", AsyncMock(return_value=False))
    await checkpoint.request_cancel(task_id)
    result = await asyncio.wait_for(worker_task, timeout=2.0)

    assert result.outcome == "lease_lost"
    assert await _status(factory, task_id) != TaskStatus.CANCELLED
    assert not any(
        call.args[1] == TaskStatus.CANCELLED
        for call in mark_spy.await_args_list
        if len(call.args) > 1
    )
    entries = await _stream(fake, task_id)
    assert not (entries and entries[-1][2].get("task_state") == "cancelled")


@pytest.mark.parametrize(
    ("delivery_state", "expected_outcome", "expected_state", "expected_db"),
    [
        (True, "sealed", "completed", TaskStatus.COMPLETED),
        (None, "sealed", "paused", TaskStatus.RUNNING),
    ],
)
async def test_worker_cancel_respects_final_delivery_state_and_settles_once(
    env, monkeypatch, delivery_state, expected_outcome, expected_state, expected_db
):
    """变异点：
    - 取消收尾忽略 read_final_delivery_state → 覆盖已提交 COMPLETED 或未知提交状态为 CANCELLED；
    - 在 finally 前就调用 _settle_running_cancelled → delivery=None 时被调用两次。
    """
    from app.agent.active_runs import active_run_registry

    _, factory = env
    task_id = await _prepare_owned(factory)
    started = asyncio.Event()
    never_set = asyncio.Event()
    _fast_cancel_poll(monkeypatch)
    delivery_spy = AsyncMock(return_value=delivery_state)
    monkeypatch.setattr(checkpoint, "read_final_delivery_state", delivery_spy)
    notify_spy = AsyncMock()
    monkeypatch.setattr(agent_worker, "notify_task_terminal", notify_spy)

    async def blocking_agent(
        *, task_id, cfg, resume_payload, fence, llm_client=None, llm_model=None
    ):
        handle = active_run_registry.register(task_id)
        try:
            started.set()
            yield AgentEvent(type="thinking", content="收尾中", task_id=task_id)
            await never_set.wait()
        finally:
            active_run_registry.unregister(task_id, handle)

    worker_task = asyncio.create_task(
        agent_worker.execute_run(
            task_id, worker_id="w1", run_agent=blocking_agent, resolve_llm=_no_llm
        )
    )
    assert await asyncio.wait_for(started.wait(), timeout=5)
    await checkpoint.request_cancel(task_id)
    result = await asyncio.wait_for(worker_task, timeout=2.0)

    assert result.outcome == expected_outcome
    assert result.task_state == expected_state
    row = await _row(factory, task_id)
    assert row.status == expected_db
    assert delivery_spy.await_count == 1, "取消收尾必须在 producer 关闭后仅判定一次"
    if delivery_state is True:
        assert any(
            call.args == (task_id, TaskStatus.COMPLETED) for call in notify_spy.await_args_list
        )
    else:
        assert row.last_error_type is None
        assert notify_spy.await_count == 0


async def test_worker_cancel_does_not_overwrite_already_terminal_row(env, monkeypatch):
    """变异点：未校验 cur_state == 'running' → 覆盖已落库的 COMPLETED 为 CANCELLED。"""
    from app.agent.active_runs import active_run_registry

    _, factory = env
    task_id = await _prepare_owned(factory)
    started = asyncio.Event()
    never_set = asyncio.Event()
    _fast_cancel_poll(monkeypatch)

    async def finishing_agent(
        *, task_id, cfg, resume_payload, fence, llm_client=None, llm_model=None
    ):
        handle = active_run_registry.register(task_id)
        try:
            started.set()
            yield AgentEvent(type="thinking", content="准备完成", task_id=task_id)
            await never_set.wait()
        finally:
            active_run_registry.unregister(task_id, handle)

    worker_task = asyncio.create_task(
        agent_worker.execute_run(
            task_id, worker_id="w1", run_agent=finishing_agent, resolve_llm=_no_llm
        )
    )
    assert await asyncio.wait_for(started.wait(), timeout=5)
    assert await checkpoint.mark_terminal(task_id, TaskStatus.COMPLETED) is True
    await checkpoint.request_cancel(task_id)
    result = await asyncio.wait_for(worker_task, timeout=2.0)

    assert result.outcome == "sealed"
    assert result.task_state == "completed"
    assert await _status(factory, task_id) == TaskStatus.COMPLETED


async def test_worker_cancel_watcher_fallback_without_registry_closes_agen(env, monkeypatch):
    """变异点：_cancel_watcher 在 active_run_registry 未命中时未回退取消 producer，或 _produce 未 aclose()。"""
    _, factory = env
    task_id = await _prepare_owned(factory)
    started = asyncio.Event()
    never_set = asyncio.Event()
    closed = asyncio.Event()
    _fast_cancel_poll(monkeypatch)

    async def unregistered_agent(
        *, task_id, cfg, resume_payload, fence, llm_client=None, llm_model=None
    ):
        try:
            started.set()
            yield AgentEvent(type="thinking", content="未注册运行", task_id=task_id)
            await never_set.wait()
        finally:
            closed.set()

    worker_task = asyncio.create_task(
        agent_worker.execute_run(
            task_id, worker_id="w1", run_agent=unregistered_agent, resolve_llm=_no_llm
        )
    )
    assert await asyncio.wait_for(started.wait(), timeout=5)
    await checkpoint.request_cancel(task_id)
    result = await asyncio.wait_for(worker_task, timeout=2.0)

    assert closed.is_set() is True, "producer 取消后必须调用 agen.aclose()"
    assert result.outcome == "sealed"
    assert result.task_state == "cancelled"
    assert await _status(factory, task_id) == TaskStatus.CANCELLED


async def test_worker_cancel_watcher_tolerates_transient_redis_error(env, monkeypatch):
    """变异点：_cancel_watcher 未吞掉瞬时 Redis 异常 → 监听任务死亡、取消永久失灵。"""
    from app.agent.active_runs import active_run_registry

    _, factory = env
    task_id = await _prepare_owned(factory)
    started = asyncio.Event()
    never_set = asyncio.Event()
    _fast_cancel_poll(monkeypatch)
    calls = {"n": 0}

    async def flaky_is_cancel(_tid: str) -> bool:
        if not started.is_set():
            return False
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("transient redis blip")
        return True

    monkeypatch.setattr(checkpoint, "is_cancel_requested", flaky_is_cancel)

    async def blocking_agent(
        *, task_id, cfg, resume_payload, fence, llm_client=None, llm_model=None
    ):
        handle = active_run_registry.register(task_id)
        try:
            started.set()
            yield AgentEvent(type="thinking", content="监听韧性", task_id=task_id)
            await never_set.wait()
        finally:
            active_run_registry.unregister(task_id, handle)

    worker_task = asyncio.create_task(
        agent_worker.execute_run(
            task_id, worker_id="w1", run_agent=blocking_agent, resolve_llm=_no_llm
        )
    )
    assert await asyncio.wait_for(started.wait(), timeout=5)
    result = await asyncio.wait_for(worker_task, timeout=2.0)

    assert calls["n"] >= 2
    assert result.outcome == "sealed"
    assert result.task_state == "cancelled"
    assert await _status(factory, task_id) == TaskStatus.CANCELLED

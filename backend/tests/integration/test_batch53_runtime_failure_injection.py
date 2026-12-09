"""Batch 53 — failure-injection E2E (real Redis + sqlite, fake run agent).

Gated by ``RUN_INTEGRATION=1`` (CI integration job provides Redis).  Locally run
with ``REDIS_PORT=6390`` (or whichever port the dev Redis listens on).

Probes:

1. worker dies mid-run → lease expires → next worker reclaims via the retry edge
   and resumes; SSE ``Last-Event-ID`` replay still reaches the final terminal.
2. duplicate delivery executes once (lease + CAS).
3. approval pause → worker restart (new process state) → approve → re-arm →
   ``approval_resume`` delivery → COMPLETED; duplicate approval is a 409.
4. cancel while paused converges CANCELLED and is never re-armed/resumed.
5. worker restart does not lose the already-published terminal frame.
"""

from __future__ import annotations

import asyncio
import os
import uuid

import pytest
import redis.asyncio as aioredis
from sqlalchemy import select

import app.models  # noqa: F401 — register tables
from app.agent import approval, checkpoint
from app.agent.config import AgentConfig
from app.agent.events import AgentEvent
from app.agent.exec_context import ExecutionContext
from app.agent.planner import Plan, PlanStep
from app.agent.runtime import claim as runtime_claim
from app.agent.runtime import follower as runtime_follower
from app.agent.runtime import keys, queue_resume, store
from app.core.config import settings
from app.models.agent_task import AgentTask, TaskStatus
from app.worker import agent_worker
from tests.unit.agent_runtime_fakes import make_runtime_db

pytestmark = pytest.mark.skipif(
    os.getenv("RUN_INTEGRATION") != "1",
    reason="failure-injection E2E requires Redis; set RUN_INTEGRATION=1",
)

CFG = {
    "query": "失败注入任务",
    "history": [],
    "session_id": None,
    "config": {"enable_thinking": False},
    "referenced_document_ids": [],
    "request_id": "req-b53",
    "user_id": 1,
    "organization_id": 7,
}


@pytest.fixture
async def env(tmp_path, monkeypatch):
    client = aioredis.Redis(
        host=settings.REDIS_HOST,
        port=settings.REDIS_PORT,
        db=settings.REDIS_DB,
        password=settings.REDIS_PASSWORD,
        decode_responses=True,
        socket_connect_timeout=2,
    )
    try:
        await client.ping()
    except Exception:  # noqa: BLE001 - opt-in integration dependency
        await client.aclose()
        pytest.skip("Redis unavailable for the failure-injection probes")
    # Inject a per-test client: pytest-asyncio gives each test a fresh loop, and
    # the process-wide client must not be closed (CI runs every suite in one
    # process; other tests may rely on the global holder).
    monkeypatch.setattr(store, "redis_client", client)
    monkeypatch.setattr(checkpoint, "redis_client", client)
    # Keep the probes deterministic and fast.  The lease-expiry probe acquires
    # its own short foreign lease (ttl_ms=250); a globally short lease would let
    # slow sqlite setup expire the real worker lease before the heartbeat starts.
    monkeypatch.setattr("app.core.config.settings.AGENT_RUNTIME_LEASE_MS", 30_000)
    monkeypatch.setattr("app.core.config.settings.AGENT_RUNTIME_HEARTBEAT_SECONDS", 1)
    monkeypatch.setattr("app.core.config.settings.AGENT_RUNTIME_MAX_ATTEMPTS", 2)
    factory, engine = await make_runtime_db(monkeypatch, tmp_path / "b53-e2e.db")
    ids: list[str] = []
    yield factory, ids
    # Best-effort per-run key cleanup (test isolation; TTL would also reclaim).
    for task_id in ids:
        for key in (
            keys.lease_key(task_id),
            keys.owner_key(task_id),
            keys.config_key(task_id),
            keys.events_key(task_id),
        ):
            try:
                await client.delete(key)
            except Exception:  # noqa: BLE001
                pass
    await engine.dispose()
    await client.aclose()


def _track(ids: list[str], task_id: str) -> str:
    ids.append(task_id)
    return task_id


async def _make_owned(factory, ids: list[str], *, status=TaskStatus.PENDING) -> str:
    task_id = _track(ids, uuid.uuid4().hex[:12])
    async with factory() as db:
        db.add(
            AgentTask(
                id=task_id,
                user_id=1,
                organization_id=7,
                query="失败注入任务",
                status=status,
            )
        )
        await db.commit()
    await store.store_run_config(task_id, CFG)
    await store.mark_queue_owned(task_id)
    return task_id


async def _status(factory, task_id: str) -> TaskStatus:
    async with factory() as db:
        return (
            await db.execute(select(AgentTask.status).where(AgentTask.id == task_id))
        ).scalar_one()


async def _row(factory, task_id: str) -> AgentTask:
    async with factory() as db:
        return await db.get(AgentTask, task_id)


def _completing_agent(calls: list):
    async def run_agent(*, task_id, cfg, resume_payload, fence, llm_client=None, llm_model=None):
        calls.append({"resume": resume_payload, "cfg": cfg})
        yield AgentEvent(type="chunk", content="续跑输出", task_id=task_id)
        await checkpoint.mark_terminal(task_id, TaskStatus.COMPLETED)
        yield AgentEvent(
            type="done", task_state="completed", final_answer="续跑输出", task_id=task_id
        )

    return run_agent


async def _no_llm(_cfg):
    return None, None


async def _seed_waiting_approval(factory, ids: list[str]) -> str:
    task_id = _track(ids, await checkpoint.create_task(user_id=1, organization_id=7, query="审批"))
    ctx = ExecutionContext(query="审批", task_id=task_id)
    plan = Plan(id="p1", goal="g", steps=[PlanStep(id="s1", description="一")])
    pending = approval.ApprovalRequest(
        tool_name="execute_python",
        tool_args={"code": "print(1)"},
        tool_call_id="tc-1",
        risk_level="high",
        reason="需要审批",
        step_id="s1",
        plan_id="p1",
    ).to_dict()
    assert await checkpoint.save_checkpoint(
        task_id=task_id,
        ctx=ctx,
        plan=plan,
        trigger="before_approval",
        config=AgentConfig(),
        run_state={"pending_approval": pending},
        session_id="sess-b53",
    )
    assert await checkpoint.mark_waiting_approval(task_id)
    await store.store_run_config(task_id, CFG)
    await store.mark_queue_owned(task_id)
    # Mirror the worker's pause seal: transport-terminal + pause marker.
    await store.publish_event(
        task_id,
        "done",
        {
            "type": "done",
            "content": "",
            "task_id": task_id,
            "task_state": "waiting_approval",
        },
        terminal=True,
        pause=True,
    )
    return task_id


# ── 1. Kill mid-run → lease expiry → resume + SSE replay ───────────────────


async def test_lease_expiry_resumes_and_last_event_id_replay(env):
    factory, ids = env
    task_id = await _make_owned(factory, ids, status=TaskStatus.RUNNING)
    # The crashed run had a checkpoint, so the reclaim executes the resume path.
    ctx = ExecutionContext(query="失败注入任务", task_id=task_id)
    plan = Plan(id="p1", goal="g", steps=[PlanStep(id="s1", description="一")])
    assert await checkpoint.save_checkpoint(
        task_id=task_id,
        ctx=ctx,
        plan=plan,
        trigger="after_planning",
        config=AgentConfig(),
        run_state={},
        session_id="sess-b53",
    )
    # A crashed worker published one event, then died without a terminal frame.
    await store.publish_event(task_id, "chunk", {"type": "chunk", "content": "before crash"})
    replayed = [
        frame
        async for frame in runtime_follower.follow_run_events(
            task_id, last_event_id="0-0", block_ms=1, max_frames=1
        )
    ]
    assert [frame.event for frame in replayed] == ["chunk"]

    # Foreign lease that is about to expire = dead worker's lease.
    assert await store.acquire_lease(task_id, "dead-worker", ttl_ms=250)
    await asyncio.sleep(0.4)
    assert not await store.lease_owned(task_id, "dead-worker")

    calls: list = []
    result = await agent_worker.execute_run(
        task_id,
        claim_kind="resume",
        worker_id="new-worker",
        run_agent=_completing_agent(calls),
        resolve_llm=_no_llm,
    )
    assert result.outcome == "sealed"
    assert calls and calls[0]["resume"] is not None, "recovery must resume, not fresh-run"
    row = await _row(factory, task_id)
    assert row.status == TaskStatus.COMPLETED
    assert row.last_error_type == runtime_claim.LEASE_EXPIRED_ERROR_TYPE
    assert row.retry_count == 1

    # Replay from the pre-crash cursor now reaches the final terminal frame.
    frames = [
        frame
        async for frame in runtime_follower.follow_run_events(
            task_id, last_event_id="0-0", block_ms=1
        )
    ]
    assert frames[-1].terminal is True and frames[-1].pause is False
    assert frames[-1].data["task_state"] == "completed"


# ── 2. Duplicate delivery executes once ────────────────────────────────────


async def test_duplicate_delivery_executes_once(env):
    factory, ids = env
    task_id = await _make_owned(factory, ids, status=TaskStatus.PENDING)
    calls: list = []
    agent = _completing_agent(calls)
    first = await agent_worker.execute_run(
        task_id, worker_id="w1", run_agent=agent, resolve_llm=_no_llm
    )
    second = await agent_worker.execute_run(
        task_id, worker_id="w2", run_agent=agent, resolve_llm=_no_llm
    )
    assert first.outcome == "sealed"
    assert second.outcome != "sealed"
    assert len(calls) == 1, "duplicate delivery must not execute the run twice"
    assert await _status(factory, task_id) == TaskStatus.COMPLETED


# ── 3. Approval pause → restart → approve → re-enqueue → COMPLETED ─────────


async def test_approval_pause_restart_approve_reenqueue_completes(env):
    factory, ids = env
    task_id = await _seed_waiting_approval(factory, ids)

    # Worker restart: the pause is durable in MySQL; no process state survives.
    assert await _status(factory, task_id) == TaskStatus.WAITING_APPROVAL
    assert await store.is_queue_owned(task_id), "pause keeps queue ownership"
    assert await store.config_exists(task_id), "pause keeps the run config"

    # F2: a duplicate delivery for the paused run must be a no-op — no
    # non-pause terminal, no ownership/config revocation.
    before_frames = await store.read_events_after(task_id, "0", count=1000)
    dup_calls: list = []
    duplicate = await agent_worker.execute_run(
        task_id,
        claim_kind="fresh",
        worker_id="duplicate-delivery",
        run_agent=_completing_agent(dup_calls),
        resolve_llm=_no_llm,
    )
    assert duplicate.outcome != "sealed"
    assert dup_calls == [], "a paused run must not execute on a duplicate delivery"
    assert await store.is_queue_owned(task_id), "duplicate must not revoke ownership"
    assert await store.config_exists(task_id), "duplicate must not revoke the config"
    after_frames = await store.read_events_after(task_id, "0", count=1000)
    assert len(after_frames) == len(before_frames), (
        "duplicate delivery must not append a non-pause terminal"
    )

    task, envelope, record = await checkpoint.apply_approval_decision(
        task_id=task_id,
        user_id=1,
        organization_id=7,
        decision="approve",
        queue_resume=True,
    )
    assert record["decision"] == "approve"
    assert task.status == TaskStatus.RUNNING
    assert (await _row(factory, task_id)).retry_count == 0

    # Duplicate approval after the decision: 409 (state moved on, lock released).
    with pytest.raises((checkpoint.TaskNotWaitingApprovalError, checkpoint.TaskBusyError)):
        await checkpoint.apply_approval_decision(
            task_id=task_id,
            user_id=1,
            organization_id=7,
            decision="approve",
            queue_resume=True,
        )

    entry_id = await queue_resume.arm_continuation(
        task, envelope, claim_kind="approval_resume", request_id="req-approve"
    )
    assert entry_id and await store.is_queue_owned(task_id)

    calls: list = []
    result = await agent_worker.execute_run(
        task_id,
        claim_kind="approval_resume",
        worker_id="worker-after-restart",
        run_agent=_completing_agent(calls),
        resolve_llm=_no_llm,
    )
    assert result.outcome == "sealed"
    assert calls and calls[0]["resume"] is not None
    row = await _row(factory, task_id)
    assert row.status == TaskStatus.COMPLETED
    assert row.retry_count == 0, "approval resume must not consume the crash budget"

    # Replay from the beginning crosses the pause boundary (the duplicate did
    # not leave a non-pause terminal) and reaches the completed final frame.
    frames = [
        frame
        async for frame in runtime_follower.follow_run_events(
            task_id, last_event_id=None, block_ms=1
        )
    ]
    assert any(
        frame.event == "done" and frame.pause and frame.data.get("task_state") == "waiting_approval"
        for frame in frames
    ), "pause frame must remain replayable"
    assert frames[-1].event == "done" and frames[-1].data.get("task_state") == "completed"


# ── 4. Cancel while paused converges CANCELLED, no resume ──────────────────


async def test_cancel_while_paused_is_terminal_and_never_resumed(env):
    factory, ids = env
    task_id = await _seed_waiting_approval(factory, ids)

    assert await checkpoint.cancel_waiting_task(task_id, error="用户取消") is True
    assert await _status(factory, task_id) == TaskStatus.CANCELLED
    assert not await store.is_queue_owned(task_id)

    with pytest.raises(checkpoint.TaskNotResumableError):
        await checkpoint.prepare_queue_resume(task_id=task_id, user_id=1, organization_id=7)

    calls: list = []
    result = await agent_worker.execute_run(
        task_id,
        claim_kind="approval_resume",
        worker_id="late-worker",
        run_agent=_completing_agent(calls),
        resolve_llm=_no_llm,
    )
    assert result.outcome != "sealed"
    assert calls == [], "a cancelled run must never resume"
    assert await _status(factory, task_id) == TaskStatus.CANCELLED


# ── 5. Worker restart does not lose a published terminal ───────────────────


async def test_worker_restart_keeps_terminal_frame(env):
    factory, ids = env
    task_id = await _make_owned(factory, ids, status=TaskStatus.PENDING)
    calls: list = []
    result = await agent_worker.execute_run(
        task_id,
        worker_id="w-before-restart",
        run_agent=_completing_agent(calls),
        resolve_llm=_no_llm,
    )
    assert result.outcome == "sealed"

    # "Restart": a fresh worker sees a terminal row and must not write again.
    calls_after: list = []
    await agent_worker.execute_run(
        task_id,
        worker_id="w-after-restart",
        run_agent=_completing_agent(calls_after),
        resolve_llm=_no_llm,
    )
    assert calls_after == []
    frames = [
        frame
        async for frame in runtime_follower.follow_run_events(
            task_id, last_event_id=None, block_ms=1
        )
    ]
    assert frames and frames[-1].terminal is True
    assert frames[-1].data["task_state"] == "completed"
    assert frames[-1].data["final_answer"] == "续跑输出"

"""Batch 48 — mutation checks (each production guard must be load-bearing).

Each test first establishes the healthy invariant, then applies one in-process
mutation to a production seam and asserts the mutation **violates** the
invariant.  A green suite means every mutation was detected ("RED against the
mutated behavior").  Nine mutations cover the batch acceptance list:

1. skip lease         6. inline mode changed
2. double run         7. org concurrency ignored
3. stale write        8. failure not terminal
4. dropped event      9. secret leak
5. no replay
"""

import json
import uuid

import pytest
from sqlalchemy import select

from app.agent import checkpoint
from app.agent.events import AgentEvent
from app.agent.runtime import claim as runtime_claim
from app.agent.runtime import keys, store
from app.agent.runtime.follower import follow_run_events
from app.core.config import settings
from app.models.agent_task import AgentTask, TaskStatus
from app.worker import agent_worker
from tests.unit.agent_runtime_fakes import install_runtime_fakes, make_runtime_db

CFG = {
    "query": "变异任务",
    "history": [],
    "session_id": None,
    "config": {"enable_thinking": False},
    "referenced_document_ids": [],
    "request_id": None,
    "user_id": 1,
    "organization_id": 7,
}


@pytest.fixture
async def env(tmp_path, monkeypatch):
    fake = await install_runtime_fakes(monkeypatch)
    factory, engine = await make_runtime_db(monkeypatch, tmp_path / "mutation.db")
    yield fake, factory
    await engine.dispose()


async def _make_task(factory, *, status=TaskStatus.PENDING, retry_count=0) -> str:
    task_id = uuid.uuid4().hex[:12]
    async with factory() as db:
        db.add(
            AgentTask(
                id=task_id,
                user_id=1,
                organization_id=7,
                query="变异任务",
                status=status,
                retry_count=retry_count,
            )
        )
        await db.commit()
    return task_id


async def _prepare_owned(factory, *, status=TaskStatus.PENDING, retry_count=0) -> str:
    """Queue-created run: ownership marker + config (review B-1)."""
    task_id = await _make_task(factory, status=status, retry_count=retry_count)
    await store.mark_queue_owned(task_id)
    await store.store_run_config(task_id, CFG)
    return task_id


async def _status(factory, task_id: str) -> TaskStatus:
    async with factory() as db:
        return (
            await db.execute(select(AgentTask.status).where(AgentTask.id == task_id))
        ).scalar_one()


async def _no_llm(_cfg):
    return None, None


def _success_agent(calls):
    async def run_agent(*, task_id, cfg, resume_payload, fence, llm_client=None, llm_model=None):
        calls.append(task_id)
        yield AgentEvent(type="chunk", content="答案", task_id=task_id)
        await checkpoint.mark_terminal(task_id, TaskStatus.COMPLETED)

    return run_agent


async def test_mutation_skip_lease_is_detected(env, monkeypatch):
    """Guard: a busy lease prevents a second worker from resuming a live run."""
    _, factory = env
    task_id = await _prepare_owned(factory, status=TaskStatus.RUNNING)
    assert await store.acquire_lease(task_id, "worker-a")

    # Healthy: lease guard skips execution.
    calls = []
    healthy = await agent_worker.execute_run(
        task_id, worker_id="worker-b", run_agent=_success_agent(calls), resolve_llm=_no_llm
    )
    assert healthy.outcome == "skipped_lease" and calls == []

    async def always_acquire(task_id, token, *, ttl_ms=None):
        return True

    monkeypatch.setattr(store, "acquire_lease", always_acquire)
    calls = []
    await agent_worker.execute_run(
        task_id, worker_id="worker-c", run_agent=_success_agent(calls), resolve_llm=_no_llm
    )
    assert calls, "mutation not detected: lease-skip led to a second execution"


async def test_mutation_double_run_is_detected(env, monkeypatch):
    """Guard: duplicate deliveries lose the DB claim CAS."""
    _, factory = env
    task_id = await _prepare_owned(factory)
    calls = []
    agent = _success_agent(calls)
    await agent_worker.process_delivery(
        "1-0",
        {"task_id": task_id, "claim_kind": "fresh"},
        worker_id="w1",
        run_agent=agent,
        resolve_llm=_no_llm,
    )
    assert len(calls) == 1

    # Simulate the crash window where terminal cleanup did not run: ownership
    # and config survive, so the DB claim CAS is the remaining guard.
    await store.mark_queue_owned(task_id)
    await store.store_run_config(task_id, CFG)

    # Healthy duplicate is skipped.
    await agent_worker.process_delivery(
        "2-0",
        {"task_id": task_id, "claim_kind": "fresh"},
        worker_id="w2",
        run_agent=agent,
        resolve_llm=_no_llm,
    )
    assert len(calls) == 1

    # The healthy skip also cleans ownership; restore it so the third delivery
    # reaches the claim CAS (the guard under test).
    await store.mark_queue_owned(task_id)
    await store.store_run_config(task_id, CFG)

    async def always_fresh_claim(task_id, *, max_attempts, clean_resume=False):
        return runtime_claim.ClaimOutcome(claimed=True, resume=False)

    monkeypatch.setattr(runtime_claim, "claim_for_execution", always_fresh_claim)
    await agent_worker.process_delivery(
        "3-0",
        {"task_id": task_id, "claim_kind": "fresh"},
        worker_id="w3",
        run_agent=agent,
        resolve_llm=_no_llm,
    )
    assert len(calls) > 1, "mutation not detected: duplicate delivery ran again"


async def test_mutation_stale_write_accepted_is_detected(env, monkeypatch):
    """Guard: a worker without the lease cannot write terminal state."""
    _, factory = env
    task_id = await _make_task(factory, status=TaskStatus.RUNNING)

    async def never_owned():
        return False

    checkpoint.set_run_fence(task_id, never_owned)
    try:
        assert await checkpoint.mark_terminal(task_id, TaskStatus.FAILED) is False
        assert await _status(factory, task_id) == TaskStatus.RUNNING

        async def always_allow(_task_id=None):
            return True

        monkeypatch.setattr(checkpoint, "fence_allows", always_allow)
        wrote = await checkpoint.mark_terminal(task_id, TaskStatus.FAILED)
        assert wrote is True
        assert await _status(factory, task_id) == TaskStatus.FAILED, (
            "mutation not detected: stale worker write was accepted"
        )
    finally:
        checkpoint.clear_run_fence(task_id, never_owned)


async def test_mutation_dropped_event_is_detected(env, monkeypatch):
    """Guard: every agent event reaches the run stream."""
    fake, factory = env
    task_id = await _prepare_owned(factory)
    calls = []
    await agent_worker.execute_run(
        task_id, worker_id="w1", run_agent=_success_agent(calls), resolve_llm=_no_llm
    )
    events = [json.loads(fields["data"]) for _id, fields in fake.streams[keys.events_key(task_id)]]
    assert any(event.get("type") == "chunk" for event in events)

    original = store.publish_event

    async def drop_chunks(task_id, event_type, data, *, terminal=False, pause=False):
        if event_type == "chunk" and not terminal:
            return "dropped"
        return await original(task_id, event_type, data, terminal=terminal, pause=pause)

    task2 = await _prepare_owned(factory)
    monkeypatch.setattr(store, "publish_event", drop_chunks)
    await agent_worker.execute_run(
        task2, worker_id="w1", run_agent=_success_agent([]), resolve_llm=_no_llm
    )
    events2 = [json.loads(fields["data"]) for _id, fields in fake.streams[keys.events_key(task2)]]
    assert not any(event.get("type") == "chunk" for event in events2), (
        "mutation not detected: dropped chunk missing from the stream"
    )


async def test_mutation_no_replay_is_detected(env, monkeypatch):
    """Guard: Last-Event-ID replay starts strictly after the cursor."""
    _, _factory = env
    ids = [
        await store.publish_event("t1", "chunk", {"type": "chunk", "content": str(i)})
        for i in range(3)
    ]
    ids.append(
        await store.publish_event(
            "t1", "done", {"type": "done", "task_state": "completed"}, terminal=True
        )
    )
    frames = [frame async for frame in follow_run_events("t1", last_event_id=ids[1])]
    assert [frame.id for frame in frames] == ids[2:]

    original = store.read_events_after

    async def ignore_cursor(task_id, after_id, *, count=500, block_ms=None):
        return await original(task_id, "0", count=count, block_ms=block_ms)

    monkeypatch.setattr(store, "read_events_after", ignore_cursor)
    frames = [frame async for frame in follow_run_events("t1", last_event_id=ids[1])]
    assert len(frames) > 1 and frames[0].id == ids[0], (
        "mutation not detected: replay ignored the cursor"
    )


async def test_mutation_inline_changed_is_detected(env, monkeypatch):
    """Guard: default mode stays inline; queue mode is opt-in."""
    from app.api.v1.endpoints import agent as agent_api

    body = agent_api.AgentChatRequest(query="你好")
    assert agent_api._queue_mode_active(body) is False

    monkeypatch.setattr(agent_api, "runtime_mode", lambda: "queue")
    assert agent_api._queue_mode_active(body) is True, (
        "mutation not detected: inline request routed to queue"
    )


async def test_mutation_concurrency_ignored_is_detected(env, monkeypatch):
    """Guard: per-org limit rejects/wait instead of over-executing."""
    _, factory = env
    monkeypatch.setattr(settings, "AGENT_RUNTIME_ORG_CONCURRENCY", 1)
    monkeypatch.setattr(settings, "AGENT_RUNTIME_OVER_LIMIT_POLICY", "reject")
    task_id = await _prepare_owned(factory)
    assert await store.acquire_org_slot(7, 1)
    calls = []
    await agent_worker.execute_run(
        task_id, worker_id="w1", run_agent=_success_agent(calls), resolve_llm=_no_llm
    )
    await store.release_org_slot(7)
    assert calls == []

    async def always_slot(org_id, limit, *, ttl_seconds=120):
        return True

    task2 = await _prepare_owned(factory)
    monkeypatch.setattr(store, "acquire_org_slot", always_slot)
    calls = []
    await agent_worker.execute_run(
        task2, worker_id="w1", run_agent=_success_agent(calls), resolve_llm=_no_llm
    )
    assert calls, "mutation not detected: org limit ignored"


async def test_mutation_failure_not_terminal_is_detected(env, monkeypatch):
    """Guard: a failed run ends FAILED, never silently RUNNING."""
    _, factory = env
    task_id = await _prepare_owned(factory)

    async def failing_agent(
        *, task_id, cfg, resume_payload, fence, llm_client=None, llm_model=None
    ):
        yield AgentEvent(type="thinking", content="x", task_id=task_id)
        raise RuntimeError("boom")

    await agent_worker.execute_run(
        task_id, worker_id="w1", run_agent=failing_agent, resolve_llm=_no_llm
    )
    assert await _status(factory, task_id) == TaskStatus.FAILED

    async def no_fail(task_id, error, error_type):
        return False

    task2 = await _prepare_owned(factory)
    monkeypatch.setattr(agent_worker, "_mark_failed", no_fail)
    await agent_worker.execute_run(
        task2, worker_id="w1", run_agent=failing_agent, resolve_llm=_no_llm
    )
    assert await _status(factory, task2) != TaskStatus.FAILED, (
        "mutation not detected: failure left a non-terminal DB state"
    )


async def test_mutation_secret_leak_is_detected(env, monkeypatch):
    """Guard: run config whitelist keeps provider secrets out of Redis."""
    fake, _factory = env
    payload = {**CFG, "api_key": "sk-leak-me", "provider_secret": "shh"}
    await store.store_run_config("t1", payload)
    raw = fake.values[keys.config_key("t1")]
    assert "sk-leak-me" not in raw

    monkeypatch.setattr(store, "sanitize_run_config", lambda value: dict(value))
    await store.store_run_config("t2", payload)
    raw2 = fake.values[keys.config_key("t2")]
    assert "sk-leak-me" in raw2, "mutation not detected: secret was stored"

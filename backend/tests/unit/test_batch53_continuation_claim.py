"""Batch 53 — explicit continuation claims and queue re-arm (worker plane).

A server-issued ``approval_resume`` / ``manual_resume`` delivery is not a crash:
the claim must verify RUNNING without the FAILED detour, retry bump or
``runtime_lease_expired`` stamp.  ``arm_continuation`` rebuilds ownership/config
from the durable snapshot before XADD so reconciliation can recover a lost entry.
"""

import uuid

import pytest

from app.agent.runtime import claim as runtime_claim
from app.agent.runtime import keys, queue_resume, store
from app.models.agent_task import AgentTask, TaskStatus
from tests.unit.agent_runtime_fakes import install_runtime_fakes, make_runtime_db


@pytest.fixture
async def env(tmp_path, monkeypatch):
    fake = await install_runtime_fakes(monkeypatch)
    factory, engine = await make_runtime_db(monkeypatch, tmp_path / "b53-claim.db")
    yield fake, factory
    await engine.dispose()


async def _make(factory, *, status: TaskStatus, retry_count: int = 0) -> str:
    task_id = uuid.uuid4().hex[:12]
    async with factory() as db:
        db.add(
            AgentTask(
                id=task_id,
                user_id=1,
                organization_id=7,
                query="队列续跑",
                status=status,
                retry_count=retry_count,
            )
        )
        await db.commit()
    return task_id


async def _row(factory, task_id: str) -> AgentTask:
    async with factory() as db:
        return await db.get(AgentTask, task_id)


async def test_clean_resume_claim_does_not_touch_crash_budget(env):
    _fake, factory = env
    task_id = await _make(factory, status=TaskStatus.RUNNING, retry_count=0)

    outcome = await runtime_claim.claim_for_execution(task_id, max_attempts=2, clean_resume=True)
    assert outcome.claimed is True
    assert outcome.resume is True
    assert outcome.reason == "explicit_resume"
    row = await _row(factory, task_id)
    assert row.status == TaskStatus.RUNNING
    assert row.retry_count == 0
    assert row.last_error is None
    assert row.last_error_type is None


async def test_crash_resume_claim_still_uses_retry_edge(env):
    _fake, factory = env
    task_id = await _make(factory, status=TaskStatus.RUNNING, retry_count=0)

    outcome = await runtime_claim.claim_for_execution(task_id, max_attempts=2, clean_resume=False)
    assert outcome.claimed is True
    assert outcome.resume is True
    row = await _row(factory, task_id)
    assert row.status == TaskStatus.RUNNING
    assert row.retry_count == 1
    assert row.last_error_type == runtime_claim.LEASE_EXPIRED_ERROR_TYPE


async def test_clean_resume_loses_to_concurrent_terminal_cas(env):
    _fake, factory = env
    task_id = await _make(factory, status=TaskStatus.CANCELLED, retry_count=0)

    outcome = await runtime_claim.claim_for_execution(task_id, max_attempts=2, clean_resume=True)
    assert outcome.claimed is False
    assert outcome.task_state == "cancelled"


async def test_enqueue_accepts_continuation_kinds(env):
    fake, _factory = env
    task_id = "abc123def456"
    entry_id = await store.enqueue_run(task_id, claim_kind="approval_resume")
    assert entry_id
    await store.enqueue_run(task_id, claim_kind="manual_resume")
    with pytest.raises(ValueError):
        await store.enqueue_run(task_id, claim_kind="not-a-kind")
    raw = fake.streams[keys.queue_key()]
    assert raw[0][1]["claim_kind"] == "approval_resume"
    assert raw[1][1]["claim_kind"] == "manual_resume"


async def test_arm_continuation_rebuilds_config_ownership_and_entry(env):
    fake, factory = env
    task_id = await _make(factory, status=TaskStatus.RUNNING, retry_count=0)
    task = await _row(factory, task_id)
    payload = {
        "v": 1,
        "session_id": "sess-1",
        "config": {"enable_thinking": False},
        "history": [{"role": "user", "content": "hi"}],
        "run": {},
    }

    entry_id = await queue_resume.arm_continuation(
        task, payload, claim_kind="approval_resume", request_id="req-9"
    )
    assert entry_id
    assert await store.is_queue_owned(task_id)
    cfg = await store.load_run_config(task_id)
    assert cfg["query"] == "队列续跑"
    assert cfg["user_id"] == 1
    assert cfg["organization_id"] == 7
    assert cfg["session_id"] == "sess-1"
    assert cfg["config"] == {"enable_thinking": False}
    assert cfg["request_id"] == "req-9"
    fields = fake.streams[keys.queue_key()][-1][1]
    assert fields["task_id"] == task_id
    assert fields["claim_kind"] == "approval_resume"


async def test_arm_continuation_without_snapshot_preserves_original_run_config(env):
    """F4: a manual resume without a checkpoint must not drop config/history/refs."""
    _fake, factory = env
    task_id = await _make(factory, status=TaskStatus.PENDING)
    original = {
        "query": "队列续跑",
        "history": [{"role": "user", "content": "原来的问题"}],
        "session_id": "sess-orig",
        "config": {"enable_thinking": False, "max_iterations": 9},
        "referenced_document_ids": ["doc-1", "doc-2"],
        "request_id": "req-orig",
        "user_id": 1,
        "organization_id": 7,
    }
    await store.store_run_config(task_id, original)
    task = await _row(factory, task_id)

    await queue_resume.arm_continuation(
        task, None, claim_kind="manual_resume", request_id="req-new"
    )

    cfg = await store.load_run_config(task_id)
    assert cfg["config"] == original["config"]
    assert cfg["history"] == original["history"]
    assert cfg["referenced_document_ids"] == ["doc-1", "doc-2"]
    assert cfg["session_id"] == "sess-orig"
    assert cfg["request_id"] == "req-new"


async def test_last_event_id_returns_newest_or_none(env):
    _fake, _factory = env
    assert await store.last_event_id("missing") is None
    await store.publish_event("t1", "chunk", {"type": "chunk", "content": "a"})
    first = await store.last_event_id("t1")
    await store.publish_event("t1", "chunk", {"type": "chunk", "content": "b"})
    second = await store.last_event_id("t1")
    assert first and second and second > first

"""Batch 48 — Agent Runtime store: config whitelist / queue / lease / events.

Unit-only (FakeRedis); no external Redis required.
"""

import json

import pytest

from app.agent.runtime import store
from app.core.config import settings
from tests.unit.agent_runtime_fakes import install_runtime_fakes


@pytest.fixture
async def fake_redis(monkeypatch):
    return await install_runtime_fakes(monkeypatch)


def _payload(**overrides):
    base = {
        "query": "总结一下这份项目资料",
        "history": [{"role": "user", "content": "hi"}, {"role": "tool", "content": "drop"}],
        "session_id": "s1",
        "config": {"model": "deepseek-v4-flash"},
        "referenced_document_ids": ["doc1", 3, ""],
        "request_id": "req-1",
        "user_id": 7,
        "organization_id": 42,
    }
    base.update(overrides)
    return base


# ── Run config ──────────────────────────────────────────────────────────────


def test_sanitize_run_config_drops_unknown_secret_fields():
    clean = store.sanitize_run_config(
        {
            **_payload(),
            "api_key": "sk-should-never-enter-redis",
            "llm_api_key": "sk-2",
            "provider_secret": {"token": "t"},
        }
    )
    assert set(clean) == {
        "query",
        "history",
        "session_id",
        "config",
        "referenced_document_ids",
        "request_id",
        "user_id",
        "organization_id",
    }
    serialized = json.dumps(clean)
    assert "sk-should-never-enter-redis" not in serialized
    assert "sk-2" not in serialized
    # history whitelist: only user/assistant/system with string content
    assert clean["history"] == [{"role": "user", "content": "hi"}]
    assert clean["referenced_document_ids"] == ["doc1"]


def test_sanitize_run_config_requires_query_user_and_org():
    with pytest.raises(store.RuntimeConfigError):
        store.sanitize_run_config({"user_id": 1, "organization_id": 1})
    with pytest.raises(store.RuntimeConfigError):
        store.sanitize_run_config({"query": "q", "user_id": 0, "organization_id": 1})
    with pytest.raises(store.RuntimeConfigError):
        store.sanitize_run_config({"query": "q", "user_id": 1, "organization_id": None})
    with pytest.raises(store.RuntimeConfigError):
        store.sanitize_run_config("not-a-dict")


async def test_store_and_load_run_config_roundtrip(fake_redis):
    stored = await store.store_run_config("t1", _payload(), ttl_seconds=60)
    loaded = await store.load_run_config("t1")
    assert loaded == stored
    assert fake_redis.values  # config lives under a TTL'd string key


async def test_load_run_config_missing_or_corrupt_is_typed(fake_redis):
    with pytest.raises(store.RuntimeConfigError):
        await store.load_run_config("missing")
    await fake_redis.setex("agent:run:bad:config", 60, "{not-json")
    with pytest.raises(store.RuntimeConfigError):
        await store.load_run_config("bad")
    await fake_redis.setex("agent:run:blank:config", 60, json.dumps({"query": "q"}))
    with pytest.raises(store.RuntimeConfigError):
        await store.load_run_config("blank")


# ── Queue ───────────────────────────────────────────────────────────────────


async def test_enqueue_read_ack_duplicate_not_redelivered(fake_redis):
    await store.ensure_group()
    entry_id = await store.enqueue_run("t1")
    first = await store.read_run("consumer-a", block_ms=None)
    assert len(first) == 1
    assert first[0][0] == entry_id
    assert first[0][1]["task_id"] == "t1"
    assert first[0][1]["claim_kind"] == "fresh"

    # Unacked entry stays in the group's PEL (not redelivered by ">").
    assert await store.read_run("consumer-a", block_ms=None) == []

    await store.ack_run(entry_id)
    # A new enqueue is a new delivery; the acked one is gone.
    entry2 = await store.enqueue_run("t2", claim_kind="resume")
    second = await store.read_run("consumer-b", block_ms=None)
    assert [e[0] for e in second] == [entry2]
    assert second[0][1]["claim_kind"] == "resume"


async def test_ensure_group_is_idempotent(fake_redis):
    await store.ensure_group()
    await store.ensure_group()


async def test_queue_is_bounded(fake_redis, monkeypatch):
    monkeypatch.setattr(settings, "AGENT_RUNTIME_QUEUE_MAXLEN", 3)
    await store.ensure_group()
    for index in range(5):
        await store.enqueue_run(f"t{index}")
    assert await store.queue_depth() == 3


# ── Lease ───────────────────────────────────────────────────────────────────


async def test_lease_is_nx_and_token_owned(fake_redis):
    assert await store.acquire_lease("t1", "worker-a", ttl_ms=10_000)
    assert not await store.acquire_lease("t1", "worker-b", ttl_ms=10_000)
    assert await store.lease_owned("t1", "worker-a")
    assert not await store.lease_owned("t1", "worker-b")
    assert not await store.renew_lease("t1", "worker-b")
    assert await store.renew_lease("t1", "worker-a")

    # A stale worker must not be able to release the new owner's lease.
    await store.release_lease("t1", "worker-b")
    assert await store.lease_owned("t1", "worker-a")
    await store.release_lease("t1", "worker-a")
    assert not await store.lease_owned("t1", "worker-a")


async def test_lease_exists_fails_closed_when_store_errors(monkeypatch):
    """Reconciliation must assume "active" when the lease cannot be read.

    A transient Redis error that read as "no lease" would requeue a live run and
    cause double execution.  Mutating the failure branch to ``return False`` is
    RED here.
    """

    class _ExplodingRedis:
        async def exists(self, key):
            raise RuntimeError("redis down")

    monkeypatch.setattr(store, "_redis", lambda: _ExplodingRedis())
    assert await store.lease_exists("t1") is True


# ── Org slots ───────────────────────────────────────────────────────────────


async def test_org_slot_limit_and_release(fake_redis):
    assert await store.acquire_org_slot(42, 1)
    assert not await store.acquire_org_slot(42, 1)
    assert await store.org_slots_in_use(42) == 1
    assert await store.renew_org_slot(42, ttl_seconds=120) is True
    await store.release_org_slot(42)
    assert await store.org_slots_in_use(42) == 0
    assert await store.acquire_org_slot(42, 1)
    # limit <= 0 means unlimited (no counter mutation)
    assert await store.acquire_org_slot(43, 0)
    assert await store.org_slots_in_use(43) == 0


# ── Events ──────────────────────────────────────────────────────────────────


async def test_event_stream_bounded_and_exclusive_after_cursor(fake_redis, monkeypatch):
    monkeypatch.setattr(settings, "AGENT_RUNTIME_STREAM_MAXLEN", 3)
    ids = []
    for index in range(5):
        ids.append(await store.publish_event("t1", "chunk", {"content": str(index)}))
    assert await store.first_event_id("t1") == ids[2]
    entries = await store.read_events_after("t1", "0", count=10)
    assert [entry[0] for entry in entries] == ids[2:]
    after = await store.read_events_after("t1", ids[3], count=10)
    assert [entry[0] for entry in after] == [ids[4]]


async def test_terminal_flag_roundtrip(fake_redis):
    await store.publish_event("t1", "chunk", {"content": "a"})
    await store.publish_event("t1", "done", {"task_state": "completed"}, terminal=True)
    entries = await store.read_events_after("t1", "0")
    assert entries[0][1][store.TERMINAL_FIELD] == "0"
    assert entries[1][1][store.TERMINAL_FIELD] == "1"
    assert await store.stream_exists("t1")
    assert not await store.stream_exists("missing")


def test_parse_stream_id():
    assert store.parse_stream_id("1700000000000-3") == (1_700_000_000_000, 3)
    assert store.parse_stream_id("s:1") is None
    assert store.parse_stream_id("") is None
    assert store.parse_stream_id("abc-def") is None


# ── Unavailable store ───────────────────────────────────────────────────────


async def test_store_operations_fail_typed_without_redis(monkeypatch):
    from app.agent.runtime import store as store_module

    monkeypatch.setattr(store_module, "redis_client", None)
    with pytest.raises(store.RuntimeUnavailable):
        await store.enqueue_run("t1")
    with pytest.raises(store.RuntimeUnavailable):
        await store.store_run_config("t1", _payload())

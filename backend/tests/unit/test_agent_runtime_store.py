"""Batch 48 — Agent Runtime store: config whitelist / queue / lease / events.

Unit-only (FakeRedis); no external Redis required.
"""

import json

import pytest

from app.agent.runtime import keys, store
from app.core.config import settings
from tests.unit.agent_runtime_fakes import FakeRedis, install_runtime_fakes


class _LeaseSpyRedis(FakeRedis):
    """FakeRedis that records lease command shapes and can simulate a steal.

    ``steal_on_get`` models a competing worker taking the lease *between* a
    naive GET and the follow-up PEXPIRE/DELETE: the GET returns the old token
    but the stored owner has already changed.  Correct (Lua) implementations
    never trigger it because they perform exactly one server-side script.
    """

    def __init__(self) -> None:
        super().__init__()
        self.calls: list[str] = []
        self.steal_on_get = False
        self.stolen = 0

    async def eval(self, script: str, numkeys: int, *args):
        self.calls.append("eval")
        return await super().eval(script, numkeys, *args)

    async def get(self, key: str):
        value = await super().get(key)
        self.calls.append("get")
        if self.steal_on_get and key.endswith(":lease") and value == "tok-a":
            await super().set(key, "tok-b", px=99_999)
            self.stolen += 1
        return value

    async def pexpire(self, key: str, ttl: int) -> bool:
        self.calls.append("pexpire")
        return await super().pexpire(key, ttl)

    async def delete(self, *key_names: str) -> int:
        self.calls.append("delete")
        return await super().delete(*key_names)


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
    assert fake_redis.expires[keys.config_key("t1")] == 60


async def test_sanitize_run_config_bounds_history_and_bytes(fake_redis, monkeypatch):
    monkeypatch.setattr(settings, "AGENT_RUNTIME_HISTORY_MAX_MESSAGES", 3)
    monkeypatch.setattr(settings, "AGENT_RUNTIME_HISTORY_MESSAGE_MAX_CHARS", 100)
    monkeypatch.setattr(settings, "AGENT_RUNTIME_CONFIG_MAX_BYTES", 10_000)
    clean = store.sanitize_run_config(
        {
            **_payload(),
            "history": [{"role": "user", "content": "x" * 5_000} for _ in range(10)],
        }
    )
    assert len(clean["history"]) == 3, "only the newest N history messages survive"
    assert all(len(item["content"]) <= 100 for item in clean["history"])
    assert len(json.dumps(clean, ensure_ascii=False).encode("utf-8")) <= 10_000

    # The total-byte cap trims older history first; a payload that still does
    # not fit is refused instead of being written unbounded.
    monkeypatch.setattr(settings, "AGENT_RUNTIME_CONFIG_MAX_BYTES", 1_000)
    clean = store.sanitize_run_config(
        {
            **_payload(),
            "history": [{"role": "user", "content": "y" * 100} for _ in range(50)],
        }
    )
    assert len(json.dumps(clean, ensure_ascii=False).encode("utf-8")) <= 1_000
    assert len(clean["history"]) < 50

    monkeypatch.setattr(settings, "AGENT_RUNTIME_CONFIG_MAX_BYTES", 100)
    with pytest.raises(store.RuntimeConfigError):
        store.sanitize_run_config({**_payload(), "query": "q" * 500})


async def test_queue_ownership_marker_lifecycle(fake_redis, monkeypatch):
    monkeypatch.setattr(settings, "AGENT_RUNTIME_CONFIG_TTL_SECONDS", 123)
    assert not await store.is_queue_owned("t1")
    await store.mark_queue_owned("t1")
    assert await store.is_queue_owned("t1")
    assert fake_redis.expires[keys.owner_key("t1")] == 123
    await store.store_run_config("t1", _payload())
    assert await store.config_exists("t1")
    await store.revoke_queue_ownership("t1")
    assert not await store.is_queue_owned("t1")
    assert not await store.config_exists("t1")


async def test_inline_lock_exists_and_fail_closed(fake_redis, monkeypatch):
    assert not await store.inline_lock_exists("t1")
    await fake_redis.setex(keys.inline_lock_key("t1"), 60, "1")
    assert await store.inline_lock_exists("t1")

    class _ExplodingRedis:
        async def exists(self, key):
            raise RuntimeError("redis down")

    monkeypatch.setattr(store, "_redis", lambda: _ExplodingRedis())
    assert await store.inline_lock_exists("t1") is True, "unreadable lock must fail closed"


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


async def test_lease_renew_and_release_are_single_server_side_scripts(monkeypatch):
    """Mutation guard (P6): renew/release are one Lua call, never GET+action."""
    spy = _LeaseSpyRedis()
    monkeypatch.setattr(store, "redis_client", spy)
    assert await store.acquire_lease("t1", "tok-a", ttl_ms=1_000)

    spy.calls.clear()
    assert await store.renew_lease("t1", "tok-a", ttl_ms=2_000) is True
    assert spy.calls == ["eval"], "renew must be a single server-side script"
    assert spy.values[keys.lease_key("t1")] == "tok-a"

    spy.calls.clear()
    await store.release_lease("t1", "tok-a")
    assert spy.calls == ["eval"], "release must be a single server-side script"
    assert keys.lease_key("t1") not in spy.values


async def test_lease_atomicity_survives_steal_between_get_and_action(monkeypatch):
    """Mutation guard (P6): a naive GET→PEXPIRE/DELETE corrupts a stolen lease.

    The fake steals the lease when someone *reads* it and then acts; Lua
    compare-and-act never reads separately, so ownership stays intact.  Mutating
    the implementation to GET+action is RED on both assertions.
    """
    spy = _LeaseSpyRedis()
    monkeypatch.setattr(store, "redis_client", spy)
    lease_key = keys.lease_key("t1")
    assert await store.acquire_lease("t1", "tok-a", ttl_ms=1_000)

    spy.calls.clear()
    spy.steal_on_get = True
    assert await store.renew_lease("t1", "tok-a", ttl_ms=2_000) is True
    assert spy.stolen == 0, "Lua renewal must not read-then-write a stolen lease"
    assert spy.values[lease_key] == "tok-a"
    assert spy.calls == ["eval"]

    assert await store.acquire_lease("t2", "tok-a", ttl_ms=1_000)
    spy.calls.clear()
    spy.stolen = 0
    await store.release_lease("t2", "tok-a")
    assert spy.stolen == 0, "Lua release must not delete a lease stolen mid-read"
    assert keys.lease_key("t2") not in spy.values
    assert spy.calls == ["eval"]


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


async def test_event_publish_sets_stream_ttl(fake_redis, monkeypatch):
    monkeypatch.setattr(settings, "AGENT_RUNTIME_EVENT_TTL_SECONDS", 456)
    await store.publish_event("t1", "chunk", {"type": "chunk"})
    assert fake_redis.expires[keys.events_key("t1")] == 456, (
        "MAXLEN alone never frees an idle stream; EXPIRE must be set"
    )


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


# ── Configuration safety ────────────────────────────────────────────────────


def test_invalid_runtime_mode_does_not_fail_settings_and_falls_back(monkeypatch):
    from pydantic import ValidationError as PydanticValidationError

    from app.agent.runtime import runtime_mode
    from app.core.config import Settings

    # Startup must not fail on a typo'd mode; runtime_mode() warns and goes inline.
    constructed = Settings(AGENT_RUNTIME_MODE="queue-but-typo")
    assert constructed.AGENT_RUNTIME_MODE == "queue-but-typo"
    monkeypatch.setattr(settings, "AGENT_RUNTIME_MODE", "queue-but-typo")
    assert runtime_mode() == "inline"

    # Numeric knobs are bounded at config load (bad values fail fast).
    with pytest.raises(PydanticValidationError):
        Settings(AGENT_RUNTIME_STREAM_MAXLEN=0)
    with pytest.raises(PydanticValidationError):
        Settings(AGENT_RUNTIME_WORKER_CONCURRENCY=0)


def test_invalid_over_limit_policy_does_not_fail_settings_and_falls_back(monkeypatch):
    from app.agent.runtime import over_limit_policy
    from app.core.config import Settings

    constructed = Settings(AGENT_RUNTIME_OVER_LIMIT_POLICY="queue-but-typo")
    assert constructed.AGENT_RUNTIME_OVER_LIMIT_POLICY == "queue-but-typo"
    monkeypatch.setattr(settings, "AGENT_RUNTIME_OVER_LIMIT_POLICY", "queue-but-typo")
    assert over_limit_policy() == "wait"

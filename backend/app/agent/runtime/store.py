"""Redis Streams / lease / config operations for the durable Agent Runtime.

Every command goes through the process-wide ``redis_client`` proxy so tests and
deployments inject the same client used by the rest of the app.  Failures are
surfaced as :class:`RuntimeUnavailable` — callers (API enqueue, worker) decide
whether to fail the request, requeue, or seal the run; the store never pretends
a write succeeded.

Run config is written through an explicit whitelist (:func:`sanitize_run_config`):
API keys / client secrets must never enter Redis.  Unknown fields are dropped,
not passed through.

Event stream layout (per run):

    entry id            = Redis Stream id (used verbatim as SSE ``id:``)
    fields["event"]     = SSE event name (existing AgentEvent types only)
    fields["data"]      = JSON ``public_agent_event_data`` payload
    fields["terminal"]  = "1" on the final seal entry, else "0"

The ``terminal`` flag is transport metadata; clients never see it (the follower
only ends the stream after emitting that entry).
"""

from __future__ import annotations

import json
import logging
import time
from typing import Any

from app.agent.runtime import keys
from app.core.config import settings
from app.core.log_safety import log_safe
from app.core.redis import redis_client

logger = logging.getLogger(__name__)

TERMINAL_FIELD = "terminal"
# Batch 53: a HITL pause seals the episode with ``terminal=1`` (so live followers
# close) but must remain replayable across the approval: ``pause=1`` tells the
# follower that this terminal entry is an episode boundary, not a run end.
PAUSE_FIELD = "pause"

# Explicit, server-issued continuation kinds.  A RUNNING row delivered with one
# of these was already CAS-transitioned by a decision/resume endpoint, so the
# claim must NOT treat it as a stale-lease crash (no FAILED detour, no retry
# budget consumption, no misleading runtime_lease_expired error).
CLEAN_RESUME_KINDS = frozenset({"approval_resume", "manual_resume"})


class RuntimeUnavailable(RuntimeError):
    """Coordinate store (Redis) is unavailable for a runtime operation."""


class RuntimeConfigError(ValueError):
    """Stored run config is missing/corrupt/incomplete; the run must not start."""


def _redis():
    if not redis_client:
        raise RuntimeUnavailable("Redis 不可用：Agent Runtime 无法访问协调存储")
    return redis_client


def _s(name: str, default: Any) -> Any:
    return getattr(settings, name, default)


# ── Run config（显式白名单，密钥绝不入 Redis）───────────────────────────────

_RUN_CONFIG_KEYS = (
    "query",
    "history",
    "session_id",
    "config",
    "referenced_document_ids",
    "request_id",
    "user_id",
    "organization_id",
)


def sanitize_run_config(payload: Any) -> dict[str, Any]:
    """Validate + whitelist + bound a run config payload.

    Only keys in ``_RUN_CONFIG_KEYS`` survive.  This is deliberate: the API must
    not accidentally persist provider API keys or any future secret field that
    happens to live next to the request.  Required: non-empty query, positive
    user id, integer organization id.  Malformed optional values degrade to
    safe defaults (empty history etc.).

    Bounds (retention/DoS): history keeps the newest
    ``AGENT_RUNTIME_HISTORY_MAX_MESSAGES`` messages, each content truncated to
    ``AGENT_RUNTIME_HISTORY_MESSAGE_MAX_CHARS``; the JSON payload is then trimmed
    from the oldest history until it fits ``AGENT_RUNTIME_CONFIG_MAX_BYTES``.
    If it still does not fit, the run is refused (never an unbounded write).
    """
    if not isinstance(payload, dict):
        raise RuntimeConfigError("run config 必须是 JSON 对象")
    query = payload.get("query")
    if not isinstance(query, str) or not query.strip():
        raise RuntimeConfigError("run config 缺少有效 query")
    user_id = payload.get("user_id")
    if not isinstance(user_id, int) or isinstance(user_id, bool) or user_id <= 0:
        raise RuntimeConfigError("run config 缺少有效 user_id")
    organization_id = payload.get("organization_id")
    if not isinstance(organization_id, int) or isinstance(organization_id, bool):
        raise RuntimeConfigError("run config 缺少有效 organization_id")

    raw_config = payload.get("config")
    if raw_config is None:
        raw_config = {}
    if not isinstance(raw_config, dict):
        raise RuntimeConfigError("run config.config 必须是对象")

    max_messages = int(_s("AGENT_RUNTIME_HISTORY_MAX_MESSAGES", 50))
    max_chars = int(_s("AGENT_RUNTIME_HISTORY_MESSAGE_MAX_CHARS", 32_768))
    raw_history = payload.get("history")
    history: list[dict[str, str]] = []
    if isinstance(raw_history, list) and max_messages > 0:
        # Keep the newest window first, then filter malformed entries.
        for message in raw_history[-max_messages:]:
            if (
                isinstance(message, dict)
                and message.get("role") in ("user", "assistant", "system")
                and isinstance(message.get("content"), str)
            ):
                history.append(
                    {
                        "role": str(message["role"]),
                        "content": str(message["content"])[:max_chars],
                    }
                )

    session_id = payload.get("session_id")
    session_id = session_id if isinstance(session_id, str) and session_id else None

    raw_refs = payload.get("referenced_document_ids")
    refs: list[str] = []
    if isinstance(raw_refs, list):
        refs = [item for item in raw_refs if isinstance(item, str) and item]

    request_id = payload.get("request_id")
    request_id = request_id if isinstance(request_id, str) and request_id else None

    clean: dict[str, Any] = {
        "query": query,
        "history": history,
        "session_id": session_id,
        "config": raw_config,
        "referenced_document_ids": refs,
        "request_id": request_id,
        "user_id": user_id,
        "organization_id": organization_id,
    }

    max_bytes = int(_s("AGENT_RUNTIME_CONFIG_MAX_BYTES", 262_144))
    encoded = json.dumps(clean, ensure_ascii=False).encode("utf-8")
    while len(encoded) > max_bytes and clean["history"]:
        clean["history"].pop(0)
        encoded = json.dumps(clean, ensure_ascii=False).encode("utf-8")
    if len(encoded) > max_bytes:
        raise RuntimeConfigError(
            "run config 超过大小上限（AGENT_RUNTIME_CONFIG_MAX_BYTES），拒绝入队"
        )
    return clean


async def store_run_config(
    task_id: str, payload: Any, *, ttl_seconds: int | None = None
) -> dict[str, Any]:
    """Persist the whitelisted run config with a TTL; returns the stored dict."""
    clean = sanitize_run_config(payload)
    ttl = int(
        ttl_seconds if ttl_seconds is not None else _s("AGENT_RUNTIME_CONFIG_TTL_SECONDS", 86400)
    )
    try:
        await _redis().setex(keys.config_key(task_id), ttl, json.dumps(clean, ensure_ascii=False))
    except Exception as exc:  # noqa: BLE001 - wrapped into a typed failure
        raise RuntimeUnavailable(f"run config 写入失败: {exc}") from exc
    return clean


async def load_run_config(task_id: str) -> dict[str, Any]:
    """Read + validate the run config; raises :class:`RuntimeConfigError`."""
    try:
        raw = await _redis().get(keys.config_key(task_id))
    except Exception as exc:  # noqa: BLE001
        raise RuntimeUnavailable(f"run config 读取失败: {exc}") from exc
    if not raw:
        raise RuntimeConfigError("run config 不存在或已过期")
    try:
        payload = json.loads(raw)
    except (TypeError, ValueError) as exc:
        raise RuntimeConfigError("run config 不是合法 JSON") from exc
    return sanitize_run_config(payload)


# ── Queue ownership（批次四十八 B-1：只有队列创建的 run 可被领取/对账）──────
#
# marker 与 config 同时存在才算 queue-owned。inline / HITL / resume / scheduler /
# fork 创建的任务行没有 marker：worker 与对账必须**跳过且不改 DB**。审批/恢复
# 转入 inline 时显式撤销（删除 marker + config），worker 永远无法再领取。

OWNER_MARKER_VALUE = "queue"


async def mark_queue_owned(task_id: str, *, ttl_seconds: int | None = None) -> None:
    """Mark a run as queue-owned (same retention as its config)."""
    ttl = int(
        ttl_seconds if ttl_seconds is not None else _s("AGENT_RUNTIME_CONFIG_TTL_SECONDS", 86400)
    )
    try:
        await _redis().setex(keys.owner_key(task_id), ttl, OWNER_MARKER_VALUE)
    except Exception as exc:  # noqa: BLE001
        raise RuntimeUnavailable(f"队列所有权标记写入失败: {exc}") from exc


async def is_queue_owned(task_id: str) -> bool:
    """True only when the explicit queue marker exists (unreadable ⇒ False)."""
    try:
        return (await _redis().get(keys.owner_key(task_id))) == OWNER_MARKER_VALUE
    except Exception as exc:  # noqa: BLE001 - cannot verify ⇒ never claim
        logger.warning(
            "队列所有权读取失败，按非队列任务处理（task=%s）: %s", log_safe(task_id), log_safe(exc)
        )
        return False


async def revoke_queue_ownership(task_id: str) -> None:
    """Remove queue ownership + run config (inline takeover / terminal cleanup)."""
    try:
        await _redis().delete(keys.owner_key(task_id), keys.config_key(task_id))
    except Exception as exc:  # noqa: BLE001 - TTL is the backstop
        logger.debug("撤销队列所有权失败（task=%s）: %s", log_safe(task_id), log_safe(exc))


async def config_exists(task_id: str) -> bool:
    try:
        return bool(await _redis().exists(keys.config_key(task_id)))
    except Exception as exc:  # noqa: BLE001
        raise RuntimeUnavailable(f"run config 存在性读取失败: {exc}") from exc


async def inline_lock_exists(task_id: str) -> bool:
    """Whether an inline resume/approval currently holds the checkpoint lock.

    Fail closed (True): if the lock cannot be read, the worker/reconciler must
    not touch the run.
    """
    try:
        return bool(await _redis().exists(keys.inline_lock_key(task_id)))
    except Exception as exc:  # noqa: BLE001
        logger.warning("inline 锁读取失败，按已持有处理（task=%s）: %s", task_id, exc)
        return True


async def cleanup_terminal(task_id: str) -> None:
    """Terminal cleanup: drop ownership/config, keep the event stream until TTL."""
    await revoke_queue_ownership(task_id)
    try:
        await _redis().expire(
            keys.events_key(task_id),
            int(_s("AGENT_RUNTIME_EVENT_TTL_SECONDS", 86400)),
        )
    except Exception as exc:  # noqa: BLE001 - publish path already set the TTL
        logger.debug("终态事件流 TTL 刷新失败（task=%s）: %s", task_id, exc)


async def refresh_ownership_ttl(task_id: str, *, ttl_seconds: int | None = None) -> bool:
    """Refresh the owner/config TTLs for a live run (heartbeat companion).

    A run longer than ``AGENT_RUNTIME_CONFIG_TTL_SECONDS`` must not age out while
    executing; the worker heartbeat extends both keys.  Returns False when
    neither key exists (ownership already gone).
    """
    ttl = int(
        ttl_seconds if ttl_seconds is not None else _s("AGENT_RUNTIME_CONFIG_TTL_SECONDS", 86400)
    )
    try:
        client = _redis()
        refreshed = False
        for key in (keys.owner_key(task_id), keys.config_key(task_id)):
            if await client.expire(key, ttl):
                refreshed = True
        return refreshed
    except Exception as exc:  # noqa: BLE001 - heartbeat must not crash the run
        logger.debug("所有权 TTL 续期失败（task=%s）: %s", task_id, exc)
        return False


# ── Queue（agent:runs + consumer group）─────────────────────────────────────


async def enqueue_run(task_id: str, *, claim_kind: str = "fresh") -> str:
    """XADD a run to the queue (bounded). Returns the stream entry id."""
    if claim_kind not in ("fresh", "resume", *CLEAN_RESUME_KINDS):
        raise ValueError(f"非法 claim_kind: {claim_kind!r}")
    fields = {
        "task_id": str(task_id),
        "claim_kind": claim_kind,
        "enqueued_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    try:
        entry_id = await _redis().xadd(
            keys.queue_key(),
            fields,
            maxlen=int(_s("AGENT_RUNTIME_QUEUE_MAXLEN", 10000)),
            approximate=True,
        )
    except Exception as exc:  # noqa: BLE001
        raise RuntimeUnavailable(f"任务入队失败: {exc}") from exc
    return str(entry_id)


async def ensure_group() -> None:
    """Create the consumer group if missing (idempotent)."""
    try:
        await _redis().xgroup_create(keys.queue_key(), keys.group_name(), "0", mkstream=True)
    except Exception as exc:  # noqa: BLE001 - BUSYGROUP means already created
        if "BUSYGROUP" in str(exc):
            return
        raise RuntimeUnavailable(f"consumer group 创建失败: {exc}") from exc


async def read_run(
    consumer: str, *, count: int = 1, block_ms: int | None = 1000
) -> list[tuple[str, dict[str, str]]]:
    """XREADGROUP one batch; returns [(entry_id, fields)]."""
    try:
        response = await _redis().xreadgroup(
            keys.group_name(),
            consumer,
            {keys.queue_key(): ">"},
            count=count,
            block=block_ms,
        )
    except Exception as exc:  # noqa: BLE001
        raise RuntimeUnavailable(f"队列读取失败: {exc}") from exc
    return _flatten_xread(response)


async def reclaim_runs(
    consumer: str, *, min_idle_ms: int, count: int = 10
) -> list[tuple[str, dict[str, str]]]:
    """XAUTOCLAIM idle pending entries (crashed/never-acked deliveries)."""
    try:
        response = await _redis().xautoclaim(
            keys.queue_key(),
            keys.group_name(),
            consumer,
            min_idle_ms,
            start_id="0-0",
            count=count,
        )
    except Exception as exc:  # noqa: BLE001
        # Older Redis (<6.2) lacks XAUTOCLAIM; recovery then relies on the
        # periodic DB reconciliation sweep.  Do not kill the worker loop.
        logger.warning("XAUTOCLAIM 不可用，依赖对账重投: %s", exc)
        return []
    # redis-py 5.x: [next_start_id, [(id, fields)], deleted_ids]
    if isinstance(response, (list, tuple)) and len(response) >= 2:
        messages = response[1] or []
        return [(str(mid), dict(fields or {})) for mid, fields in messages]
    return []


async def ack_run(entry_id: str) -> None:
    try:
        await _redis().xack(keys.queue_key(), keys.group_name(), entry_id)
    except Exception as exc:  # noqa: BLE001 - an unacked entry is reclaimable
        logger.warning("XACK 失败（条目可被 reclaim 重投）: %s", exc)


async def queue_depth() -> int:
    try:
        return int(await _redis().xlen(keys.queue_key()))
    except Exception as exc:  # noqa: BLE001
        raise RuntimeUnavailable(f"队列长度读取失败: {exc}") from exc


def _flatten_xread(response: Any) -> list[tuple[str, dict[str, str]]]:
    entries: list[tuple[str, dict[str, str]]] = []
    if not response:
        return entries
    for _stream, messages in response:
        for entry_id, fields in messages or []:
            entries.append((str(entry_id), dict(fields or {})))
    return entries


# ── Per-run event stream ────────────────────────────────────────────────────


async def publish_event(
    task_id: str,
    event_type: str,
    data: dict[str, Any] | None,
    *,
    terminal: bool = False,
    pause: bool = False,
) -> str:
    """Append one event to the run stream (bounded MAXLEN + explicit TTL)."""
    fields = {
        "event": str(event_type),
        "data": json.dumps(data or {}, ensure_ascii=False, default=str),
        TERMINAL_FIELD: "1" if terminal else "0",
    }
    if pause:
        fields[PAUSE_FIELD] = "1"
    try:
        client = _redis()
        entry_id = await client.xadd(
            keys.events_key(task_id),
            fields,
            maxlen=int(_s("AGENT_RUNTIME_STREAM_MAXLEN", 2000)),
            approximate=True,
        )
        # MAXLEN alone never frees an idle stream; EXPIRE bounds retention.
        try:
            await client.expire(
                keys.events_key(task_id),
                int(_s("AGENT_RUNTIME_EVENT_TTL_SECONDS", 86400)),
            )
        except Exception as exc:  # noqa: BLE001 - event is already durable
            logger.warning("事件流 TTL 设置失败（task=%s）: %s", log_safe(task_id), log_safe(exc))
    except Exception as exc:  # noqa: BLE001
        raise RuntimeUnavailable(f"事件写入失败: {exc}") from exc
    return str(entry_id)


async def stream_exists(task_id: str) -> bool:
    try:
        return bool(await _redis().exists(keys.events_key(task_id)))
    except Exception as exc:  # noqa: BLE001
        raise RuntimeUnavailable(f"事件流状态读取失败: {exc}") from exc


async def first_event_id(task_id: str) -> str | None:
    try:
        rows = await _redis().xrange(keys.events_key(task_id), "-", "+", count=1)
    except Exception as exc:  # noqa: BLE001
        raise RuntimeUnavailable(f"事件流读取失败: {exc}") from exc
    if not rows:
        return None
    return str(rows[0][0])


async def last_event_id(task_id: str) -> str | None:
    """Newest entry id, or None when the stream is absent.

    Used by queue-mode approval/resume to follow only the *new* episode: the
    cursor is read before enqueueing so the next worker's events are never
    skipped by a read-after-enqueue race.
    """
    try:
        rows = await _redis().xrevrange(keys.events_key(task_id), "+", "-", count=1)
    except Exception as exc:  # noqa: BLE001
        raise RuntimeUnavailable(f"事件流读取失败: {exc}") from exc
    if not rows:
        return None
    return str(rows[0][0])


async def read_events_after(
    task_id: str,
    after_id: str,
    *,
    count: int = 500,
    block_ms: int | None = None,
) -> list[tuple[str, dict[str, str]]]:
    """XREAD entries with id > ``after_id`` (exclusive; note ``"0"`` = from start)."""
    try:
        response = await _redis().xread(
            {keys.events_key(task_id): str(after_id)},
            count=count,
            block=block_ms,
        )
    except Exception as exc:  # noqa: BLE001
        raise RuntimeUnavailable(f"事件流读取失败: {exc}") from exc
    return _flatten_xread(response)


def parse_stream_id(value: str) -> tuple[int, int] | None:
    """Parse ``ms-seq``; returns None for non-stream / malformed ids."""
    if not isinstance(value, str) or "-" not in value:
        return None
    left, _, right = value.partition("-")
    try:
        return int(left), int(right)
    except ValueError:
        return None


# ── Lease（SET NX PX + token 校验）──────────────────────────────────────────


async def acquire_lease(task_id: str, token: str, *, ttl_ms: int | None = None) -> bool:
    ttl = int(ttl_ms if ttl_ms is not None else _s("AGENT_RUNTIME_LEASE_MS", 30000))
    try:
        return bool(await _redis().set(keys.lease_key(task_id), token, nx=True, px=ttl))
    except Exception as exc:  # noqa: BLE001
        raise RuntimeUnavailable(f"租约获取失败: {exc}") from exc


async def lease_owned(task_id: str, token: str) -> bool:
    try:
        return (await _redis().get(keys.lease_key(task_id))) == token
    except Exception:  # noqa: BLE001 - fence must fail closed
        return False


# Compare-and-renew / compare-and-delete are single Lua round-trips: a GET then
# PEXPIRE/DELETE window could renew or delete a lease another worker just stole.
_RENEW_LEASE_LUA = """
if redis.call('GET', KEYS[1]) == ARGV[1] then
  return redis.call('PEXPIRE', KEYS[1], ARGV[2])
end
return 0
"""

_RELEASE_LEASE_LUA = """
if redis.call('GET', KEYS[1]) == ARGV[1] then
  return redis.call('DEL', KEYS[1])
end
return 0
"""


async def renew_lease(task_id: str, token: str, *, ttl_ms: int | None = None) -> bool:
    """Atomically renew only if we still own the lease (Lua compare + PEXPIRE)."""
    ttl = int(ttl_ms if ttl_ms is not None else _s("AGENT_RUNTIME_LEASE_MS", 30000))
    try:
        result = await _redis().eval(_RENEW_LEASE_LUA, 1, keys.lease_key(task_id), token, ttl)
        return bool(result)
    except Exception as exc:  # noqa: BLE001 - a lost heartbeat must read as "not owned"
        logger.warning("租约续期失败（按失去租约处理, task=%s）: %s", task_id, exc)
        return False


async def release_lease(task_id: str, token: str) -> None:
    """Atomically delete the lease only if this token still owns it (Lua)."""
    try:
        await _redis().eval(_RELEASE_LEASE_LUA, 1, keys.lease_key(task_id), token)
    except Exception as exc:  # noqa: BLE001
        logger.debug("租约释放失败（TTL 兜底）: %s", exc)


async def lease_exists(task_id: str) -> bool:
    try:
        return bool(await _redis().exists(keys.lease_key(task_id)))
    except Exception as exc:  # noqa: BLE001
        # Fail closed for reconciliation: an unreadable lease means "assume
        # active" so a transient Redis error cannot trigger a duplicate run.
        logger.warning("租约存在性读取失败，按持有处理: %s", exc)
        return True


# ── Per-org execution slots ─────────────────────────────────────────────────


async def acquire_org_slot(organization_id: int, limit: int, *, ttl_seconds: int = 120) -> bool:
    """INCR + check; over limit rolls back and returns False.

    The counter carries a TTL renewed by every acquisition; a crashed worker's
    slot therefore disappears after ``ttl_seconds`` at the latest.  Release is
    a best-effort decrement (:func:`release_org_slot`).
    """
    if limit <= 0:
        return True
    key = keys.org_running_key(organization_id)
    try:
        client = _redis()
        value = int(await client.incr(key))
        await client.expire(key, max(int(ttl_seconds), 1))
        if value <= limit:
            return True
        await client.decr(key)
        return False
    except Exception as exc:  # noqa: BLE001
        raise RuntimeUnavailable(f"组织并发计数失败: {exc}") from exc


async def release_org_slot(organization_id: int) -> None:
    key = keys.org_running_key(organization_id)
    try:
        client = _redis()
        value = int(await client.get(key) or 0)
        if value > 0:
            await client.decr(key)
    except Exception as exc:  # noqa: BLE001
        logger.debug("组织并发计数释放失败（TTL 兜底）: %s", exc)


async def renew_org_slot(organization_id: int, *, ttl_seconds: int) -> bool:
    """Keep a held org slot alive during a long run (heartbeat companion)."""
    try:
        return bool(
            await _redis().expire(keys.org_running_key(organization_id), max(int(ttl_seconds), 1))
        )
    except Exception:  # noqa: BLE001 - renewal failure is covered by TTL safety
        return False


async def org_slots_in_use(organization_id: int) -> int:
    try:
        raw = await _redis().get(keys.org_running_key(organization_id))
        return int(raw) if raw is not None else 0
    except Exception as exc:  # noqa: BLE001
        raise RuntimeUnavailable(f"组织并发计数读取失败: {exc}") from exc


__all__ = [
    "RuntimeUnavailable",
    "RuntimeConfigError",
    "TERMINAL_FIELD",
    "OWNER_MARKER_VALUE",
    "sanitize_run_config",
    "store_run_config",
    "load_run_config",
    "mark_queue_owned",
    "is_queue_owned",
    "revoke_queue_ownership",
    "config_exists",
    "inline_lock_exists",
    "cleanup_terminal",
    "refresh_ownership_ttl",
    "enqueue_run",
    "ensure_group",
    "read_run",
    "reclaim_runs",
    "ack_run",
    "queue_depth",
    "publish_event",
    "stream_exists",
    "first_event_id",
    "read_events_after",
    "parse_stream_id",
    "acquire_lease",
    "lease_owned",
    "renew_lease",
    "release_lease",
    "lease_exists",
    "acquire_org_slot",
    "release_org_slot",
    "renew_org_slot",
    "org_slots_in_use",
]

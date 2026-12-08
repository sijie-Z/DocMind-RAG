"""Redis key builders for the durable Agent Runtime (batch 48).

All keys are parameterized by task id so a run's queue entry, config, event
stream and lease share one namespace.  ``agent:run:{id}:*`` must not collide
with the existing checkpoint keys (``agent:task:lock`` / ``agent:task:cancel``)
or the generic SSE ring buffer (``sse:buf:*``).
"""

from __future__ import annotations

from app.core.config import settings


def queue_key() -> str:
    return str(getattr(settings, "AGENT_RUNTIME_QUEUE_KEY", "agent:runs"))


def group_name() -> str:
    return str(getattr(settings, "AGENT_RUNTIME_GROUP", "agent-workers"))


def events_key(task_id: str) -> str:
    return f"agent:run:{task_id}:events"


def config_key(task_id: str) -> str:
    return f"agent:run:{task_id}:config"


def owner_key(task_id: str) -> str:
    """Explicit queue-ownership marker (only queue-created runs have it)."""
    return f"agent:run:{task_id}:owner"


def lease_key(task_id: str) -> str:
    return f"agent:run:{task_id}:lease"


def inline_lock_key(task_id: str) -> str:
    """Checkpoint resume lock (inline/HITL ownership), owned by checkpoint.py."""
    return f"agent:task:lock:{task_id}"


def org_running_key(organization_id: int) -> str:
    return f"agent:org:{organization_id}:running"


def consumer_name(worker_id: str) -> str:
    return f"agent-worker-{worker_id}"


__all__ = [
    "queue_key",
    "group_name",
    "events_key",
    "config_key",
    "owner_key",
    "lease_key",
    "inline_lock_key",
    "org_running_key",
    "consumer_name",
]

"""Durable Agent Runtime — queue + worker + lease + event replay (batch 48/53).

Modules:

- :mod:`app.agent.runtime.store`   — Redis Streams/keys operations (no DB)
- :mod:`app.agent.runtime.claim`   — conditional DB state claims (CAS)
- :mod:`app.agent.runtime.follower`— SSE follower/replay over the per-run stream
- :mod:`app.agent.runtime.reconcile` — startup/periodic requeue of orphaned runs
- :mod:`app.agent.runtime.queue_resume` — HITL/manual continuation re-arm

Design constraints (see ``_scratch/orchestration/ARCHITECTURE_CHARTER.md``):

- Reuses ``agent_tasks``; no schema migration.
- ``AGENT_RUNTIME_MODE=inline`` (default) leaves every existing code path
  byte-compatible; queue mode is opt-in.
- Batch 53: WAITING_APPROVAL / WAITING_PLAN_APPROVAL are non-terminal durable
  states.  The decision endpoint CAS-transitions the run, re-arms queue
  ownership + config and enqueues an explicit ``approval_resume`` delivery; the
  worker resumes with its normal lease/fence path.  Queue mode never executes a
  post-approval continuation inline.  Inline mode keeps the legacy inline resume.
"""

from __future__ import annotations

import logging

from app.core.config import settings

logger = logging.getLogger(__name__)

VALID_RUNTIME_MODES = ("inline", "queue")
VALID_OVER_LIMIT_POLICIES = ("wait", "reject")


def runtime_mode() -> str:
    """Effective runtime mode; unknown/invalid values safely fall back to inline.

    The settings field is a plain string (see config/base.py), but env patches
    and older config files can still surface arbitrary values.  A typo must never
    silently move production traffic onto the queue path.
    """
    raw = getattr(settings, "AGENT_RUNTIME_MODE", "inline")
    mode = str(raw or "inline").strip().lower()
    if mode in VALID_RUNTIME_MODES:
        return mode
    logger.warning("AGENT_RUNTIME_MODE 非法值 %r，安全回退 inline", raw)
    return "inline"


def over_limit_policy() -> str:
    """Effective per-org over-limit policy (invalid ⇒ wait, with a warning)."""
    raw = getattr(settings, "AGENT_RUNTIME_OVER_LIMIT_POLICY", "wait")
    policy = str(raw or "wait").strip().lower()
    if policy in VALID_OVER_LIMIT_POLICIES:
        return policy
    logger.warning("AGENT_RUNTIME_OVER_LIMIT_POLICY 非法值 %r，安全回退 wait", raw)
    return "wait"


__all__ = [
    "runtime_mode",
    "over_limit_policy",
    "VALID_RUNTIME_MODES",
    "VALID_OVER_LIMIT_POLICIES",
]

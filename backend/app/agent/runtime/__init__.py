"""Durable Agent Runtime — queue + worker + lease + event replay (batch 48).

Modules:

- :mod:`app.agent.runtime.store`   — Redis Streams/keys operations (no DB)
- :mod:`app.agent.runtime.claim`   — conditional DB state claims (CAS)
- :mod:`app.agent.runtime.follower`— SSE follower/replay over the per-run stream
- :mod:`app.agent.runtime.reconcile` — startup/periodic requeue of orphaned runs

Design constraints (see ``_scratch/batch48_design_probe.md``):

- Reuses ``agent_tasks``; no schema migration.
- ``AGENT_RUNTIME_MODE=inline`` (default) leaves every existing code path
  byte-compatible; queue mode is opt-in.
- Queue mode covers ordinary runs. HITL pauses are set by the existing PER loop
  and resumed through the existing inline approval/resume endpoints — queue mode
  does not re-claim post-approval runs in this batch.
"""

from __future__ import annotations

import logging

from app.core.config import settings

logger = logging.getLogger(__name__)

VALID_RUNTIME_MODES = ("inline", "queue")


def runtime_mode() -> str:
    """Effective runtime mode; unknown/invalid values safely fall back to inline.

    The settings field is a ``Literal``, but env patches/tests and older config
    files can still surface arbitrary strings.  A typo must never silently move
    production traffic onto the queue path.
    """
    raw = getattr(settings, "AGENT_RUNTIME_MODE", "inline")
    mode = str(raw or "inline").strip().lower()
    if mode in VALID_RUNTIME_MODES:
        return mode
    logger.warning("AGENT_RUNTIME_MODE 非法值 %r，安全回退 inline", raw)
    return "inline"


__all__ = ["runtime_mode", "VALID_RUNTIME_MODES"]

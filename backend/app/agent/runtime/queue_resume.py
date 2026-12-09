"""Queue-mode continuation handoff (batch 53).

HITL pause is a first-class non-terminal Run state.  When a human answers an
approval/plan-approval (or explicitly resumes a crashed run) in queue mode, the
API must **not** execute the continuation inline: it re-establishes the run's
queue ownership + whitelisted run config from the durable DB snapshot and
enqueues an explicit continuation delivery.  A worker then claims it with its
normal lease/fence/concurrency controls.

The run config written here is a reconstruction, not the original request:
``query``/``user_id``/``organization_id`` come from the task row, ``config`` and
``history`` from the checkpoint envelope.  API keys and per-request secrets never
enter Redis (``store.sanitize_run_config`` remains the only writer path).
"""

from __future__ import annotations

import logging
from typing import Any

from app.agent.runtime import store
from app.core.log_safety import log_safe
from app.models.agent_task import AgentTask

logger = logging.getLogger(__name__)


def build_continuation_config(
    task: AgentTask,
    payload: dict[str, Any] | None,
    *,
    request_id: str | None = None,
    fallback: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build the whitelist-shaped run config for a resumed execution.

    ``payload`` is the checkpoint envelope returned by
    :func:`app.agent.checkpoint.load_for_resume` (``None`` = missing/corrupt
    snapshot: the resumed loop degrades to fresh planning, config defaults).
    ``fallback`` is the still-retained original Redis run config; it supplies
    the fields a snapshot never stores (referenced documents) and preserves the
    original config/history when a manual resume has no checkpoint (F4).
    """
    envelope = payload if isinstance(payload, dict) else {}
    existing = fallback if isinstance(fallback, dict) else {}

    raw_config = envelope.get("config")
    if not isinstance(raw_config, dict) or not raw_config:
        raw_config = existing.get("config")
    config = raw_config if isinstance(raw_config, dict) else {}

    raw_history = envelope.get("history")
    if not isinstance(raw_history, list) or not raw_history:
        raw_history = existing.get("history")
    history = raw_history if isinstance(raw_history, list) else []

    raw_refs = existing.get("referenced_document_ids")
    refs = raw_refs if isinstance(raw_refs, list) else []

    session_id = (
        envelope.get("session_id")
        or existing.get("session_id")
        or getattr(task, "session_id", None)
    )
    return {
        "query": task.query,
        "history": history,
        "session_id": session_id,
        "config": config,
        # A checkpoint never stores explicit @-references; preserve them from
        # the retained original run config (otherwise a resume silently drops
        # the user's referenced documents).
        "referenced_document_ids": refs,
        "request_id": request_id or existing.get("request_id"),
        "user_id": int(task.user_id),
        "organization_id": int(task.organization_id) if task.organization_id is not None else None,
    }


async def arm_continuation(
    task: AgentTask,
    payload: dict[str, Any] | None,
    *,
    claim_kind: str,
    request_id: str | None = None,
) -> str:
    """Write config + ownership, then enqueue one continuation delivery.

    Ordering matters for crash recovery: ownership/config are written **before**
    the queue entry, so a crash between this call and enqueue leaves a
    queue-owned RUNNING/PENDING row that the periodic reconciler requeues.
    Returns the queue entry id.
    """
    try:
        fallback = await store.load_run_config(task.id)
    except store.RuntimeConfigError:
        # Missing/corrupt original config: the snapshot/task defaults are the
        # only source (honest degradation, same as a missing checkpoint).
        fallback = None
    cfg = build_continuation_config(task, payload, request_id=request_id, fallback=fallback)
    await store.store_run_config(task.id, cfg)
    await store.mark_queue_owned(task.id)
    entry_id = await store.enqueue_run(task.id, claim_kind=claim_kind)
    logger.info(
        "queue continuation armed (task=%s, kind=%s, entry=%s)",
        log_safe(task.id),
        claim_kind,
        log_safe(entry_id),
    )
    return entry_id


__all__ = ["arm_continuation", "build_continuation_config"]

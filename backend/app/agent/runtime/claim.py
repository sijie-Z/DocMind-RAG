"""Conditional DB claims for queue-mode runs (no new migration).

The lease answers "who is allowed to execute", but the DB state machine remains
the authoritative arbiter of "is this run claimable".  Every claim is an atomic
``UPDATE ... WHERE status = <expected>`` (CAS): two workers racing the same
delivery, or a duplicate queue entry, can never both win.

State flows (existing edges only):

- fresh:      ``PENDING → RUNNING``
- recovery:   ``RUNNING → FAILED (runtime_lease_expired) → RUNNING``, retry+1
- explicit:   ``RUNNING`` stays ``RUNNING`` for a server-issued
  ``approval_resume`` / ``manual_resume`` delivery (batch 53).  The decision or
  resume endpoint already performed the CAS; treating it as a stale lease would
  burn the crash-retry budget and stamp a misleading ``runtime_lease_expired``.
- post-crash: ``FAILED (runtime_lease_expired) → RUNNING`` (no extra retry bump)
- exhausted:  stay ``FAILED`` once ``retry_count >= AGENT_RUNTIME_MAX_ATTEMPTS``

HITL pause states (WAITING_*) are never claimed directly: the approval decision
CAS-transitions them to RUNNING and re-enqueues an explicit resume (batch 53).
Terminal states are never claimed.
"""

from __future__ import annotations

import contextlib
import logging
from dataclasses import dataclass

from sqlalchemy import select, update
from sqlalchemy.orm import defer

from app.core.database import AsyncSessionLocal
from app.core.prometheus import AGENT_LEASE_EXPIRY_TOTAL
from app.models.agent_task import AgentTask, TaskStatus

logger = logging.getLogger(__name__)

LEASE_EXPIRED_ERROR_TYPE = "runtime_lease_expired"

_RESUMABLE_STATES = frozenset({TaskStatus.FAILED})


@dataclass(frozen=True)
class ClaimOutcome:
    """Result of a conditional claim attempt."""

    claimed: bool
    resume: bool = False
    reason: str = ""
    task_state: str = ""

    @classmethod
    def skip(cls, reason: str, state: TaskStatus | None = None) -> ClaimOutcome:
        return cls(
            claimed=False,
            reason=reason,
            task_state=state.value if state is not None else "",
        )


async def _load_row(db, task_id: str) -> AgentTask | None:
    return await db.get(AgentTask, task_id, options=[defer(AgentTask.context_snapshot)])


async def _reload_status(db, task_id: str) -> AgentTask | None:
    db.expire_all()
    return await _load_row(db, task_id)


async def claim_for_execution(
    task_id: str, *, max_attempts: int, clean_resume: bool = False
) -> ClaimOutcome:
    """Try to claim one run for execution.

    Returns ``claimed=True`` with ``resume=True`` when the caller must run the
    checkpoint-resume path (snapshot payload), or ``resume=False`` for a fresh
    run.  ``claimed=False`` means: do not execute; ``reason`` explains why and
    ``task_state`` carries the DB state for an honest terminal seal.

    ``clean_resume`` is set only for server-issued continuation deliveries
    (``claim_kind`` in :data:`store.CLEAN_RESUME_KINDS`).  The endpoint already
    CAS-transitioned the row to RUNNING; this call verifies the state with a
    no-op conditional update and returns a resume outcome without touching the
    crash-retry budget or ``last_error``.
    """
    async with AsyncSessionLocal() as db:
        task = await _load_row(db, task_id)
        if task is None:
            return ClaimOutcome.skip("not_found")

        if task.status == TaskStatus.PENDING:
            result = await db.execute(
                update(AgentTask)
                .where(
                    AgentTask.id == task_id,
                    AgentTask.status == TaskStatus.PENDING,
                )
                .values(status=TaskStatus.RUNNING)
            )
            await db.commit()
            if result.rowcount == 1:
                return ClaimOutcome(claimed=True, resume=False)
            task = await _reload_status(db, task_id)
            if task is None:
                return ClaimOutcome.skip("not_found")
            return ClaimOutcome.skip("state_changed", task.status)

        if task.status == TaskStatus.RUNNING:
            if clean_resume:
                # MySQL's default affected-rows semantics report 0 for a no-op
                # UPDATE, so a ``SET status=RUNNING`` CAS would falsely lose.
                # Verify under a row lock instead: the delivery holds the
                # runtime lease, and competing transitions out of RUNNING need
                # either inline ownership (checked before claiming) or the
                # terminal write of this same lease holder.
                current = (
                    await db.execute(
                        select(AgentTask.status).where(AgentTask.id == task_id).with_for_update()
                    )
                ).scalar_one_or_none()
                await db.commit()
                if current == TaskStatus.RUNNING:
                    return ClaimOutcome(claimed=True, resume=True, reason="explicit_resume")
                if current is None:
                    return ClaimOutcome.skip("not_found")
                return ClaimOutcome.skip("state_changed", current)
            # Stale RUNNING delivery (no lease was acquired by anyone else —
            # the worker checked the lease before claiming).  Move it through
            # the existing retry edge; the CAS picks a single winner.
            result = await db.execute(
                update(AgentTask)
                .where(
                    AgentTask.id == task_id,
                    AgentTask.status == TaskStatus.RUNNING,
                )
                .values(
                    status=TaskStatus.FAILED,
                    retry_count=AgentTask.retry_count + 1,
                    last_error="租约过期：执行 worker 未能续租，任务被重新领取",
                    last_error_type=LEASE_EXPIRED_ERROR_TYPE,
                )
            )
            await db.commit()
            if result.rowcount != 1:
                task = await _reload_status(db, task_id)
                if task is None:
                    return ClaimOutcome.skip("not_found")
                return ClaimOutcome.skip("state_changed", task.status)
            with contextlib.suppress(Exception):
                AGENT_LEASE_EXPIRY_TOTAL.inc()
            row = (
                await db.execute(select(AgentTask.retry_count).where(AgentTask.id == task_id))
            ).scalar_one_or_none()
            if row is not None and int(row) >= max_attempts:
                logger.warning(
                    "任务 %s 重试额度已尽（retry=%s/%s），停留 FAILED",
                    task_id,
                    row,
                    max_attempts,
                )
                return ClaimOutcome.skip("retry_exhausted", TaskStatus.FAILED)
            return await _promote_failed_to_running(db, task_id)

        if task.status in _RESUMABLE_STATES:
            # Only lease-expiry leftovers are auto-resumed.  A genuine run
            # failure must go through the explicit resume API (no silent retry).
            if task.last_error_type != LEASE_EXPIRED_ERROR_TYPE:
                return ClaimOutcome.skip("failed_not_retryable", task.status)
            if int(task.retry_count or 0) >= max_attempts:
                return ClaimOutcome.skip("retry_exhausted", task.status)
            return await _promote_failed_to_running(db, task_id)

        return ClaimOutcome.skip("not_claimable", task.status)


async def _promote_failed_to_running(db, task_id: str) -> ClaimOutcome:
    result = await db.execute(
        update(AgentTask)
        .where(AgentTask.id == task_id, AgentTask.status == TaskStatus.FAILED)
        .values(status=TaskStatus.RUNNING)
    )
    await db.commit()
    if result.rowcount != 1:
        task = await _reload_status(db, task_id)
        if task is None:
            return ClaimOutcome.skip("not_found")
        return ClaimOutcome.skip("state_changed", task.status)
    return ClaimOutcome(claimed=True, resume=True)


async def promote_pending_to_running(task_id: str) -> bool:
    """CAS ``PENDING → RUNNING`` for pre-execution failure paths.

    PENDING→FAILED is intentionally not a legal state-machine edge, so a policy
    rejection that happens before the normal claim must first acquire the row
    through PENDING→RUNNING.  Returns False when another actor won the row (in
    which case the caller must not touch it).
    """
    async with AsyncSessionLocal() as db:
        result = await db.execute(
            update(AgentTask)
            .where(AgentTask.id == task_id, AgentTask.status == TaskStatus.PENDING)
            .values(status=TaskStatus.RUNNING)
        )
        await db.commit()
        return result.rowcount == 1


async def read_task_state(task_id: str) -> str | None:
    """Current DB state value (string) or None when the row is gone."""
    async with AsyncSessionLocal() as db:
        status = (
            await db.execute(select(AgentTask.status).where(AgentTask.id == task_id))
        ).scalar_one_or_none()
    if status is None:
        return None
    return status.value if isinstance(status, TaskStatus) else str(status)


async def read_task_org_id(task_id: str) -> int | None:
    """Organization id for per-org concurrency accounting (None = row gone/absent)."""
    async with AsyncSessionLocal() as db:
        return (
            await db.execute(select(AgentTask.organization_id).where(AgentTask.id == task_id))
        ).scalar_one_or_none()


async def read_task_created_at(task_id: str):
    """Row creation time (naive UTC) or None when the row is gone.

    Used by the ownership-expiry sweep/delivery path to distinguish a genuinely
    expired queue task from a fresh spurious delivery.
    """
    async with AsyncSessionLocal() as db:
        return (
            await db.execute(select(AgentTask.created_at).where(AgentTask.id == task_id))
        ).scalar_one_or_none()


__all__ = [
    "ClaimOutcome",
    "claim_for_execution",
    "promote_pending_to_running",
    "read_task_state",
    "read_task_created_at",
    "read_task_org_id",
    "LEASE_EXPIRED_ERROR_TYPE",
]

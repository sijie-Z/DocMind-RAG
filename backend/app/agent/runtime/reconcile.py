"""Startup / periodic reconciliation for orphaned queue-mode runs.

Recovery sources (no double execution):

- ``PENDING`` rows — the enqueue may have been lost (API crash between DB
  commit and XADD, Redis failover, stream trim).  Re-enqueueing is idempotent:
  a duplicate delivery loses the DB claim CAS or the lease.
- ``RUNNING`` rows without a lease — the worker died without writing a terminal
  state.  Re-enqueued as ``claim_kind=resume``; the claim path moves
  RUNNING→FAILED→RUNNING and the PER loop resumes from the last checkpoint.
- ``FAILED`` rows whose last error is ``runtime_lease_expired`` and whose retry
  budget is not exhausted — a crash between the two CAS steps of the claim.

Leases are checked fail-closed (Redis unreadable ⇒ assume active) so a
transient Redis error cannot trigger a duplicate run.
"""

from __future__ import annotations

import logging
from datetime import datetime

from sqlalchemy import or_, select

from app.agent.runtime import claim as runtime_claim
from app.agent.runtime import store
from app.core.config import settings
from app.core.database import AsyncSessionLocal
from app.models.agent_task import AgentTask, TaskStatus

logger = logging.getLogger(__name__)


async def reconcile_orphans(*, batch: int | None = None) -> dict[str, int]:
    """Scan DB for orphaned runs and re-enqueue them.

    Returns counters ``{pending, running, failed, skipped, errors}`` for logs and
    tests.  Raises :class:`store.RuntimeUnavailable` if the queue is unusable
    (the worker cannot operate without Redis).
    """
    limit = int(batch if batch is not None else getattr(settings, "AGENT_RUNTIME_RECONCILE_BATCH", 200))
    max_attempts = int(getattr(settings, "AGENT_RUNTIME_MAX_ATTEMPTS", 2))
    counters = {"pending": 0, "running": 0, "failed": 0, "skipped": 0, "errors": 0}
    now = datetime.utcnow()

    async with AsyncSessionLocal() as db:
        rows = (
            (
                await db.execute(
                    select(
                        AgentTask.id,
                        AgentTask.status,
                        AgentTask.retry_count,
                        AgentTask.last_error_type,
                    )
                    .where(
                        AgentTask.status.in_(
                            [TaskStatus.PENDING, TaskStatus.RUNNING, TaskStatus.FAILED]
                        ),
                        or_(AgentTask.expires_at.is_(None), AgentTask.expires_at > now),
                    )
                    .order_by(AgentTask.created_at.asc())
                    .limit(limit)
                )
            )
            .all()
        )

    for task_id, status, retry_count, error_type in rows:
        try:
            if status == TaskStatus.PENDING:
                await store.enqueue_run(task_id, claim_kind="fresh")
                counters["pending"] += 1
            elif status == TaskStatus.RUNNING:
                if await store.lease_exists(task_id):
                    counters["skipped"] += 1
                    continue
                await store.enqueue_run(task_id, claim_kind="resume")
                counters["running"] += 1
            elif (
                status == TaskStatus.FAILED
                and error_type == runtime_claim.LEASE_EXPIRED_ERROR_TYPE
                and int(retry_count or 0) < max_attempts
            ):
                await store.enqueue_run(task_id, claim_kind="resume")
                counters["failed"] += 1
            else:
                counters["skipped"] += 1
        except store.RuntimeUnavailable:
            raise
        except Exception as exc:  # noqa: BLE001 - one bad row must not stop the sweep
            counters["errors"] += 1
            logger.warning("对账重投失败（task=%s）: %s", task_id, exc)

    if any(counters[key] for key in ("pending", "running", "failed", "errors")):
        logger.info("Agent Runtime 对账: %s", counters)
    return counters


__all__ = ["reconcile_orphans"]

"""Startup / periodic reconciliation for orphaned queue-mode runs.

Ownership (batch 48 review B-1): **only queue-created runs are reconcilable**.
A run is queue-owned iff its explicit Redis marker ``agent:run:{id}:owner`` and
its run config both exist.  Inline chat runs, HITL pauses, manual resume,
scheduler and fork rows have no marker and are never re-enqueued.  Rows whose
checkpoint resume lock (``agent:task:lock:{id}``) is held are skipped too — an
inline owner is active.  Rows with a ready final snapshot are not requeued.

Starvation (review B-2): the sweep uses **id-keyed pagination** over bounded
scopes instead of ``ORDER BY created_at LIMIT batch``:

- scope A: PENDING / RUNNING (fresh + crashed orphans)
- scope B: FAILED with ``runtime_lease_expired`` and retry budget left

Old FAILED rows can therefore never crowd a newer PENDING/RUNNING orphan out
of the scan.  Each scope walks every page up to ``RECONCILE_MAX_ROWS``.

Recovery sources (no double execution):

- ``PENDING`` queue-owned rows — enqueue was lost (API crash, Redis failover).
- ``RUNNING`` queue-owned rows without a lease — worker died; requeued as
  ``claim_kind=resume`` (claim moves RUNNING→FAILED→RUNNING, then checkpoint
  resume continues).
- ``FAILED(runtime_lease_expired)`` — crash between the claim's two CAS steps.

Leases are checked fail-closed (Redis unreadable ⇒ assume active).
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from datetime import datetime
from typing import Any

from sqlalchemy import and_, or_, select

from app.agent import checkpoint
from app.agent.runtime import claim as runtime_claim
from app.agent.runtime import store
from app.core.config import settings
from app.core.database import AsyncSessionLocal
from app.models.agent_task import AgentTask, TaskStatus

logger = logging.getLogger(__name__)


def _s(name: str, default: Any) -> Any:
    return getattr(settings, name, default)


async def _scan_scope(
    statuses: list[TaskStatus],
    *,
    batch: int,
    max_rows: int,
    extra_condition=None,
) -> AsyncIterator[tuple[str, TaskStatus, int | None, str | None]]:
    """Yield (id, status, retry_count, last_error_type) with id keyset paging."""
    last_id = ""
    scanned = 0
    while scanned < max_rows:
        conditions = [AgentTask.status.in_(statuses), AgentTask.id > last_id]
        if extra_condition is not None:
            conditions.append(extra_condition)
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
                        .where(*conditions)
                        .order_by(AgentTask.id.asc())
                        .limit(batch)
                    )
                )
                .all()
            )
        if not rows:
            return
        for row in rows:
            yield row
        scanned += len(rows)
        last_id = str(rows[-1][0])
        if len(rows) < batch:
            return
    logger.warning(
        "Agent Runtime 对账达到单轮扫描上限 %d（存在更多待扫描行，下一轮继续）",
        max_rows,
    )


async def _requeue_owned_row(
    task_id: str,
    status: TaskStatus,
    retry_count: int | None,
    counters: dict[str, int],
    *,
    max_attempts: int,
) -> None:
    """Re-enqueue one row iff it is queue-owned, unlocked and recoverable."""
    if await store.inline_lock_exists(task_id):
        counters["skipped_locked"] += 1
        return
    if not await store.is_queue_owned(task_id):
        counters["skipped_unowned"] += 1
        return
    if not await store.config_exists(task_id):
        counters["skipped_config"] += 1
        return

    if status == TaskStatus.PENDING:
        await store.enqueue_run(task_id, claim_kind="fresh")
        counters["pending"] += 1
        return
    if status == TaskStatus.RUNNING:
        if await store.lease_exists(task_id):
            counters["skipped_active"] += 1
            return
        if await checkpoint.read_final_delivery_state(task_id) is True:
            # Answer already committed (ready snapshot); never replay tools.
            counters["skipped_ready"] += 1
            return
        await store.enqueue_run(task_id, claim_kind="resume")
        counters["running"] += 1
        return
    # FAILED(lease-expired) crash leftovers.
    if int(retry_count or 0) >= max_attempts:
        counters["skipped_exhausted"] += 1
        return
    await store.enqueue_run(task_id, claim_kind="resume")
    counters["failed"] += 1


async def reconcile_orphans(
    *, batch: int | None = None, max_rows: int | None = None
) -> dict[str, int]:
    """Scan both bounded scopes and re-enqueue queue-owned orphaned runs.

    Returns counters for logs/tests.  Raises :class:`store.RuntimeUnavailable`
    if the queue/ownership store is unusable (the worker cannot operate without
    Redis and will retry).
    """
    page = int(batch if batch is not None else _s("AGENT_RUNTIME_RECONCILE_BATCH", 200))
    limit = int(
        max_rows if max_rows is not None else _s("AGENT_RUNTIME_RECONCILE_MAX_ROWS", 5000)
    )
    max_attempts = int(_s("AGENT_RUNTIME_MAX_ATTEMPTS", 2))
    counters = {
        "pending": 0,
        "running": 0,
        "failed": 0,
        "skipped": 0,
        "skipped_locked": 0,
        "skipped_unowned": 0,
        "skipped_config": 0,
        "skipped_active": 0,
        "skipped_ready": 0,
        "skipped_exhausted": 0,
        "errors": 0,
    }
    # The DB expiry filter requires a naive UTC boundary (column is naive UTC).
    now = datetime.utcnow()
    not_expired = or_(AgentTask.expires_at.is_(None), AgentTask.expires_at > now)

    scopes = [
        ([TaskStatus.PENDING, TaskStatus.RUNNING], not_expired),
        (
            [TaskStatus.FAILED],
            and_(
                AgentTask.last_error_type == runtime_claim.LEASE_EXPIRED_ERROR_TYPE,
                not_expired,
            ),
        ),
    ]
    for statuses, extra in scopes:
        async for task_id, status, retry_count, _error_type in _scan_scope(
            statuses, batch=page, max_rows=limit, extra_condition=extra
        ):
            try:
                await _requeue_owned_row(
                    task_id,
                    status,
                    retry_count,
                    counters,
                    max_attempts=max_attempts,
                )
            except store.RuntimeUnavailable:
                raise
            except Exception as exc:  # noqa: BLE001 - one bad row must not stop the sweep
                counters["errors"] += 1
                logger.warning("对账重投失败（task=%s）: %s", task_id, exc)

    counters["skipped"] = (
        counters["skipped_locked"]
        + counters["skipped_unowned"]
        + counters["skipped_config"]
        + counters["skipped_active"]
        + counters["skipped_ready"]
        + counters["skipped_exhausted"]
    )
    if any(
        counters[key]
        for key in ("pending", "running", "failed", "errors", "skipped_locked")
    ):
        logger.info("Agent Runtime 对账: %s", counters)
    return counters


__all__ = ["reconcile_orphans"]

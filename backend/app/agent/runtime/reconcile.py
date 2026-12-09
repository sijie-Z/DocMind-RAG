"""Startup / periodic reconciliation for orphaned queue-mode runs.

Ownership (batch 48 review B-1): **only queue-created runs are reconcilable**.
A run is queue-owned iff its explicit Redis marker ``agent:run:{id}:owner`` and
its run config both exist.  Inline chat runs, manual resume, scheduler and fork
rows have no marker and are never re-enqueued.  HITL pauses (WAITING_*) are
queue-owned and keep their marker/config (batch 53), but are **not** in the
reconcile scopes: their continuation is re-armed by the approval/plan-approval
endpoint, which CASes the decision first.  Rows whose checkpoint resume lock
(``agent:task:lock:{id}``) is held are skipped too — an inline owner is active.
Rows with a ready final snapshot are not requeued.

Starvation (review B-2): the sweep uses **id-keyed pagination** over bounded
scopes instead of ``ORDER BY created_at LIMIT batch``:

- scope A: PENDING / RUNNING (fresh + crashed orphans)
- scope B: FAILED with ``runtime_lease_expired`` and retry budget left

Old FAILED rows can therefore never crowd a newer PENDING/RUNNING orphan out
of the scan.  Each scope walks every page up to ``RECONCILE_MAX_ROWS``.

Recovery sources (no double execution):

- ``PENDING`` queue-owned rows — enqueue was lost (API crash, Redis failover).
  Rows with config but no marker are a legacy crash window; config is treated as
  queue-creation evidence and ownership is re-established before enqueueing.
- ``RUNNING`` queue-owned rows without a lease — worker died; requeued as
  ``claim_kind=resume`` (claim moves RUNNING→FAILED→RUNNING, then checkpoint
  resume continues).  A ready final snapshot is converged to COMPLETED (with a
  terminal event + notification) instead of leaving the row RUNNING forever.
  A RUNNING row with config but no owner marker is the batch-53 decision/arm
  crash window: config is treated as queue-creation evidence and ownership is
  re-established before requeueing.
- ``FAILED(runtime_lease_expired)`` — crash between the claim's two CAS steps.
- Ownership expiry sweep — old PENDING/RUNNING rows whose config **and** owner
  TTL expired are failed with ``runtime_ownership_expired`` (bounded, id-keyed,
  skips inline-locked rows), instead of being skipped as "unowned" forever.

Leases are checked fail-closed (Redis unreadable ⇒ assume active).
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import and_, or_, select

from app.agent import checkpoint
from app.agent.runtime import claim as runtime_claim
from app.agent.runtime import store
from app.core.config import settings
from app.core.database import AsyncSessionLocal
from app.core.prometheus import AGENT_RECONCILE_TOTAL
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
            ).all()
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


async def _publish_terminal(task_id: str, state: str) -> None:
    try:
        await store.publish_event(
            task_id,
            "done",
            {
                "type": "done",
                "content": "",
                "task_id": task_id,
                "task_state": state,
            },
            terminal=True,
        )
    except store.RuntimeUnavailable as exc:
        logger.warning("对账终态事件发布失败（task=%s）: %s", task_id, exc)
    await store.cleanup_terminal(task_id)


async def _notify_terminal(task_id: str, state: TaskStatus, *, error: str | None = None) -> None:
    try:
        from app.agent.service import notify_task_terminal

        await notify_task_terminal(task_id, state, error=error)
    except Exception as exc:  # noqa: BLE001 - notification is best-effort
        logger.debug("对账终态通知失败（task=%s）: %s", task_id, exc)


async def _converge_ready(task_id: str, counters: dict[str, int]) -> None:
    """RUNNING + ready final snapshot: complete it without replaying tools.

    The answer is already durably committed; leaving the row RUNNING forever
    (previous ``skipped_ready``) is a lie.  Mark COMPLETED, publish one terminal
    event (so any follower ends) and notify.
    """
    ok = await checkpoint.mark_terminal(task_id, TaskStatus.COMPLETED)
    if not ok:
        counters["skipped_ready"] += 1
        return
    await _publish_terminal(task_id, "completed")
    await _notify_terminal(task_id, TaskStatus.COMPLETED)
    counters["completed_ready"] += 1


async def _fail_ownership_expired(
    task_id: str, status: TaskStatus, counters: dict[str, int]
) -> None:
    """Old PENDING/RUNNING row with no owner/config and no inline lock.

    Ownership TTL expiry used to leave these rows skipped as "unowned" forever.
    Converge honestly to FAILED (``runtime_ownership_expired``) + terminal event.
    """
    if status == TaskStatus.PENDING:
        # PENDING→FAILED is not a legal edge; acquire the row first.
        if not await runtime_claim.promote_pending_to_running(task_id):
            counters["sweep_skipped_changed"] += 1
            return
    ok = await checkpoint.mark_terminal(
        task_id,
        TaskStatus.FAILED,
        error="运行所有权已过期（config/owner TTL），任务无法继续执行",
        error_type="runtime_ownership_expired",
    )
    if not ok:
        counters["sweep_skipped_changed"] += 1
        return
    await _publish_terminal(task_id, "failed")
    await _notify_terminal(task_id, TaskStatus.FAILED, error="runtime_ownership_expired")
    counters["ownership_expired"] += 1


async def _sweep_expired_ownership(
    counters: dict[str, int],
    *,
    batch: int,
    max_rows: int,
    ttl_seconds: int,
    now: datetime,
) -> None:
    """Fail queue-owned rows whose config/owner TTL expired (bounded)."""
    cutoff = now - timedelta(seconds=max(int(ttl_seconds), 0))
    not_expired = or_(AgentTask.expires_at.is_(None), AgentTask.expires_at > now)
    condition = and_(AgentTask.created_at < cutoff, not_expired)
    async for task_id, status, _retry_count, _error_type in _scan_scope(
        [TaskStatus.PENDING, TaskStatus.RUNNING],
        batch=batch,
        max_rows=max_rows,
        extra_condition=condition,
    ):
        try:
            if await store.inline_lock_exists(task_id):
                counters["sweep_skipped_locked"] += 1
                continue
            if await store.lease_exists(task_id):
                # An active worker lease outranks age: a >TTL live run must not
                # be failed while it is still executing (fail-closed read).
                counters["sweep_skipped_lease"] += 1
                continue
            if await checkpoint.is_fork_clone(task_id):
                # issue #499 fork clones: PENDING without queue ownership is
                # legitimate and can live for TASK_EXPIRES_DAYS.
                counters["sweep_skipped_fork"] += 1
                continue
            if await store.is_queue_owned(task_id):
                continue  # active owner; the requeue scope handles it
            if await store.config_exists(task_id):
                continue  # config is queue-creation evidence; recovery scope handles it
            if await checkpoint.read_final_delivery_state(task_id) is True:
                # A ready answer outranks expired ownership: complete, don't fail.
                await _converge_ready(task_id, counters)
                continue
            await _fail_ownership_expired(task_id, status, counters)
        except store.RuntimeUnavailable:
            raise
        except Exception as exc:  # noqa: BLE001 - one bad row must not stop the sweep
            counters["errors"] += 1
            logger.warning("所有权过期清扫失败（task=%s）: %s", task_id, exc)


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
    owned = await store.is_queue_owned(task_id)
    config_present = await store.config_exists(task_id)

    if status == TaskStatus.PENDING:
        if not owned and config_present:
            # Crash-window recovery (residual 1): the queue API writes config +
            # owner before the DB row, but rows created by older builds could
            # still have config without a marker.  Config is queue-creation
            # evidence for PENDING rows (inline never persists PENDING), so
            # re-establish ownership and enqueue.
            try:
                await store.mark_queue_owned(task_id)
            except store.RuntimeUnavailable:
                raise
            owned = True
            counters["recovered_ownership"] += 1
        if not owned:
            counters["skipped_unowned"] += 1
            return
        if not config_present:
            counters["skipped_config"] += 1
            return
        await store.enqueue_run(task_id, claim_kind="fresh")
        counters["pending"] += 1
        return

    if status == TaskStatus.RUNNING:
        if not owned and config_present:
            # Batch 53 crash window: a queue-mode approval/resume writes the
            # reconstructed config before the ownership marker / queue entry.
            # Config is queue-creation evidence for RUNNING rows too (inline
            # runs never persist one), so recover ownership and requeue.
            try:
                await store.mark_queue_owned(task_id)
            except store.RuntimeUnavailable:
                raise
            owned = True
            counters["recovered_ownership"] += 1
        if not owned:
            counters["skipped_unowned"] += 1
            return
        if not config_present:
            counters["skipped_config"] += 1
            return
        if await store.lease_exists(task_id):
            counters["skipped_active"] += 1
            return
        if await checkpoint.read_final_delivery_state(task_id) is True:
            await _converge_ready(task_id, counters)
            return
        await store.enqueue_run(task_id, claim_kind="resume")
        counters["running"] += 1
        return

    # FAILED(lease-expired) crash leftovers.  Ownership evidence is mandatory
    # here too: unowned FAILED rows must not be re-enqueued (the worker delivery
    # path would otherwise run the expiry branch on them).
    if not owned:
        counters["skipped_unowned"] += 1
        return
    if not config_present:
        counters["skipped_config"] += 1
        return
    if int(retry_count or 0) >= max_attempts:
        counters["skipped_exhausted"] += 1
        return
    await store.enqueue_run(task_id, claim_kind="resume")
    counters["failed"] += 1


async def reconcile_orphans(
    *, batch: int | None = None, max_rows: int | None = None
) -> dict[str, int]:
    """Sweep expired ownership, then requeue queue-owned orphaned runs.

    Returns counters for logs/tests.  Raises :class:`store.RuntimeUnavailable`
    if the queue/ownership store is unusable (the worker cannot operate without
    Redis and will retry).
    """
    page = int(batch if batch is not None else _s("AGENT_RUNTIME_RECONCILE_BATCH", 200))
    limit = int(max_rows if max_rows is not None else _s("AGENT_RUNTIME_RECONCILE_MAX_ROWS", 5000))
    max_attempts = int(_s("AGENT_RUNTIME_MAX_ATTEMPTS", 2))
    ttl_seconds = int(_s("AGENT_RUNTIME_CONFIG_TTL_SECONDS", 86400))
    counters = {
        "pending": 0,
        "running": 0,
        "failed": 0,
        "completed_ready": 0,
        "ownership_expired": 0,
        "recovered_ownership": 0,
        "skipped": 0,
        "skipped_locked": 0,
        "skipped_unowned": 0,
        "skipped_config": 0,
        "skipped_active": 0,
        "skipped_ready": 0,
        "skipped_exhausted": 0,
        "sweep_skipped_locked": 0,
        "sweep_skipped_lease": 0,
        "sweep_skipped_fork": 0,
        "sweep_skipped_changed": 0,
        "errors": 0,
    }
    # The DB expiry filter requires a naive UTC boundary (column is naive UTC).
    now = datetime.utcnow()
    not_expired = or_(AgentTask.expires_at.is_(None), AgentTask.expires_at > now)

    # Residual 3 first: fail rows whose ownership evidence expired, so the
    # requeue scopes no longer see them as "unowned" leftovers.
    await _sweep_expired_ownership(
        counters,
        batch=page,
        max_rows=limit,
        ttl_seconds=ttl_seconds,
        now=now,
    )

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
        for key in (
            "pending",
            "running",
            "failed",
            "completed_ready",
            "ownership_expired",
            "recovered_ownership",
            "errors",
            "skipped_locked",
        )
    ):
        logger.info("Agent Runtime 对账: %s", counters)
    try:
        for action, count in counters.items():
            if action != "skipped" and count:
                AGENT_RECONCILE_TOTAL.labels(action=action).inc(count)
    except Exception:  # noqa: BLE001 - observability must not break reconciliation
        pass
    return counters


__all__ = ["reconcile_orphans"]

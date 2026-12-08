"""Durable Agent Runtime worker (batch 48).

Consumes ``agent:runs`` via a Redis Streams consumer group, executes each run
through the existing :class:`AgentService` / PER loop (no agent logic is copied),
publishes events to ``agent:run:{id}:events`` and seals one terminal event.

Guarantees (tested):

- one execution per task under normal operation (SET NX PX lease + atomic DB
  state CAS; duplicate deliveries lose one of the two);
- crash recovery: expired lease + stale RUNNING is reclaimed through the
  existing FAILED→RUNNING retry edge and resumed from the last checkpoint;
- stale workers cannot write terminal/snapshot state (checkpoint fence);
- cancellation converges to CANCELLED (worker observes the existing cancel
  flag at checkpoints);
- failures end in FAILED + terminal event (never a silent hang);
- per-worker semaphore + per-org Redis counter bound concurrency.

HITL boundary: approval / plan-approval pauses are set by the loop (existing
behavior); the worker seals the stream with ``task_state=waiting_*`` and exits.
Those runs are resumed by the existing inline approval/resume endpoints — queue
mode does not re-claim post-approval runs in this batch.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import logging
import os
import socket
import time
import uuid
from collections.abc import AsyncGenerator, Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from app.agent import checkpoint
from app.agent.config import AgentConfig
from app.agent.events import AgentEvent, FinalAnswerAccumulator
from app.agent.runtime import claim as runtime_claim
from app.agent.runtime import keys, store
from app.agent.runtime.reconcile import reconcile_orphans
from app.agent.service import agent_service
from app.core.config import settings
from app.core.database import AsyncSessionLocal
from app.core.error_mapping import public_agent_event_data, public_exception_message
from app.core.log_safety import log_safe
from app.models.agent_task import TaskStatus
from app.models.user import User
from app.services.llm_settings_service import resolve_for_user

logger = logging.getLogger(__name__)

RunAgentFn = Callable[..., AsyncGenerator[AgentEvent, None]]
ResolveLLMFn = Callable[[dict[str, Any]], Awaitable[tuple[Any, str | None]]]


class LeaseLost(RuntimeError):
    """This worker no longer owns the run lease; stop and write nothing."""


@dataclass(frozen=True)
class ExecuteResult:
    outcome: str
    task_state: str = ""


def new_worker_id() -> str:
    return f"{socket.gethostname()}-{os.getpid()}-{uuid.uuid4().hex[:6]}"


def _s(name: str, default: Any) -> Any:
    return getattr(settings, name, default)


async def _default_resolve_llm(cfg: dict[str, Any]) -> tuple[Any, str | None]:
    """Re-resolve the user's personal LLM settings inside the worker.

    API keys never enter Redis: the worker loads the user row and runs the same
    resolver as the HTTP path.  Any failure falls back to the server default.
    """
    try:
        async with AsyncSessionLocal() as db:
            user = await db.get(User, int(cfg["user_id"]))
            if user is None:
                return None, None
            resolution = await resolve_for_user(db, user)
            if getattr(resolution, "source", "") == "user":
                return (
                    getattr(resolution, "client", None),
                    getattr(resolution, "model", None),
                )
    except Exception as exc:  # noqa: BLE001 - fall back to the server default
        logger.warning(
            "worker 解析个人模型设置失败，回退服务端默认: %s", log_safe(exc)
        )
    return None, None


async def _default_run_agent(
    *,
    task_id: str,
    cfg: dict[str, Any],
    resume_payload: dict[str, Any] | None,
    fence: Callable[[], Awaitable[bool]],
    llm_client: Any = None,
    llm_model: str | None = None,
) -> AsyncGenerator[AgentEvent, None]:
    """Run the existing service path for a claimed task (fresh or resume)."""
    agent_config = AgentConfig.from_dict(cfg.get("config") or {})
    if resume_payload is not None:
        agen = agent_service.resume_chat(
            task_id,
            user_id=int(cfg["user_id"]),
            config=agent_config,
            claim=False,
            request_id=cfg.get("request_id"),
            llm_client=llm_client,
            llm_model=llm_model,
            fence=fence,
        )
    else:
        agen = agent_service.chat(
            query=str(cfg["query"]),
            history=cfg.get("history") or [],
            organization_id=int(cfg["organization_id"]),
            user_id=int(cfg["user_id"]),
            session_id=cfg.get("session_id"),
            config=agent_config,
            referenced_document_ids=cfg.get("referenced_document_ids") or None,
            request_id=cfg.get("request_id"),
            llm_client=llm_client,
            llm_model=llm_model,
            task_id=task_id,
            fence=fence,
        )
    async for event in agen:
        yield event


def _sse_task_state(state: str | None) -> str:
    """Map DB states onto the existing SSE done.task_state vocabulary."""
    if not state:
        return "failed"
    # REJECTED has no SSE vocabulary; the frontend treats unknown values as
    # completed, so map it to failed honestly (never claim success).
    return {"rejected": "failed", "abandoned": "cancelled", "running": "failed"}.get(
        state, state
    )


async def _publish(task_id: str, event: AgentEvent) -> None:
    try:
        await store.publish_event(task_id, event.type, public_agent_event_data(event))
    except store.RuntimeUnavailable as exc:
        # Observability channel failure must not kill a running agent; the
        # follower will fail honestly (SSE_RESUME_GONE) on reconnect.
        logger.warning(
            "run 事件发布失败（task=%s, type=%s）: %s",
            log_safe(task_id),
            event.type,
            log_safe(exc),
        )


async def _publish_error(task_id: str, exc: BaseException) -> None:
    message = public_exception_message(exc, None, generic="Agent 执行出错，请稍后重试")
    try:
        await store.publish_event(task_id, "error", {"type": "error", "content": message})
    except store.RuntimeUnavailable:
        logger.warning("worker 错误事件发布失败（task=%s）", log_safe(task_id))


async def _seal(
    task_id: str, state: str | None, *, acc: FinalAnswerAccumulator | None = None
) -> None:
    """Publish the single terminal-marked event that ends the SSE follower."""
    sse_state = _sse_task_state(state)
    data: dict[str, Any] = {
        "type": "done",
        "content": "",
        "task_id": task_id,
        "task_state": sse_state,
    }
    if sse_state == "completed" and acc is not None and not acc.blocked:
        answer = acc.answer
        if answer:
            data["final_answer"] = answer
    try:
        await store.publish_event(task_id, "done", data, terminal=True)
    except store.RuntimeUnavailable as exc:
        logger.warning("终态事件发布失败（task=%s）: %s", log_safe(task_id), log_safe(exc))


async def _requeue(task_id: str, claim_kind: str, delay: float | None) -> None:
    wait = float(
        delay
        if delay is not None
        else _s("AGENT_RUNTIME_REQUEUE_DELAY_SECONDS", 2.0)
    )
    if wait > 0:
        await asyncio.sleep(wait)
    try:
        await store.enqueue_run(task_id, claim_kind=claim_kind)
    except store.RuntimeUnavailable as exc:
        logger.error("重新入队失败（task=%s）: %s", log_safe(task_id), log_safe(exc))


async def _acquire_org_slot(
    organization_id: int | None,
    *,
    renew: Callable[[], Awaitable[bool]] | None = None,
) -> tuple[bool, str]:
    """Acquire an org execution slot; returns (ok, reason)."""
    if organization_id is None:
        return True, ""
    limit = int(_s("AGENT_RUNTIME_ORG_CONCURRENCY", 4))
    policy = str(_s("AGENT_RUNTIME_OVER_LIMIT_POLICY", "wait"))
    wait_seconds = float(_s("AGENT_RUNTIME_ORG_WAIT_SECONDS", 60))
    lease_seconds = max(int(_s("AGENT_RUNTIME_LEASE_MS", 30000)) // 1000, 1)
    deadline = time.monotonic() + max(wait_seconds, 0.0)
    while True:
        acquired = await store.acquire_org_slot(
            organization_id, limit, ttl_seconds=max(lease_seconds * 2, 60)
        )
        if acquired:
            return True, ""
        if policy == "reject":
            return False, "reject"
        if time.monotonic() >= deadline:
            return False, "timeout"
        await asyncio.sleep(min(0.5, max(wait_seconds, 0.01)))
        # We hold the run lease while waiting for an org slot; keep it alive so
        # a long wait cannot hand the run to a second worker.
        if renew is not None and not await renew():
            return False, "lease_lost"


async def _mark_failed(task_id: str, error: str, error_type: str) -> bool:
    return await checkpoint.mark_terminal(
        task_id,
        TaskStatus.FAILED,
        error=error[:2000],
        error_type=(error_type or "worker_error")[:50],
    )


async def execute_run(
    task_id: str,
    *,
    claim_kind: str = "fresh",
    worker_id: str,
    token: str | None = None,
    run_agent: RunAgentFn | None = None,
    resolve_llm: ResolveLLMFn | None = None,
    semaphore: asyncio.Semaphore | None = None,
    requeue_delay: float | None = None,
) -> ExecuteResult:
    """Claim and execute one queued run. Never raises for expected pathways."""
    token = token or f"{worker_id}:{uuid.uuid4().hex}"
    run_agent = run_agent or _default_run_agent
    resolve_llm = resolve_llm or _default_resolve_llm
    wait_seconds = float(_s("AGENT_RUNTIME_ORG_WAIT_SECONDS", 60))
    heartbeat = max(float(_s("AGENT_RUNTIME_HEARTBEAT_SECONDS", 10)), 0.05)
    max_attempts = int(_s("AGENT_RUNTIME_MAX_ATTEMPTS", 2))

    acquired_sem = False
    org_slot = False
    org_id: int | None = None
    lease = False
    checker: Callable[[], Awaitable[bool]] | None = None

    try:
        # 1) per-worker capacity
        if semaphore is not None:
            try:
                await asyncio.wait_for(semaphore.acquire(), timeout=max(wait_seconds, 0.01))
                acquired_sem = True
            except TimeoutError:
                await _requeue(task_id, claim_kind, requeue_delay)
                return ExecuteResult("requeued")

        # 2) row must still exist (org id needed for the per-org counter), then
        #    take the run lease **before** any claim/policy decision.  The lease
        #    is renewed while waiting for an org slot, so pre-claim decisions
        #    (including reject) are always lease-protected.
        state = await runtime_claim.read_task_state(task_id)
        if state is None:
            return ExecuteResult("skipped", "")
        org_id = await runtime_claim.read_task_org_id(task_id)
        lease = await store.acquire_lease(task_id, token)
        if not lease:
            return ExecuteResult("skipped_lease")
        # Every write from here on is lease-fenced (org reject FAILED, config
        # errors, cancel convergence, checkpoints, terminal state).
        checker = functools.partial(store.lease_owned, task_id, token)
        checkpoint.set_run_fence(task_id, checker)
        ok, reason = await _acquire_org_slot(
            org_id, renew=functools.partial(store.renew_lease, task_id, token)
        )
        if not ok:
            if reason == "reject":
                # PENDING→FAILED is not a legal edge: acquire the row first.
                if await runtime_claim.promote_pending_to_running(task_id):
                    await _mark_failed(
                        task_id,
                        "组织并发已达上限（AGENT_RUNTIME_OVER_LIMIT_POLICY=reject）",
                        "runtime_org_concurrency_limited",
                    )
                    state = await runtime_claim.read_task_state(task_id)
                    await _seal(task_id, state)
                    return ExecuteResult("failed", state or "failed")
                # Another actor won the row (e.g. concurrent claim/cancel): do
                # not overwrite it; seal the authoritative state only.
                return ExecuteResult("skipped", await runtime_claim.read_task_state(task_id) or "")
            if reason == "lease_lost":
                return ExecuteResult("lease_lost")
            await _requeue(task_id, claim_kind, requeue_delay)
            return ExecuteResult("requeued")
        org_slot = True

        # 3) cancel pre-check, then CAS claim
        if await checkpoint.is_cancel_requested(task_id):
            await checkpoint.mark_terminal(
                task_id,
                TaskStatus.CANCELLED,
                error="用户取消（worker 领取前观察到取消旗）",
                error_type="user_cancelled",
            )
            await _seal(task_id, "cancelled")
            return ExecuteResult("cancelled", "cancelled")

        outcome = await runtime_claim.claim_for_execution(
            task_id, max_attempts=max_attempts
        )
        if not outcome.claimed:
            if outcome.task_state:
                await _seal(task_id, outcome.task_state)
            return ExecuteResult("skipped", outcome.task_state)

        # 4) run config (whitelisted; secrets never stored)
        try:
            cfg = await store.load_run_config(task_id)
        except store.RuntimeConfigError as exc:
            logger.error("run config 无效（task=%s）: %s", log_safe(task_id), exc)
            await _mark_failed(
                task_id, f"运行配置缺失或损坏：{exc}", "runtime_config_invalid"
            )
            await _seal(task_id, await runtime_claim.read_task_state(task_id))
            return ExecuteResult("failed", "failed")
        except store.RuntimeUnavailable:
            # Do not manufacture FAILED on a transient Redis outage; the DB row
            # stays RUNNING and reconciliation requeues it later.
            await _requeue(task_id, "resume", requeue_delay)
            return ExecuteResult("requeued")

        resume_payload: dict[str, Any] | None = None
        if outcome.resume:
            try:
                _, resume_payload = await checkpoint.load_for_resume(
                    task_id=task_id,
                    user_id=int(cfg["user_id"]),
                    organization_id=int(cfg["organization_id"]),
                )
            except checkpoint.TaskNotFoundError:
                await _mark_failed(task_id, "任务归属校验失败", "runtime_resume_forbidden")
                await _seal(task_id, await runtime_claim.read_task_state(task_id))
                return ExecuteResult("failed", "failed")

        # 5) resolve the user's model and execute
        try:
            llm_client, llm_model = await resolve_llm(cfg)
        except Exception as exc:  # noqa: BLE001 - injection/DB failures degrade
            logger.warning("worker LLM 解析失败，回退服务端默认: %s", log_safe(exc))
            llm_client, llm_model = None, None

        acc = FinalAnswerAccumulator()
        queue: asyncio.Queue[tuple[str, Any]] = asyncio.Queue(maxsize=1024)
        agen = run_agent(
            task_id=task_id,
            cfg=cfg,
            resume_payload=resume_payload,
            fence=checker,
            llm_client=llm_client,
            llm_model=llm_model,
        )
        producer: asyncio.Task | None = None

        async def _produce() -> None:
            try:
                async for event in agen:
                    await queue.put(("event", event))
            except asyncio.CancelledError:
                with contextlib.suppress(Exception):
                    queue.put_nowait(("cancelled", None))
                raise
            except Exception as exc:  # noqa: BLE001 - surfaced to the consumer
                with contextlib.suppress(Exception):
                    queue.put_nowait(("error", exc))
            else:
                with contextlib.suppress(Exception):
                    queue.put_nowait(("done", None))

        producer = asyncio.create_task(_produce())

        async def _heartbeat() -> None:
            slot_ttl = max(int(_s("AGENT_RUNTIME_LEASE_MS", 30000)) // 1000 * 2, 60)
            while True:
                await asyncio.sleep(heartbeat)
                if not await store.renew_lease(task_id, token):
                    logger.error("租约续期失败，取消本地执行（task=%s）", log_safe(task_id))
                    if not producer.done():
                        producer.cancel()
                    return
                # A long run must not lose its per-org slot to the TTL safety net.
                if org_id is not None:
                    await store.renew_org_slot(org_id, ttl_seconds=slot_ttl)

        beat_task = asyncio.create_task(_heartbeat())
        try:
            while True:
                kind, payload = await queue.get()
                if kind == "event":
                    acc.add(payload)
                    await _publish(task_id, payload)
                elif kind == "cancelled":
                    raise LeaseLost("lease lost")
                elif kind == "error":
                    raise payload
                else:
                    break
        finally:
            beat_task.cancel()
            with contextlib.suppress(BaseException):
                await beat_task
            if not producer.done():
                producer.cancel()
            with contextlib.suppress(BaseException):
                await producer

        # 6) seal with the authoritative DB state
        state = await runtime_claim.read_task_state(task_id)
        if state == "running":
            logger.error(
                "worker 结束但任务仍为 RUNNING（task=%s）：如实置 FAILED", log_safe(task_id)
            )
            await _mark_failed(
                task_id,
                "worker 执行结束但未产生终态（runtime_no_terminal_state）",
                "runtime_no_terminal_state",
            )
            state = await runtime_claim.read_task_state(task_id)
        await _seal(task_id, state, acc=acc if state == "completed" else None)
        return ExecuteResult("sealed", state or "")

    except LeaseLost:
        logger.warning(
            "租约丢失：停止执行并拒绝任何迟到写回（task=%s）", log_safe(task_id)
        )
        return ExecuteResult("lease_lost")
    except asyncio.CancelledError:
        # Worker shutdown: release below; DB stays RUNNING and reconciliation
        # (or XAUTOCLAIM) requeues it.  Do not seal a lie.
        raise
    except store.RuntimeUnavailable as exc:
        # Do not manufacture a terminal state while the coordination store is
        # unreachable (lease/cancel/fence cannot be verified).  The DB row stays
        # in its current state; reconciliation requeues it later.
        logger.error(
            "协调存储不可用，停止本次执行（task=%s）: %s", log_safe(task_id), log_safe(exc)
        )
        return ExecuteResult("runtime_unavailable")
    except Exception as exc:  # noqa: BLE001 - worker must not die on one run
        logger.error(
            "worker 执行异常（task=%s）: %s", log_safe(task_id), log_safe(exc), exc_info=True
        )
        if not await store.lease_owned(task_id, token):
            return ExecuteResult("lease_lost")
        state = await runtime_claim.read_task_state(task_id)
        if state == "running":
            await _mark_failed(
                task_id,
                f"{type(exc).__name__}: {exc}",
                type(exc).__name__,
            )
            state = await runtime_claim.read_task_state(task_id)
        await _publish_error(task_id, exc)
        await _seal(task_id, state)
        return ExecuteResult("failed", state or "failed")
    finally:
        if checker is not None:
            checkpoint.clear_run_fence(task_id, checker)
        if org_slot and org_id is not None:
            await store.release_org_slot(org_id)
        if lease:
            await store.release_lease(task_id, token)
        if acquired_sem and semaphore is not None:
            semaphore.release()


async def process_delivery(
    entry_id: str,
    fields: dict[str, Any],
    *,
    worker_id: str,
    run_agent: RunAgentFn | None = None,
    resolve_llm: ResolveLLMFn | None = None,
    semaphore: asyncio.Semaphore | None = None,
    requeue_delay: float | None = None,
) -> ExecuteResult:
    """Handle one queue delivery and always XACK it (recovery is lease-driven)."""
    task_id = str((fields or {}).get("task_id") or "").strip()
    claim_kind = str((fields or {}).get("claim_kind") or "fresh")
    try:
        if not task_id:
            logger.warning("队列消息缺少 task_id（entry=%s），丢弃", entry_id)
            return ExecuteResult("skipped")
        return await execute_run(
            task_id,
            claim_kind=claim_kind,
            worker_id=worker_id,
            run_agent=run_agent,
            resolve_llm=resolve_llm,
            semaphore=semaphore,
            requeue_delay=requeue_delay,
        )
    except store.RuntimeUnavailable as exc:
        logger.error("协调存储不可用，delivery 未处理（entry=%s）: %s", entry_id, exc)
        return ExecuteResult("runtime_unavailable")
    except Exception as exc:  # noqa: BLE001 - poison message must not kill the loop
        logger.error(
            "delivery 处理失败（entry=%s）: %s", entry_id, log_safe(exc), exc_info=True
        )
        return ExecuteResult("failed")
    finally:
        await store.ack_run(entry_id)


async def run_worker(
    *,
    worker_id: str | None = None,
    stop_event: asyncio.Event | None = None,
    run_agent: RunAgentFn | None = None,
    resolve_llm: ResolveLLMFn | None = None,
    max_iterations: int | None = None,
    poll_block_ms: int | None = 1000,
    reconcile_seconds: float | None = None,
) -> None:
    """Consume until ``stop_event`` (or ``max_iterations`` for tests)."""
    worker_id = worker_id or new_worker_id()
    consumer = keys.consumer_name(worker_id)
    await store.ensure_group()
    await reconcile_orphans()
    semaphore = asyncio.Semaphore(int(_s("AGENT_RUNTIME_WORKER_CONCURRENCY", 2)))
    in_flight: set[asyncio.Task] = set()
    reconcile_every = float(
        reconcile_seconds
        if reconcile_seconds is not None
        else _s("AGENT_RUNTIME_RECONCILE_SECONDS", 60)
    )
    last_reconcile = time.monotonic()
    iterations = 0
    lease_ms = int(_s("AGENT_RUNTIME_LEASE_MS", 30000))

    try:
        while True:
            if stop_event is not None and stop_event.is_set():
                break
            now = time.monotonic()
            if now - last_reconcile >= reconcile_every:
                try:
                    await reconcile_orphans()
                except store.RuntimeUnavailable as exc:
                    logger.warning("周期对账跳过（Redis 不可用）: %s", exc)
                last_reconcile = now

            entries = await store.read_run(consumer, block_ms=poll_block_ms)
            if not entries:
                entries = await store.reclaim_runs(consumer, min_idle_ms=lease_ms * 2)
            for entry_id, fields in entries:
                task = asyncio.create_task(
                    process_delivery(
                        entry_id,
                        fields,
                        worker_id=worker_id,
                        run_agent=run_agent,
                        resolve_llm=resolve_llm,
                        semaphore=semaphore,
                    )
                )
                in_flight.add(task)
                task.add_done_callback(in_flight.discard)

            iterations += 1
            if max_iterations is not None and iterations >= max_iterations:
                break
    finally:
        if in_flight:
            await asyncio.gather(*list(in_flight), return_exceptions=True)
        logger.info("Agent Runtime worker 停止（%s）", worker_id)


async def _main() -> int:
    while True:
        try:
            await run_worker()
            return 0
        except store.RuntimeUnavailable as exc:
            logger.error(
                "Agent Runtime worker 无法连接协调存储，5s 后重试: %s", log_safe(exc)
            )
            await asyncio.sleep(5)


def main() -> int:
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s - %(name)s - %(levelname)s - %(message)s"
    )
    try:
        return asyncio.run(_main())
    except KeyboardInterrupt:
        logger.info("Agent Runtime worker 手动停止")
        return 0


__all__ = [
    "ExecuteResult",
    "LeaseLost",
    "execute_run",
    "process_delivery",
    "run_worker",
    "main",
    "new_worker_id",
]


if __name__ == "__main__":
    raise SystemExit(main())

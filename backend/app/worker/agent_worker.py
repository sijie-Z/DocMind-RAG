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

HITL (batch 53): approval / plan-approval pauses are first-class non-terminal
states.  At a pause the worker publishes an episode-ending ``done`` frame
(``terminal=1`` + transport ``pause=1``), keeps queue ownership/config alive and
exits **without** cleanup; the approval endpoint CASes the decision, re-arms
ownership/config and enqueues an ``approval_resume`` delivery.  Queue mode never
executes the post-approval continuation inline.
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import logging
import os
import signal
import socket
import time
import uuid
from collections.abc import AsyncGenerator, Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from app.agent import checkpoint
from app.agent.active_runs import active_run_registry
from app.agent.config import AgentConfig
from app.agent.events import AgentEvent, FinalAnswerAccumulator
from app.agent.runtime import claim as runtime_claim
from app.agent.runtime import keys, over_limit_policy, store
from app.agent.runtime.reconcile import reconcile_orphans
from app.agent.service import agent_service, notify_task_terminal
from app.core.config import settings
from app.core.database import AsyncSessionLocal
from app.core.error_mapping import public_agent_event_data, public_exception_message
from app.core.log_safety import log_safe
from app.core.prometheus import AGENT_WORKER_INFLIGHT_RUNS
from app.exceptions import QuotaExceededError
from app.models.agent_task import TaskStatus
from app.models.user import User
from app.services.llm_settings_service import resolve_for_user
from app.services.organization_settings_service import enforce_organization_quota

logger = logging.getLogger(__name__)

RunAgentFn = Callable[..., AsyncGenerator[AgentEvent, None]]
ResolveLLMFn = Callable[[dict[str, Any]], Awaitable[tuple[Any, str | None]]]

# DB states that end an execution episode but are NOT terminal for the run.
PAUSED_STATES = frozenset({"waiting_approval", "waiting_plan_approval"})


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
        logger.warning("worker 解析个人模型设置失败，回退服务端默认: %s", log_safe(exc))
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
            existing_task_id=task_id,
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
    return {"rejected": "failed", "abandoned": "cancelled", "running": "failed"}.get(state, state)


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


async def _publish_error(task_id: str, exc: BaseException, *, token: str) -> None:
    """Publish an error event only while this worker still owns the lease."""
    if not await store.lease_owned(task_id, token):
        logger.warning("租约已丢失，拒绝发布错误事件（task=%s）", log_safe(task_id))
        return
    message = public_exception_message(exc, None, generic="Agent 执行出错，请稍后重试")
    try:
        await store.publish_event(task_id, "error", {"type": "error", "content": message})
    except store.RuntimeUnavailable:
        logger.warning("worker 错误事件发布失败（task=%s）", log_safe(task_id))


async def _seal(
    task_id: str,
    state: str | None,
    *,
    token: str,
    acc: FinalAnswerAccumulator | None = None,
) -> bool:
    """Publish the terminal-marked event iff this worker still owns the lease.

    A stale worker (lease stolen/expired) must never publish a false terminal
    frame; the new owner seals.  Successful seals also hand ownership back by
    deleting the queue marker/config (the event stream stays until its TTL).
    """
    if not await store.lease_owned(task_id, token):
        logger.warning("租约已丢失，拒绝发布终态事件（task=%s）", log_safe(task_id))
        return False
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
        # Still drop ownership: the DB state is authoritative and a later
        # duplicate must not re-run a finished/queued-away task.
    await store.cleanup_terminal(task_id)
    return True


async def _seal_paused(
    task_id: str,
    state: str,
    *,
    token: str,
    acc: FinalAnswerAccumulator | None = None,
) -> bool:
    """End the execution episode at a HITL pause **without** ending the run.

    The frame is transport-terminal (live followers close, reconnect probes stay
    honest) and pause-marked (replay can cross it after approval).  Ownership and
    run config are kept — and their TTL refreshed — so the approval endpoint can
    re-enqueue the continuation and a worker can claim it.  No terminal cleanup.
    """
    if not await store.lease_owned(task_id, token):
        logger.warning("租约已丢失，拒绝发布暂停事件（task=%s）", log_safe(task_id))
        return False
    data: dict[str, Any] = {
        "type": "done",
        "content": "",
        "task_id": task_id,
        "task_state": _sse_task_state(state),
    }
    try:
        await store.publish_event(task_id, "done", data, terminal=True, pause=True)
    except store.RuntimeUnavailable as exc:
        # The DB pause is authoritative; a missing transport frame degrades to
        # the follower's terminal_probe on reconnect.  Keep ownership either way.
        logger.warning("暂停事件发布失败（task=%s）: %s", log_safe(task_id), log_safe(exc))
    await store.refresh_ownership_ttl(task_id)
    return True


async def _persist_queue_session_interaction(
    *,
    cfg: dict[str, Any],
    task_id: str,
    acc: FinalAnswerAccumulator,
) -> None:
    """Phase 0：queue 模式成功终态时由 worker 权威落库会话消息（按 task_id 幂等）。

    防止客户端断连/刷新后 HTTP 跟随者提前结束导致整轮问答丢失；若跟随者仍在线，
    两处调用共用 ``save_session_interaction`` 的 ``(session_id, agent_task_id, message_type)``
    幂等契约，不会重复写行。任何异常只记日志，绝不破坏任务封口。
    """
    session_id = str(cfg.get("session_id") or "").strip()
    raw_user = cfg.get("user_id")
    if not session_id or raw_user is None:
        return
    try:
        from app.models.agent_task import AgentTask
        from app.services.session_service import save_session_interaction

        raw_org = cfg.get("organization_id")
        run_started_at = None
        async with AsyncSessionLocal() as db:
            task_row = await db.get(AgentTask, task_id)
            if task_row is not None:
                run_started_at = task_row.created_at

        await save_session_interaction(
            session_id=session_id,
            user_id=int(raw_user),
            query=str(cfg.get("query") or ""),
            organization_id=int(raw_org) if raw_org is not None else None,
            assistant_response=acc.answer,
            session_factory=AsyncSessionLocal,
            bypass_org=False,
            agent_task_id=task_id,
            create_if_missing=True,
            replace_existing_assistant=True,
            run_started_at=run_started_at,
        )
    except Exception as exc:  # noqa: BLE001 — 会话落库异常不得阻止终态封口
        logger.warning(
            "队列 worker 会话落库失败（task=%s, session=%s）: %s",
            log_safe(task_id),
            log_safe(session_id),
            log_safe(exc),
        )


def _schedule_queue_agent_sample(
    *,
    cfg: dict[str, Any],
    task_id: str,
    acc: FinalAnswerAccumulator,
) -> None:
    """批次八十三：queue 模式成功终态 → 后台在线采样（与 inline 同一 run_ref）。"""
    try:
        from app.services import eval_online_loop_service

        raw_org = cfg.get("organization_id")
        raw_user = cfg.get("user_id")
        eval_online_loop_service.schedule_production_sample(
            organization_id=int(raw_org) if raw_org is not None else None,
            source="agent",
            run_ref=f"agent:{task_id}",
            source_ref=task_id,
            user_id=int(raw_user) if raw_user is not None else None,
            payload=eval_online_loop_service.sanitize_sample_payload(
                input_text=cfg.get("query") or "",
                answer=acc.answer,
                context=None,
            ),
        )
    except Exception as exc:  # noqa: BLE001 — 采样旁路绝不影响运行结果
        logger.warning("队列 Agent 样本调度失败（不影响运行）: %s", log_safe(exc))


async def _seal_if_terminal(
    task_id: str,
    state: str | None,
    *,
    token: str,
    acc: FinalAnswerAccumulator | None = None,
) -> bool:
    """Seal only a real terminal outcome from a claim-skip path.

    A duplicate delivery for a RUNNING/PENDING row that was concurrently paused
    (WAITING_APPROVAL / WAITING_PLAN_APPROVAL) must **not** publish a non-pause
    terminal or revoke ownership: the pause episode is already sealed, and a
    later non-pause terminal would stop replay before the post-approval
    continuation (batch 53 F2).  Non-terminal reportable states are skipped too.
    """
    if not state or state in PAUSED_STATES or state in ("running", "pending"):
        return True
    return await _seal(task_id, state, token=token, acc=acc)


def _heartbeat_path() -> str:
    """Resolved worker liveness file (env override, else OS temp dir)."""
    configured = str(_s("AGENT_WORKER_HEARTBEAT_FILE", "") or "").strip()
    if configured:
        return configured
    import tempfile

    return os.path.join(tempfile.gettempdir(), "docmind_agent_worker.heartbeat")


def _touch_heartbeat() -> None:
    try:
        path = _heartbeat_path()
        parent = os.path.dirname(path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(f"{time.time():.3f}\n")
    except Exception as exc:  # noqa: BLE001 - liveness must not kill execution
        logger.warning("worker 心跳文件写入失败: %s", log_safe(exc))


async def _heartbeat_loop(stop_event: asyncio.Event) -> None:
    """Refresh the liveness file even while starting up, reconciling or blocked."""
    while not stop_event.is_set():
        _touch_heartbeat()
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=10)
        except TimeoutError:
            pass


def _install_stop_signals(stop_event: asyncio.Event) -> None:
    """Wire SIGTERM/SIGINT to a graceful stop (best-effort, main thread only)."""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except (NotImplementedError, RuntimeError, ValueError):
            # Windows: asyncio signal handlers are unsupported; fall back to
            # signal.signal (works in the main thread) and wake the loop safely.
            try:
                signal.signal(
                    sig,
                    lambda *_args: loop.call_soon_threadsafe(stop_event.set),
                )
            except (ValueError, OSError, RuntimeError):
                pass


async def _requeue(task_id: str, claim_kind: str, delay: float | None) -> None:
    wait = float(delay if delay is not None else _s("AGENT_RUNTIME_REQUEUE_DELAY_SECONDS", 2.0))
    if wait > 0:
        await asyncio.sleep(wait)
    try:
        await store.enqueue_run(task_id, claim_kind=claim_kind)
    except store.RuntimeUnavailable as exc:
        logger.error("重新入队失败（task=%s）: %s", log_safe(task_id), log_safe(exc))


async def _release_then_requeue(
    task_id: str, token: str, claim_kind: str, delay: float | None
) -> None:
    """Release the lease **before** XADD, so the next delivery is claimable.

    Requeue-before-release lets another worker pick the entry while we still own
    the lease; it then skips as lease-busy and XACKs the entry — swallowed.
    """
    await store.release_lease(task_id, token)
    await _requeue(task_id, claim_kind, delay)


async def _acquire_org_slot(
    organization_id: int | None,
    *,
    renew: Callable[[], Awaitable[bool]] | None = None,
) -> tuple[bool, str]:
    """Acquire an org execution slot; returns (ok, reason)."""
    if organization_id is None:
        return True, ""
    limit = int(_s("AGENT_RUNTIME_ORG_CONCURRENCY", 4))
    policy = over_limit_policy()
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


async def _settle_running(
    task_id: str, *, error: str | None = None, error_type: str | None = None
) -> str:
    """Resolve a task the loop left in RUNNING after the generator ended.

    Preserves the loop invariant for ``paused_for_final_commit``: when the final
    write outcome is *unknown* (``read_final_delivery_state`` is None), the task
    must stay RUNNING for readback coordination — never FAILED.  A genuinely
    missing terminal state (delivery False) is failed honestly.  A committed
    ready answer (delivery True) is completed without replaying tools.
    """
    delivery = await checkpoint.read_final_delivery_state(task_id)
    if delivery is True:
        await checkpoint.mark_terminal(task_id, TaskStatus.COMPLETED)
        # Ready-snapshot completion is a real terminal outcome: notify (best-effort).
        await notify_task_terminal(task_id, TaskStatus.COMPLETED)
        return await runtime_claim.read_task_state(task_id) or "completed"
    if delivery is None:
        logger.error("最终提交结果未知，保持 RUNNING 等待读回协调（task=%s）", log_safe(task_id))
        return "paused"
    await _mark_failed(
        task_id,
        error or "worker 执行结束但未产生终态（runtime_no_terminal_state）",
        error_type or "runtime_no_terminal_state",
    )
    state = await runtime_claim.read_task_state(task_id)
    # If the fenced write was refused, do not claim a terminal frame.
    return state if state and state != "running" else "paused"


async def _fail_ownership_expired(task_id: str, state: str) -> ExecuteResult:
    """Honest convergence for a queue delivery whose ownership TTL expired.

    Both marker and config are gone and the row is old; leaving it skipped as
    "unowned" forever is the residual this closes.  No tools are replayed.
    """
    if state == "pending" and not await runtime_claim.promote_pending_to_running(task_id):
        return ExecuteResult("skipped_unowned", await runtime_claim.read_task_state(task_id) or "")
    ok = await checkpoint.mark_terminal(
        task_id,
        TaskStatus.FAILED,
        error="运行所有权已过期（config/owner TTL），任务无法继续执行",
        error_type="runtime_ownership_expired",
    )
    if not ok:
        return ExecuteResult("skipped_unowned", await runtime_claim.read_task_state(task_id) or "")
    try:
        await store.publish_event(
            task_id,
            "done",
            {
                "type": "done",
                "content": "",
                "task_id": task_id,
                "task_state": "failed",
            },
            terminal=True,
        )
    except store.RuntimeUnavailable as exc:
        logger.warning("所有权过期终态事件发布失败（task=%s）: %s", task_id, exc)
    await store.cleanup_terminal(task_id)
    await notify_task_terminal(task_id, TaskStatus.FAILED, error="runtime_ownership_expired")
    return ExecuteResult("ownership_expired", "failed")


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
    # A misconfigured heartbeat >= lease would make renewal always late; clamp
    # it to at most a third of the lease (invalid numeric settings still fail
    # fast at config load via field bounds).
    heartbeat = min(
        heartbeat,
        max(int(_s("AGENT_RUNTIME_LEASE_MS", 30000)) / 3000.0, 0.05),
    )
    max_attempts = int(_s("AGENT_RUNTIME_MAX_ATTEMPTS", 2))
    clean_resume = claim_kind in store.CLEAN_RESUME_KINDS
    with contextlib.suppress(Exception):
        AGENT_WORKER_INFLIGHT_RUNS.inc()

    acquired_sem = False
    org_slot = False
    org_id: int | None = None
    lease = False
    checker: Callable[[], Awaitable[bool]] | None = None

    try:
        # 0) Queue ownership (review B-1): inline/HITL/resume/scheduler/fork rows
        #    have no marker.  Skip them without touching the DB (never FAILED),
        #    except a delivery for an old row whose owner+config TTL expired:
        #    that is converged honestly to runtime_ownership_expired.
        if not await store.is_queue_owned(task_id):
            state = await runtime_claim.read_task_state(task_id)
            if state in ("pending", "running"):
                if await store.lease_exists(task_id):
                    # A live worker owns this run (possibly >TTL); never fail it.
                    return ExecuteResult("skipped_active_lease", state)
                if await checkpoint.is_fork_clone(task_id):
                    # issue #499 fork clones are legitimately PENDING/unowned.
                    return ExecuteResult("skipped_unowned", state)
                created = await runtime_claim.read_task_created_at(task_id)
                ttl_seconds = int(_s("AGENT_RUNTIME_CONFIG_TTL_SECONDS", 86400))
                if (
                    created is not None
                    and created < datetime.utcnow() - timedelta(seconds=ttl_seconds)
                    and not await store.inline_lock_exists(task_id)
                    and not await store.config_exists(task_id)
                ):
                    return await _fail_ownership_expired(task_id, state)
            return ExecuteResult("skipped_unowned")
        if await store.inline_lock_exists(task_id):
            return ExecuteResult("skipped_inline")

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

        # 2b) ownership may have been revoked while waiting for capacity.
        if not await store.is_queue_owned(task_id) or await store.inline_lock_exists(task_id):
            return ExecuteResult("skipped_unowned")
        # 2c) require the config before claiming: missing config/ownership is
        #     "not ours" (skip without DB change), never a fabricated FAILED.
        if not await store.config_exists(task_id):
            return ExecuteResult("skipped_unowned")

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
                    await _seal_if_terminal(task_id, state, token=token)
                    return ExecuteResult("failed", state or "failed")
                # Another actor won the row (e.g. concurrent claim/cancel): do
                # not overwrite it; seal only if it is a reportable end state.
                state = await runtime_claim.read_task_state(task_id)
                await _seal_if_terminal(task_id, state, token=token)
                return ExecuteResult("skipped", state or "")
            if reason == "lease_lost":
                return ExecuteResult("lease_lost")
            # Release before XADD: otherwise the next delivery can be skipped as
            # lease-busy and XACKed (swallowed).
            await _release_then_requeue(task_id, token, claim_kind, requeue_delay)
            lease = False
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
            state = await runtime_claim.read_task_state(task_id)
            await _seal_if_terminal(task_id, state or "cancelled", token=token)
            return ExecuteResult("cancelled", "cancelled")

        # 3b) load the run config before claiming.  Missing config was already
        #     skipped above; a *corrupt* present config is a claimed failure.
        try:
            cfg = await store.load_run_config(task_id)
        except store.RuntimeConfigError as exc:
            # A config that vanished between the exists-check and the read is
            # "not ours" (expiry) — skip without a DB change.  A present but
            # corrupt config is a claimed failure.
            if not await store.config_exists(task_id):
                return ExecuteResult("skipped_unowned")
            logger.error("run config 损坏（task=%s）: %s", log_safe(task_id), exc)
            outcome = await runtime_claim.claim_for_execution(
                task_id, max_attempts=max_attempts, clean_resume=clean_resume
            )
            if not outcome.claimed:
                state = await runtime_claim.read_task_state(task_id)
                if outcome.task_state:
                    await _seal_if_terminal(task_id, outcome.task_state, token=token)
                return ExecuteResult("skipped", outcome.task_state or state or "")
            await _mark_failed(task_id, f"运行配置损坏：{exc}", "runtime_config_invalid")
            state = await runtime_claim.read_task_state(task_id)
            await _seal_if_terminal(task_id, state, token=token)
            return ExecuteResult("failed", state or "failed")
        except store.RuntimeUnavailable:
            # Do not manufacture FAILED on a transient Redis outage; the DB row
            # stays PENDING and reconciliation requeues it later.
            await _release_then_requeue(task_id, token, claim_kind, requeue_delay)
            lease = False
            return ExecuteResult("requeued")

        # 3c) conditional claim
        outcome = await runtime_claim.claim_for_execution(
            task_id, max_attempts=max_attempts, clean_resume=clean_resume
        )
        if not outcome.claimed:
            if outcome.task_state:
                await _seal_if_terminal(task_id, outcome.task_state, token=token)
            return ExecuteResult("skipped", outcome.task_state)

        resume_payload: dict[str, Any] | None = None
        if outcome.resume or clean_resume:
            # A PENDING row delivered as a clean continuation may still carry a
            # checkpoint (fork clone / manual resume): presence of the resume
            # payload, not the claim edge, decides fresh-vs-resume (batch 53 F1).
            try:
                _, resume_payload = await checkpoint.load_for_resume(
                    task_id=task_id,
                    user_id=int(cfg["user_id"]),
                    organization_id=int(cfg["organization_id"]),
                )
            except checkpoint.TaskNotFoundError:
                await _mark_failed(task_id, "任务归属校验失败", "runtime_resume_forbidden")
                state = await runtime_claim.read_task_state(task_id)
                await _seal_if_terminal(task_id, state, token=token)
                return ExecuteResult("failed", "failed")

        # 3e) Organization budget gate (batch 61): before resolving/using any LLM.
        #     The row is already claimed RUNNING, so a quota rejection must be
        #     settled as an honest FAILED terminal (never leave a zombie RUNNING).
        try:
            await enforce_organization_quota(
                AsyncSessionLocal,
                int(cfg["organization_id"]),
                user_id=int(cfg["user_id"]),
            )
        except QuotaExceededError as exc:
            await _mark_failed(task_id, exc.message[:2000], "org_quota_exceeded")
            state = await runtime_claim.read_task_state(task_id)
            await _seal_if_terminal(task_id, state or "failed", token=token)
            return ExecuteResult("failed", state or "failed")

        # 4) resolve the user's model and execute
        try:
            llm_client, llm_model = await resolve_llm(cfg)
        except Exception as exc:  # noqa: BLE001 - injection/DB failures degrade
            logger.warning("worker LLM 解析失败，回退服务端默认: %s", log_safe(exc))
            llm_client, llm_model = None, None

        acc = FinalAnswerAccumulator()
        run_queue: asyncio.Queue[tuple[str, Any]] = asyncio.Queue(maxsize=1024)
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
                    await run_queue.put(("event", event))
            except asyncio.CancelledError:
                with contextlib.suppress(Exception):
                    run_queue.put_nowait(("cancelled", None))
                raise
            except Exception as exc:  # noqa: BLE001 - surfaced to the consumer
                with contextlib.suppress(Exception):
                    run_queue.put_nowait(("error", exc))
            else:
                with contextlib.suppress(Exception):
                    run_queue.put_nowait(("done", None))
            finally:
                with contextlib.suppress(Exception):
                    await agen.aclose()

        producer = asyncio.create_task(_produce())

        async def _settle_running_cancelled() -> str:
            if not await store.lease_owned(task_id, token):
                raise LeaseLost("lease lost")
            delivery = await checkpoint.read_final_delivery_state(task_id)
            if delivery is True:
                await checkpoint.mark_terminal(task_id, TaskStatus.COMPLETED)
                await notify_task_terminal(task_id, TaskStatus.COMPLETED)
                return await runtime_claim.read_task_state(task_id) or "completed"
            if delivery is None:
                logger.error("最终提交结果未知，取消不覆盖 RUNNING（task=%s）", log_safe(task_id))
                return "paused"
            cur_state = await runtime_claim.read_task_state(task_id)
            if cur_state == "running":
                ok = await checkpoint.mark_terminal(
                    task_id,
                    TaskStatus.CANCELLED,
                    error="用户取消（worker 主动取消在途执行）",
                    error_type="user_cancelled",
                )
                if ok:
                    await notify_task_terminal(task_id, TaskStatus.CANCELLED)
            return await runtime_claim.read_task_state(task_id) or "cancelled"

        async def _heartbeat() -> None:
            slot_ttl = max(int(_s("AGENT_RUNTIME_LEASE_MS", 30000)) // 1000 * 2, 60)
            config_ttl = int(_s("AGENT_RUNTIME_CONFIG_TTL_SECONDS", 86400))
            while True:
                await asyncio.sleep(heartbeat)
                if not await store.renew_lease(task_id, token):
                    logger.error("租约续期失败，取消本地执行（task=%s）", log_safe(task_id))
                    if not producer.done():
                        producer.cancel()
                    return
                # A live run must not age out of its owner/config TTL.
                await store.refresh_ownership_ttl(task_id, ttl_seconds=config_ttl)
                # A long run must not lose its per-org slot to the TTL safety net.
                if org_id is not None:
                    await store.renew_org_slot(org_id, ttl_seconds=slot_ttl)

        cancel_poll = max(float(_s("AGENT_WORKER_CANCEL_POLL_SECONDS", 0.15)), 0.02)
        cancel_triggered = False

        async def _cancel_watcher() -> None:
            nonlocal cancel_triggered
            while True:
                await asyncio.sleep(cancel_poll)
                try:
                    if await checkpoint.is_cancel_requested(task_id):
                        cancel_triggered = True
                        hit = active_run_registry.cancel(task_id, reason="user_cancelled")
                        if not hit and not producer.done():
                            producer.cancel()
                        return
                except Exception as exc:  # noqa: BLE001 — transient Redis hiccup must not kill run
                    logger.debug(
                        "worker 取消监听暂不可用（task=%s）: %s",
                        log_safe(task_id),
                        log_safe(exc),
                    )

        beat_task = asyncio.create_task(_heartbeat())
        cancel_watch_task = asyncio.create_task(_cancel_watcher())
        try:
            while True:
                kind, payload = await run_queue.get()
                if kind == "event":
                    acc.add(payload)
                    await _publish(task_id, payload)
                elif kind == "cancelled":
                    if cancel_triggered:
                        break
                    raise LeaseLost("lease lost")
                elif kind == "error":
                    raise payload
                else:
                    break
        finally:
            cancel_watch_task.cancel()
            with contextlib.suppress(BaseException):
                await cancel_watch_task
            beat_task.cancel()
            with contextlib.suppress(BaseException):
                await beat_task
            if not producer.done():
                producer.cancel()
            with contextlib.suppress(BaseException):
                await producer

        # 5) seal with the authoritative DB state (final-commit pause preserved)
        if cancel_triggered and not await store.lease_owned(task_id, token):
            raise LeaseLost("lease lost")
        state = await runtime_claim.read_task_state(task_id)
        if state == "running":
            if cancel_triggered:
                state = await _settle_running_cancelled()
            else:
                state = await _settle_running(task_id)
        if state in PAUSED_STATES:
            # HITL pause: episode ends, run does not.  Ownership/config stay for
            # the approval endpoint to re-arm the continuation (batch 53).
            published = await _seal_paused(task_id, state, token=token)
            if not published:
                return ExecuteResult("seal_refused", state or "")
            return ExecuteResult("paused", state or "")
        if state == "completed" and acc.answer.strip() and not acc.blocked:
            if not await store.lease_owned(task_id, token):
                logger.warning("租约已丢失，拒绝落库并发布终态事件（task=%s）", log_safe(task_id))
                return ExecuteResult("seal_refused", state or "")
            await _persist_queue_session_interaction(cfg=cfg, task_id=task_id, acc=acc)
        published = await _seal(
            task_id,
            state,
            token=token,
            acc=acc if state == "completed" else None,
        )
        if not published:
            # Lease stolen before the terminal frame: report honestly, never
            # claim "sealed".
            return ExecuteResult("seal_refused", state or "")
        if state == "completed" and acc.answer.strip() and not acc.blocked:
            _schedule_queue_agent_sample(cfg=cfg, task_id=task_id, acc=acc)
        return ExecuteResult("sealed", state or "")

    except LeaseLost:
        logger.warning("租约丢失：停止执行并拒绝任何迟到写回（task=%s）", log_safe(task_id))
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
            state = await _settle_running(
                task_id,
                error=f"{type(exc).__name__}: {exc}",
                error_type=type(exc).__name__,
            )
        await _publish_error(task_id, exc, token=token)
        published = await _seal(task_id, state, token=token)
        if not published:
            return ExecuteResult("lease_lost", state or "failed")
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
        with contextlib.suppress(Exception):
            AGENT_WORKER_INFLIGHT_RUNS.dec()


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
        logger.error("delivery 处理失败（entry=%s）: %s", entry_id, log_safe(exc), exc_info=True)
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
    """Consume until ``stop_event`` (or ``max_iterations`` for tests).

    In production ``stop_event`` is wired to SIGTERM/SIGINT: the loop stops
    claiming new deliveries, in-flight runs get ``AGENT_WORKER_SHUTDOWN_GRACE_SECONDS``
    to finish (their ``finally`` releases the lease), then remaining tasks are
    cancelled — which also releases their leases.  Unfinished DB rows stay
    RUNNING and are reconciled by the next worker.
    """
    worker_id = worker_id or new_worker_id()
    consumer = keys.consumer_name(worker_id)
    if stop_event is None:
        # Test/embedded callers: no signal wiring, never stops on its own.
        stop_event = asyncio.Event()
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
    last_heartbeat = 0.0
    iterations = 0
    lease_ms = int(_s("AGENT_RUNTIME_LEASE_MS", 30000))

    try:
        while True:
            # Throttle the liveness write: a store double that returns without
            # blocking (tests) would otherwise rewrite the file every iteration.
            now_hb = time.monotonic()
            if now_hb - last_heartbeat >= 5:
                _touch_heartbeat()
                last_heartbeat = now_hb
            if stop_event.is_set():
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
            if not entries:
                # Awaiting a store double that returns immediately does not yield
                # to the event loop (test starvation); a real XREAD blocks
                # server-side, so this is a no-op for production semantics.
                await asyncio.sleep(0)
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
        _touch_heartbeat()
        if in_flight:
            grace = float(_s("AGENT_WORKER_SHUTDOWN_GRACE_SECONDS", 25))
            try:
                await asyncio.wait_for(
                    asyncio.gather(*list(in_flight), return_exceptions=True),
                    timeout=max(grace, 0.0),
                )
            except TimeoutError:
                logger.warning(
                    "优雅停机宽限 %.1fs 用尽，取消 %d 个在飞 run（取消路径会释放租约）",
                    grace,
                    len(in_flight),
                )
                for task in list(in_flight):
                    task.cancel()
                await asyncio.gather(*list(in_flight), return_exceptions=True)
        logger.info("Agent Runtime worker 停止（%s）", worker_id)


async def _main() -> int:
    # Production entry: one stop event wired to SIGTERM/SIGINT, reused across
    # Redis reconnect retries so a signal during a backoff also exits promptly.
    stop_event = asyncio.Event()
    _install_stop_signals(stop_event)
    heartbeat_task = asyncio.create_task(_heartbeat_loop(stop_event))
    try:
        while not stop_event.is_set():
            try:
                await run_worker(stop_event=stop_event)
                return 0
            except store.RuntimeUnavailable as exc:
                logger.error("Agent Runtime worker 无法连接协调存储，5s 后重试: %s", log_safe(exc))
                try:
                    await asyncio.wait_for(stop_event.wait(), timeout=5)
                except TimeoutError:
                    pass
        return 0
    finally:
        heartbeat_task.cancel()
        with contextlib.suppress(BaseException):
            await heartbeat_task


def main() -> int:
    try:
        # Same JSON/request-context logging discipline as the other roles.
        from app.core.logging import setup_logging

        setup_logging()
    except Exception:  # noqa: BLE001 - logging setup must not block the worker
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

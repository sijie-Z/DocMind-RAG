"""In-process active run registry for sub-200ms cooperative-plus-preemptive cancellation.

Cross-worker cancellation still relies on the authoritative Redis flag in
``app.agent.checkpoint.request_cancel``. When the target run is executing inside
the same process, this registry immediately fires registered abort callbacks and
cancels the hosting ``asyncio.Task`` so blocked LLM / tool awaits unwind right away
instead of waiting for the next step boundary.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from app.core.log_safety import log_safe

logger = logging.getLogger(__name__)

CancelCallback = Callable[[], Any]


@dataclass
class ActiveRunHandle:
    """Lifecycle handle for one in-flight agent run in the current process."""

    task_id: str
    task: asyncio.Task[Any] | None = None
    cancel_event: asyncio.Event = field(default_factory=asyncio.Event)
    cancel_requested: bool = False
    cancel_reason: str = ""
    cancelled_at: float | None = None
    task_cancel_issued: bool = False
    _callbacks: list[CancelCallback] = field(default_factory=list)


class ActiveRunRegistry:
    """Process-local mapping from ``task_id`` to its currently running handle."""

    def __init__(self) -> None:
        self._handles: dict[str, ActiveRunHandle] = {}
        self._callback_tasks: set[asyncio.Task[Any]] = set()

    def register(self, task_id: str, *, task: asyncio.Task[Any] | None = None) -> ActiveRunHandle:
        """Register ``task_id`` with ``task`` (defaults to the current running task)."""
        if task is None:
            try:
                task = asyncio.current_task()
            except RuntimeError:
                task = None
        handle = ActiveRunHandle(task_id=task_id, task=task)
        self._handles[task_id] = handle
        return handle

    def unregister(self, task_id: str, handle: ActiveRunHandle) -> None:
        """Remove ``task_id`` only if ``handle`` is still the registered instance."""
        current = self._handles.get(task_id)
        if current is handle:
            self._handles.pop(task_id, None)

    def get(self, task_id: str) -> ActiveRunHandle | None:
        return self._handles.get(task_id)

    def is_active(self, task_id: str) -> bool:
        return task_id in self._handles

    def is_cancelled(self, task_id: str) -> bool:
        handle = self._handles.get(task_id)
        return bool(handle and handle.cancel_requested)

    def active_count(self) -> int:
        return len(self._handles)

    def add_cancel_callback(self, task_id: str, callback: CancelCallback) -> Callable[[], None]:
        """Attach an abort callback to an active run; returns an idempotent unsubscribe closure.

        If the run has already been cancelled, ``callback`` is invoked immediately so
        callers racing with ``cancel()`` cannot miss the abort signal.
        """
        handle = self._handles.get(task_id)
        if handle is None:
            return lambda: None
        if handle.cancel_requested:
            self._invoke_callback(task_id, callback)
            return lambda: None
        handle._callbacks.append(callback)

        def _unsubscribe() -> None:
            try:
                handle._callbacks.remove(callback)
            except ValueError:
                pass

        return _unsubscribe

    def cancel(self, task_id: str, *, reason: str = "user_cancelled") -> bool:
        """Signal immediate cancellation for ``task_id`` if it is active in this process.

        Returns True when a matching active run handle existed, False otherwise.
        """
        handle = self._handles.get(task_id)
        if handle is None:
            return False
        first_cancel = not handle.cancel_requested
        handle.cancel_requested = True
        handle.cancel_reason = reason or "user_cancelled"
        if handle.cancelled_at is None:
            handle.cancelled_at = time.monotonic()
        handle.cancel_event.set()

        if first_cancel:
            callbacks = list(handle._callbacks)
            handle._callbacks.clear()
            for cb in callbacks:
                self._invoke_callback(task_id, cb)

        try:
            cur = asyncio.current_task()
        except RuntimeError:
            cur = None
        if (
            handle.task is not None
            and handle.task is not cur
            and not handle.task.done()
            and not handle.task_cancel_issued
        ):
            handle.task_cancel_issued = True
            handle.task.cancel(msg=handle.cancel_reason)
        return True

    def _invoke_callback(self, task_id: str, callback: CancelCallback) -> None:
        try:
            result = callback()
            if inspect.isawaitable(result):
                try:
                    loop = asyncio.get_running_loop()
                except RuntimeError:
                    close = getattr(result, "close", None)
                    if callable(close):
                        close()
                    return
                future = asyncio.ensure_future(result, loop=loop)
                if isinstance(future, asyncio.Task):
                    self._callback_tasks.add(future)

                    def _on_done(done_task: asyncio.Task[Any]) -> None:
                        self._callback_tasks.discard(done_task)
                        if done_task.cancelled():
                            return
                        exc = done_task.exception()
                        if exc is not None:
                            logger.warning(
                                "active_run async cancel callback failed (task=%s): %s",
                                log_safe(task_id),
                                log_safe(exc),
                            )

                    future.add_done_callback(_on_done)
        except Exception as exc:  # noqa: BLE001 — callback failure must not block task.cancel()
            logger.warning(
                "active_run cancel callback failed (task=%s): %s",
                log_safe(task_id),
                log_safe(exc),
            )


active_run_registry = ActiveRunRegistry()

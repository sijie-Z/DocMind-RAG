"""SSE follower over a queue-mode run event stream.

The follower is transport-only: it reads the bounded Redis Stream written by the
worker and yields structured frames.  HTTP endpoints encode them with the
existing :func:`app.core.sse.format_sse` so the wire contract (existing event
types, ``data:`` JSON, optional ``id:``) is unchanged.

Replay contract:

- ``Last-Event-ID`` is the Redis Stream entry id of the last frame the client
  saw.  Replay uses ``XREAD`` with that id (exclusive) and then switches to
  live ``XREAD BLOCK``.
- If the cursor predates the oldest retained entry (MAXLEN trim) or the stream
  is gone, the caller receives an ``error`` frame with code
  ``SSE_RESUME_GONE`` — same code as inline resume; never a silent gap.
- Heartbeats are SSE comment frames (``: ping``) and never enter the stream.
- A terminal-marked entry ends live following.  A *pause-marked* terminal entry
  (HITL WAITING_APPROVAL / WAITING_PLAN_APPROVAL) ends the live episode but is
  transparent to replay: a cursor taken before the pause can still replay the
  post-approval resume events on the same run stream (batch 53).
"""

from __future__ import annotations

import json
import logging
import time
from collections.abc import AsyncGenerator, Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from app.agent.runtime import store
from app.core.config import settings
from app.core.sse import format_sse

logger = logging.getLogger(__name__)

TERMINAL_STATES = frozenset({"completed", "failed", "cancelled", "rejected", "abandoned"})
_PAUSED_STATES = frozenset({"waiting_approval", "waiting_plan_approval"})

_REPLAY_PAGE = 200


@dataclass
class RunFrame:
    """One SSE frame (or heartbeat) from a run stream."""

    id: str | None
    event: str
    data: dict[str, Any] = field(default_factory=dict)
    terminal: bool = False
    pause: bool = False
    heartbeat: bool = False


def encode_frame(frame: RunFrame) -> str:
    """Encode a frame with the single existing SSE encoder."""
    if frame.heartbeat:
        return ": ping\n\n"
    return format_sse(frame.event, frame.data, frame.id)


def _field(fields: dict, name: str) -> str | None:
    value = fields.get(name)
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace")
    return None if value is None else str(value)


def _frame_from_entry(entry_id: str, fields: dict) -> RunFrame | None:
    event = _field(fields, "event") or "message"
    raw_data = _field(fields, "data")
    if raw_data is None:
        return None
    try:
        data = json.loads(raw_data)
    except (TypeError, ValueError):
        logger.warning("run 事件载荷不是合法 JSON（entry=%s），跳过", entry_id)
        return None
    if not isinstance(data, dict):
        return None
    terminal = _field(fields, store.TERMINAL_FIELD) == "1"
    pause = _field(fields, store.PAUSE_FIELD) == "1"
    return RunFrame(id=entry_id, event=event, data=data, terminal=terminal, pause=pause)


async def follow_run_events(
    task_id: str,
    *,
    last_event_id: str | None = None,
    block_ms: int | None = None,
    heartbeat_seconds: float | None = None,
    terminal_probe: Callable[[], Awaitable[str | None]] | None = None,
    max_frames: int | None = None,
) -> AsyncGenerator[RunFrame, None]:
    """Yield replay + live frames for one run.

    ``terminal_probe`` is an optional DB-backed callback used only when the
    stream has no events: it returns a terminal DB state (or None) so a client
    attaching after completion/trim still receives an honest final ``done``.
    """
    block = int(
        block_ms if block_ms is not None else getattr(settings, "AGENT_RUNTIME_SSE_BLOCK_MS", 15000)
    )
    heartbeat = float(
        heartbeat_seconds
        if heartbeat_seconds is not None
        else getattr(settings, "AGENT_RUNTIME_SSE_HEARTBEAT_SECONDS", 15)
    )
    effective_block = max(1, min(block, int(heartbeat * 1000)))
    cursor = str(last_event_id) if last_event_id else "0"
    emitted = 0

    # ── Cursor validation + replay ─────────────────────────────────────
    if last_event_id:
        try:
            exists = await store.stream_exists(task_id)
            first_id = await store.first_event_id(task_id) if exists else None
        except store.RuntimeUnavailable:
            yield RunFrame(
                id=None,
                event="error",
                data={"type": "error", "code": "SSE_RESUME_GONE"},
                terminal=True,
            )
            return
        if not exists:
            yield RunFrame(
                id=None,
                event="error",
                data={"type": "error", "code": "SSE_RESUME_GONE"},
                terminal=True,
            )
            return
        cursor_parsed = store.parse_stream_id(str(last_event_id))
        first_parsed = store.parse_stream_id(first_id) if first_id else None
        if cursor_parsed is None:
            # Not a stream id (e.g. the generic ``{stream}:{seq}`` format): the
            # cursor cannot address this stream — honest GONE, never replay-all.
            yield RunFrame(
                id=None,
                event="error",
                data={"type": "error", "code": "SSE_RESUME_GONE"},
                terminal=True,
            )
            return
        if (
            first_parsed is not None
            and str(last_event_id) not in ("0", "0-0")
            and first_parsed > cursor_parsed
        ):
            # Entries up to the cursor were trimmed (MAXLEN): replay would lose
            # frames silently.  Fail honestly instead.
            yield RunFrame(
                id=None,
                event="error",
                data={"type": "error", "code": "SSE_RESUME_GONE"},
                terminal=True,
            )
            return

    # Replay everything after the cursor (fresh follow starts at "0" to close
    # the enqueue/follow race).  Loop until the page is short.
    ended_at_pause = False
    try:
        while True:
            entries = await store.read_events_after(task_id, cursor, count=_REPLAY_PAGE)
            if not entries:
                break
            for entry_id, fields in entries:
                frame = _frame_from_entry(entry_id, fields)
                cursor = entry_id
                if frame is None:
                    continue
                yield frame
                emitted += 1
                # A pause terminal is an episode boundary, not a run end: keep
                # replaying so a pre-pause cursor can reach post-approval events.
                if frame.terminal:
                    if not frame.pause:
                        return
                    ended_at_pause = True
                else:
                    ended_at_pause = False
                if max_frames is not None and emitted >= max_frames:
                    return
            if len(entries) < _REPLAY_PAGE:
                break
    except store.RuntimeUnavailable:
        yield RunFrame(
            id=None,
            event="error",
            data={"type": "error", "code": "SSE_RESUME_GONE"},
            terminal=True,
        )
        return

    if ended_at_pause:
        # The replay itself ended on the pause boundary: the episode is over and
        # there is no post-approval output yet.  Do not synthesize a second done.
        return

    # ── Live tail ──────────────────────────────────────────────────────
    last_emit = time.monotonic()
    while True:
        try:
            entries = await store.read_events_after(
                task_id, cursor, count=_REPLAY_PAGE, block_ms=effective_block
            )
        except store.RuntimeUnavailable:
            yield RunFrame(
                id=None,
                event="error",
                data={"type": "error", "code": "SSE_RESUME_GONE"},
                terminal=True,
            )
            return
        now = time.monotonic()
        if entries:
            for entry_id, fields in entries:
                frame = _frame_from_entry(entry_id, fields)
                cursor = entry_id
                if frame is None:
                    continue
                yield frame
                emitted += 1
                last_emit = now
                if frame.terminal:
                    return
                if max_frames is not None and emitted >= max_frames:
                    return
            continue

        if terminal_probe is not None:
            try:
                state = await terminal_probe()
            except Exception:  # noqa: BLE001 - probe is best-effort
                state = None
            if state in TERMINAL_STATES or state in _PAUSED_STATES:
                yield RunFrame(
                    id=None,
                    event="done",
                    data={
                        "type": "done",
                        "content": "",
                        "task_state": state,
                        "task_id": task_id,
                    },
                    terminal=True,
                )
                return

        if now - last_emit >= heartbeat:
            yield RunFrame(id=None, event="", heartbeat=True)
            emitted += 1
            last_emit = now
            if max_frames is not None and emitted >= max_frames:
                return


__all__ = [
    "RunFrame",
    "encode_frame",
    "follow_run_events",
    "TERMINAL_STATES",
]

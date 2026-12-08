"""Batch 48 — SSE follower: Last-Event-ID replay, GONE, heartbeat, terminal end."""

import pytest

from app.agent.runtime import keys, store
from app.agent.runtime.follower import RunFrame, encode_frame, follow_run_events
from tests.unit.agent_runtime_fakes import install_runtime_fakes


@pytest.fixture
async def fake_redis(monkeypatch):
    return await install_runtime_fakes(monkeypatch)


async def _seed_run(fake_redis, *, terminal: bool = True):
    ids = [
        await store.publish_event("t1", "thinking", {"type": "thinking", "content": "plan"}),
        await store.publish_event("t1", "chunk", {"type": "chunk", "content": "a"}),
        await store.publish_event("t1", "chunk", {"type": "chunk", "content": "b"}),
    ]
    if terminal:
        ids.append(
            await store.publish_event(
                "t1",
                "done",
                {"type": "done", "content": "", "task_state": "completed"},
                terminal=True,
            )
        )
    return ids


async def _collect(agen):
    return [frame async for frame in agen]


async def test_replay_starts_after_cursor_and_stops_at_terminal(fake_redis):
    ids = await _seed_run(fake_redis)
    frames = await _collect(follow_run_events("t1", last_event_id=ids[1]))
    assert [frame.id for frame in frames] == ids[2:]
    assert frames[-1].terminal is True
    assert frames[-1].event == "done"
    assert frames[-1].data["task_state"] == "completed"
    # No earlier frame leaked into the replay.
    assert all(frame.id != ids[0] and frame.id != ids[1] for frame in frames)


async def test_replay_from_start_without_cursor(fake_redis):
    ids = await _seed_run(fake_redis)
    frames = await _collect(follow_run_events("t1"))
    assert [frame.id for frame in frames] == ids


async def test_cursor_before_trimmed_window_is_gone(fake_redis):
    await _seed_run(fake_redis)
    frames = await _collect(follow_run_events("t1", last_event_id="1500000000000-0"))
    assert len(frames) == 1
    assert frames[0].event == "error"
    assert frames[0].data["code"] == "SSE_RESUME_GONE"


async def test_missing_stream_with_cursor_is_gone(fake_redis):
    frames = await _collect(follow_run_events("nope", last_event_id="1700000000000-0"))
    assert frames[0].data["code"] == "SSE_RESUME_GONE"


async def test_malformed_cursor_is_gone_not_replay_all(fake_redis):
    await _seed_run(fake_redis)
    frames = await _collect(follow_run_events("t1", last_event_id="session:12"))
    assert len(frames) == 1
    assert frames[0].data["code"] == "SSE_RESUME_GONE"


async def test_heartbeat_is_sse_comment_and_not_a_stream_event(fake_redis):
    frames = await _collect(
        follow_run_events("empty", heartbeat_seconds=0.0, max_frames=1)
    )
    assert len(frames) == 1
    assert frames[0].heartbeat is True
    assert encode_frame(frames[0]) == ": ping\n\n"
    assert not fake_redis.streams.get(keys.events_key("empty"))


async def test_terminal_probe_closes_trimmed_completed_run(fake_redis):
    async def probe():
        return "completed"

    frames = await _collect(
        follow_run_events("gone", terminal_probe=probe, heartbeat_seconds=999)
    )
    assert len(frames) == 1
    assert frames[0].terminal is True
    assert frames[0].event == "done"
    assert frames[0].data["task_state"] == "completed"
    assert frames[0].data["task_id"] == "gone"


async def test_malformed_event_payload_is_skipped(fake_redis):
    await fake_redis.xadd(
        keys.events_key("t1"), {"event": "chunk", "data": "{bad", "terminal": "0"}
    )
    await store.publish_event(
        "t1", "done", {"type": "done", "task_state": "failed"}, terminal=True
    )
    frames = await _collect(follow_run_events("t1"))
    assert [frame.event for frame in frames] == ["done"]


async def test_max_frames_bounds_replay(fake_redis):
    await _seed_run(fake_redis, terminal=False)
    frames = await _collect(follow_run_events("t1", max_frames=2, heartbeat_seconds=999))
    assert len(frames) == 2
    assert all(not frame.terminal for frame in frames)


def test_encode_frame_uses_existing_sse_contract():
    frame = RunFrame(id="1700000000000-4", event="chunk", data={"type": "chunk", "content": "x"})
    text = encode_frame(frame)
    assert text.startswith("event: chunk\nid: 1700000000000-4\ndata: ")
    assert text.endswith("\n\n")
    assert '"content": "x"' in text
    assert encode_frame(RunFrame(id=None, event="", heartbeat=True)) == ": ping\n\n"

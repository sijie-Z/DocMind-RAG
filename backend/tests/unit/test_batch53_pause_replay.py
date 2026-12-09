"""Batch 53 — pause boundaries are replayable, terminal ends are final.

A HITL pause publishes a transport-terminal, pause-marked entry: live followers
stop there, but a cursor taken before the pause can replay across it into the
post-approval continuation.  A genuine terminal entry still ends replay at once.
"""

import pytest

from app.agent.runtime import keys, store
from app.agent.runtime.follower import follow_run_events
from tests.unit.agent_runtime_fakes import install_runtime_fakes


@pytest.fixture
async def fake(tmp_path, monkeypatch):
    return await install_runtime_fakes(monkeypatch)


async def _collect(task_id: str, **kwargs) -> list:
    return [frame async for frame in follow_run_events(task_id, **kwargs)]


async def test_replay_crosses_pause_into_resumed_terminal(fake):
    task_id = "pause-cross"
    await store.publish_event(task_id, "chunk", {"type": "chunk", "content": "before"})
    await store.publish_event(
        task_id,
        "done",
        {"type": "done", "task_state": "waiting_approval"},
        terminal=True,
        pause=True,
    )
    await store.publish_event(task_id, "chunk", {"type": "chunk", "content": "after"})
    await store.publish_event(
        task_id,
        "done",
        {"type": "done", "task_state": "completed", "final_answer": "done"},
        terminal=True,
    )

    frames = await _collect(task_id, last_event_id=None, block_ms=1)
    assert [f.event for f in frames] == ["chunk", "done", "chunk", "done"]
    assert frames[1].pause is True and frames[1].terminal is True
    assert frames[-1].terminal is True and frames[-1].pause is False
    assert frames[-1].data["task_state"] == "completed"


async def test_replay_ending_on_pause_ends_episode_once(fake):
    task_id = "pause-end"
    await store.publish_event(task_id, "chunk", {"type": "chunk", "content": "x"})
    await store.publish_event(
        task_id,
        "done",
        {"type": "done", "task_state": "waiting_plan_approval"},
        terminal=True,
        pause=True,
    )

    frames = await _collect(task_id, last_event_id=None, block_ms=1)
    assert [f.event for f in frames] == ["chunk", "done"]
    assert frames[-1].pause is True


async def test_cursor_at_pause_uses_terminal_probe_without_crossing(fake):
    task_id = "pause-probe"
    await store.publish_event(task_id, "chunk", {"type": "chunk", "content": "x"})
    await store.publish_event(
        task_id,
        "done",
        {"type": "done", "task_state": "waiting_approval"},
        terminal=True,
        pause=True,
    )
    pause_id = await store.last_event_id(task_id)

    async def _probe() -> str:
        return "waiting_approval"

    frames = await _collect(
        task_id,
        last_event_id=pause_id,
        block_ms=1,
        terminal_probe=_probe,
    )
    assert [f.event for f in frames] == ["done"]
    assert frames[0].data["task_state"] == "waiting_approval"


async def test_terminal_entry_still_stops_replay_immediately(fake):
    task_id = "final-stop"
    await store.publish_event(
        task_id, "done", {"type": "done", "task_state": "completed"}, terminal=True
    )
    await store.publish_event(task_id, "chunk", {"type": "chunk", "content": "late"})

    frames = await _collect(task_id, last_event_id=None, block_ms=1)
    assert [f.event for f in frames] == ["done"]


async def test_pause_transport_field_is_not_sent_in_event_data(fake):
    task_id = "pause-data"
    await store.publish_event(
        task_id,
        "done",
        {"type": "done", "task_state": "waiting_approval"},
        terminal=True,
        pause=True,
    )
    raw = fake.streams[keys.events_key(task_id)][-1][1]
    assert raw[store.PAUSE_FIELD] == "1"
    assert raw[store.TERMINAL_FIELD] == "1"
    assert "pause" not in raw["data"]

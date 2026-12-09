"""Batch 48 — service seam: existing task id + lease fence + worker dispatch.

These tests exercise the real ``AgentService.chat`` wrapper and the worker's
``_default_run_agent`` dispatch with a fake PER loop / fake service methods, so
the production wiring (not just the runtime modules) is covered without LLM or
external services.
"""

from unittest.mock import AsyncMock

import pytest

from app.agent.config import AgentConfig
from app.agent.events import AgentEvent
from app.worker import agent_worker
from tests.unit.agent_runtime_fakes import install_runtime_fakes


class _FakeLoop:
    def __init__(self, **kwargs):
        self.__dict__.update(kwargs)
        self.cancel_check = None
        self.run_failed = False
        self.run_failure = None
        self.paused_for_approval = False
        self.paused_for_plan_approval = False
        self.paused_for_final_commit = False
        self.run_cancelled = False
        self.last_execution_context = None

    def _get_tools(self):
        return []

    async def run(self, query, **kwargs):
        yield AgentEvent(type="chunk", content="接缝答案")
        yield AgentEvent(type="done", task_state="completed", final_answer="接缝答案")


@pytest.fixture
def fake_redis(monkeypatch):
    async def _install():
        return await install_runtime_fakes(monkeypatch)

    return _install


async def test_service_chat_uses_existing_task_and_never_creates_one(monkeypatch):
    import app.agent.service as service_module

    monkeypatch.setattr(service_module, "PERAgentLoop", _FakeLoop)
    monkeypatch.setattr(service_module.agent_service, "_client", object())
    monkeypatch.setattr(
        service_module.agent_service, "_resolve_tool_whitelist", AsyncMock(return_value=None)
    )
    create_task = AsyncMock(side_effect=AssertionError("must not create a second task row"))
    monkeypatch.setattr(service_module.checkpoint, "create_task", create_task)
    mark = AsyncMock(return_value=True)
    monkeypatch.setattr(service_module.checkpoint, "mark_terminal", mark)
    monkeypatch.setattr(
        service_module.checkpoint, "read_final_delivery_state", AsyncMock(return_value=False)
    )
    monkeypatch.setattr(service_module, "notify_task_terminal", AsyncMock())

    fence_calls = {"n": 0}

    async def fence():
        fence_calls["n"] += 1
        return True

    events = []
    async for event in service_module.agent_service.chat(
        query="队列问题",
        history=[],
        organization_id=7,
        user_id=1,
        config=AgentConfig(enable_memory=False, enable_experience=False),
        existing_task_id="task-existing-1",
        fence=fence,
    ):
        events.append(event)

    assert [event.type for event in events] == ["thinking", "chunk", "done"]
    create_task.assert_not_awaited()
    assert fence_calls["n"] >= 1
    mark.assert_awaited_once()
    assert mark.await_args.args[0] == "task-existing-1"


async def test_service_chat_inline_still_creates_task_when_no_existing(monkeypatch):
    import app.agent.service as service_module

    monkeypatch.setattr(service_module, "PERAgentLoop", _FakeLoop)
    monkeypatch.setattr(service_module.agent_service, "_client", object())
    monkeypatch.setattr(
        service_module.agent_service, "_resolve_tool_whitelist", AsyncMock(return_value=None)
    )
    create_task = AsyncMock(return_value=None)
    monkeypatch.setattr(service_module.checkpoint, "create_task", create_task)
    monkeypatch.setattr(service_module, "notify_task_terminal", AsyncMock())

    async for _event in service_module.agent_service.chat(
        query="内联问题",
        history=[],
        organization_id=7,
        user_id=1,
        config=AgentConfig(enable_memory=False, enable_experience=False),
    ):
        pass

    create_task.assert_awaited_once()


async def test_failed_fence_skips_terminal_write(monkeypatch):
    import app.agent.service as service_module

    monkeypatch.setattr(service_module, "PERAgentLoop", _FakeLoop)
    monkeypatch.setattr(service_module.agent_service, "_client", object())
    monkeypatch.setattr(
        service_module.agent_service, "_resolve_tool_whitelist", AsyncMock(return_value=None)
    )
    mark = AsyncMock(return_value=True)
    monkeypatch.setattr(service_module.checkpoint, "mark_terminal", mark)
    monkeypatch.setattr(
        service_module.checkpoint, "read_final_delivery_state", AsyncMock(return_value=False)
    )
    monkeypatch.setattr(service_module, "notify_task_terminal", AsyncMock())

    async def stale_fence():
        return False

    events = []
    async for event in service_module.agent_service.chat(
        query="队列问题",
        history=[],
        organization_id=7,
        user_id=1,
        config=AgentConfig(enable_memory=False, enable_experience=False),
        existing_task_id="task-stale-1",
        fence=stale_fence,
    ):
        events.append(event)

    assert not mark.await_count, "a stale worker must not write a terminal state"
    assert events  # the run itself still streamed; only the write was refused


# ── Worker dispatch (fresh vs resume) ──────────────────────────────────────


async def test_worker_dispatch_calls_chat_for_fresh_runs(monkeypatch):
    captured = {}

    async def fake_chat(**kwargs):
        captured.update(kwargs)
        yield AgentEvent(type="done", task_state="completed")

    async def fake_resume(*args, **kwargs):
        raise AssertionError("fresh run must not use resume_chat")

    monkeypatch.setattr(agent_worker.agent_service, "chat", fake_chat)
    monkeypatch.setattr(agent_worker.agent_service, "resume_chat", fake_resume)
    cfg = {
        "query": "q",
        "history": [],
        "session_id": None,
        "config": {},
        "referenced_document_ids": [],
        "request_id": "r",
        "user_id": 1,
        "organization_id": 7,
    }
    fence = AsyncMock(return_value=True)
    events = [
        event
        async for event in agent_worker._default_run_agent(
            task_id="t1", cfg=cfg, resume_payload=None, fence=fence
        )
    ]
    assert events and events[0].type == "done"
    # Batch 53 regression guard: the production dispatch must use the real
    # ``existing_task_id`` keyword (``task_id`` is not a chat() parameter).
    assert captured["existing_task_id"] == "t1"
    assert "task_id" not in captured
    assert captured["fence"] is fence
    assert captured["organization_id"] == 7


async def test_worker_dispatch_calls_resume_chat_for_resumed_runs(monkeypatch):
    captured = {}

    async def fake_chat(**kwargs):
        raise AssertionError("resumed run must not use fresh chat")

    async def fake_resume(task_id, user_id, **kwargs):
        captured.update({"task_id": task_id, "user_id": user_id, **kwargs})
        yield AgentEvent(type="done", task_state="completed")

    monkeypatch.setattr(agent_worker.agent_service, "chat", fake_chat)
    monkeypatch.setattr(agent_worker.agent_service, "resume_chat", fake_resume)
    cfg = {
        "query": "q",
        "history": [],
        "session_id": None,
        "config": {},
        "referenced_document_ids": [],
        "request_id": "r",
        "user_id": 3,
        "organization_id": 7,
    }
    fence = AsyncMock(return_value=True)
    events = [
        event
        async for event in agent_worker._default_run_agent(
            task_id="t2", cfg=cfg, resume_payload={"v": 1}, fence=fence
        )
    ]
    assert events and events[0].type == "done"
    assert captured["task_id"] == "t2"
    assert captured["user_id"] == 3
    assert captured["claim"] is False
    assert captured["fence"] is fence

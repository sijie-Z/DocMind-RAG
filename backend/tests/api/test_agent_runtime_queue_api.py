"""Batch 48 — queue-mode API contract: default inline unchanged, enqueue + SSE follow.

All external services are replaced (auth, quota, store, follower, task rows);
the routing/response shape is what is under test.  Real worker/DB behavior is
covered by tests/unit/test_agent_runtime_worker.py.
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

from app.agent.config import AgentConfig
from app.agent.events import AgentEvent
from app.agent.runtime.follower import RunFrame
from app.core.config import settings
from app.core.security import get_current_user
from app.models.agent_task import AgentTask, TaskStatus


@pytest.fixture
def client():
    from app.main import app

    return TestClient(app)


def _mock_user(user_id: int = 1, org_id: int | None = 1):
    class _User:
        pass

    user = _User()
    user.id = user_id
    user.organization_id = org_id
    user.is_active = True
    return user


@pytest.fixture
def auth():
    from app.main import app

    user = _mock_user()
    app.dependency_overrides[get_current_user] = lambda: user
    yield user
    app.dependency_overrides.pop(get_current_user, None)


@pytest.fixture(autouse=True)
def _no_external_io(monkeypatch):
    import app.api.v1.endpoints.agent as agent_api

    async def _config(body, user_id):
        return AgentConfig()

    async def _quota(*args, **kwargs):
        return None

    async def _resolve(_db, _user):
        return SimpleNamespace(source="server", client=None, model="server-model")

    monkeypatch.setattr(agent_api, "_build_agent_config", _config)
    monkeypatch.setattr(agent_api.organization_settings_service, "ensure_monthly_quota", _quota)
    monkeypatch.setattr(agent_api, "resolve_for_user", _resolve)
    return agent_api


def _queue_follower(frames):
    async def _follow(task_id, **kwargs):
        for frame in frames:
            yield frame

    return _follow


def _task(status: TaskStatus = TaskStatus.PENDING) -> AgentTask:
    return AgentTask(
        id="task00000048",
        user_id=1,
        organization_id=1,
        query="队列问题",
        status=status,
    )


# ── Default inline mode is unchanged ────────────────────────────────────────


def test_default_inline_chat_never_enqueues(client, auth, monkeypatch):
    import app.api.v1.endpoints.agent as agent_api

    async def _pending(**kwargs):
        raise AssertionError("inline mode must not create PENDING runtime tasks")

    called = {"chat": 0}

    async def _chat(**kwargs):
        called["chat"] += 1
        yield AgentEvent(type="chunk", content="内联答案", task_id="t-inline")
        yield AgentEvent(type="done", task_state="completed", final_answer="内联答案")

    monkeypatch.setattr(agent_api.checkpoint, "create_pending_task", _pending)
    monkeypatch.setattr(agent_api.agent_service, "chat", _chat)
    monkeypatch.setattr(settings, "AGENT_RUNTIME_MODE", "inline")

    response = client.post("/api/v1/agent/chat", json={"query": "你好"})

    assert response.status_code == 200
    assert called["chat"] == 1
    assert "内联答案" in response.text
    assert response.headers["content-type"].startswith("text/event-stream")


def test_inline_mode_ignores_queue_flag(client, auth, monkeypatch):
    import app.api.v1.endpoints.agent as agent_api

    async def _pending(**kwargs):
        raise AssertionError("queue branch must be unreachable in inline mode")

    async def _chat(**kwargs):
        yield AgentEvent(type="done", task_state="completed", final_answer="ok")

    monkeypatch.setattr(agent_api.checkpoint, "create_pending_task", _pending)
    monkeypatch.setattr(agent_api.agent_service, "chat", _chat)
    monkeypatch.setattr(settings, "AGENT_RUNTIME_MODE", "queue-but-typo")

    response = client.post("/api/v1/agent/chat", json={"query": "你好"})
    assert response.status_code == 200
    assert "ok" in response.text


# ── Queue mode: enqueue + follow ────────────────────────────────────────────


def test_queue_mode_creates_pending_task_enqueues_and_follows_stream(client, auth, monkeypatch):
    import app.api.v1.endpoints.agent as agent_api

    captured = {
        "pending": None,
        "stored": None,
        "enqueued": [],
        "order": [],
        "task_id": None,
    }

    async def _pending(**kwargs):
        captured["order"].append("db")
        captured["pending"] = kwargs
        return kwargs["task_id"]

    async def _store(task_id, payload):
        captured["order"].append("config")
        captured["task_id"] = task_id
        captured["stored"] = payload
        return payload

    async def _own(task_id):
        captured["order"].append("owner")

    async def _enqueue(task_id, claim_kind="fresh"):
        captured["order"].append("enqueue")
        captured["enqueued"].append((task_id, claim_kind))
        return "1-0"

    monkeypatch.setattr(settings, "AGENT_RUNTIME_MODE", "queue")
    monkeypatch.setattr(agent_api.checkpoint, "create_pending_task", _pending)
    monkeypatch.setattr(agent_api.runtime_store, "store_run_config", _store)
    monkeypatch.setattr(agent_api.runtime_store, "mark_queue_owned", _own)
    monkeypatch.setattr(agent_api.runtime_store, "enqueue_run", _enqueue)
    monkeypatch.setattr(
        agent_api.runtime_follower,
        "follow_run_events",
        _queue_follower(
            [
                RunFrame(
                    id="2-0",
                    event="thinking",
                    data={"type": "thinking", "content": "执行中", "task_id": "task-queue-1"},
                ),
                RunFrame(
                    id="3-0",
                    event="done",
                    data={
                        "type": "done",
                        "content": "",
                        "task_id": "task-queue-1",
                        "task_state": "completed",
                        "final_answer": "队列答案",
                    },
                    terminal=True,
                ),
            ]
        ),
    )

    response = client.post("/api/v1/agent/chat", json={"query": "队列问题"})

    assert response.status_code == 200
    assert captured["pending"]["query"] == "队列问题"
    assert captured["pending"]["organization_id"] == 1
    assert captured["stored"]["query"] == "队列问题"
    assert captured["stored"]["user_id"] == 1
    # Residual 1: Redis config + owner are written BEFORE the DB row, and every
    # step uses the same pre-generated task id.
    assert captured["order"] == ["config", "owner", "db", "enqueue"]
    assert captured["pending"]["task_id"] == captured["task_id"]
    assert captured["enqueued"] == [(captured["task_id"], "fresh")]
    body = response.text
    assert "任务已入队" in body
    assert captured["task_id"] in body
    assert "task-queue-1" in body
    assert "event: done" in body
    assert "id: 3-0" in body
    assert "队列答案" in body


def test_queue_enqueue_failure_is_http_503_and_fails_task(client, auth, monkeypatch):
    import app.api.v1.endpoints.agent as agent_api

    captured = {"task_id": None}

    async def _pending(**kwargs):
        captured["task_id"] = kwargs["task_id"]
        return kwargs["task_id"]

    async def _store(task_id, payload):
        return payload

    async def _enqueue(task_id, claim_kind="fresh"):
        from app.agent.runtime.store import RuntimeUnavailable

        raise RuntimeUnavailable("redis down")

    mark = AsyncMock(return_value=False)
    promote = AsyncMock(return_value=True)
    revoke = AsyncMock(return_value=None)
    monkeypatch.setattr(settings, "AGENT_RUNTIME_MODE", "queue")
    monkeypatch.setattr(agent_api.checkpoint, "create_pending_task", _pending)
    monkeypatch.setattr(agent_api.checkpoint, "mark_terminal", mark)
    monkeypatch.setattr(agent_api.runtime_claim, "promote_pending_to_running", promote)
    monkeypatch.setattr(agent_api.runtime_store, "store_run_config", _store)
    monkeypatch.setattr(agent_api.runtime_store, "mark_queue_owned", AsyncMock(return_value=None))
    monkeypatch.setattr(agent_api.runtime_store, "revoke_queue_ownership", revoke)
    monkeypatch.setattr(agent_api.runtime_store, "enqueue_run", _enqueue)

    response = client.post("/api/v1/agent/chat", json={"query": "队列问题"})

    assert response.status_code == 503
    revoke.assert_awaited_once_with(captured["task_id"])
    promote.assert_awaited_once_with(captured["task_id"])
    mark.assert_awaited_once()
    assert mark.await_args.args[1] == TaskStatus.FAILED


def test_queue_config_invalid_is_http_422_without_db_row(client, auth, monkeypatch):
    import app.api.v1.endpoints.agent as agent_api

    captured = {"task_id": None}

    async def _pending(**kwargs):
        raise AssertionError("config must be written before the DB row exists")

    async def _store(task_id, payload):
        captured["task_id"] = task_id
        from app.agent.runtime.store import RuntimeConfigError

        raise RuntimeConfigError("too big")

    promote = AsyncMock(return_value=True)
    revoke = AsyncMock(return_value=None)
    monkeypatch.setattr(settings, "AGENT_RUNTIME_MODE", "queue")
    monkeypatch.setattr(agent_api.checkpoint, "create_pending_task", _pending)
    monkeypatch.setattr(agent_api.runtime_claim, "promote_pending_to_running", promote)
    monkeypatch.setattr(agent_api.runtime_store, "store_run_config", _store)
    monkeypatch.setattr(agent_api.runtime_store, "revoke_queue_ownership", revoke)

    response = client.post("/api/v1/agent/chat", json={"query": "队列问题"})

    assert response.status_code == 422
    revoke.assert_awaited_once_with(captured["task_id"])
    promote.assert_not_awaited()


def test_queue_chat_with_last_event_id_is_gone(client, auth, monkeypatch):
    import app.api.v1.endpoints.agent as agent_api

    async def _pending(**kwargs):
        raise AssertionError("replay request must not enqueue again")

    monkeypatch.setattr(settings, "AGENT_RUNTIME_MODE", "queue")
    monkeypatch.setattr(agent_api.checkpoint, "create_pending_task", _pending)

    response = client.post(
        "/api/v1/agent/chat",
        json={"query": "队列问题"},
        headers={"Last-Event-ID": "1700000000000-2"},
    )
    assert response.status_code == 200
    assert "SSE_RESUME_GONE" in response.text


def test_user_command_stays_inline_in_queue_mode(client, auth, monkeypatch):
    import app.api.v1.endpoints.agent as agent_api

    async def _pending(**kwargs):
        raise AssertionError("commands must not create runtime tasks")

    monkeypatch.setattr(settings, "AGENT_RUNTIME_MODE", "queue")
    monkeypatch.setattr(settings, "COMMANDS_ENABLED", True)
    monkeypatch.setattr(agent_api.checkpoint, "create_pending_task", _pending)

    body = agent_api.AgentChatRequest(query="/status")
    assert agent_api._queue_mode_active(body) is False


# ── Resume gate (queue mode must not double-run alongside a worker) ─────────


def test_queue_resume_blocks_while_worker_holds_lease(client, auth, monkeypatch):
    import app.api.v1.endpoints.agent as agent_api

    monkeypatch.setattr(settings, "AGENT_RUNTIME_MODE", "queue")
    monkeypatch.setattr(
        agent_api.checkpoint, "load_task", AsyncMock(return_value=_task(TaskStatus.RUNNING))
    )
    monkeypatch.setattr(agent_api.runtime_store, "lease_exists", AsyncMock(return_value=True))
    prepare = AsyncMock()
    monkeypatch.setattr(agent_api.agent_service, "prepare_resume", prepare)

    response = client.post("/api/v1/agent/tasks/task00000048/resume")

    assert response.status_code == 409
    assert response.json()["error_code"] == "TASK_BUSY"
    prepare.assert_not_awaited()


def test_queue_resume_allowed_when_no_worker_lease(client, auth, monkeypatch):
    import app.api.v1.endpoints.agent as agent_api

    task = _task(TaskStatus.FAILED)
    monkeypatch.setattr(settings, "AGENT_RUNTIME_MODE", "queue")
    monkeypatch.setattr(agent_api.checkpoint, "load_task", AsyncMock(return_value=task))
    monkeypatch.setattr(agent_api.runtime_store, "lease_exists", AsyncMock(return_value=False))
    prepare = AsyncMock(return_value=(task, None))
    monkeypatch.setattr(agent_api.checkpoint, "prepare_queue_resume", prepare)
    monkeypatch.setattr(agent_api.runtime_store, "last_event_id", AsyncMock(return_value=None))
    arm = AsyncMock(return_value="entry-1")
    monkeypatch.setattr(agent_api.runtime_queue_resume, "arm_continuation", arm)

    async def _resume(*args, **kwargs):
        raise AssertionError("queue mode must re-enqueue, never resume inline")

    monkeypatch.setattr(agent_api.agent_service, "resume_chat", _resume)
    monkeypatch.setattr(
        agent_api,
        "_queue_continuation_response",
        lambda **kwargs: {"success": True, "data": {"task_id": kwargs["task_id"]}},
    )

    response = client.post("/api/v1/agent/tasks/task00000048/resume")

    assert response.status_code == 200
    prepare.assert_awaited_once()
    arm.assert_awaited_once()
    assert arm.await_args.kwargs["claim_kind"] == "manual_resume"


# ── Stream endpoint / cancel ────────────────────────────────────────────────


def test_task_stream_endpoint_follows_events(client, auth, monkeypatch):
    import app.api.v1.endpoints.agent as agent_api

    load = AsyncMock(return_value=_task(TaskStatus.RUNNING))
    monkeypatch.setattr(agent_api.checkpoint, "load_task", load)
    monkeypatch.setattr(
        agent_api.runtime_follower,
        "follow_run_events",
        _queue_follower(
            [
                RunFrame(id="1-0", event="chunk", data={"type": "chunk", "content": "a"}),
                RunFrame(
                    id="2-0",
                    event="done",
                    data={"type": "done", "task_state": "completed"},
                    terminal=True,
                ),
            ]
        ),
    )

    response = client.get("/api/v1/agent/tasks/task00000048/stream")

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    assert "event: chunk" in response.text
    assert "id: 2-0" in response.text
    load.assert_awaited_once()


def test_cancel_pending_queue_task_converges_cancelled(client, auth, monkeypatch):
    import app.api.v1.endpoints.agent as agent_api

    monkeypatch.setattr(settings, "AGENT_RUNTIME_MODE", "queue")
    monkeypatch.setattr(
        agent_api.checkpoint, "load_task", AsyncMock(return_value=_task(TaskStatus.PENDING))
    )
    monkeypatch.setattr(
        agent_api.checkpoint, "read_final_delivery_state", AsyncMock(return_value=False)
    )
    mark = AsyncMock(return_value=True)
    request_cancel = AsyncMock(return_value=True)
    publish = AsyncMock(return_value="1-0")
    monkeypatch.setattr(agent_api.checkpoint, "mark_terminal", mark)
    monkeypatch.setattr(agent_api.checkpoint, "request_cancel", request_cancel)
    monkeypatch.setattr(agent_api, "notify_task_terminal", AsyncMock())
    monkeypatch.setattr(agent_api.runtime_store, "publish_event", publish)

    response = client.post("/api/v1/agent/tasks/task00000048/cancel")

    assert response.status_code == 200
    assert response.json()["data"]["state"] == "cancelled"
    mark.assert_awaited_once()
    assert mark.await_args.args[1] == TaskStatus.CANCELLED
    request_cancel.assert_awaited_once_with("task00000048")
    publish.assert_awaited_once()
    assert publish.await_args.kwargs.get("terminal") is True

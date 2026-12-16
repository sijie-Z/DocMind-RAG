"""Batch 53 — queue-mode HITL API: decide → re-arm → enqueue → follow.

The request must never execute the continuation inline.  These tests patch the
decision/arm/follow seams and assert the routing contract + 409 semantics.
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

from app.core.config import settings
from app.core.security import get_current_user
from app.models.agent_task import AgentTask, TaskStatus

TASK_ID = "task00000053"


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

    async def _quota(*args, **kwargs):
        return None

    async def _resolve(_db, _user):
        return SimpleNamespace(source="server", client=None, model="server-model")

    monkeypatch.setattr(agent_api.organization_settings_service, "ensure_monthly_quota", _quota)
    monkeypatch.setattr(agent_api, "resolve_for_user", _resolve)
    monkeypatch.setattr(agent_api.runtime_store, "lease_exists", AsyncMock(return_value=False))
    # Queue-mode approval/plan endpoints perform the ownership check before the
    # lease probe; default it to a WAITING task and override per test.
    monkeypatch.setattr(
        agent_api.checkpoint,
        "load_task",
        AsyncMock(return_value=_task(TaskStatus.WAITING_APPROVAL)),
    )
    monkeypatch.setattr(settings, "AGENT_RUNTIME_MODE", "queue")
    return agent_api


def _task(status: TaskStatus) -> AgentTask:
    return AgentTask(
        id=TASK_ID,
        user_id=1,
        organization_id=1,
        query="队列审批",
        status=status,
    )


def _continuation_stub(captured: dict):
    def _stub(**kwargs):
        captured.update(kwargs)
        return JSONResponse(
            {
                "ok": True,
                "task_id": kwargs["task_id"],
                "last_event_id": kwargs["last_event_id"],
                "lead": kwargs["lead_message"],
            }
        )

    return _stub


def _inline_must_not_run(monkeypatch, agent_api):
    async def _boom(*args, **kwargs):
        raise AssertionError("queue mode must not execute the continuation inline")

    monkeypatch.setattr(agent_api.agent_service, "resume_chat", _boom)


# ── Tool approval ───────────────────────────────────────────────────────────


def test_queue_approval_rearms_and_enqueues_without_inline(client, auth, monkeypatch):
    import app.api.v1.endpoints.agent as agent_api

    task = _task(TaskStatus.RUNNING)
    decision = AsyncMock(
        return_value=(task, {"session_id": None}, {"decision": "approve", "tool_name": "t"})
    )
    monkeypatch.setattr(agent_api.checkpoint, "apply_approval_decision", decision)
    monkeypatch.setattr(agent_api.runtime_store, "last_event_id", AsyncMock(return_value="12-0"))
    arm = AsyncMock(return_value="13-0")
    monkeypatch.setattr(agent_api.runtime_queue_resume, "arm_continuation", arm)
    captured: dict = {}
    monkeypatch.setattr(agent_api, "_queue_continuation_response", _continuation_stub(captured))
    _inline_must_not_run(monkeypatch, agent_api)

    response = client.post(
        f"/api/v1/agent/tasks/{TASK_ID}/approval",
        json={"decision": "approve", "approval_id": "hash-1"},
    )

    assert response.status_code == 200
    assert response.json()["last_event_id"] == "12-0"
    kwargs = decision.await_args.kwargs
    assert kwargs["queue_resume"] is True
    assert kwargs["approval_id"] == "hash-1"
    arm.assert_awaited_once()
    assert arm.await_args.kwargs["claim_kind"] == "approval_resume"
    assert captured["task_id"] == TASK_ID


def test_queue_duplicate_approval_is_409(client, auth, monkeypatch):
    import app.api.v1.endpoints.agent as agent_api

    monkeypatch.setattr(
        agent_api.checkpoint,
        "apply_approval_decision",
        AsyncMock(side_effect=agent_api.checkpoint.TaskNotWaitingApprovalError("already decided")),
    )
    arm = AsyncMock()
    monkeypatch.setattr(agent_api.runtime_queue_resume, "arm_continuation", arm)

    response = client.post(f"/api/v1/agent/tasks/{TASK_ID}/approval", json={"decision": "approve"})

    assert response.status_code == 409
    assert response.json()["error_code"] == "TASK_NOT_WAITING_APPROVAL"
    arm.assert_not_awaited()


def test_queue_stale_approval_fingerprint_is_409(client, auth, monkeypatch):
    import app.api.v1.endpoints.agent as agent_api

    monkeypatch.setattr(
        agent_api.checkpoint,
        "apply_approval_decision",
        AsyncMock(side_effect=agent_api.checkpoint.TaskApprovalStaleError("stale")),
    )
    response = client.post(
        f"/api/v1/agent/tasks/{TASK_ID}/approval",
        json={"decision": "approve", "approval_id": "old-hash"},
    )
    assert response.status_code == 409
    assert response.json()["error_code"] == "TASK_APPROVAL_STALE"


def test_queue_approval_409_while_worker_lease_is_held(client, auth, monkeypatch):
    import app.api.v1.endpoints.agent as agent_api

    monkeypatch.setattr(agent_api.runtime_store, "lease_exists", AsyncMock(return_value=True))
    decision = AsyncMock()
    monkeypatch.setattr(agent_api.checkpoint, "apply_approval_decision", decision)

    response = client.post(f"/api/v1/agent/tasks/{TASK_ID}/approval", json={"decision": "approve"})

    assert response.status_code == 409
    assert response.json()["error_code"] == "TASK_BUSY"
    decision.assert_not_awaited()


def test_queue_approval_checks_ownership_before_the_lease_probe(client, auth, monkeypatch):
    """Non-owner must get 404 without revealing worker-lease state (409 oracle)."""
    import app.api.v1.endpoints.agent as agent_api

    monkeypatch.setattr(
        agent_api.checkpoint,
        "load_task",
        AsyncMock(side_effect=agent_api.checkpoint.TaskNotFoundError("not yours")),
    )
    lease = AsyncMock(return_value=True)
    monkeypatch.setattr(agent_api.runtime_store, "lease_exists", lease)
    decision = AsyncMock()
    monkeypatch.setattr(agent_api.checkpoint, "apply_approval_decision", decision)

    response = client.post(f"/api/v1/agent/tasks/{TASK_ID}/approval", json={"decision": "approve"})

    assert response.status_code == 404
    lease.assert_not_awaited()
    decision.assert_not_awaited()


# ── Plan approval ───────────────────────────────────────────────────────────


def test_queue_plan_approval_rearms_with_plan_binding(client, auth, monkeypatch):
    import app.api.v1.endpoints.agent as agent_api

    task = _task(TaskStatus.RUNNING)
    decision = AsyncMock(
        return_value=(task, {"session_id": None}, {"decision": "approve", "plan_id": "p1"})
    )
    monkeypatch.setattr(agent_api.checkpoint, "apply_plan_approval_decision", decision)
    monkeypatch.setattr(agent_api.runtime_store, "last_event_id", AsyncMock(return_value="20-0"))
    arm = AsyncMock(return_value="21-0")
    monkeypatch.setattr(agent_api.runtime_queue_resume, "arm_continuation", arm)
    captured: dict = {}
    monkeypatch.setattr(agent_api, "_queue_continuation_response", _continuation_stub(captured))
    _inline_must_not_run(monkeypatch, agent_api)

    response = client.post(
        f"/api/v1/agent/tasks/{TASK_ID}/plan-approval",
        json={"decision": "approve", "plan_id": "p1"},
    )

    assert response.status_code == 200
    kwargs = decision.await_args.kwargs
    assert kwargs["queue_resume"] is True
    assert kwargs["plan_id"] == "p1"
    assert arm.await_args.kwargs["claim_kind"] == "approval_resume"


def test_queue_plan_reject_terminal_publishes_rejected(client, auth, monkeypatch):
    import app.api.v1.endpoints.agent as agent_api

    task = _task(TaskStatus.REJECTED)
    monkeypatch.setattr(
        agent_api.checkpoint,
        "apply_plan_approval_decision",
        AsyncMock(
            return_value=(
                task,
                {"session_id": None},
                {"decision": "reject", "terminal": True, "rejections": 2, "message": "no"},
            )
        ),
    )
    publish = AsyncMock()
    monkeypatch.setattr(agent_api.runtime_store, "publish_event", publish)
    arm = AsyncMock()
    monkeypatch.setattr(agent_api.runtime_queue_resume, "arm_continuation", arm)

    response = client.post(
        f"/api/v1/agent/tasks/{TASK_ID}/plan-approval", json={"decision": "reject"}
    )

    assert response.status_code == 200
    assert response.json()["data"]["state"] == "rejected"
    arm.assert_not_awaited()
    publish.assert_awaited_once()
    assert publish.await_args.kwargs.get("terminal") is True
    assert publish.await_args.args[2]["task_state"] == "rejected"


# ── Resume ──────────────────────────────────────────────────────────────────


def test_queue_resume_enqueues_manual_resume_without_inline(client, auth, monkeypatch):
    import app.api.v1.endpoints.agent as agent_api

    task = _task(TaskStatus.RUNNING)
    monkeypatch.setattr(agent_api.checkpoint, "load_task", AsyncMock(return_value=task))
    monkeypatch.setattr(agent_api.runtime_store, "lease_exists", AsyncMock(return_value=False))
    prepare = AsyncMock(return_value=(task, None))
    monkeypatch.setattr(agent_api.checkpoint, "prepare_queue_resume", prepare)
    monkeypatch.setattr(agent_api.runtime_store, "last_event_id", AsyncMock(return_value="30-0"))
    arm = AsyncMock(return_value="31-0")
    monkeypatch.setattr(agent_api.runtime_queue_resume, "arm_continuation", arm)
    captured: dict = {}
    monkeypatch.setattr(agent_api, "_queue_continuation_response", _continuation_stub(captured))
    _inline_must_not_run(monkeypatch, agent_api)

    response = client.post(f"/api/v1/agent/tasks/{TASK_ID}/resume")

    assert response.status_code == 200
    prepare.assert_awaited_once()
    assert arm.await_args.kwargs["claim_kind"] == "manual_resume"
    assert captured["last_event_id"] == "30-0"


def test_queue_resume_409_while_worker_holds_lease(client, auth, monkeypatch):
    import app.api.v1.endpoints.agent as agent_api

    monkeypatch.setattr(
        agent_api.checkpoint,
        "load_task",
        AsyncMock(return_value=_task(TaskStatus.RUNNING)),
    )
    monkeypatch.setattr(agent_api.runtime_store, "lease_exists", AsyncMock(return_value=True))
    prepare = AsyncMock()
    monkeypatch.setattr(agent_api.checkpoint, "prepare_queue_resume", prepare)

    response = client.post(f"/api/v1/agent/tasks/{TASK_ID}/resume")

    assert response.status_code == 409
    assert response.json()["error_code"] == "TASK_BUSY"
    prepare.assert_not_awaited()


# ── Cancel vs approval ──────────────────────────────────────────────────────


def test_queue_cancel_waiting_cas_winner_returns_cancelled(client, auth, monkeypatch):
    import app.api.v1.endpoints.agent as agent_api

    monkeypatch.setattr(
        agent_api.checkpoint,
        "read_final_delivery_state",
        AsyncMock(return_value=False),
    )
    monkeypatch.setattr(
        agent_api.checkpoint,
        "load_task",
        AsyncMock(return_value=_task(TaskStatus.WAITING_APPROVAL)),
    )
    cancel = AsyncMock(return_value=True)
    monkeypatch.setattr(agent_api.checkpoint, "cancel_waiting_task", cancel)
    monkeypatch.setattr(agent_api.checkpoint, "request_cancel", AsyncMock(return_value=True))
    monkeypatch.setattr(agent_api, "notify_task_terminal", AsyncMock())
    publish = AsyncMock()
    monkeypatch.setattr(agent_api.runtime_store, "publish_event", publish)

    response = client.post(f"/api/v1/agent/tasks/{TASK_ID}/cancel")

    assert response.status_code == 200
    assert response.json()["data"]["state"] == "cancelled"
    cancel.assert_awaited_once()
    assert publish.await_args.kwargs.get("terminal") is True


def test_queue_cancel_cas_lost_to_approval_returns_202(client, auth, monkeypatch):
    import app.api.v1.endpoints.agent as agent_api

    waiting = _task(TaskStatus.WAITING_APPROVAL)
    running = _task(TaskStatus.RUNNING)
    monkeypatch.setattr(
        agent_api.checkpoint,
        "read_final_delivery_state",
        AsyncMock(return_value=False),
    )
    monkeypatch.setattr(
        agent_api.checkpoint,
        "load_task",
        AsyncMock(side_effect=[waiting, running]),
    )
    monkeypatch.setattr(agent_api.checkpoint, "cancel_waiting_task", AsyncMock(return_value=False))
    monkeypatch.setattr(agent_api.checkpoint, "request_cancel", AsyncMock(return_value=True))

    response = client.post(f"/api/v1/agent/tasks/{TASK_ID}/cancel")

    assert response.status_code == 202
    assert response.json()["data"]["state"] == "cancel_requested"


def test_queue_cancel_cas_lost_to_terminal_returns_409(client, auth, monkeypatch):
    import app.api.v1.endpoints.agent as agent_api

    waiting = _task(TaskStatus.WAITING_APPROVAL)
    completed = _task(TaskStatus.COMPLETED)
    monkeypatch.setattr(
        agent_api.checkpoint,
        "read_final_delivery_state",
        AsyncMock(return_value=False),
    )
    monkeypatch.setattr(
        agent_api.checkpoint,
        "load_task",
        AsyncMock(side_effect=[waiting, completed]),
    )
    monkeypatch.setattr(agent_api.checkpoint, "cancel_waiting_task", AsyncMock(return_value=False))

    response = client.post(f"/api/v1/agent/tasks/{TASK_ID}/cancel")

    assert response.status_code == 409
    assert response.json()["error_code"] == "TASK_NOT_CANCELLABLE"


def test_queue_approval_passes_task_owner_user_id_when_approved_by_admin(client, auth, monkeypatch):
    """Phase 0 回归：管理员代审批他人任务时，endpoint 必须向 _queue_continuation_response 传 task.user_id。

    变异点：删除 decide_agent_task_approval 中传给 _queue_continuation_response 的
    ``owner_user_id`` 参数 → 本用例红。
    """
    import app.api.v1.endpoints.agent as agent_api

    owned_by_other = AgentTask(
        id=TASK_ID,
        user_id=42,
        organization_id=1,
        query="他人任务",
        status=TaskStatus.RUNNING,
    )
    monkeypatch.setattr(
        agent_api.checkpoint,
        "load_task",
        AsyncMock(
            return_value=AgentTask(
                id=TASK_ID,
                user_id=42,
                organization_id=1,
                query="他人任务",
                status=TaskStatus.WAITING_APPROVAL,
            )
        ),
    )
    monkeypatch.setattr(
        agent_api.checkpoint,
        "apply_approval_decision",
        AsyncMock(return_value=(owned_by_other, {"session_id": "s-42"}, {"decision": "approve"})),
    )
    monkeypatch.setattr(agent_api.runtime_store, "last_event_id", AsyncMock(return_value="12-0"))
    monkeypatch.setattr(
        agent_api.runtime_queue_resume, "arm_continuation", AsyncMock(return_value="13-0")
    )
    captured: dict = {}
    monkeypatch.setattr(agent_api, "_queue_continuation_response", _continuation_stub(captured))
    _inline_must_not_run(monkeypatch, agent_api)

    response = client.post(
        f"/api/v1/agent/tasks/{TASK_ID}/approval",
        json={"decision": "approve"},
    )

    assert response.status_code == 200
    assert captured["owner_user_id"] == 42, (
        f"必须传原任务所有者 42 而非审批管理员，实际: {captured.get('owner_user_id')}"
    )

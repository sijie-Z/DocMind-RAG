"""批次八十三 A 接线：chat / agent / workflow / public KB 成功完成触发后台采样。

每个用例都直接断言对应生产完成点调用 ``schedule_production_sample`` 的
source/run_ref/payload（删除 hook → 用例 RED），并验证失败/错误路径不采样。
"""

from __future__ import annotations

import time
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import app.models  # noqa: F401 — 注册全部 ORM 表
from app.agent.events import AgentEvent
from app.agent.service import agent_service
from app.core.database import Base, get_db
from app.core.security import get_current_user
from app.exceptions import AppError
from app.main import app
from app.services import eval_online_loop_service as loop_service
from app.services.chat_service import RAGEvent

MIN_FLOW = {
    "nodes": [
        {
            "id": "in1",
            "type": "input",
            "data": {"prompt": "{{input}}"},
            "position": {"x": 0, "y": 0},
        },
        {"id": "out1", "type": "output", "data": {}, "position": {"x": 1, "y": 0}},
    ],
    "edges": [{"id": "e1", "source": "in1", "target": "out1"}],
}


def _calls(monkeypatch) -> list[dict]:
    calls: list[dict] = []

    def _schedule(**kwargs):
        calls.append(kwargs)
        return

    monkeypatch.setattr(loop_service, "schedule_production_sample", _schedule)
    return calls


# ── 公开 KB ──────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_public_kb_success_schedules_and_failure_does_not(monkeypatch):
    import app.api.v1.endpoints.public_kb as pb

    calls = _calls(monkeypatch)

    async def _noop_finalize(**kwargs):
        return None

    async def _noop_analytics(*args, **kwargs):
        return None

    monkeypatch.setattr(pb, "_finalize_chat", _noop_finalize)
    monkeypatch.setattr(pb, "_record_chat_analytics", _noop_analytics)
    monkeypatch.setattr(pb.compat, "current_token_usage", lambda: (10, 5))
    pub = SimpleNamespace(id="pub-83", organization_id=1, created_by=7)
    context = [{"title": "制度", "prompt_text": "制度原文"}]
    citations = [{"rank": 1, "title": "制度", "snippet": "原文", "score": 0.9}]

    async def _collect(**kwargs):
        return "公开回答"

    monkeypatch.setattr(pb.compat, "collect_completion", _collect)
    data = await pb._non_stream_chat(
        db=None,
        publication=pub,
        message="公开问题",
        history=[],
        history_mask_mapping={},
        context=context,
        citations=citations,
        run_id="req-1",
    )
    assert data["answer"] == "公开回答"
    assert len(calls) == 1
    call = calls[0]
    assert call["organization_id"] == 1
    assert call["source"] == "public_kb"
    assert call["run_ref"] == "public_kb:pub-83:req-1"
    assert call["source_ref"] == "pub-83"
    # 公开 KB 为系统级归属：不传发布创建人 user_id（不用其个人 LLM key / 不记其用量）。
    assert call["user_id"] is None
    assert call["payload"]["input"] == "公开问题"
    assert call["payload"]["answer"] == "公开回答"
    assert call["payload"]["context"][0]["prompt_text"] == "制度原文"

    # 非流式生成失败：不采样。
    calls.clear()

    async def _collect_boom(**kwargs):
        raise RuntimeError("llm down")

    monkeypatch.setattr(pb.compat, "collect_completion", _collect_boom)
    with pytest.raises(AppError):
        await pb._non_stream_chat(
            db=None,
            publication=pub,
            message="公开问题",
            history=[],
            history_mask_mapping={},
            context=context,
            citations=citations,
            run_id="req-fail",
        )
    assert calls == []

    # 流式成功：done 之前采样一次，payload 为累计答案。
    calls.clear()

    async def _iter_ok(**kwargs):
        for text in ("公开", "回答"):
            yield text

    monkeypatch.setattr(pb.compat, "iter_completion_chunks", _iter_ok)
    frames = [
        frame
        async for frame in pb._stream_chat(
            db=None,
            publication=pub,
            message="流式问题",
            history=[],
            history_mask_mapping={},
            context=context,
            citations=citations,
            run_id="req-stream",
        )
    ]
    assert any("event: done" in frame for frame in frames)
    assert len(calls) == 1
    assert calls[0]["run_ref"] == "public_kb:pub-83:req-stream"
    assert calls[0]["payload"]["answer"] == "公开回答"

    # 流式生成错误：不采样。
    calls.clear()

    async def _iter_boom(**kwargs):
        raise RuntimeError("llm down")
        yield ""

    monkeypatch.setattr(pb.compat, "iter_completion_chunks", _iter_boom)
    frames = [
        frame
        async for frame in pb._stream_chat(
            db=None,
            publication=pub,
            message="流式问题",
            history=[],
            history_mask_mapping={},
            context=context,
            citations=citations,
            run_id="req-stream-fail",
        )
    ]
    assert any("event: error" in frame for frame in frames)
    assert calls == []


# ── chat（RAG SSE + legacy Agent 分支）───────────────────────────────────────


class _FakeSessionCtx:
    async def __aenter__(self):
        return SimpleNamespace()

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        return False


def _chat_user() -> SimpleNamespace:
    return SimpleNamespace(
        id=1,
        organization_id=1,
        is_active=True,
        is_superuser=False,
        token_organization_id=None,
    )


@pytest.fixture
async def chat_client():
    async def _override_db():
        yield SimpleNamespace()

    app.dependency_overrides[get_current_user] = lambda: _chat_user()
    app.dependency_overrides[get_db] = _override_db
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://chat83") as c:
        yield c
    app.dependency_overrides.pop(get_current_user, None)
    app.dependency_overrides.pop(get_db, None)


@pytest.mark.asyncio
async def test_chat_rag_stream_success_and_error_wiring(chat_client, monkeypatch):
    import app.api.v1.endpoints.chat as chat_api

    calls = _calls(monkeypatch)
    monkeypatch.setattr(chat_api, "DEEP_ANALYSIS_GUARD_ENABLED", True)
    monkeypatch.setattr(chat_api, "AsyncSessionLocal", lambda: _FakeSessionCtx())

    async def _resolve(_db, _user):
        return SimpleNamespace(source="server", client=None, model="server-model")

    monkeypatch.setattr(chat_api, "resolve_for_user", _resolve)

    async def _fake_rag(**kwargs):
        await kwargs["event_queue"].put(
            RAGEvent(
                type="message",
                content="RAG 完整回答",
                conversation_id="conv-83",
                message_id="msg-83",
                sources=[{"title": "制度", "snippet": "证据"}],
            )
        )

    monkeypatch.setattr(chat_api, "run_rag_pipeline", _fake_rag)
    resp = await chat_client.post("/api/v1/chat/stream", json={"content": "RAG 问题"})
    assert resp.status_code == 200
    assert len(calls) == 1
    call = calls[0]
    assert call["organization_id"] == 1
    assert call["source"] == "chat"
    assert call["run_ref"] == "chat:msg-83"
    assert call["source_ref"] == "msg-83"
    assert call["user_id"] == 1
    assert call["payload"]["input"] == "RAG 问题"
    assert call["payload"]["answer"] == "RAG 完整回答"
    assert call["payload"]["context"][0]["title"] == "制度"

    # 错误路径（无成功 message 事件）：不采样。
    calls.clear()

    async def _fake_rag_error(**kwargs):
        await kwargs["event_queue"].put(
            RAGEvent(type="error", content="失败", conversation_id="conv-83")
        )

    monkeypatch.setattr(chat_api, "run_rag_pipeline", _fake_rag_error)
    resp = await chat_client.post("/api/v1/chat/stream", json={"content": "会失败"})
    assert resp.status_code == 200
    assert "event: error" in resp.text
    assert calls == []


@pytest.mark.asyncio
async def test_chat_legacy_agent_branch_wiring(chat_client, monkeypatch):
    import app.api.v1.endpoints.chat as chat_api

    calls = _calls(monkeypatch)
    monkeypatch.setattr(chat_api, "DEEP_ANALYSIS_GUARD_ENABLED", False)

    async def _noop_save(*_args, **_kwargs):
        return None

    monkeypatch.setattr(chat_api, "save_session_interaction", _noop_save)

    async def _fake_agent_chat(**_kwargs):
        yield AgentEvent(type="chunk", content="Agent 回答", task_id="task-83")
        yield AgentEvent(type="done", content="", task_state="completed", task_id="task-83")

    monkeypatch.setattr(agent_service, "chat", _fake_agent_chat)
    resp = await chat_client.post(
        "/api/v1/chat/stream",
        json={"content": "Agent 问题", "useAgent": True, "conversationId": "conv-a"},
    )
    assert resp.status_code == 200
    assert len(calls) == 1
    call = calls[0]
    assert call["source"] == "agent"
    assert call["run_ref"] == "agent:task-83"
    assert call["source_ref"] == "task-83"
    assert call["payload"]["input"] == "Agent 问题"
    assert call["payload"]["answer"] == "Agent 回答"

    # 失败 run：不采样。
    calls.clear()

    async def _fake_agent_failed(**_kwargs):
        yield AgentEvent(type="chunk", content="占位", task_id="task-fail")
        yield AgentEvent(type="done", content="", task_state="failed", task_id="task-fail")

    monkeypatch.setattr(agent_service, "chat", _fake_agent_failed)
    resp = await chat_client.post(
        "/api/v1/chat/stream",
        json={"content": "失败问题", "useAgent": True, "conversationId": "conv-b"},
    )
    assert resp.status_code == 200
    assert calls == []


# ── chat WebSocket（RAG）────────────────────────────────────────────────────


def test_websocket_rag_success_schedules_sample_once(monkeypatch):
    """WS RAG 成功 message 事件 → schedule_production_sample 恰调用一次。

    变异点：删除 chat.py WebSocket 分支的 schedule_production_sample 调用 →
    本用例 RED（m01f 存活 mutant 的判别用例）。
    """
    from fastapi.testclient import TestClient

    from app.services.auth_service import auth_service

    calls = _calls(monkeypatch)
    monkeypatch.setattr(
        "app.core.ws_auth.auth_service.is_token_blacklisted",
        AsyncMock(return_value=False),
    )
    token = auth_service.create_access_token(
        {"sub": "ws-ok-83", "user_id": 1, "role": "user", "organization_id": 1}
    )

    handshake_db = MagicMock()
    handshake_result = MagicMock()
    handshake_result.first = MagicMock(
        return_value=SimpleNamespace(id=1, is_active=True, organization_id=1)
    )
    handshake_db.execute = AsyncMock(return_value=handshake_result)
    handshake_db.close = AsyncMock()

    async def _override_get_db():
        yield handshake_db

    class _Ctx:
        async def __aenter__(self):
            return MagicMock()

        async def __aexit__(self, *exc):
            return False

    async def _resolve(_db, _user):
        return SimpleNamespace(source="server", client=None, model="server-model")

    async def _fake_rag(**kwargs):
        queue = kwargs["event_queue"]
        await queue.put(
            RAGEvent(
                type="chunk",
                content="WS ",
                conversation_id="conv-ws",
                message_id="msg-ws-83",
            )
        )
        await queue.put(
            RAGEvent(
                type="message",
                content="WS 完整回答",
                conversation_id="conv-ws",
                message_id="msg-ws-83",
                sources=[{"title": "制度", "snippet": "证据"}],
            )
        )

    app.dependency_overrides[get_db] = _override_get_db
    try:
        with (
            patch(
                "app.api.v1.endpoints.chat.load_active_ws_user",
                new=AsyncMock(
                    return_value=SimpleNamespace(id=1, is_active=True, organization_id=1)
                ),
            ),
            patch("app.api.v1.endpoints.chat.AsyncSessionLocal", new=lambda: _Ctx()),
            patch("app.api.v1.endpoints.chat.resolve_for_user", new=_resolve),
            patch("app.api.v1.endpoints.chat.cache_scope", new=lambda *_a, **_k: None),
            patch("app.api.v1.endpoints.chat.run_rag_pipeline", new=_fake_rag),
            TestClient(app).websocket_connect(
                "/api/v1/chat/ws", subprotocols=[f"auth.{token}"]
            ) as ws,
        ):
            ws.send_json({"content": "WS 问题", "conversationId": "conv-ws"})
            frames = [ws.receive_json(), ws.receive_json()]
            # 事件泵在收到 message 后需等一次 0.1s 队列超时收口才执行采样。
            deadline = time.monotonic() + 3.0
            while not calls and time.monotonic() < deadline:
                time.sleep(0.02)
    finally:
        app.dependency_overrides.pop(get_db, None)

    assert [frame["type"] for frame in frames] == ["chunk", "message"]
    assert len(calls) == 1
    call = calls[0]
    assert call["organization_id"] == 1
    assert call["source"] == "chat"
    assert call["run_ref"] == "chat:msg-ws-83"
    assert call["source_ref"] == "msg-ws-83"
    assert call["user_id"] == 1
    assert call["payload"]["input"] == "WS 问题"
    assert call["payload"]["answer"] == "WS 完整回答"
    assert call["payload"]["context"][0]["title"] == "制度"


# ── agent /chat ──────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_agent_chat_endpoint_success_and_failure_wiring(tmp_path, monkeypatch):
    import app.api.v1.endpoints.agent as agent_api
    from app.agent.config import AgentConfig

    calls = _calls(monkeypatch)
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'agent-wire.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)

    async def _override_db():
        async with factory() as session:
            yield session

    user = SimpleNamespace(
        id=1,
        organization_id=1,
        is_active=True,
        is_superuser=False,
        username="u1",
        email="u1@example.com",
        role="user",
    )

    async def _no_cfg(cls, key):
        return None

    monkeypatch.setattr(AgentConfig, "load_from_redis", classmethod(_no_cfg))

    async def _resolve(_db, _user):
        return SimpleNamespace(client=None, model="server-model", source="server")

    monkeypatch.setattr(agent_api, "resolve_for_user", _resolve)
    app.dependency_overrides[get_current_user] = lambda: user
    app.dependency_overrides[get_db] = _override_db
    try:

        async def _ok_chat(**_kwargs):
            yield AgentEvent(type="chunk", content="Agent 回答", task_id="task-83")
            yield AgentEvent(
                type="done",
                content="",
                task_state="completed",
                final_answer="Agent 回答",
                task_id="task-83",
            )

        monkeypatch.setattr(agent_service, "chat", _ok_chat)
        async with AsyncClient(
            transport=ASGITransport(app=app, raise_app_exceptions=False),
            base_url="http://agent83",
        ) as ac:
            resp = await ac.post(
                "/api/v1/agent/chat",
                json={"query": "Agent 问题", "enable_planning": False},
            )
        assert resp.status_code == 200, resp.text[:400]
        assert len(calls) == 1
        call = calls[0]
        assert call["organization_id"] == 1
        assert call["source"] == "agent"
        assert call["run_ref"] == "agent:task-83"
        assert call["source_ref"] == "task-83"
        assert call["user_id"] == 1
        assert call["payload"]["input"] == "Agent 问题"
        assert call["payload"]["answer"] == "Agent 回答"

        # 失败 run：不采样。
        calls.clear()

        async def _failed_chat(**_kwargs):
            yield AgentEvent(type="chunk", content="占位", task_id="task-bad")
            yield AgentEvent(type="done", content="", task_state="failed", task_id="task-bad")

        monkeypatch.setattr(agent_service, "chat", _failed_chat)
        async with AsyncClient(
            transport=ASGITransport(app=app, raise_app_exceptions=False),
            base_url="http://agent83",
        ) as ac:
            resp = await ac.post(
                "/api/v1/agent/chat",
                json={"query": "失败问题", "enable_planning": False},
            )
        assert resp.status_code == 200
        assert calls == []
    finally:
        app.dependency_overrides.pop(get_current_user, None)
        app.dependency_overrides.pop(get_db, None)
        await engine.dispose()


# ── workflow ─────────────────────────────────────────────────────────────────


def _wf_user():
    u = MagicMock()
    u.id = 1
    u.username = "wfowner"
    u.organization_id = 1
    u.role = "user"
    u.is_superuser = False
    u.is_active = True
    return u


async def _setup_workflow_app(tmp_path, monkeypatch):
    import app.api.v1.endpoints.workflow as wf_api
    from app.models.workflow import Workflow

    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'wf-wire.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as s:
        wf = Workflow(name="wf83", flow_data=MIN_FLOW, created_by=1, organization_id=1)
        s.add(wf)
        await s.commit()
        wf_id = wf.id

    async def _override_db():
        async with factory() as session:
            yield session

    async def _no_quota(*args, **kwargs):
        return None

    monkeypatch.setattr(wf_api.organization_settings_service, "ensure_monthly_quota", _no_quota)
    monkeypatch.setattr(wf_api, "AsyncSessionLocal", factory)
    app.dependency_overrides[get_db] = _override_db
    app.dependency_overrides[get_current_user] = lambda: _wf_user()
    return engine, factory, wf_id


@pytest.mark.asyncio
async def test_workflow_execute_success_and_failure_wiring(tmp_path, monkeypatch):
    from app.models.workflow import Workflow

    calls = _calls(monkeypatch)
    engine, factory, wf_id = await _setup_workflow_app(tmp_path, monkeypatch)
    try:
        async with AsyncClient(
            transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
            base_url="http://wf83",
        ) as ac:
            r = await ac.post(
                f"/api/v1/workflows/{wf_id}/execute",
                params={"stream": "false"},
                json={"text": "你好"},
            )
            assert r.status_code == 200, r.text[:500]
            data = r.json()["data"]
            assert data["output"]["success"] is True
            assert len(calls) == 1
            call = calls[0]
            assert call["organization_id"] == 1
            assert call["source"] == "workflow"
            assert call["run_ref"] == f"workflow:{data['execution_id']}"
            assert call["source_ref"] == str(data["execution_id"])
            assert call["user_id"] == 1
            assert "你好" in call["payload"]["input"]

            # 节点失败的工作流：不采样。
            calls.clear()
            bad_flow = {
                "nodes": [
                    {
                        "id": "n0",
                        "type": "bogus_type_83",
                        "data": {},
                        "position": {"x": 0, "y": 0},
                    },
                    {"id": "out1", "type": "output", "data": {}, "position": {"x": 1, "y": 0}},
                ],
                "edges": [{"id": "e1", "source": "n0", "target": "out1"}],
            }
            async with factory() as s:
                bad = Workflow(name="wf83-bad", flow_data=bad_flow, created_by=1, organization_id=1)
                s.add(bad)
                await s.commit()
                bad_id = bad.id
            failed = await ac.post(
                f"/api/v1/workflows/{bad_id}/execute",
                params={"stream": "false"},
                json={"text": "失败"},
            )
            assert failed.status_code in (200, 500)
            if failed.status_code == 200:
                assert failed.json()["data"]["status"] == "failed"
            assert calls == []
    finally:
        app.dependency_overrides.pop(get_current_user, None)
        app.dependency_overrides.pop(get_db, None)
        await engine.dispose()


@pytest.mark.asyncio
async def test_workflow_stream_success_wiring(tmp_path, monkeypatch):
    calls = _calls(monkeypatch)
    engine, factory, wf_id = await _setup_workflow_app(tmp_path, monkeypatch)
    try:
        async with AsyncClient(
            transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
            base_url="http://wf83s",
            timeout=60,
        ) as ac:
            r = await ac.post(
                f"/api/v1/workflows/{wf_id}/execute",
                params={"stream": "true"},
                json={"text": "流式问题"},
            )
            assert r.status_code == 200, r.text[:500]
            assert "event: complete" in r.text
            assert len(calls) == 1
            call = calls[0]
            assert call["source"] == "workflow"
            assert call["run_ref"].startswith("workflow:")
            assert call["run_ref"].split(":", 1)[1].isdigit()
            assert "流式问题" in call["payload"]["input"]
    finally:
        app.dependency_overrides.pop(get_current_user, None)
        app.dependency_overrides.pop(get_db, None)
        await engine.dispose()


@pytest.mark.asyncio
async def test_agent_queue_worker_success_schedules_sample(tmp_path, monkeypatch):
    """queue 模式 worker 成功终态同样触发在线采样（run_ref=agent:<task_id>）。"""
    from app.agent import checkpoint
    from app.agent.runtime import store
    from app.core.config import settings
    from app.models.agent_task import AgentTask, TaskStatus
    from app.worker import agent_worker
    from tests.unit.agent_runtime_fakes import install_runtime_fakes, make_runtime_db

    calls = _calls(monkeypatch)
    await install_runtime_fakes(monkeypatch)
    factory, engine = await make_runtime_db(monkeypatch, tmp_path / "queue-wire.db")
    monkeypatch.setattr(
        settings, "AGENT_WORKER_HEARTBEAT_FILE", str(tmp_path / "agent_worker.heartbeat")
    )
    try:
        task_id = uuid.uuid4().hex[:12]
        cfg = {
            "query": "队列问题",
            "history": [],
            "session_id": None,
            "config": {"enable_thinking": False},
            "referenced_document_ids": [],
            "request_id": "req-queue-83",
            "user_id": 7,
            "organization_id": 1,
        }
        async with factory() as db:
            db.add(
                AgentTask(
                    id=task_id,
                    user_id=7,
                    organization_id=1,
                    query="队列问题",
                    status=TaskStatus.PENDING,
                )
            )
            await db.commit()
        await store.mark_queue_owned(task_id)
        await store.store_run_config(task_id, cfg)

        async def _run_agent(
            *, task_id, cfg, resume_payload, fence, llm_client=None, llm_model=None
        ):
            yield AgentEvent(type="chunk", content="队列回答", task_id=task_id)
            await checkpoint.mark_terminal(task_id, TaskStatus.COMPLETED)
            yield AgentEvent(
                type="done",
                task_state="completed",
                final_answer="队列回答",
                task_id=task_id,
            )

        async def _no_llm(_cfg):
            return None, None

        result = await agent_worker.execute_run(
            task_id,
            worker_id="w83",
            run_agent=_run_agent,
            resolve_llm=_no_llm,
        )
        assert result.outcome == "sealed"
        assert result.task_state == "completed"
        assert len(calls) == 1
        call = calls[0]
        assert call["organization_id"] == 1
        assert call["source"] == "agent"
        assert call["run_ref"] == f"agent:{task_id}"
        assert call["source_ref"] == task_id
        assert call["user_id"] == 7
        assert call["payload"]["input"] == "队列问题"
        assert call["payload"]["answer"] == "队列回答"
    finally:
        await engine.dispose()

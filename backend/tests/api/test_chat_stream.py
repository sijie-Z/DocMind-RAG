"""`/api/v1/chat/stream` 的入口守卫与回归锚点（issue #508，方案 B）。

覆盖：
- 旧客户端仍发 ``useAgent=true`` → 流内显式 ``error`` 事件，错误码
  ``DEEP_ANALYSIS_MOVED_TO_AGENT`` + ``redirect=/agent``；**不**进入 Agent
  链路（agent_service.chat 零调用），也**不**静默降级成 RAG；
- 回滚阀：``CHAT_DEEP_ANALYSIS_GUARD=false`` 时 legacy Agent 分支仍可用
  （部署窗口期回滚；既有 #480/#301/#475 等用例依赖该分支继续可测）；
- 普通 RAG 聊天（无 useAgent）行为不变：chunk/message 照常投影；
- 静态契约：``frontend/src/types/agent.ts::AGENT_EVENT_TYPES`` 与后端
  ``app/agent/events.py::EventType`` 逐字一致——Chat 不再消费 Agent 事件，
  但事件分类漂移必须在两侧同时可见（配合前端
  ``chatEventCoverage.test.ts`` 的显式豁免表，防止 approval 类事件无声丢失）。
"""

import json
import os
import re
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import get_args
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from httpx import ASGITransport, AsyncClient

import app.api.v1.endpoints.chat as chat_api
from app.agent.events import AgentEvent, EventType
from app.agent.service import agent_service
from app.core.database import get_db
from app.core.security import get_current_user
from app.main import app
from app.rag.pipeline import USER_LLM_REQUEST_FAILED_MESSAGE

USER_ID = 1
STREAM_URL = "/api/v1/chat/stream"


def _fake_user() -> SimpleNamespace:
    return SimpleNamespace(
        id=USER_ID,
        organization_id=1,
        is_active=True,
        is_superuser=False,
        token_organization_id=None,
    )


def _parse_frames(text: str) -> list[dict]:
    frames: list[dict] = []
    for block in text.split("\n\n"):
        if not block.strip():
            continue
        event = None
        data_lines: list[str] = []
        for line in block.split("\n"):
            if line.startswith("event: "):
                event = line[7:]
            elif line.startswith("data: "):
                data_lines.append(line[6:])
        frames.append(
            {
                "event": event,
                "data": json.loads("\n".join(data_lines)) if data_lines else None,
            }
        )
    return frames


@pytest.fixture
async def client():
    async def _override_db():
        yield SimpleNamespace()

    app.dependency_overrides[get_current_user] = lambda: _fake_user()
    app.dependency_overrides[get_db] = _override_db
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://chat-stream") as c:
        yield c
    app.dependency_overrides.pop(get_current_user, None)
    app.dependency_overrides.pop(get_db, None)


@pytest.mark.asyncio
async def test_use_agent_true_gets_explicit_moved_error(client, monkeypatch):
    """issue #508：旧客户端的 useAgent=true 必须显式失败，不得跑 Agent 链路。"""
    monkeypatch.setattr(chat_api, "DEEP_ANALYSIS_GUARD_ENABLED", True)

    agent_calls = {"n": 0}

    async def _fake_agent_chat(**_kwargs):
        agent_calls["n"] += 1
        yield AgentEvent(type="chunk", content="SHOULD_NOT_RUN")

    monkeypatch.setattr(agent_service, "chat", _fake_agent_chat)

    resp = await client.post(
        STREAM_URL,
        json={"content": "帮我做深度分析", "useAgent": True},
    )
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/event-stream")

    frames = _parse_frames(resp.text)
    assert [f["event"] for f in frames] == ["error"], frames
    payload = frames[0]["data"]
    assert payload["code"] == "DEEP_ANALYSIS_MOVED_TO_AGENT"
    assert payload["redirect"] == "/agent"
    assert "Agent 工作台" in payload["content"]
    assert "SHOULD_NOT_RUN" not in resp.text
    assert agent_calls["n"] == 0, "守卫必须阻止进入无审批 UI 的 Agent 链路"


@pytest.mark.asyncio
async def test_use_agent_true_is_not_silently_downgraded_to_rag(client, monkeypatch):
    """守卫命中后必须立刻结束流——不得回退到 RAG 继续产出回答。"""
    monkeypatch.setattr(chat_api, "DEEP_ANALYSIS_GUARD_ENABLED", True)

    rag_calls = {"n": 0}

    async def _fake_rag_pipeline(**_kwargs):
        rag_calls["n"] += 1

    monkeypatch.setattr(chat_api, "run_rag_pipeline", _fake_rag_pipeline)

    resp = await client.post(STREAM_URL, json={"content": "x", "useAgent": True})

    assert "event: chunk" not in resp.text
    assert "event: message" not in resp.text
    assert rag_calls["n"] == 0, "不得静默降级为普通 RAG"


@pytest.mark.asyncio
async def test_guard_off_keeps_legacy_agent_branch_for_rollback(client, monkeypatch):
    """回滚阀：guard 关闭时旧 Agent 分支仍按原样转发（既有用例依赖它）。"""
    monkeypatch.setattr(chat_api, "DEEP_ANALYSIS_GUARD_ENABLED", False)
    monkeypatch.setattr(chat_api, "save_session_interaction", _noop_save)

    async def _fake_agent_chat(**_kwargs):
        yield AgentEvent(type="chunk", content="legacy-chunk")
        yield AgentEvent(type="done", content="")

    monkeypatch.setattr(agent_service, "chat", _fake_agent_chat)

    resp = await client.post(
        STREAM_URL,
        json={"content": "旧客户端", "useAgent": True},
    )

    assert resp.status_code == 200
    assert "event: chunk" in resp.text
    assert "legacy-chunk" in resp.text


@pytest.mark.asyncio
async def test_legacy_agent_branch_projects_artifact_event(client, monkeypatch):
    """批次七：chat 出口必须把 artifact 事件投影成 camelCase 载荷（右栏数据源）。

    变异点：删 chat.py 的 ``elif agent_event.type == "artifact"`` 分支 → 该事件
    落进 else 只转发 content → 本用例红（id/kind/contentUrl 全缺）。
    """
    monkeypatch.setattr(chat_api, "DEEP_ANALYSIS_GUARD_ENABLED", False)
    monkeypatch.setattr(chat_api, "save_session_interaction", _noop_save)

    async def _fake_agent_chat(**_kwargs):
        yield AgentEvent(type="chunk", content="报告已生成")
        yield AgentEvent(
            type="artifact",
            content="季度报告",
            artifact_id="art-42",
            artifact_title="季度报告",
            artifact_kind="markdown",
            artifact_version=2,
            artifact_source_tool="create_artifact",
            artifact_origin="tool",
        )
        yield AgentEvent(type="done", content="")

    monkeypatch.setattr(agent_service, "chat", _fake_agent_chat)

    resp = await client.post(STREAM_URL, json={"content": "产出报告", "useAgent": True})

    assert resp.status_code == 200
    assert "event: artifact" in resp.text
    assert '"artifactId": "art-42"' in resp.text
    assert '"kind": "markdown"' in resp.text
    assert '"version": 2' in resp.text
    assert '"/api/v1/artifacts/art-42/content"' in resp.text


@pytest.mark.asyncio
async def test_legacy_agent_failed_done_is_not_persisted(client, monkeypatch):
    """回滚阀分支：done(task_state=failed) 不得把占位/半截回答落库。"""
    monkeypatch.setattr(chat_api, "DEEP_ANALYSIS_GUARD_ENABLED", False)
    saved: dict = {}

    async def _save(*_args, **_kwargs):
        saved["called"] = True
        return "msg-1"

    monkeypatch.setattr(chat_api, "save_session_interaction", _save)

    async def _fake_agent_chat(**_kwargs):
        yield AgentEvent(type="chunk", content="[该步骤因 API 连接问题未能完成，已跳过]")
        yield AgentEvent(type="done", content="", task_state="failed")

    monkeypatch.setattr(agent_service, "chat", _fake_agent_chat)

    resp = await client.post(
        STREAM_URL,
        json={"content": "旧客户端", "useAgent": True, "conversationId": "conv-failed"},
    )

    assert resp.status_code == 200
    # 只抑制持久化，流式输出不变（占位 chunk 仍到达客户端）
    assert "event: chunk" in resp.text
    assert "该步骤因 API 连接问题未能完成" in resp.text
    assert "called" not in saved, "失败 run 的占位回答不得落库"


async def _noop_save(*_args, **_kwargs):
    return None


@pytest.mark.asyncio
async def test_rag_stream_unchanged_without_use_agent(client, monkeypatch):
    """普通 RAG 聊天不回归：chunk/message 事件照常投影（守卫不触碰 RAG 分支）。"""
    from app.services.chat_service import RAGEvent

    monkeypatch.setattr(chat_api, "DEEP_ANALYSIS_GUARD_ENABLED", True)
    monkeypatch.setattr(chat_api, "AsyncSessionLocal", lambda: _FakeSessionCtx())

    async def _fake_rag_pipeline(**kwargs):
        queue = kwargs["event_queue"]
        await queue.put(
            RAGEvent(
                type="chunk",
                content="RAG 片段",
                conversation_id="conv-508",
                message_id="msg-508",
            )
        )
        await queue.put(
            RAGEvent(
                type="message",
                content="RAG 完整回答",
                conversation_id="conv-508",
                message_id="msg-508",
            )
        )

    monkeypatch.setattr(chat_api, "run_rag_pipeline", _fake_rag_pipeline)

    resp = await client.post(STREAM_URL, json={"content": "普通问题"})

    assert resp.status_code == 200
    frames = _parse_frames(resp.text)
    chunk_frames = [f for f in frames if f["event"] == "chunk"]
    message_frames = [f for f in frames if f["event"] == "message"]
    # 事件数/内容不回归：恰好一条 chunk + 一条 message，且无 error 帧
    assert [f["data"]["content"] for f in chunk_frames] == ["RAG 片段"]
    assert [f["data"]["content"] for f in message_frames] == ["RAG 完整回答"]
    assert "error" not in [f["event"] for f in frames]
    assert all(f["data"].get("code") != "DEEP_ANALYSIS_MOVED_TO_AGENT" for f in frames)


@pytest.mark.asyncio
async def test_rag_stream_passes_personal_llm_resolution(client, monkeypatch):
    """端点接线：个人配置解析出的 client/model 必须真正到达 run_rag_pipeline。"""
    from app.services.chat_service import RAGEvent

    monkeypatch.setattr(chat_api, "DEEP_ANALYSIS_GUARD_ENABLED", True)
    monkeypatch.setattr(chat_api, "AsyncSessionLocal", lambda: _FakeSessionCtx())
    personal_client = object()

    async def _resolve(_db, _user):
        return SimpleNamespace(
            source="user",
            client=personal_client,
            model="personal-model",
            provider="deepseek",
        )

    monkeypatch.setattr(chat_api, "resolve_for_user", _resolve)
    captured: dict = {}

    async def _fake_rag(**kwargs):
        captured.update(kwargs)
        queue = kwargs["event_queue"]
        await queue.put(
            RAGEvent(
                type="message",
                content="ok",
                conversation_id="conv-640",
                message_id="msg-640",
            )
        )

    monkeypatch.setattr(chat_api, "run_rag_pipeline", _fake_rag)

    resp = await client.post(STREAM_URL, json={"content": "个人模型"})

    assert resp.status_code == 200
    assert captured.get("llm_client") is personal_client
    assert captured.get("llm_model") == "personal-model"
    assert captured.get("cache_scope") == "user:1:deepseek:personal-model"


@pytest.mark.asyncio
async def test_rag_error_event_forwards_error_code(client, monkeypatch):
    """个人模型失败的 error 帧必须带错误码（前端据此四语化）。"""
    from app.services.chat_service import RAGEvent

    monkeypatch.setattr(chat_api, "DEEP_ANALYSIS_GUARD_ENABLED", True)
    monkeypatch.setattr(chat_api, "AsyncSessionLocal", lambda: _FakeSessionCtx())

    async def _fake_rag(**kwargs):
        await kwargs["event_queue"].put(
            RAGEvent(
                type="error",
                content=USER_LLM_REQUEST_FAILED_MESSAGE,
                debug_data={"error_code": "USER_LLM_REQUEST_FAILED"},
            )
        )

    monkeypatch.setattr(chat_api, "run_rag_pipeline", _fake_rag)

    resp = await client.post(STREAM_URL, json={"content": "个人模型错误"})

    assert resp.status_code == 200
    frames = _parse_frames(resp.text)
    error_frames = [frame for frame in frames if frame["event"] == "error"]
    assert error_frames, "应收到 error 帧"
    assert error_frames[0]["data"]["code"] == "USER_LLM_REQUEST_FAILED"
    assert error_frames[0]["data"]["content"] == USER_LLM_REQUEST_FAILED_MESSAGE


@pytest.fixture
def ws_test_client():
    """与模块内 async ``client`` 区分：WebSocket 用例需要同步 TestClient。"""
    from fastapi.testclient import TestClient

    return TestClient(app)


def test_websocket_rag_error_forwards_error_code(ws_test_client, monkeypatch):
    """WS 传送带同样要带 code：前端按码四语化，不能只发中文 content。"""
    from app.services.auth_service import auth_service
    from app.services.chat_service import RAGEvent

    monkeypatch.setattr(
        "app.core.ws_auth.auth_service.is_token_blacklisted",
        AsyncMock(return_value=False),
    )
    token = auth_service.create_access_token(
        {"sub": "ws-llm-err", "user_id": 1, "role": "user", "organization_id": 1}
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
        await kwargs["event_queue"].put(
            RAGEvent(
                type="error",
                content=USER_LLM_REQUEST_FAILED_MESSAGE,
                debug_data={"error_code": "USER_LLM_REQUEST_FAILED"},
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
            ws_test_client.websocket_connect(
                "/api/v1/chat/ws", subprotocols=[f"auth.{token}"]
            ) as ws,
        ):
            ws.send_json({"content": "个人模型错误"})
            payload = ws.receive_json()
    finally:
        app.dependency_overrides.pop(get_db, None)

    assert payload["type"] == "error", payload
    assert payload["code"] == "USER_LLM_REQUEST_FAILED"
    assert payload["content"] == USER_LLM_REQUEST_FAILED_MESSAGE


@pytest.mark.asyncio
async def test_rag_stream_server_default_passes_none(client, monkeypatch):
    """未配置个人模型时保持原行为：llm_client/llm_model 均为 None。"""
    from app.services.chat_service import RAGEvent

    monkeypatch.setattr(chat_api, "DEEP_ANALYSIS_GUARD_ENABLED", True)
    monkeypatch.setattr(chat_api, "AsyncSessionLocal", lambda: _FakeSessionCtx())

    async def _resolve(_db, _user):
        return SimpleNamespace(source="server", client=None, model="server-model")

    monkeypatch.setattr(chat_api, "resolve_for_user", _resolve)
    captured: dict = {}

    async def _fake_rag(**kwargs):
        captured.update(kwargs)
        await kwargs["event_queue"].put(
            RAGEvent(
                type="message",
                content="ok",
                conversation_id="conv-640",
                message_id="msg-640",
            )
        )

    monkeypatch.setattr(chat_api, "run_rag_pipeline", _fake_rag)

    resp = await client.post(STREAM_URL, json={"content": "服务端默认"})

    assert resp.status_code == 200
    assert captured.get("llm_client") is None
    assert captured.get("llm_model") is None
    assert captured.get("cache_scope") == "server:server-model"


class _FakeSessionCtx:
    async def __aenter__(self):
        return SimpleNamespace()

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        return False


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (None, True),  # 生产默认：未设置环境变量时必须拒绝旧客户端
        ("", True),  # 空串（如 compose 里留空）同样按默认开启
        ("true", True),
        ("1", True),
        ("0", False),
        ("false", False),
        ("FALSE", False),
        ("off", False),
        ("no", False),
    ],
)
def test_guard_env_parser_defaults_to_rejecting_legacy_clients(raw, expected):
    """钉住守卫的默认值语义（conftest 全局关闭后，防止默认值被静默反转）。"""
    assert chat_api._guard_enabled_from_env(raw) is expected


def test_guard_module_constant_defaults_true_without_env():
    """无 ``CHAT_DEEP_ANALYSIS_GUARD`` 环境变量时，模块常量必须是 True。

    上一条只钉解析函数语义；本用例清空该 env 后起**子进程**重新导入模块，
    钉住真实调用点（``os.getenv(...)`` 的缺省路径）——把缺省值改成 false /
    硬编码 False 都会让本用例红。子进程继承父进程 conftest 已注入的其余测试 env。
    """
    env = dict(os.environ)
    env.pop("CHAT_DEEP_ANALYSIS_GUARD", None)
    backend_dir = Path(__file__).resolve().parents[2]
    proc = subprocess.run(
        [
            sys.executable,
            "-c",
            "import app.api.v1.endpoints.chat as c; print(c.DEEP_ANALYSIS_GUARD_ENABLED)",
        ],
        cwd=backend_dir,
        env=env,
        capture_output=True,
        text=True,
        timeout=180,
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == "True"


def test_frontend_agent_event_taxonomy_matches_backend_literal():
    """跨语言静态契约：前端 AGENT_EVENT_TYPES 与后端 EventType 必须逐字一致。"""
    repo_root = Path(__file__).resolve().parents[3]
    ts_path = repo_root / "frontend" / "src" / "types" / "agent.ts"
    source = ts_path.read_text(encoding="utf-8")

    block = re.search(
        r"export const AGENT_EVENT_TYPES\s*=\s*\[(.*?)\]\s*as const",
        source,
        re.DOTALL,
    )
    assert block is not None, "frontend/src/types/agent.ts 缺少 AGENT_EVENT_TYPES 常量"

    frontend_types = set(re.findall(r"'([a-z_]+)'", block.group(1)))
    backend_types = set(get_args(EventType))

    assert frontend_types == backend_types, (
        "Agent 事件分类漂移："
        f"仅前端={sorted(frontend_types - backend_types)}，"
        f"仅后端={sorted(backend_types - frontend_types)}；"
        "新增/删除事件时必须同步 types/agent.ts 与后端 EventType，并更新 "
        "chatEventCoverage.test.ts 的豁免表"
    )

    # 审批类事件必须在两侧都可见（防止「无声丢失」的回归起点）。
    for required in ("approval_required", "plan_approval_required", "run_cancelled"):
        assert required in backend_types
        assert required in frontend_types

    # 批次七：artifact 事件必须在两侧都可见。chat 投影是白名单式 if/elif（缺
    # case 即静默消失），必须显式登记；/agent 出口是全量转发
    # public_agent_event_data(event)（序列化在 AgentEvent.to_sse_dict），只要
    # 事件类型与字段在 events.py 中存在就自动带出——这里钉住"全量转发"形态，
    # 防止有人把它改成白名单后 artifact 在 /agent 入口静默失效。
    assert "artifact" in backend_types
    assert "artifact" in frontend_types
    chat_source = Path(chat_api.__file__).read_text(encoding="utf-8")
    agent_source = (Path(chat_api.__file__).parent / "agent.py").read_text(encoding="utf-8")
    assert '"artifactId": agent_event.artifact_id' in chat_source
    assert "public_agent_event_data(event)" in agent_source
    from app.agent.events import AgentEvent

    payload = AgentEvent(
        type="artifact",
        artifact_id="a-1",
        artifact_title="T",
        artifact_kind="markdown",
        artifact_version=2,
        artifact_origin="tool",
    ).to_sse_dict()
    for key in ("artifact_id", "artifact_title", "artifact_kind", "artifact_version"):
        assert key in payload, f"artifact 事件缺少 {key}"


@pytest.mark.asyncio
async def test_regenerate_flag_forwarded_and_warning_visible(client, monkeypatch):
    """payload.regenerate 必须透传给 pipeline；保存失败 warning 必须成帧。"""
    from app.services.chat_service import RAGEvent

    monkeypatch.setattr(chat_api, "DEEP_ANALYSIS_GUARD_ENABLED", True)
    monkeypatch.setattr(chat_api, "AsyncSessionLocal", lambda: _FakeSessionCtx())

    seen: dict = {}

    async def _fake_rag_pipeline(**kwargs):
        seen.update(kwargs)
        queue = kwargs["event_queue"]
        await queue.put(
            RAGEvent(
                type="message",
                content="新答案",
                conversation_id="conv-regenerate",
                message_id="msg-a1",
            )
        )
        await queue.put(
            RAGEvent(
                type="warning",
                content="回答已生成，但会话记录保存失败；刷新后可能仍显示旧回答",
                conversation_id="conv-regenerate",
            )
        )

    monkeypatch.setattr(chat_api, "run_rag_pipeline", _fake_rag_pipeline)

    resp = await client.post(
        STREAM_URL,
        json={
            "content": "本轮问题",
            "conversationId": "conv-regenerate",
            "payload": {"regenerate": True},
        },
    )

    assert resp.status_code == 200
    assert seen["regenerate"] is True
    assert seen["conversation_id"] == "conv-regenerate"
    frames = _parse_frames(resp.text)
    assert [f["event"] for f in frames] == ["message", "warning"], frames
    assert frames[1]["data"]["content"].startswith("回答已生成")
    assert frames[0]["data"]["messageId"] == "msg-a1"


@pytest.mark.asyncio
async def test_regenerate_defaults_to_false(client, monkeypatch):
    """普通发送不得被误标成重新生成。"""
    from app.services.chat_service import RAGEvent

    monkeypatch.setattr(chat_api, "DEEP_ANALYSIS_GUARD_ENABLED", True)
    monkeypatch.setattr(chat_api, "AsyncSessionLocal", lambda: _FakeSessionCtx())

    seen: dict = {}

    async def _fake_rag_pipeline(**kwargs):
        seen.update(kwargs)
        await kwargs["event_queue"].put(
            RAGEvent(type="message", content="A", conversation_id="c", message_id="m")
        )

    monkeypatch.setattr(chat_api, "run_rag_pipeline", _fake_rag_pipeline)

    resp = await client.post(STREAM_URL, json={"content": "普通问题"})
    assert resp.status_code == 200
    assert seen["regenerate"] is False


@pytest.mark.asyncio
async def test_legacy_agent_save_refusal_emits_warning(client, monkeypatch):
    """legacy Agent 收尾被墓碑/无权拒绝时，必须发 warning，不得静默当作已保存。"""
    monkeypatch.setattr(chat_api, "DEEP_ANALYSIS_GUARD_ENABLED", False)

    async def _refuse(*_args, **_kwargs):
        return None

    monkeypatch.setattr(chat_api, "save_session_interaction", _refuse)

    async def _fake_agent_chat(**_kwargs):
        yield AgentEvent(type="chunk", content="答案")
        yield AgentEvent(type="done", content="", task_state="completed")

    monkeypatch.setattr(agent_service, "chat", _fake_agent_chat)

    resp = await client.post(
        STREAM_URL,
        json={"content": "旧客户端", "useAgent": True, "conversationId": "conv-gone"},
    )

    assert resp.status_code == 200
    frames = _parse_frames(resp.text)
    warnings = [f for f in frames if f["event"] == "warning"]
    assert warnings, frames
    assert "会话记录保存失败" in warnings[0]["data"]["content"]


@pytest.mark.asyncio
async def test_legacy_agent_empty_answer_none_save_is_not_a_warning(client, monkeypatch):
    """空回答返回 None 不是保存失败：不得误报 warning。"""
    monkeypatch.setattr(chat_api, "DEEP_ANALYSIS_GUARD_ENABLED", False)

    async def _refuse(*_args, **_kwargs):
        return None

    monkeypatch.setattr(chat_api, "save_session_interaction", _refuse)

    async def _fake_agent_chat(**_kwargs):
        yield AgentEvent(type="done", content="", task_state="completed")

    monkeypatch.setattr(agent_service, "chat", _fake_agent_chat)

    resp = await client.post(
        STREAM_URL,
        json={"content": "旧客户端", "useAgent": True, "conversationId": "conv-empty"},
    )

    assert resp.status_code == 200
    frames = _parse_frames(resp.text)
    assert not [f for f in frames if f["event"] == "warning"], frames


@pytest.mark.asyncio
async def test_chat_stream_forwards_knowledge_base_id_and_rejects_oversized(client, monkeypatch):
    """Phase 1B (I7): SSE 透传 top-level/payload knowledgeBaseId 并拒绝超长或非法类型。"""
    from app.services.chat_service import RAGEvent

    monkeypatch.setattr(chat_api, "DEEP_ANALYSIS_GUARD_ENABLED", True)
    monkeypatch.setattr(chat_api, "AsyncSessionLocal", lambda: _FakeSessionCtx())

    calls: list[dict] = []

    async def _fake_rag_pipeline(**kwargs):
        calls.append(dict(kwargs))
        await kwargs["event_queue"].put(
            RAGEvent(type="message", content="ok", conversation_id="c-kb", message_id="m-kb")
        )

    monkeypatch.setattr(chat_api, "run_rag_pipeline", _fake_rag_pipeline)

    resp_top = await client.post(
        STREAM_URL,
        json={"content": "查知识库", "knowledgeBaseId": "kb-42"},
    )
    assert resp_top.status_code == 200
    assert calls[-1]["knowledge_base_id"] == "kb-42"

    resp_payload = await client.post(
        STREAM_URL,
        json={"content": "查知识库", "payload": {"knowledgeBaseId": "kb-from-payload"}},
    )
    assert resp_payload.status_code == 200
    assert calls[-1]["knowledge_base_id"] == "kb-from-payload"

    calls_before_reject = len(calls)
    resp_over = await client.post(
        STREAM_URL,
        json={"content": "超长", "knowledgeBaseId": "k" * 65},
    )
    assert resp_over.status_code == 422

    resp_payload_over = await client.post(
        STREAM_URL,
        json={"content": "超长payload", "payload": {"knowledgeBaseId": "k" * 65}},
    )
    assert resp_payload_over.status_code == 422

    resp_payload_type = await client.post(
        STREAM_URL,
        json={"content": "非法类型payload", "payload": {"knowledgeBaseId": 12345}},
    )
    assert resp_payload_type.status_code == 422
    assert len(calls) == calls_before_reject


def test_ws_forwards_knowledge_base_id_and_rejects_invalid(ws_test_client, monkeypatch):
    """Phase 1B (I7): WS 去除首尾空白后透传 knowledgeBaseId，并在检索前拒绝非法类型或原始超长值。"""
    from app.services.auth_service import auth_service
    from app.services.chat_service import RAGEvent

    monkeypatch.setattr(
        "app.core.ws_auth.auth_service.is_token_blacklisted",
        AsyncMock(return_value=False),
    )
    token = auth_service.create_access_token(
        {"sub": "ws-kb-test", "user_id": 1, "role": "user", "organization_id": 1}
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

    seen_kb_ids: list[str | None] = []

    async def _fake_rag(**kwargs):
        seen_kb_ids.append(kwargs.get("knowledge_base_id"))
        await kwargs["event_queue"].put(
            RAGEvent(type="message", content="ok", conversation_id="c-ws", message_id="m-ws")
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
            ws_test_client.websocket_connect(
                "/api/v1/chat/ws", subprotocols=[f"auth.{token}"]
            ) as ws,
        ):
            ws.send_json({"content": "合法 KB", "knowledgeBaseId": " kb-ws "})
            ok_payload = ws.receive_json()
            assert ok_payload["type"] == "message", ok_payload

            for bad_kb in (12345, "k" * 65, "  " + "k" * 63):
                ws.send_json({"content": "非法 KB", "knowledgeBaseId": bad_kb})
                err_payload = ws.receive_json()
                assert err_payload["type"] == "error", (bad_kb, err_payload)
                assert err_payload["content"] == "目标知识库参数无效", (bad_kb, err_payload)
    finally:
        app.dependency_overrides.pop(get_db, None)

    assert seen_kb_ids == ["kb-ws"]

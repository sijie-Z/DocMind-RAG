"""会话工作区工具 / RunContext 注入 / 子代理策略继承（批次五十八）。

判别点：
- RunContext 回退到 config.agent_id（`session:<id>`）→ 原始 id 用例红；
- 工具从模型参数读 tenant/session → 隔离用例红；
- ro/none 策略不拦写 → 策略用例红；
- 子代理不继承 session_id/workspace_access → 继承用例红；
- AST 模式不拒绝工作区引用 → AST 用例红。
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import app.agent.service  # noqa: F401 — 触发全部工具注册
import app.models  # noqa: F401
from app.agent.config import AgentConfig
from app.agent.executor import Executor
from app.agent.memory_bridge import AgentMemoryBridge
from app.agent.planner import Plan, PlanStep
from app.agent.registry import tool_registry
from app.agent.run_context import RunContext
from app.core.database import Base
from app.models.chat import ChatSession
from app.models.organization import Organization
from app.models.user import User
from app.services import workspace_service

ORG = 1
USER = 5
SESSION = "sess-tool-1"


class FakeStorage:
    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}

    def put_object(
        self, object_name, data, length, content_type="application/octet-stream", **kwargs
    ):
        self.objects[object_name] = data.read()
        return object_name

    def get_object(self, object_name):
        if object_name not in self.objects:
            raise KeyError(object_name)
        storage = self.objects

        class _Response:
            def read(self):
                return storage[object_name]

            def close(self):
                return None

            def release_conn(self):
                return None

        return _Response()

    def copy_object(self, source_object_name=None, target_object_name=None, **kwargs):
        source = source_object_name or kwargs.get("source_object_name")
        target = target_object_name or kwargs.get("target_object_name")
        self.objects[target] = self.objects[source]
        return target

    def remove_object(self, object_name, bucket_name=None):
        self.objects.pop(object_name, None)

    def list_objects(self, prefix="", *, max_items=None):
        items = [(key, None) for key in sorted(self.objects) if key.startswith(prefix)]
        return items[:max_items] if max_items is not None else items

    def stat_object(self, object_name, **kwargs):
        if object_name not in self.objects:
            raise KeyError(object_name)

        class _Stat:
            last_modified = None

        return _Stat()


@pytest.fixture
async def factory(tmp_path, monkeypatch):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'workspace-tools.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as db:
        db.add(Organization(id=ORG, name="Org", owner_id=USER))
        db.add(
            User(
                id=USER,
                username="u",
                email="u@x.com",
                hashed_password="h",
                organization_id=ORG,
            )
        )
        db.add(ChatSession(id=SESSION, user_id=USER, organization_id=ORG, title="t"))
        await db.commit()
    import app.core.database as db_module

    monkeypatch.setattr(db_module, "AsyncSessionLocal", maker)
    yield maker
    await engine.dispose()


@pytest.fixture(autouse=True)
def fake_storage(monkeypatch):
    storage = FakeStorage()
    monkeypatch.setattr(workspace_service.minio_client, "put_object", storage.put_object)
    monkeypatch.setattr(workspace_service.minio_client, "get_object", storage.get_object)
    monkeypatch.setattr(workspace_service.minio_client, "copy_object", storage.copy_object)
    monkeypatch.setattr(workspace_service.minio_client, "remove_object", storage.remove_object)
    monkeypatch.setattr(workspace_service.minio_client, "list_objects", storage.list_objects)
    monkeypatch.setattr(workspace_service.minio_client, "stat_object", storage.stat_object)
    return storage


def _ctx(*, policy="rw", session=SESSION):
    return RunContext(
        user_id=USER,
        organization_id=ORG,
        session_id=session,
        agent_id="default",
        extra={"workspace_access": policy},
    )


async def _call(action, args, ctx):
    return await tool_registry.execute_detailed(
        "workspace",
        {"action": action, **args},
        organization_id=ORG,
        user_id=USER,
        run_context=ctx,
    )


async def test_workspace_tools_roundtrip_via_registry(factory):
    write = await _call("write", {"path": "docs/a.txt", "content": "hello"}, _ctx())
    assert write.success, write.error

    listed = await _call("list", {}, _ctx())
    assert listed.success, listed.error
    assert '"docs/a.txt"' in listed.data

    read = await _call("read", {"path": "docs/a.txt"}, _ctx())
    assert read.success, read.error
    assert read.data == "hello"

    renamed = await _call(
        "rename",
        {"path": "docs/a.txt", "new_path": "docs/b.txt"},
        _ctx(),
    )
    assert renamed.success, renamed.error

    deleted = await _call("delete", {"path": "docs/b.txt"}, _ctx())
    assert deleted.success, deleted.error

    listed = await _call("list", {}, _ctx())
    assert listed.success
    assert '"files": []' in listed.data


async def test_read_only_and_none_policies_enforced(factory):
    await _call("write", {"path": "a.txt", "content": "x"}, _ctx())

    read = await _call("read", {"path": "a.txt"}, _ctx(policy="ro"))
    assert read.success, read.error

    for action, args in (
        ("write", {"path": "b.txt", "content": "y"}),
        ("delete", {"path": "a.txt"}),
        ("rename", {"path": "a.txt", "new_path": "c.txt"}),
    ):
        result = await _call(action, args, _ctx(policy="ro"))
        assert not result.success
        assert result.error.code == "workspace_read_only"

    for action in ("list", "read"):
        result = await _call(
            action, {"path": "a.txt"} if action == "read" else {}, _ctx(policy="none")
        )
        assert not result.success
        assert result.error.code == "workspace_forbidden"


async def test_prefixed_or_missing_session_id_fails_closed(factory):
    """执行器回归成 `session:<id>` 时工作区工具必须拒绝（不猜/不剥前缀）。"""
    for bad in ("session:whatever", None, ""):
        result = await _call("list", {}, _ctx(session=bad))
        assert not result.success
        assert result.error.code == "workspace_unavailable"


def _client_with_tool_call(tool_name: str, raw_arguments: str = "{}"):
    client = MagicMock()

    async def _create(*, messages, tools=None, **kwargs):
        resp = MagicMock()
        choice = MagicMock()
        msg = MagicMock()
        tc = MagicMock()
        tc.id = "tc-1"
        tc.function.name = tool_name
        tc.function.arguments = raw_arguments
        msg.tool_calls = [tc]
        msg.content = ""
        msg.role = "assistant"
        choice.message = msg
        resp.choices = [choice]
        return resp

    client.chat.completions.create = _create
    return client


class _Ok:
    success = True
    error = None
    meta = SimpleNamespace()

    def __str__(self):
        return "ok"


async def test_executor_runcontext_carries_raw_session_and_policy():
    executor = Executor(
        _client_with_tool_call("search_knowledge_base", '{"query": "q"}'),
        AgentConfig(agent_id="session:legacy-agent-id", enable_planning=False),
        AgentMemoryBridge(agent_id="t", organization_id=ORG, user_id=USER),
    )
    # loop 在 run 起点注入的原始 id；config.agent_id 故意是前缀形态。
    executor.session_id = "raw-chat-session"
    executor.workspace_access = "ro"
    with patch.object(tool_registry, "execute_detailed", new=AsyncMock(return_value=_Ok())) as spy:
        step = PlanStep(id="s1", description="x")
        plan = Plan(id="p1", goal="g", steps=[step])
        async for _ in executor._execute_step_once(
            step=step,
            plan=plan,
            history=None,
            organization_id=ORG,
            user_id=USER,
            enable_thinking=False,
        ):
            pass
    run_context = spy.await_args.kwargs["run_context"]
    assert isinstance(run_context, RunContext)
    assert run_context.session_id == "raw-chat-session"
    assert not run_context.session_id.startswith("session:")
    assert run_context.extra["workspace_access"] == "ro"


async def test_subagent_inherits_session_and_policy(monkeypatch):
    captured: dict = {}

    class FakeLoop:
        def __init__(self, **kwargs):
            captured["init"] = kwargs

        async def run(self, task, **kwargs):
            captured["run"] = {"task": task, **kwargs}
            if False:  # pragma: no cover — async generator 空实现
                yield None

    async def _noop_usage(*args, **kwargs):
        return None

    monkeypatch.setattr("app.agent.subagent.PERAgentLoop", FakeLoop)
    monkeypatch.setattr("app.agent.subagent._record_subagent_usage", _noop_usage)

    from app.agent.subagent import delegate_task

    events = [
        event
        async for event in delegate_task(
            client=MagicMock(),
            task="do it",
            organization_id=ORG,
            user_id=USER,
            session_id=SESSION,
            workspace_access="ro",
        )
    ]
    assert events == []
    assert captured["init"]["workspace_access"] == "ro"
    assert captured["run"]["session_id"] == SESSION


async def test_delegation_tool_forwards_workspace_policy(monkeypatch):
    captured: dict = {}

    async def _fake_parallel(**kwargs):
        captured.update(kwargs)
        return ["ok"]

    monkeypatch.setattr("app.agent.subagent.run_parallel_subtasks", _fake_parallel)
    monkeypatch.setattr(
        "app.dependencies.get_rag_pipeline",
        lambda: SimpleNamespace(openai_client=MagicMock()),
    )
    ctx = RunContext(
        user_id=USER,
        organization_id=ORG,
        session_id=SESSION,
        extra={"workspace_access": "ro", "tool_whitelist": None},
    )
    result = await tool_registry.execute_detailed(
        "delegate_subtask",
        {"tasks": ["子任务"]},
        organization_id=ORG,
        user_id=USER,
        run_context=ctx,
    )
    assert result.success, result.error
    assert captured["session_id"] == SESSION
    assert captured["workspace_access"] == "ro"


async def test_ast_mode_rejects_workspace_path_reference(monkeypatch):
    from app.agent.tools.code_execution import execute_python

    monkeypatch.setattr("app.core.config.settings.SANDBOX_MODE", "ast")
    result = await execute_python(
        "print(open('/workspace/notes.txt'))",
        organization_id=ORG,
        user_id=USER,
        run_context=_ctx(),
    )
    assert not isinstance(result, str)
    assert not result.success
    assert result.error.code == "workspace_requires_docker"

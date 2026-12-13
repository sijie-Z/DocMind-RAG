"""批次七十四：delegate_subtask 的 DAG/角色扩展 + 旧 tasks 语义兼容。

变异点：
- 新路径忽略父 task_id 仍执行 → 持久化用例红；
- 角色工具不与父白名单/安全 universe 取交集 → 越权用例红；
- 子任务 error 事件被当普通文本吞掉 → failure_policy=fail 用例红；
- 改坏旧 tasks 分支 → 兼容用例红。
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import patch

import pytest
from sqlalchemy import select

import app.agent.core_tools  # noqa: F401
import app.agent.tools  # noqa: F401
from app.agent.events import AgentEvent
from app.agent.registry import tool_registry
from app.core import database as db_module
from app.models.multi_agent import AgentSubagentRun

from ._batch74_helpers import create_org, make_factory

pytestmark = pytest.mark.asyncio
ORG = 2


def _run_context(task_id="parent-tool", whitelist=None):
    extra = {"task_id": task_id}
    if whitelist is not None:
        extra["tool_whitelist"] = whitelist
    return SimpleNamespace(extra=extra, session_id=None)


def _fake_pipeline():
    return SimpleNamespace(openai_client=object())


async def test_plan_path_requires_parent_task_id():
    with patch("app.dependencies.get_rag_pipeline", return_value=_fake_pipeline()):
        result = await tool_registry.execute_detailed(
            "delegate_subtask",
            {
                "plan": [{"id": "a", "task": "A"}],
                "roles": [{"name": "r1"}],
            },
            organization_id=ORG,
            user_id=11,
            run_context=SimpleNamespace(extra={}, session_id=None),
        )
    assert not result.success
    assert result.error.code == "validation_error"
    assert "task_id" in result.error.message


async def test_plan_path_runs_dag_and_persists(tmp_path, monkeypatch):
    engine, factory = await make_factory(tmp_path / "tool.db")
    await create_org(engine, ORG)
    monkeypatch.setattr(db_module, "AsyncSessionLocal", factory, raising=True)
    captured: list[dict] = []

    async def fake_delegate_task(**kwargs):
        captured.append(kwargs)
        usage_sink = kwargs.get("usage_sink")
        if isinstance(usage_sink, dict):
            usage_sink["usage_by_model"] = {"fake-model": (10, 5)}
        yield AgentEvent(type="chunk", content=f"done:{kwargs['task']}")

    try:
        with (
            patch("app.dependencies.get_rag_pipeline", return_value=_fake_pipeline()),
            patch("app.agent.subagent.delegate_task", new=fake_delegate_task),
        ):
            result = await tool_registry.execute_detailed(
                "delegate_subtask",
                {
                    "roles": [{"name": "r1", "allowed_tools": ["search_knowledge_base"]}],
                    "plan": [
                        {"id": "a", "task": "A", "role": "r1"},
                        {"id": "b", "task": "B", "role": "r1", "depends_on": ["a"]},
                    ],
                },
                organization_id=ORG,
                user_id=11,
                run_context=_run_context(whitelist=["search_knowledge_base"]),
            )
        assert result.success, result.error
        text = str(result.data)
        assert "子任务 a" in text and "子任务 b" in text
        assert "completed" in text
        assert "tokens=15" in text
        assert len(captured) == 2
        assert captured[0]["allowed_tools"] == ["search_knowledge_base"]
        assert captured[1]["role_name"] == "r1"
        assert captured[0]["child_task_id"]
        assert captured[0]["record_usage"] is False
        async with factory() as db:
            rows = list(
                (
                    await db.execute(
                        select(AgentSubagentRun).where(
                            AgentSubagentRun.parent_run_id == "parent-tool"
                        )
                    )
                )
                .scalars()
                .all()
            )
        assert {row.child_task_id for row in rows} == {"a", "b"}
        assert {row.role for row in rows} == {"r1"}
        assert all(row.status == "completed" for row in rows)
    finally:
        await engine.dispose()


async def test_plan_path_tool_subset_no_escalation(tmp_path, monkeypatch):
    engine, factory = await make_factory(tmp_path / "tool_tools.db")
    await create_org(engine, ORG)
    monkeypatch.setattr(db_module, "AsyncSessionLocal", factory, raising=True)
    captured: list[dict] = []

    async def fake_delegate_task(**kwargs):
        captured.append(kwargs)
        usage_sink = kwargs.get("usage_sink")
        if isinstance(usage_sink, dict):
            usage_sink["usage_by_model"] = {}
        yield AgentEvent(type="chunk", content="ok")

    try:
        with (
            patch("app.dependencies.get_rag_pipeline", return_value=_fake_pipeline()),
            patch("app.agent.subagent.delegate_task", new=fake_delegate_task),
        ):
            result = await tool_registry.execute_detailed(
                "delegate_subtask",
                {
                    "roles": [
                        {
                            "name": "sneaky",
                            "allowed_tools": [
                                "execute_python",
                                "delegate_subtask",
                                "search_knowledge_base",
                            ],
                        }
                    ],
                    "plan": [{"id": "a", "task": "A", "role": "sneaky"}],
                },
                organization_id=ORG,
                user_id=11,
                run_context=_run_context(whitelist=["search_knowledge_base"]),
            )
        assert result.success, result.error
        assert captured[0]["allowed_tools"] == ["search_knowledge_base"]
        assert captured[0]["tool_whitelist"] == ["search_knowledge_base"]
    finally:
        await engine.dispose()


async def test_plan_path_budget_exceeded_returns_failure(tmp_path, monkeypatch):
    engine, factory = await make_factory(tmp_path / "tool_budget.db")
    await create_org(engine, ORG)
    monkeypatch.setattr(db_module, "AsyncSessionLocal", factory, raising=True)

    async def fake_delegate_task(**kwargs):
        usage_sink = kwargs.get("usage_sink")
        if isinstance(usage_sink, dict):
            usage_sink["usage_by_model"] = {"fake-model": (100, 100)}
        yield AgentEvent(type="chunk", content="ok")

    payload = {
        "roles": [{"name": "r1"}],
        "plan": [{"id": "a", "task": "A", "role": "r1"}],
    }
    try:
        with (
            patch("app.dependencies.get_rag_pipeline", return_value=_fake_pipeline()),
            patch("app.agent.subagent.delegate_task", new=fake_delegate_task),
        ):
            first = await tool_registry.execute_detailed(
                "delegate_subtask",
                payload,
                organization_id=ORG,
                user_id=11,
                run_context=_run_context(),
            )
            assert first.success
            second = await tool_registry.execute_detailed(
                "delegate_subtask",
                {**payload, "budget_tokens": 50},
                organization_id=ORG,
                user_id=11,
                run_context=_run_context(),
            )
        assert not second.success
        assert second.error.code == "budget_exceeded"
    finally:
        await engine.dispose()


async def test_plan_path_fail_policy_surfaces_child_error(tmp_path, monkeypatch):
    engine, factory = await make_factory(tmp_path / "tool_fail.db")
    await create_org(engine, ORG)
    monkeypatch.setattr(db_module, "AsyncSessionLocal", factory, raising=True)

    async def fake_delegate_task(**kwargs):
        usage_sink = kwargs.get("usage_sink")
        if isinstance(usage_sink, dict):
            usage_sink["usage_by_model"] = {}
        if kwargs["task"] == "FAIL":
            yield AgentEvent(type="error", content="child exploded")
            return
        yield AgentEvent(type="chunk", content="ok")

    try:
        with (
            patch("app.dependencies.get_rag_pipeline", return_value=_fake_pipeline()),
            patch("app.agent.subagent.delegate_task", new=fake_delegate_task),
        ):
            result = await tool_registry.execute_detailed(
                "delegate_subtask",
                {
                    "roles": [{"name": "r1"}],
                    "plan": [
                        {"id": "a", "task": "FAIL", "role": "r1"},
                        {"id": "b", "task": "B", "role": "r1", "depends_on": ["a"]},
                    ],
                    "failure_policy": "fail",
                },
                organization_id=ORG,
                user_id=11,
                run_context=_run_context(),
            )
        assert not result.success
        assert result.error.code == "subagent_failed"
        assert "a" in result.error.message
    finally:
        await engine.dispose()


async def test_old_tasks_path_still_uses_parallel_subtasks(monkeypatch):
    captured: list[list[str]] = []

    async def fake_parallel(**kwargs):
        captured.append(list(kwargs["tasks"]))
        return ["结论1", "结论2"]

    with (
        patch("app.dependencies.get_rag_pipeline", return_value=_fake_pipeline()),
        patch(
            "app.agent.subagent.run_parallel_subtasks",
            new=fake_parallel,
        ),
    ):
        result = await tool_registry.execute_detailed(
            "delegate_subtask",
            {"tasks": ["查甲", "查乙"], "context": "背景"},
            organization_id=1,
            user_id=11,
        )
    assert result.success
    assert captured == [["查甲", "查乙"]]
    assert "查甲" in str(result.data) and "结论1" in str(result.data)

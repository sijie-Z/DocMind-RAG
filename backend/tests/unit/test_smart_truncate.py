"""`_smart_truncate` 的契约测试（issue #203 ④）。

该函数生于 2026-05-10 且一直零测试覆盖；PER 重写（3535958）把它搬进新 loop.py
却丢掉了唯一调用点，本次接线（executor._synthesize_tool_results）把第一批测试补齐。

阈值语义：`MAX_RESULT_TOKENS * 2 = 6000` **字符**（常量名说 tokens、实为 chars，
历史怪癖，接线不改）。
"""

from app.agent.loop import _smart_truncate


def test_under_threshold_identity():
    # 恰好 6000（<=6000）原样返回。
    assert _smart_truncate("x" * 6000, "list_documents") == "x" * 6000
    assert _smart_truncate("", "list_documents") == ""
    # 6001 字符、默认分支 → 截为前 6000 + 标记。
    assert _smart_truncate("x" * 6001, "code_execution") == "x" * 6000 + "\n...[result truncated]"


def test_list_single_oversized_line_returned_as_is():
    """锁住继承怪癖（接线不引入、暂不修）：list 分支对单条超长行（无 \\n 可分行）原样返回。"""
    blob = "x" * 7000
    assert _smart_truncate(blob, "list_documents") == blob


def test_list_keeps_first_15_lines_and_marker():
    text = "\n".join(f"line-{i:02d}-" + "q" * 200 for i in range(30))  # ~6.3k 字符
    out = _smart_truncate(text, "list_documents")
    assert "line-00-" in out and "line-14-" in out
    assert "line-15-" not in out
    assert "... and 15 more items" in out


def test_search_keeps_first_3_sections_and_marker():
    text = "\n\n".join(f"section-{i}-" + "y" * 2100 for i in range(5))
    out = _smart_truncate(text, "search_knowledge_base")
    assert "section-0-" in out and "section-2-" in out
    assert "section-3-" not in out
    assert "... and 2 more results omitted" in out


def test_head_tail_for_conversation():
    text = "HEAD" * 2000 + "MID" + "TAIL" * 500  # 10003 字符
    out = _smart_truncate(text, "get_conversation_history")
    assert out.startswith("HEAD")
    assert out.endswith("TAIL")
    assert "[middle omitted]" in out


def test_default_branch_unknown_tool():
    out = _smart_truncate("z" * 7000, "code_execution")
    assert out == "z" * 6000 + "\n...[result truncated]"


# ── Phase 2C: 大工具输出卸载至会话 Workspace ────────────────────────────────


def _mk_offload_executor(
    payload: str,
    *,
    tool_name: str = "search_knowledge_base",
    call_id: str = "call-big-1",
    workspace_access: str = "rw",
    session_id: str | None = "sess-1",
    user_id: int = 7,
    organization_id: int = 1,
    tool_tags: list[str] | None = None,
):
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    from app.agent.config import AgentConfig
    from app.agent.executor import Executor
    from app.agent.memory_bridge import AgentMemoryBridge

    captured: dict = {}

    async def _create(*, messages, tools=None, **kwargs):
        captured.setdefault("messages", []).append(messages)
        if tools:
            tc = SimpleNamespace(
                id=call_id,
                function=SimpleNamespace(name=tool_name, arguments='{"query": "合同要点"}'),
            )
            msg = SimpleNamespace(content="", tool_calls=[tc], role="assistant")
        else:
            msg = SimpleNamespace(content="总结完成", tool_calls=None, role="assistant")
        return SimpleNamespace(
            choices=[SimpleNamespace(message=msg, finish_reason="stop")],
            usage=SimpleNamespace(prompt_tokens=1, completion_tokens=1),
        )

    client = MagicMock()
    client.chat.completions.create = _create
    cfg = AgentConfig(
        enable_planning=False,
        enable_reflection=False,
        enable_memory=False,
        enable_skills=False,
        tool_tags=tool_tags,
    )
    ex = Executor(
        client,
        cfg,
        AgentMemoryBridge(agent_id="t", organization_id=organization_id, user_id=user_id),
    )
    ex.workspace_access = workspace_access
    ex.session_id = session_id
    return ex, captured


async def _run_offload_step(
    ex,
    payload: str,
    *,
    user_id: int = 7,
    organization_id: int = 1,
    tool_name: str = "search_knowledge_base",
):
    from unittest.mock import AsyncMock, patch

    from app.agent.planner import Plan, PlanStep
    from app.agent.registry import tool_registry

    class _Ok:
        success = True
        error = None

        def __str__(self):
            return payload

    step = PlanStep(id="s1", description="检索长文档")
    plan = Plan(id="p1", goal="g", steps=[step])
    with patch.object(tool_registry, "execute_detailed", new=AsyncMock(return_value=_Ok())):
        return [
            ev
            async for ev in ex._execute_step_once(
                step=step,
                plan=plan,
                history=None,
                organization_id=organization_id,
                user_id=user_id,
                enable_thinking=False,
            )
        ]


import pytest  # noqa: E402


@pytest.mark.asyncio
async def test_large_tool_output_offloads_to_workspace_with_handle(monkeypatch):
    """变异点：
    - 移除 _maybe_offload_tool_output 调用或 workspace 启用检查 → write_file 未调用或无句柄（红）；
    - 移除 head/tail 预览裁剪 → _MID_ 未被裁剪或缺少卸载标记（红）；
    - 先截断再登记 untrusted_tracker → tracker 未保留完整原文（红）；
    - cleanup_replaced_object 异常未回滚 → 未 fail-open 返回路径（红）。
    """
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    import app.agent.service  # noqa: F401
    from app.core import database as db_mod
    from app.services import workspace_service

    payload = "HEAD_" + ("A" * 5000) + "_MID_" + ("B" * 2000) + "_TAIL"
    ex, captured = _mk_offload_executor(payload, tool_tags=["search", "workspace"])
    write_spy = AsyncMock(side_effect=lambda _db, **kw: SimpleNamespace(path=kw["path"]))
    cleanup_spy = AsyncMock()
    db_stub = AsyncMock()

    class _CM:
        async def __aenter__(self):
            return db_stub

        async def __aexit__(self, *_a):
            return False

    monkeypatch.setattr(db_mod, "AsyncSessionLocal", lambda: _CM())
    monkeypatch.setattr(workspace_service, "write_file", write_spy)
    monkeypatch.setattr(workspace_service, "cleanup_replaced_object", cleanup_spy)

    tracked: list[tuple[str, str]] = []
    orig_reg = ex.untrusted_tracker.register_untrusted
    ex.untrusted_tracker.register_untrusted = lambda src, txt: (
        tracked.append((src, txt)),
        orig_reg(src, txt),
    )

    await _run_offload_step(ex, payload)

    assert write_spy.await_count == 1
    assert cleanup_spy.await_count == 1
    kw = write_spy.await_args.kwargs
    assert kw["path"] == "tool_outputs/search_knowledge_base_call-big-1.txt"
    assert kw["content"] == payload.encode("utf-8")
    assert any(txt == payload for _src, txt in tracked), "untrusted_tracker 仍必须登记完整原始输出"

    synth_user = [m["content"] for m in captured["messages"][-1] if m["role"] == "user"][0]
    assert kw["path"] in synth_user
    assert 'workspace(action="read"' in synth_user
    assert "完整输出" in synth_user
    assert "HEAD_" in synth_user and "_TAIL" in synth_user
    assert "_MID_" not in synth_user
    assert "...[完整内容已卸载至工作区]..." in synth_user


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "tool_name,workspace_access,session_id,org_id,user_id,tool_tags,payload_len",
    [
        ("search_knowledge_base", "ro", "sess-1", 1, 7, ["search", "workspace"], 5000),
        ("search_knowledge_base", "none", "sess-1", 1, 7, ["search", "workspace"], 5000),
        ("search_knowledge_base", "rw", None, 1, 7, ["search", "workspace"], 5000),
        ("workspace", "rw", "sess-1", 1, 7, ["search", "workspace"], 5000),
        ("search_knowledge_base", "rw", "sess-1", 0, 7, ["search", "workspace"], 5000),
        ("search_knowledge_base", "rw", "sess-1", 1, 0, ["search", "workspace"], 5000),
        # workspace 工具未激活（默认无 tool_tags）时不得落库或引用不可用工具。
        ("search_knowledge_base", "rw", "sess-1", 1, 7, None, 5000),
        # 阈值边界：恰好 4096 不卸载。
        ("search_knowledge_base", "rw", "sess-1", 1, 7, ["search", "workspace"], 4096),
    ],
)
async def test_workspace_offload_respects_policy_and_prevents_recursion(
    monkeypatch, tool_name, workspace_access, session_id, org_id, user_id, tool_tags, payload_len
):
    """变异点：漏掉 rw/session_id/非 workspace/ID/active/阈值守门 → write_file 被错误调用（红）。"""
    from unittest.mock import AsyncMock

    import app.agent.service  # noqa: F401
    from app.services import workspace_service

    payload = "X" * payload_len
    ex, _ = _mk_offload_executor(
        payload,
        tool_name=tool_name,
        workspace_access=workspace_access,
        session_id=session_id,
        organization_id=org_id if org_id > 0 else 1,
        user_id=user_id,
        tool_tags=tool_tags,
    )
    write_spy = AsyncMock()
    monkeypatch.setattr(workspace_service, "write_file", write_spy)

    await _run_offload_step(
        ex, payload, tool_name=tool_name, organization_id=org_id, user_id=user_id
    )
    assert write_spy.await_count == 0


@pytest.mark.asyncio
async def test_workspace_offload_boundary_4097_sanitization_and_cleanup_rollback(monkeypatch):
    """变异点：
    - 阈值误改 6000 → 4097 未卸载（红）；
    - 未对 call_id 清洗或未加 hash 后缀 → 含 .. 或碰撞（红）；
    - cleanup_replaced_object 抛错未 rollback/fail-open → 丢失卸载句柄（红）。
    """
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    import app.agent.service  # noqa: F401
    from app.core import database as db_mod
    from app.services import workspace_service

    payload = "Q" * 4097
    db_stub = AsyncMock()

    class _CM:
        async def __aenter__(self):
            return db_stub

        async def __aexit__(self, *_a):
            return False

    monkeypatch.setattr(db_mod, "AsyncSessionLocal", lambda: _CM())
    write_spy = AsyncMock(side_effect=lambda _db, **kw: SimpleNamespace(path=kw["path"]))
    monkeypatch.setattr(workspace_service, "write_file", write_spy)
    monkeypatch.setattr(
        workspace_service, "cleanup_replaced_object", AsyncMock(side_effect=RuntimeError("gc boom"))
    )

    ex, captured = _mk_offload_executor(
        payload, call_id="../evil/secret", tool_tags=["search", "workspace"]
    )
    await _run_offload_step(ex, payload)
    assert write_spy.await_count == 1
    assert db_stub.rollback.await_count == 1
    p1 = write_spy.await_args.kwargs["path"]
    assert ".." not in p1 and "/" not in p1.removeprefix("tool_outputs/")
    assert p1 in [m["content"] for m in captured["messages"][-1] if m["role"] == "user"][0]

    # 同前缀被清洗后完全相同的不同 call_id 必须通过 hash 后缀避免覆盖碰撞。
    ex2, _ = _mk_offload_executor(
        payload, call_id=".._evil/secret", tool_tags=["search", "workspace"]
    )
    await _run_offload_step(ex2, payload)
    p2 = write_spy.await_args.kwargs["path"]
    assert p1 != p2

    # 超长 (>40) 同前缀 call_id 截断后也必须通过 hash 后缀区分。
    ex_long1, _ = _mk_offload_executor(
        payload, call_id="a" * 45 + "1", tool_tags=["search", "workspace"]
    )
    await _run_offload_step(ex_long1, payload)
    p_long1 = write_spy.await_args.kwargs["path"]
    ex_long2, _ = _mk_offload_executor(
        payload, call_id="a" * 45 + "2", tool_tags=["search", "workspace"]
    )
    await _run_offload_step(ex_long2, payload)
    p_long2 = write_spy.await_args.kwargs["path"]
    assert p_long1 != p_long2
    assert (
        len(p_long1.removeprefix("tool_outputs/search_knowledge_base_").removesuffix(".txt")) == 40
    )

    # 空 call_id 走随机后缀兜底。
    ex3, _ = _mk_offload_executor(payload, call_id="", tool_tags=["search", "workspace"])
    await _run_offload_step(ex3, payload)
    p3 = write_spy.await_args.kwargs["path"]
    assert p3.startswith("tool_outputs/search_knowledge_base_") and p3.endswith(".txt")


@pytest.mark.asyncio
async def test_workspace_offload_fail_open_falls_back_to_smart_truncate(monkeypatch):
    """变异点：write_file 抛错未兜底 → 步骤失败而不是 fail-open 退回 _smart_truncate（红）。"""
    from unittest.mock import AsyncMock

    import app.agent.service  # noqa: F401
    from app.core import database as db_mod
    from app.services import workspace_service

    payload = "\n\n".join(f"sec-{i}-" + ("Z" * 2100) for i in range(5))
    ex, captured = _mk_offload_executor(payload, tool_tags=["search", "workspace"])

    class _CM:
        async def __aenter__(self):
            return AsyncMock()

        async def __aexit__(self, *_a):
            return False

    monkeypatch.setattr(db_mod, "AsyncSessionLocal", lambda: _CM())
    monkeypatch.setattr(
        workspace_service, "write_file", AsyncMock(side_effect=RuntimeError("disk full"))
    )

    await _run_offload_step(ex, payload)
    assert len(captured["messages"]) >= 2
    synth_user = [m["content"] for m in captured["messages"][-1] if m["role"] == "user"][0]
    assert "... and 2 more results omitted" in synth_user
    assert "tool_outputs/" not in synth_user

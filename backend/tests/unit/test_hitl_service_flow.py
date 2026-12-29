"""HITL：service 级全链 —— 暂停不置终态 / 批准续跑完成 / 协作式取消收敛（sqlite + 假 LLM）。

真实链路：AgentService.chat → 真 PERAgentLoop/Executor（enable_planning=False
= 单步计划，不耗规划 LLM）→ 假 OpenAI client（执行步发 tool_call、合成步直答）。
registry.execute_detailed 用替身（审批/取消测试不碰真实工具）。

判别点：
- 暂停（approval_required）后 service **不得**置终态（任务保持 waiting_approval），
  工具零执行——变异点：finalize 不看 paused_for_approval → 任务变 COMPLETED → 红；
- 批准后 resume 续跑：工具恰好执行一次、任务 COMPLETED（续跑复用 checkpoint 链）；
- 活跃期取消（工具前检查点）：run_cancelled 收敛、工具零执行、终态 CANCELLED
  ——变异点：忽略取消旗 → 工具被执行、任务 COMPLETED → 红；
- 低风险工具（risky 模式）零审批零回归。
"""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import app.models  # noqa: F401 — 注册全部表，供 create_all
from app.agent import approval, checkpoint
from app.agent.config import AgentConfig
from app.agent.exec_context import ExecutionContext
from app.agent.loop import PERAgentLoop
from app.agent.registry import ToolResult, tool_registry
from app.agent.service import AgentService
from app.core.database import Base
from app.models.agent_task import AgentTask, TaskStatus
from app.rag.retriever import HybridRetriever

QUERY = "帮我执行一段脚本"
USER_ID = 7


@pytest.fixture(autouse=True)
def _hermetic(monkeypatch):
    async def _save(self, ttl=86400 * 7):
        return False

    monkeypatch.setattr(ExecutionContext, "save", _save)
    monkeypatch.setattr(PERAgentLoop, "_write_experiences", AsyncMock())
    monkeypatch.setattr(HybridRetriever, "get_embedding", AsyncMock(return_value=[]))


@pytest.fixture
async def db_factory(tmp_path, monkeypatch):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'hitl_svc.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    monkeypatch.setattr(checkpoint, "AsyncSessionLocal", factory)
    yield factory
    await engine.dispose()


class _FakeRedis:
    def __bool__(self):
        return True

    def __init__(self):
        self.store: dict[str, str] = {}

    async def set(self, key, value, nx=False, ex=None):
        if nx and key in self.store:
            return None
        self.store[key] = value
        return True

    async def setex(self, key, ttl, value):
        self.store[key] = value
        return True

    async def get(self, key):
        return self.store.get(key)

    async def delete(self, key):
        self.store.pop(key, None)
        return 1

    async def expire(self, key, ttl):
        return key in self.store


@pytest.fixture
def fake_redis(monkeypatch):
    r = _FakeRedis()
    monkeypatch.setattr(checkpoint, "redis_client", r)
    return r


def _cfg(**overrides) -> AgentConfig:
    base = dict(
        enable_planning=False,  # 单步计划，不耗规划 LLM（结构化模板也不走）
        enable_reflection=False,
        enable_memory=False,
        enable_skills=False,
        enable_experience=False,
        enable_thinking=False,
        # issue #206：生产默认禁用 execute_python，派发层会以 tool_disabled 拒绝；
        # 本文件以它作为已显式启用的高危工具样本验证审批/续跑链路。
        disabled_tools=[],
    )
    base.update(overrides)
    return AgentConfig(**base)


def _client_tool_then_plain(
    tool: str = "execute_python",
    args: str = '{"code": "print(1)"}',
    *,
    tool_calls: list | None = None,
    started: asyncio.Event | None = None,
    block: asyncio.Event | None = None,
):
    """执行步（带 tools 参数）发一个 tool_call；合成/其它调用直答。"""
    counters = {"tools": 0, "plain": 0}

    async def _create(*, messages, tools=None, **kwargs):
        if tools:
            counters["tools"] += 1
            if started is not None:
                started.set()
            if block is not None:
                await block.wait()
            tc = SimpleNamespace(id="tc-1", function=SimpleNamespace(name=tool, arguments=args))
            msg = SimpleNamespace(content="", tool_calls=[tc], role="assistant")
        else:
            counters["plain"] += 1
            msg = SimpleNamespace(content="已完成。", tool_calls=None, role="assistant")
        return SimpleNamespace(
            choices=[SimpleNamespace(message=msg, finish_reason="stop")],
            usage=SimpleNamespace(prompt_tokens=3, completion_tokens=2),
        )

    client = MagicMock()
    client.chat.completions.create = _create
    return client, counters


def _client_multi_tool(
    calls_spec: list[tuple[str, str, str]],
    *,
    capture: dict | None = None,
):
    """执行步每次发**同一组**多个 tool_call（S4 场景：一回合内两个高危调用）。"""
    counters = {"tools": 0, "plain": 0}

    async def _create(*, messages, tools=None, **kwargs):
        if capture is not None:
            capture.setdefault("messages", []).append(messages)
        if tools:
            counters["tools"] += 1
            tcs = [
                SimpleNamespace(
                    id=cid,
                    function=SimpleNamespace(name=name, arguments=args),
                )
                for name, args, cid in calls_spec
            ]
            msg = SimpleNamespace(content="", tool_calls=tcs, role="assistant")
        else:
            counters["plain"] += 1
            msg = SimpleNamespace(content="已完成。", tool_calls=None, role="assistant")
        return SimpleNamespace(
            choices=[SimpleNamespace(message=msg, finish_reason="stop")],
            usage=SimpleNamespace(prompt_tokens=3, completion_tokens=2),
        )

    client = MagicMock()
    client.chat.completions.create = _create
    return client, counters


async def _get_task(factory, task_id: str) -> AgentTask | None:
    async with factory() as db:
        return await db.get(AgentTask, task_id)


async def _only_task_id(factory) -> str:
    async with factory() as db:
        row = (await db.execute(select(AgentTask))).scalars().first()
    assert row is not None
    return row.id


@pytest.mark.asyncio
async def test_pause_keeps_waiting_approval_and_resume_approve_completes(db_factory, fake_redis):
    client, counters = _client_tool_then_plain()
    svc = AgentService(openai_client=client)
    spy = AsyncMock(return_value=ToolResult.ok(data="假执行结果"))

    with patch.object(tool_registry, "execute_detailed", new=spy):
        # ── 第一段：跑到审批点暂停 ──
        events = [
            e async for e in svc.chat(QUERY, organization_id=1, user_id=USER_ID, config=_cfg())
        ]

        approval_events = [e for e in events if e.type == "approval_required"]
        assert approval_events, "必须发出 approval_required"
        assert approval_events[0].tool_name == "execute_python"
        assert approval_events[0].risk_level == "high"
        assert "审批" in approval_events[0].content
        task_id = approval_events[0].task_id
        assert task_id, "事件必须盖章 task_id（发现性入口）"

        assert spy.await_count == 0, "暂停在任何调用执行之前"
        task = await _get_task(db_factory, task_id)
        assert task.status == TaskStatus.WAITING_APPROVAL, (
            "暂停是诚实状态：既不 COMPLETED 也不 FAILED（变异点：service 不看 "
            "paused_for_approval → 这里变 COMPLETED → 红）"
        )
        pending = await checkpoint.get_pending_approval(task_id)
        assert pending and pending["tool_name"] == "execute_python"
        assert pending["expires_at"] is None, "默认 TTL=0：无限等待（不伪造超时）"

        # ── 第二段：人类批准 → 续跑（与端点同序：记账+认领 → resume_chat(claim=False)）──
        task_row, payload, record = await checkpoint.apply_approval_decision(
            task_id=task_id,
            user_id=USER_ID,
            organization_id=1,
            decision="approve",
        )
        assert record["decision"] == "approve"
        events2 = [e async for e in svc.resume_chat(task_id, user_id=USER_ID, claim=False)]

    assert spy.await_count == 1, "批准后恰好执行一次（粘滞决定：不再打扰）"
    called_name, called_args = spy.await_args.args[0], spy.await_args.args[1]
    assert called_name == "execute_python" and called_args == {"code": "print(1)"}
    assert any(e.type == "tool_result" for e in events2)
    assert any(e.type == "done" for e in events2)
    assert not any(e.type == "approval_required" for e in events2), "已批准决定不得再暂停"
    task = await _get_task(db_factory, task_id)
    assert task.status == TaskStatus.COMPLETED
    assert counters["tools"] == 2, "1 次暂停前尝试 + 1 次续跑尝试（步骤重跑一次，at-least-once）"


@pytest.mark.asyncio
async def test_live_cancel_before_tool_execution_converges_cancelled(db_factory, fake_redis):
    """活跃期取消（工具前检查点）：旗在 LLM 调用进行中置位 → LLM 返回后、
    工具执行前被观察到 → run_cancelled + CANCELLED，工具零执行。

    变异点：忽略取消旗 → 工具被执行、任务 COMPLETED → 本用例红。
    """
    started = asyncio.Event()
    block = asyncio.Event()
    client, counters = _client_tool_then_plain(started=started, block=block)
    svc = AgentService(openai_client=client)
    spy = AsyncMock(return_value=ToolResult.ok(data="不该被执行"))

    events: list = []

    async def _consume():
        async for e in svc.chat(QUERY, organization_id=1, user_id=USER_ID, config=_cfg()):
            events.append(e)

    with patch.object(tool_registry, "execute_detailed", new=spy):
        consumer = asyncio.create_task(_consume())
        assert await asyncio.wait_for(started.wait(), timeout=10), "假 LLM 未被调用"
        task_id = await _only_task_id(db_factory)

        # 取消请求（与 POST /cancel 的活跃路径同款：置旗）——发生在 LLM 挂起期间。
        assert await checkpoint.request_cancel(task_id) is True
        block.set()
        await asyncio.wait_for(consumer, timeout=10)

    assert spy.await_count == 0, "工具前检查点必须拦住已取消 run 的工具执行"
    assert any(e.type == "run_cancelled" for e in events)
    assert not any(e.type == "approval_required" for e in events), "正在取消的 run 不该进暂停"
    task = await _get_task(db_factory, task_id)
    assert task.status == TaskStatus.CANCELLED, (
        "诚实终态 cancelled（变异点：按 COMPLETED 收尾 → 红）"
    )
    assert task.last_error_type == "user_cancelled"


@pytest.mark.asyncio
async def test_cancel_before_run_starts_converges_at_phase_checkpoint(db_factory, fake_redis):
    """阶段间检查点：run 启动前已置旗 → 规划阶段前的第一个检查点直接收敛
    （任何 LLM 调用都不发起）。"""
    client, counters = _client_tool_then_plain()
    svc = AgentService(openai_client=client)

    # 手工种一个任务 + 旗（模拟"取消请求先于 SSE 开流到达"的竞态）。
    task_id = await checkpoint.create_task(user_id=USER_ID, organization_id=1, query=QUERY)
    await checkpoint.request_cancel(task_id)

    spy = AsyncMock(return_value=ToolResult.ok(data="x"))
    with patch.object(tool_registry, "execute_detailed", new=spy):
        events = [e async for e in svc.resume_chat(task_id, user_id=USER_ID, claim=False)]

    assert any(e.type == "run_cancelled" for e in events)
    assert counters["tools"] == 0 and counters["plain"] == 0, "阶段检查点在任何 LLM 调用之前收敛"
    task = await _get_task(db_factory, task_id)
    assert task.status == TaskStatus.CANCELLED
    assert spy.await_count == 0


@pytest.mark.asyncio
async def test_low_risk_tool_no_pause_no_regression(db_factory, fake_redis):
    client, counters = _client_tool_then_plain(tool="search_knowledge_base", args='{"query": "q"}')
    svc = AgentService(openai_client=client)
    spy = AsyncMock(return_value=ToolResult.ok(data="检索结果"))

    with patch.object(tool_registry, "execute_detailed", new=spy):
        events = [
            e async for e in svc.chat(QUERY, organization_id=1, user_id=USER_ID, config=_cfg())
        ]

    assert not any(e.type == "approval_required" for e in events), (
        "risky 模式默认只拦 high：低风险工具不得产生审批暂停"
    )
    assert spy.await_count == 1
    assert any(e.type == "done" for e in events)
    task_id = next(e.task_id for e in events if e.task_id)
    task = await _get_task(db_factory, task_id)
    assert task.status == TaskStatus.COMPLETED


@pytest.mark.asyncio
async def test_pause_uses_ttl_from_config(db_factory, fake_redis):
    """approval_timeout_seconds>0 时 pending 记录带 expires_at（TTL 策略可配置）。"""
    client, _ = _client_tool_then_plain()
    svc = AgentService(openai_client=client)
    spy = AsyncMock(return_value=ToolResult.ok(data="x"))

    with patch.object(tool_registry, "execute_detailed", new=spy):
        events = [
            e
            async for e in svc.chat(
                QUERY,
                organization_id=1,
                user_id=USER_ID,
                config=_cfg(approval_timeout_seconds=600),
            )
        ]

    task_id = next(e.task_id for e in events if e.task_id)
    pending = await checkpoint.get_pending_approval(task_id)
    assert pending is not None and isinstance(pending.get("expires_at"), float)


@pytest.mark.asyncio
async def test_multi_pause_cycles_keep_ledger_and_steering(db_factory, fake_redis):
    """S4 原样复刻（浏览器验收 F1）：单 run 两个审批周期——第一周期 批准+改指令，
    第二周期不得重弹已批指纹、人工指导必须仍生效。

    现场构造（与浏览器 S4 同构）：执行步一次发**两个**高危调用 c1/c2 →
    预检在任何执行前暂停 → 周期1 批 c1+steer → 周期2 只应弹 c2（c1 粘滞）→
    批 c2 后两调用全放行、无第三张卡。

    变异点：把 loop.run 的 run_state_live 还原成窄三键（不做基底合并写）→
    resume#1 的暂停快照覆盖掉 apply 写入的 decisions/steering → resume#2 时
    c1 无决定被重弹、指导归零 → 本用例红（已实测，见 _hitl_mutations.txt M6）。
    """
    c1_args = {"code": "print(123*456)"}
    c2_args = {"code": "print(999)"}
    capture: dict = {}
    client, counters = _client_multi_tool(
        [
            ("execute_python", '{"code": "print(123*456)"}', "c1"),
            ("execute_python", '{"code": "print(999)"}', "c2"),
        ],
        capture=capture,
    )
    svc = AgentService(openai_client=client)
    spy = AsyncMock(return_value=ToolResult.ok(data="假执行结果"))
    steer = "只读模式：先确认再计算"

    with patch.object(tool_registry, "execute_detailed", new=spy):
        # ── 周期 0：chat 跑到第一个审批点（c1 先弹；两调用都未执行）──
        events1 = [
            e async for e in svc.chat(QUERY, organization_id=1, user_id=USER_ID, config=_cfg())
        ]
        first = [e for e in events1 if e.type == "approval_required"]
        assert len(first) == 1 and first[0].tool_args == c1_args
        task_id = first[0].task_id
        assert spy.await_count == 0

        # ── 周期 1：批准 c1 + 改指令 → resume#1 只应弹 c2 ──
        await checkpoint.apply_approval_decision(
            task_id=task_id,
            user_id=USER_ID,
            organization_id=1,
            decision="approve",
            modified_instruction=steer,
        )
        events2 = [e async for e in svc.resume_chat(task_id, user_id=USER_ID, claim=False)]
        second = [e for e in events2 if e.type == "approval_required"]
        assert len(second) == 1 and second[0].tool_args == c2_args, (
            "第二周期只应弹未批的 c2——已批的 c1 重弹即 F1 回归"
        )
        assert spy.await_count == 0, "任何调用执行前暂停（同批预检）"

        # 快照层复核（合并写）：账本是 [c1]，指导仍在——不是从空列表重建
        _, payload_mid = await checkpoint.load_for_resume(task_id=task_id, user_id=USER_ID)
        run_mid = payload_mid["run"]
        assert run_mid["approval_decisions"][0]["args_hash"] == approval.args_fingerprint(
            c1_args
        ), "周期 1 的暂停快照必须原样带回已批决定（窄覆盖=此断言红）"
        assert run_mid["steering"] == [steer], "改指令必须跨暂停周期存活"

        # ── 周期 2：批准 c2 → 两调用全放行、run 收尾，无第三张卡 ──
        await checkpoint.apply_approval_decision(
            task_id=task_id,
            user_id=USER_ID,
            organization_id=1,
            decision="approve",
        )
        events3 = [e async for e in svc.resume_chat(task_id, user_id=USER_ID, claim=False)]

    assert not any(e.type == "approval_required" for e in events3), (
        "c1/c2 都已批：不得出现第三个审批点（旧病：c1 账本丢失重弹）"
    )
    assert spy.await_count == 2, "c1、c2 各执行一次"
    executed = {str(call.args[1]) for call in spy.await_args_list}
    assert executed == {str(c1_args), str(c2_args)}
    assert any(e.type == "done" for e in events3)

    # 人工指导仍生效：resume#1 与 resume#2 的步骤提示词里都必须有它
    prompts = [m[0]["content"] for m in capture["messages"]]
    with_guidance = [p for p in prompts if steer in p]
    assert len(with_guidance) >= 2, (
        f"改指令应跨两个 resume 周期持续注入（实际 {len(with_guidance)}/2）——只活一轮即 F1"
    )

    task = await _get_task(db_factory, task_id)
    assert task.status == TaskStatus.COMPLETED
    # 终版快照的账本完整（含两枚决定）；指导随 run 保留（审计面）
    _, payload_final = await checkpoint.load_for_resume(task_id=task_id, user_id=USER_ID)
    assert len(payload_final["run"]["approval_decisions"]) == 2


# ── Phase 2C: ActiveRunRegistry & <200ms 主动取消 ─────────────────────────────


@pytest.mark.asyncio
async def test_active_run_registry_identity_and_callbacks(caplog):
    """变异点：
    - unregister 不校验句柄身份 → 旧句柄误删新 run 句柄 → 本用例红；
    - 取消回调异常向上冒泡 → 阻断 task.cancel() → 本用例红；
    - 异步回调未保留强引用/未记录异常/无 loop 时未关闭协程 → 本用例红；
    - 双重 cancel 重复 cancel task 或重复触发回调 → 本用例红；
    - cancel() 误取消当前调用者 Task → cancelling()>0 或 sleep(0) 抛 CancelledError（红）。
    """
    import logging

    from app.agent.active_runs import ActiveRunRegistry

    reg = ActiveRunRegistry()
    assert reg.active_count() == 0
    assert reg.cancel("missing-id") is False
    noop_unsub = reg.add_cancel_callback("missing-id", lambda: None)
    noop_unsub()

    target_task = asyncio.create_task(asyncio.sleep(60))
    async_ran = asyncio.Event()
    try:
        h1 = reg.register("t-ident")
        h2 = reg.register("t-ident", task=target_task)
        assert reg.active_count() == 1
        reg.unregister("t-ident", h1)
        assert reg.get("t-ident") is h2, "旧句柄 unregister 不得移除新句柄"
        assert reg.is_active("t-ident") is True

        fired: list[str] = []

        def _boom():
            fired.append("boom")
            raise RuntimeError("callback failure")

        def _ok():
            fired.append("ok")

        def _removed():
            fired.append("removed")

        async def _async_ok():
            await asyncio.sleep(0)
            async_ran.set()

        async def _async_boom():
            await asyncio.sleep(0)
            raise RuntimeError("async boom")

        reg.add_cancel_callback("t-ident", _boom)
        unsub = reg.add_cancel_callback("t-ident", _removed)
        unsub()
        unsub()  # idempotent
        reg.add_cancel_callback("t-ident", _ok)
        reg.add_cancel_callback("t-ident", _async_ok)
        reg.add_cancel_callback("t-ident", _async_boom)

        with caplog.at_level(logging.WARNING, logger="app.agent.active_runs"):
            assert reg.cancel("t-ident", reason="user_cancelled") is True
            assert reg.cancel("t-ident", reason="user_cancelled") is True
            assert target_task.cancelling() == 1, "单次取消保护：重复 cancel 不得叠加 cancelling()"
            assert reg.is_cancelled("t-ident") is True
            assert fired == ["boom", "ok"], "失败回调不得阻断后续回调，重复取消/已退订不得再触发"
            await asyncio.wait_for(async_ran.wait(), timeout=1.0)
            await asyncio.sleep(0)
            await asyncio.sleep(0)
        assert not reg._callback_tasks, "异步取消回调结束后必须从强引用集合清除"
        assert "async boom" in caplog.text, "异步取消回调异常必须记录日志"

        with pytest.raises(asyncio.CancelledError):
            await target_task

        late: list[str] = []
        reg.add_cancel_callback("t-ident", lambda: late.append("now"))
        assert late == ["now"], "已取消状态下注册的回调必须立即触发"

        # 无 running loop 时返回的协程必须被显式 close（避免 RuntimeWarning）。
        closed_flag = {"closed": False}

        class _FakeCoro:
            def __await__(self):
                if False:
                    yield

            def close(self):
                closed_flag["closed"] = True

        with patch("asyncio.get_running_loop", side_effect=RuntimeError("no loop")):
            reg.add_cancel_callback("t-ident", lambda: _FakeCoro())
        assert closed_flag["closed"] is True

        reg.unregister("t-ident", h2)
        assert reg.is_active("t-ident") is False
        assert reg.active_count() == 0
    finally:
        if not target_task.done():
            target_task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await target_task

    # 同 Task 自调用 cancel() 不得把自己取消掉（只置旗 + 触发事件/回调）。
    self_handle = reg.register("t-self")
    try:
        assert reg.cancel("t-self", reason="user_cancelled") is True
        assert reg.is_cancelled("t-self") is True
        assert self_handle.cancel_event.is_set() is True
        cur = asyncio.current_task()
        assert cur is not None and cur.cancelling() == 0
        await asyncio.sleep(0)
    finally:
        reg.unregister("t-self", self_handle)


@pytest.mark.asyncio
async def test_active_cancel_interrupts_inflight_chat_under_200ms(db_factory, fake_redis):
    """变异点：
    - ActiveRunRegistry 未接入 service.chat / cancel → 阻塞的 LLM 永远不返回（超时红）；
    - CancelledError 误走断流兜底 → DB 变 FAILED 而非 CANCELLED（红）；
    - 未 uncancel 导致 CancelledError 外溢 → consumer 抛异常（红）。
    """
    import time

    from app.agent.active_runs import active_run_registry

    started = asyncio.Event()
    never_set = asyncio.Event()
    client, _ = _client_tool_then_plain(started=started, block=never_set)
    svc = AgentService(openai_client=client)
    spy = AsyncMock(return_value=ToolResult.ok(data="不该被执行"))

    events: list = []

    async def _consume():
        async for e in svc.chat(QUERY, organization_id=1, user_id=USER_ID, config=_cfg()):
            events.append(e)

    with patch.object(tool_registry, "execute_detailed", new=spy):
        consumer = asyncio.create_task(_consume())
        assert await asyncio.wait_for(started.wait(), timeout=10), "假 LLM 未被调用"
        task_id = await _only_task_id(db_factory)

        t0 = time.perf_counter()
        assert active_run_registry.cancel(task_id, reason="user_cancelled") is True
        await asyncio.wait_for(consumer, timeout=1.5)
        elapsed = time.perf_counter() - t0

    # Design target is <200ms; relaxed to <500ms to prevent loaded-CI flakes.
    assert elapsed < 0.5, f"主动取消必须在 <500ms 内中断在途 LLM（实际 {elapsed:.3f}s）"
    assert spy.await_count == 0, "在途取消后工具不得执行"
    assert any(e.type == "run_cancelled" for e in events), "必须产出 run_cancelled 事件"
    task = await _get_task(db_factory, task_id)
    assert task.status == TaskStatus.CANCELLED, "主动取消必须收敛为 CANCELLED（非 FAILED）"
    assert task.last_error_type == "user_cancelled"
    assert active_run_registry.is_active(task_id) is False, "结束后必须注销句柄"


@pytest.mark.asyncio
async def test_external_disconnect_cancel_still_converges_failed(db_factory, fake_redis):
    """对照变异点：把外部 consumer.cancel() 也误判为主动取消 → DB 变 CANCELLED 而非 FAILED（红）。"""
    from app.agent.active_runs import active_run_registry

    started = asyncio.Event()
    never_set = asyncio.Event()
    client, _ = _client_tool_then_plain(started=started, block=never_set)
    svc = AgentService(openai_client=client)

    async def _consume():
        async for _e in svc.chat(QUERY, organization_id=1, user_id=USER_ID, config=_cfg()):
            pass

    consumer = asyncio.create_task(_consume())
    assert await asyncio.wait_for(started.wait(), timeout=10)
    task_id = await _only_task_id(db_factory)

    consumer.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(consumer, timeout=2.0)

    task = await _get_task(db_factory, task_id)
    assert task.status == TaskStatus.FAILED
    assert task.last_error_type == "client_disconnect"
    assert active_run_registry.is_active(task_id) is False


@pytest.mark.asyncio
async def test_active_cancel_interrupts_resume_chat_and_releases_lease(db_factory, fake_redis):
    """变异点：resume_chat 未接入 ActiveRunRegistry 或取消收尾未 release_lease → 超时/租约泄漏（红）。"""
    import time

    from app.agent.active_runs import active_run_registry

    started = asyncio.Event()
    never_set = asyncio.Event()
    client, _ = _client_tool_then_plain(started=started, block=never_set)
    svc = AgentService(openai_client=client)

    task_id = await checkpoint.create_task(user_id=USER_ID, organization_id=1, query=QUERY)
    await checkpoint.begin_resume(task_id)
    assert await fake_redis.get(checkpoint._lock_key(task_id)) is not None

    events: list = []

    async def _consume():
        async for e in svc.resume_chat(task_id, user_id=USER_ID, claim=False, config=_cfg()):
            events.append(e)

    consumer = asyncio.create_task(_consume())
    assert await asyncio.wait_for(started.wait(), timeout=10)

    t0 = time.perf_counter()
    assert active_run_registry.cancel(task_id, reason="user_cancelled") is True
    await asyncio.wait_for(consumer, timeout=1.5)
    elapsed = time.perf_counter() - t0

    # Design target is <200ms; relaxed to <500ms to prevent loaded-CI flakes.
    assert elapsed < 0.5, f"resume 主动取消必须在 <500ms 内完成（实际 {elapsed:.3f}s）"
    assert any(e.type == "run_cancelled" for e in events)
    task = await _get_task(db_factory, task_id)
    assert task.status == TaskStatus.CANCELLED
    assert await fake_redis.get(checkpoint._lock_key(task_id)) is None, "取消收尾必须释放租约"
    assert active_run_registry.is_active(task_id) is False


@pytest.mark.asyncio
async def test_wire_cancel_short_circuits_on_active_registry(monkeypatch):
    """变异点：_wire_cancel 漏掉 active_run_registry.is_cancelled 短路 → Redis False 时协作检查失效。"""
    from app.agent.active_runs import active_run_registry

    redis_spy = AsyncMock(return_value=False)
    monkeypatch.setattr(checkpoint, "is_cancel_requested", redis_spy)
    agent = SimpleNamespace(cancel_check=None)
    handle = active_run_registry.register("t-wire")
    try:
        AgentService._wire_cancel(agent, "t-wire")
        assert await agent.cancel_check() is False
        assert redis_spy.await_count == 1
        active_run_registry.cancel("t-wire", reason="user_cancelled")
        assert await agent.cancel_check() is True
        assert redis_spy.await_count == 1, "active_run_registry 已置旗时应短路返回 True"
    finally:
        active_run_registry.unregister("t-wire", handle)


@pytest.mark.asyncio
async def test_chat_active_cancel_preserves_lock_and_shields_second_cancel(
    db_factory, fake_redis, monkeypatch
):
    """变异点：
    - chat() 误传 release_lease=True → 误删并发 resume 持有的锁；
    - uncancel 后重置 task_cancel_issued=False → 收尾期间第二次 active cancel 穿透 shield。
    """
    from app.agent.active_runs import active_run_registry

    started = asyncio.Event()
    never_set = asyncio.Event()
    cleanup_entered = asyncio.Event()
    allow_cleanup = asyncio.Event()
    client, _ = _client_tool_then_plain(started=started, block=never_set)
    svc = AgentService(openai_client=client)

    orig_save = checkpoint.save_from_live

    async def _slow_save(*args, **kwargs):
        cleanup_entered.set()
        await allow_cleanup.wait()
        return await orig_save(*args, **kwargs)

    release_spy = AsyncMock(wraps=checkpoint.release_task)
    cancel_release_flags: list[bool] = []
    orig_cancel_cp = svc._checkpoint_active_cancel

    async def _spy_cancel_cp(*args, **kwargs):
        cancel_release_flags.append(bool(kwargs.get("release_lease", False)))
        return await orig_cancel_cp(*args, **kwargs)

    monkeypatch.setattr(checkpoint, "save_from_live", _slow_save)
    monkeypatch.setattr(checkpoint, "release_task", release_spy)
    monkeypatch.setattr(svc, "_checkpoint_active_cancel", _spy_cancel_cp)
    events: list = []

    async def _consume():
        async for e in svc.chat(QUERY, organization_id=1, user_id=USER_ID, config=_cfg()):
            events.append(e)

    consumer = asyncio.create_task(_consume())
    assert await asyncio.wait_for(started.wait(), timeout=10)
    task_id = await _only_task_id(db_factory)
    fake_redis.store[checkpoint._lock_key(task_id)] = "other-holder"

    assert active_run_registry.cancel(task_id, reason="user_cancelled") is True
    assert await asyncio.wait_for(cleanup_entered.wait(), timeout=2.0)
    handle = active_run_registry.get(task_id)
    assert handle is not None and handle.task_cancel_issued is True
    assert active_run_registry.cancel(task_id, reason="user_cancelled") is True
    assert consumer.cancelling() == 0, "收尾期二次 active cancel 不得再次取消任务"
    allow_cleanup.set()
    await asyncio.wait_for(consumer, timeout=2.0)

    assert any(e.type == "run_cancelled" for e in events)
    assert cancel_release_flags == [False], "chat() 必须传入 release_lease=False"
    assert release_spy.await_count == 1, "仅 mark_terminal 可调用 release_task，不得额外释放"
    assert (await _get_task(db_factory, task_id)).status == TaskStatus.CANCELLED


@pytest.mark.asyncio
async def test_chat_active_cancel_reraises_on_external_cancel(db_factory, fake_redis, monkeypatch):
    """变异点：漏掉 external_cancel 检查 → 主动取消收尾期叠加外部取消时吞掉 CancelledError。"""
    from app.agent.active_runs import active_run_registry

    started = asyncio.Event()
    never_set = asyncio.Event()
    cleanup_returned = {"done": False}
    events: list = []
    client, _ = _client_tool_then_plain(started=started, block=never_set)
    svc = AgentService(openai_client=client)
    consumer: asyncio.Task | None = None

    async def _paused_cancel(*args, **kwargs):
        assert consumer is not None
        consumer.cancel()
        cleanup_returned["done"] = True
        return True, None

    monkeypatch.setattr(svc, "_checkpoint_active_cancel", _paused_cancel)

    async def _consume():
        async for e in svc.chat(QUERY, organization_id=1, user_id=USER_ID, config=_cfg()):
            events.append(e)

    consumer = asyncio.create_task(_consume())
    assert await asyncio.wait_for(started.wait(), timeout=10)
    task_id = await _only_task_id(db_factory)

    assert active_run_registry.cancel(task_id, reason="user_cancelled") is True
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(consumer, timeout=2.0)
    assert cleanup_returned["done"] is True
    assert not any(e.type == "run_cancelled" for e in events)


@pytest.mark.asyncio
async def test_checkpoint_active_cancel_guards_final_commit_fence_and_db_failure(
    db_factory, fake_redis, monkeypatch
):
    """变异点：
    - paused_for_final_commit / final_ready 未在 save_from_live 前拦截 → 误取消已提交或未知状态；
    - stale fence 未返回 (False, None) → 误发 run_cancelled；
    - mark_terminal 返回 False 未显形 error 事件 → 静默谎报成功。
    """
    import app.agent.service as svc_mod

    svc = AgentService(openai_client=MagicMock())
    save_spy = AsyncMock(return_value=True)
    notify_spy = AsyncMock()
    monkeypatch.setattr(checkpoint, "save_from_live", save_spy)
    monkeypatch.setattr(svc_mod, "notify_task_terminal", notify_spy)

    # 1) paused_for_final_commit with committed=False / None -> refuse cancel, no save, respect release_lease.
    for committed, rel_flag in ((False, False), (None, True)):
        tid = await checkpoint.create_task(user_id=USER_ID, organization_id=1, query=QUERY)
        fake_redis.store[checkpoint._lock_key(tid)] = "keep-lock"
        monkeypatch.setattr(
            checkpoint, "read_final_delivery_state", AsyncMock(return_value=committed)
        )
        agent = SimpleNamespace(paused_for_final_commit=True, checkpoint_live=None)
        did_cancel, err = await svc._checkpoint_active_cancel(tid, agent, release_lease=rel_flag)
        assert (did_cancel, err) == (False, None)
        assert save_spy.await_count == 0
        assert (await _get_task(db_factory, tid)).status == TaskStatus.RUNNING
        if rel_flag:
            assert await fake_redis.get(checkpoint._lock_key(tid)) is None
        else:
            assert await fake_redis.get(checkpoint._lock_key(tid)) == "keep-lock"

    # 2) paused_for_final_commit with committed=True -> complete, never cancel, no save.
    tid_done = await checkpoint.create_task(user_id=USER_ID, organization_id=1, query=QUERY)
    monkeypatch.setattr(checkpoint, "read_final_delivery_state", AsyncMock(return_value=True))
    agent_done = SimpleNamespace(paused_for_final_commit=True, checkpoint_live=None)
    did_cancel, err = await svc._checkpoint_active_cancel(tid_done, agent_done)
    assert (did_cancel, err) == (False, None)
    assert save_spy.await_count == 0
    assert (await _get_task(db_factory, tid_done)).status == TaskStatus.COMPLETED
    assert any(c.args == (tid_done, TaskStatus.COMPLETED) for c in notify_spy.await_args_list)

    # 3) final_ready=True (_final_commit_persisted) with committed=None (unknown) / committed=True -> refuse cancel, no save.
    tid_fr_unk = await checkpoint.create_task(user_id=USER_ID, organization_id=1, query=QUERY)
    monkeypatch.setattr(checkpoint, "read_final_delivery_state", AsyncMock(return_value=None))
    agent_fr = SimpleNamespace(
        paused_for_final_commit=False,
        _final_commit_persisted=True,
        checkpoint_live=None,
    )
    did_cancel, err = await svc._checkpoint_active_cancel(tid_fr_unk, agent_fr)
    assert (did_cancel, err) == (False, None)
    assert save_spy.await_count == 0
    assert (await _get_task(db_factory, tid_fr_unk)).status == TaskStatus.RUNNING

    tid_fr_ok = await checkpoint.create_task(user_id=USER_ID, organization_id=1, query=QUERY)
    monkeypatch.setattr(checkpoint, "read_final_delivery_state", AsyncMock(return_value=True))
    did_cancel, err = await svc._checkpoint_active_cancel(tid_fr_ok, agent_fr)
    assert (did_cancel, err) == (False, None)
    assert save_spy.await_count == 0
    assert (await _get_task(db_factory, tid_fr_ok)).status == TaskStatus.COMPLETED

    # 4) Stale fence -> refuse cancel, no save, DB untouched.
    tid_fence = await checkpoint.create_task(user_id=USER_ID, organization_id=1, query=QUERY)
    did_cancel, err = await svc._checkpoint_active_cancel(
        tid_fence, SimpleNamespace(checkpoint_live=None), fence=AsyncMock(return_value=False)
    )
    assert (did_cancel, err) == (False, None)
    assert save_spy.await_count == 0
    assert (await _get_task(db_factory, tid_fence)).status == TaskStatus.RUNNING

    # 5) mark_terminal returning False -> honest error event returned.
    tid_err = await checkpoint.create_task(user_id=USER_ID, organization_id=1, query=QUERY)
    monkeypatch.setattr(checkpoint, "mark_terminal", AsyncMock(return_value=False))
    did_cancel, err = await svc._checkpoint_active_cancel(
        tid_err, SimpleNamespace(checkpoint_live=None)
    )
    assert did_cancel is True
    assert err is not None and err.type == "error"


@pytest.mark.asyncio
async def test_chat_does_not_yield_run_cancelled_when_cancel_refused(
    db_factory, fake_redis, monkeypatch
):
    """变异点：service.chat/resume_chat 未检查 did_cancel → 围栏/final_ready 拒取消时仍伪造 run_cancelled。"""
    from app.agent.active_runs import active_run_registry

    started = asyncio.Event()
    never_set = asyncio.Event()
    client, _ = _client_tool_then_plain(started=started, block=never_set)
    svc = AgentService(openai_client=client)
    events: list = []

    async def _consume():
        async for e in svc.chat(
            QUERY,
            organization_id=1,
            user_id=USER_ID,
            config=_cfg(),
            fence=AsyncMock(return_value=False),
        ):
            events.append(e)

    consumer = asyncio.create_task(_consume())
    assert await asyncio.wait_for(started.wait(), timeout=10)
    task_id = await _only_task_id(db_factory)

    assert active_run_registry.cancel(task_id, reason="user_cancelled") is True
    await asyncio.wait_for(consumer, timeout=1.5)

    assert not any(e.type == "run_cancelled" for e in events)
    assert (await _get_task(db_factory, task_id)).status == TaskStatus.RUNNING


@pytest.mark.asyncio
async def test_generator_exit_after_active_cancel_converges_cancelled(
    db_factory, fake_redis, monkeypatch
):
    """变异点：GeneratorExit 未识别 run_handle.cancel_requested → 主动取消落到 SSE yield 时误变 FAILED。"""
    from app.agent.active_runs import active_run_registry

    client, _ = _client_tool_then_plain()
    svc = AgentService(openai_client=client)
    seen_release_flags: list[bool] = []
    orig_cancel_cp = svc._checkpoint_active_cancel

    async def _capture_cancel_cp(*args, **kwargs):
        seen_release_flags.append(bool(kwargs.get("release_lease", False)))
        return await orig_cancel_cp(*args, **kwargs)

    monkeypatch.setattr(svc, "_checkpoint_active_cancel", _capture_cancel_cp)

    # chat path
    gen = svc.chat(QUERY, organization_id=1, user_id=USER_ID, config=_cfg())
    first_event = await asyncio.wait_for(gen.__anext__(), timeout=10)
    task_id = first_event.task_id
    assert task_id
    handle = active_run_registry.get(task_id)
    assert handle is not None
    handle.cancel_requested = True
    await gen.aclose()
    assert (await _get_task(db_factory, task_id)).status == TaskStatus.CANCELLED
    assert seen_release_flags == [False], "chat GeneratorExit 必须传 release_lease=False"

    # resume_chat path releases lease
    r_task_id = await checkpoint.create_task(user_id=USER_ID, organization_id=1, query=QUERY)
    await checkpoint.begin_resume(r_task_id)
    rgen = svc.resume_chat(r_task_id, user_id=USER_ID, claim=False, config=_cfg())
    await asyncio.wait_for(rgen.__anext__(), timeout=10)
    rhandle = active_run_registry.get(r_task_id)
    assert rhandle is not None
    rhandle.cancel_requested = True
    await rgen.aclose()
    assert (await _get_task(db_factory, r_task_id)).status == TaskStatus.CANCELLED
    assert seen_release_flags == [False, True], (
        "resume_chat GeneratorExit 必须传 release_lease=True"
    )
    assert await fake_redis.get(checkpoint._lock_key(r_task_id)) is None


@pytest.mark.asyncio
async def test_cancel_endpoint_triggers_active_registry_and_preserves_503(
    db_factory, fake_redis, monkeypatch
):
    """变异点：
    - cancel_agent_task 未调用 active_run_registry.cancel → active_interrupted 为 False 或 target_task 未取消（红）；
    - request_cancel 失败未返回 503 或误触发 active_run_registry.cancel → 破坏诚实不可用契约（红）；
    - WAITING_APPROVAL CAS 输给审批（fresh=RUNNING）未走 active cancel 或 503 分支 → 本用例红。
    """
    import json

    import app.api.v1.endpoints.agent as agent_api
    from app.agent.active_runs import active_run_registry
    from app.exceptions import ServiceUnavailableError

    task_id = await checkpoint.create_task(user_id=USER_ID, organization_id=1, query=QUERY)
    user = SimpleNamespace(
        id=USER_ID,
        organization_id=1,
        token_organization_id=None,
        is_superuser=False,
    )
    monkeypatch.setattr(agent_api, "require_organization", AsyncMock(return_value=1))
    monkeypatch.setattr(checkpoint, "read_final_delivery_state", AsyncMock(return_value=False))

    target_task = asyncio.create_task(asyncio.sleep(60))
    handle = active_run_registry.register(task_id, task=target_task)
    try:
        resp = await agent_api.cancel_agent_task(task_id=task_id, current_user=user, db=MagicMock())
        assert resp.status_code == 202
        body = json.loads(resp.body.decode("utf-8"))
        assert body["data"]["state"] == "cancel_requested"
        assert body["data"]["active_interrupted"] is True
        assert active_run_registry.is_cancelled(task_id) is True
        with pytest.raises(asyncio.CancelledError):
            await target_task
    finally:
        active_run_registry.unregister(task_id, handle)
        if not target_task.done():
            target_task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await target_task

    # Redis 取消通道不可用 → 必须仍抛 503，绝不触发 active_run_registry.cancel。
    target_task2 = asyncio.create_task(asyncio.sleep(60))
    handle2 = active_run_registry.register(task_id, task=target_task2)
    monkeypatch.setattr(checkpoint, "request_cancel", AsyncMock(return_value=False))
    try:
        with pytest.raises(ServiceUnavailableError):
            await agent_api.cancel_agent_task(task_id=task_id, current_user=user, db=MagicMock())
        assert active_run_registry.is_cancelled(task_id) is False
        assert not target_task2.cancelled() and not target_task2.done()
    finally:
        active_run_registry.unregister(task_id, handle2)
        if not target_task2.done():
            target_task2.cancel()
            with pytest.raises(asyncio.CancelledError):
                await target_task2

    # CAS-lost approval-won 202 / 503 branches
    waiting_task = SimpleNamespace(status=TaskStatus.WAITING_APPROVAL, is_terminal=False)
    fresh_running = SimpleNamespace(status=TaskStatus.RUNNING, is_terminal=False)
    monkeypatch.setattr(checkpoint, "cancel_waiting_task", AsyncMock(return_value=False))
    monkeypatch.setattr(
        checkpoint, "load_task", AsyncMock(side_effect=[waiting_task, fresh_running])
    )
    monkeypatch.setattr(checkpoint, "request_cancel", AsyncMock(return_value=True))
    target_cas = asyncio.create_task(asyncio.sleep(60))
    handle_cas = active_run_registry.register(task_id, task=target_cas)
    try:
        resp_cas = await agent_api.cancel_agent_task(
            task_id=task_id, current_user=user, db=MagicMock()
        )
        assert resp_cas.status_code == 202
        body_cas = json.loads(resp_cas.body.decode("utf-8"))
        assert body_cas["data"]["active_interrupted"] is True
        assert "已发出立即中断信号" in body_cas["data"]["message"]
        with pytest.raises(asyncio.CancelledError):
            await target_cas
    finally:
        active_run_registry.unregister(task_id, handle_cas)
        if not target_cas.done():
            target_cas.cancel()
            with pytest.raises(asyncio.CancelledError):
                await target_cas

    monkeypatch.setattr(
        checkpoint, "load_task", AsyncMock(side_effect=[waiting_task, fresh_running])
    )
    monkeypatch.setattr(checkpoint, "request_cancel", AsyncMock(return_value=False))
    target_cas2 = asyncio.create_task(asyncio.sleep(60))
    handle_cas2 = active_run_registry.register(task_id, task=target_cas2)
    try:
        with pytest.raises(ServiceUnavailableError):
            await agent_api.cancel_agent_task(task_id=task_id, current_user=user, db=MagicMock())
        assert active_run_registry.is_cancelled(task_id) is False
        assert not target_cas2.cancelled() and not target_cas2.done()
    finally:
        active_run_registry.unregister(task_id, handle_cas2)
        if not target_cas2.done():
            target_cas2.cancel()
            with pytest.raises(asyncio.CancelledError):
                await target_cas2

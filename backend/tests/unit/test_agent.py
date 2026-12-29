"""Agent 模块测试 —— Tool Registry / Config / Planner / Executor / Reflector / MemoryBridge."""

from unittest.mock import AsyncMock, MagicMock

import pytest

# ── Event wire contract ────────────────────────────────────────────────────


def test_agent_event_code_survives_public_serialization():
    """error 事件的机器码必须到达客户端（前端据此四语化）。"""
    from app.agent.events import AgentEvent
    from app.core.error_mapping import public_agent_event_data
    from app.core.llm_failures import USER_LLM_REQUEST_FAILED_MESSAGE

    event = AgentEvent(
        type="error",
        content=USER_LLM_REQUEST_FAILED_MESSAGE,
        code="USER_LLM_REQUEST_FAILED",
    )
    data = public_agent_event_data(event)
    assert data["code"] == "USER_LLM_REQUEST_FAILED"
    assert data["content"] == USER_LLM_REQUEST_FAILED_MESSAGE, "白名单文案不得被清洗"


# ── Tool Registry ──────────────────────────────────────────────────────────


class TestToolRegistry:
    """ToolRegistry: 注册、查询、导出、执行."""

    def test_register_and_get(self):
        from app.agent.registry import ToolRegistry

        registry = ToolRegistry()

        async def dummy_handler(query: str, **ctx) -> str:
            return f"result: {query}"

        registry.register(
            name="test_tool",
            description="A test tool",
            parameters={"type": "object", "properties": {"query": {"type": "string"}}},
            handler=dummy_handler,
            tags=["test"],
        )
        entry = registry.get("test_tool")
        assert entry is not None
        assert entry.name == "test_tool"
        assert "test" in entry.tags

    def test_get_unknown_tool_returns_none(self):
        from app.agent.registry import ToolRegistry

        registry = ToolRegistry()
        assert registry.get("nonexistent") is None

    def test_list_tools_with_tags(self):
        from app.agent.registry import ToolRegistry

        registry = ToolRegistry()

        async def h1(**ctx):
            return "a"

        async def h2(**ctx):
            return "b"

        registry.register(
            "tool_a", "desc", {"type": "object", "properties": {}}, h1, tags=["search"]
        )
        registry.register(
            "tool_b", "desc", {"type": "object", "properties": {}}, h2, tags=["analysis"]
        )

        all_tools = registry.list_tools()
        assert len(all_tools) == 2

        search_tools = registry.list_tools(tags=["search"])
        assert len(search_tools) == 1
        assert search_tools[0].name == "tool_a"

    def test_to_openai_tools_format(self):
        from app.agent.registry import ToolRegistry

        registry = ToolRegistry()

        async def h(**ctx):
            return "ok"

        registry.register(
            "my_tool",
            "My tool description",
            {"type": "object", "properties": {"x": {"type": "string"}}},
            h,
        )

        tools = registry.to_openai_tools()
        assert len(tools) == 1
        assert tools[0]["type"] == "function"
        assert tools[0]["function"]["name"] == "my_tool"
        assert tools[0]["function"]["description"] == "My tool description | (超时30s)"
        assert "parameters" in tools[0]["function"]

    @pytest.mark.asyncio
    async def test_execute_success(self):
        from app.agent.registry import ToolRegistry

        registry = ToolRegistry()

        async def greet(name: str, **ctx) -> str:
            return f"Hello, {name}!"

        registry.register(
            "greet",
            "Greet someone",
            {"type": "object", "properties": {"name": {"type": "string"}}, "required": ["name"]},
            greet,
        )

        result = await registry.execute("greet", {"name": "World"})
        assert result == "Hello, World!"

    @pytest.mark.asyncio
    async def test_execute_unknown_tool_returns_error(self):
        from app.agent.registry import ToolRegistry

        registry = ToolRegistry()
        result = await registry.execute("nope", {})
        assert result.startswith("Error:")

    @pytest.mark.asyncio
    async def test_execute_handler_exception_returns_error(self):
        from app.agent.registry import ToolRegistry

        registry = ToolRegistry()

        async def broken(**ctx) -> str:
            raise ValueError("something broke")

        registry.register("broken", "Broken tool", {"type": "object", "properties": {}}, broken)
        result = await registry.execute("broken", {})
        assert "Error" in result
        assert "ValueError" in result

    def test_register_twice_overwrites(self):
        from app.agent.registry import ToolRegistry

        registry = ToolRegistry()

        async def h1(**ctx):
            return "v1"

        async def h2(**ctx):
            return "v2"

        registry.register("dup", "v1", {"type": "object", "properties": {}}, h1)
        registry.register("dup", "v2", {"type": "object", "properties": {}}, h2)
        assert registry.get("dup").description == "v2"


# ── AgentConfig ────────────────────────────────────────────────────────────


class TestAgentConfig:
    """AgentConfig: 序列化、反序列化、Redis 持久化."""

    def test_default_config(self):
        from app.agent.config import AgentConfig

        cfg = AgentConfig()
        assert cfg.model == "deepseek-v4-flash"
        assert cfg.temperature == 0.1
        assert cfg.enable_planning is True
        assert cfg.enable_reflection is True
        assert cfg.enable_tools is True
        assert cfg.max_plan_steps == 10
        assert cfg.max_retries_per_step == 3

    def test_to_dict_and_from_dict(self):
        from app.agent.config import AgentConfig

        cfg = AgentConfig(model="gpt-4", temperature=0.5, enable_reflection=False)
        data = cfg.to_dict()
        assert data["model"] == "gpt-4"
        assert data["temperature"] == 0.5
        assert data["enable_reflection"] is False

        restored = AgentConfig.from_dict(data)
        assert restored.model == "gpt-4"
        assert restored.temperature == 0.5
        assert restored.enable_reflection is False

    def test_from_dict_ignores_unknown_fields(self):
        from app.agent.config import AgentConfig

        data = {
            "model": "deepseek-v4-flash",
            "enable_planning": True,
            "unknown_field": "should_ignore",
        }
        cfg = AgentConfig.from_dict(data)
        assert cfg.model == "deepseek-v4-flash"
        assert not hasattr(cfg, "unknown_field")

    @pytest.mark.asyncio
    async def test_save_and_load_from_redis(self):
        """Test Redis persistence with real Redis (running in Docker)."""
        from app.agent.config import AgentConfig
        from app.core.redis import redis_client

        if not redis_client:
            pytest.skip("Redis not available")

        cfg = AgentConfig(model="deepseek-v4-flash", temperature=0.5)
        await cfg.save_to_redis("test-session-123", ttl=60)

        loaded = await AgentConfig.load_from_redis("test-session-123")
        assert loaded is not None
        assert loaded.model == "deepseek-v4-flash"
        assert loaded.temperature == 0.5

        # Cleanup
        await redis_client.delete("agent:config:test-session-123")

    @pytest.mark.asyncio
    async def test_load_from_redis_nonexistent(self):
        from app.agent.config import AgentConfig

        cfg = await AgentConfig.load_from_redis("no-such-session-test")
        assert cfg is None


# ── Agent Events ───────────────────────────────────────────────────────────


class TestAgentEvents:
    """AgentEvent 创建与类型."""

    def test_thinking_event(self):
        from app.agent.events import AgentEvent

        event = AgentEvent(type="thinking", content="处理中...")
        assert event.type == "thinking"
        assert event.content == "处理中..."

    def test_tool_call_event(self):
        from app.agent.events import AgentEvent

        event = AgentEvent(
            type="tool_call",
            tool_name="search_knowledge_base",
            tool_args={"query": "test"},
            tool_call_id="call_123",
        )
        assert event.type == "tool_call"
        assert event.tool_name == "search_knowledge_base"
        assert event.tool_args["query"] == "test"

    def test_tool_result_event(self):
        from app.agent.events import AgentEvent

        event = AgentEvent(
            type="tool_result",
            tool_name="search_knowledge_base",
            content="result data",
            tool_duration_ms=150.0,
        )
        assert event.type == "tool_result"
        assert event.tool_duration_ms == 150.0

    def test_tool_error_event(self):
        from app.agent.events import AgentEvent

        event = AgentEvent(type="tool_error", content="Connection timeout")
        assert event.type == "tool_error"
        assert "timeout" in event.content

    def test_plan_events(self):
        from app.agent.events import AgentEvent

        start = AgentEvent(type="plan_start", plan_id="p1", content="planning...")
        step = AgentEvent(
            type="plan_step",
            plan_id="p1",
            plan_step_id="s1",
            content="Step 1",
            dependencies=[],
            tool_hint="search",
        )
        complete = AgentEvent(type="plan_complete", plan_id="p1", content="done")

        assert start.type == "plan_start"
        assert step.plan_step_id == "s1"
        assert step.dependencies == []
        assert complete.type == "plan_complete"

    def test_reflection_event(self):
        from app.agent.events import AgentEvent

        event = AgentEvent(type="reflection", reflection_result="pass", content="All good")
        assert event.type == "reflection"
        assert event.reflection_result == "pass"

    def test_done_event(self):
        from app.agent.events import AgentEvent

        event = AgentEvent(type="done", plan_progress=1.0)
        assert event.type == "done"
        assert event.plan_progress == 1.0

    def test_error_event(self):
        from app.agent.events import AgentEvent

        event = AgentEvent(type="error", content="LLM API error")
        assert event.type == "error"


# ── Planner ────────────────────────────────────────────────────────────────


class TestPlanner:
    """Planner: JSON 提取、DAG 校验、Plan 结构."""

    def test_extract_json_from_code_fence(self):
        from app.agent.config import AgentConfig
        from app.agent.planner import Planner

        planner = Planner(None, AgentConfig())

        text = """一些推理过程
```json
{"goal": "test", "reasoning": "simple", "steps": [{"id": "s1", "description": "do something", "dependencies": []}]}
```"""
        result = planner._extract_json(text)
        assert result["goal"] == "test"
        assert len(result["steps"]) == 1

    def test_extract_json_raw(self):
        planner = self._make_planner()
        text = '{"goal": "raw", "steps": [{"id": "s1", "description": "x", "dependencies": []}]}'
        result = planner._extract_json(text)
        assert result["goal"] == "raw"

    def test_extract_json_braces(self):
        planner = self._make_planner()
        text = 'some text\n{"goal": "braces", "steps": [{"id": "s1", "description": "x", "dependencies": []}]}\nmore text'
        result = planner._extract_json(text)
        assert result["goal"] == "braces"

    def test_extract_json_invalid_returns_empty(self):
        planner = self._make_planner()
        result = planner._extract_json("not json at all")
        assert result == {}

    def _make_planner(self):
        from app.agent.config import AgentConfig
        from app.agent.planner import Planner

        return Planner(None, AgentConfig())

    def test_parse_plan_valid(self):
        from app.agent.config import AgentConfig
        from app.agent.planner import Planner

        planner = Planner(None, AgentConfig())

        data = {
            "goal": "对比两份合同",
            "reasoning": "需要先搜索再对比",
            "steps": [
                {"id": "s1", "description": "搜索合同A", "dependencies": []},
                {"id": "s2", "description": "搜索合同B", "dependencies": []},
                {"id": "s3", "description": "对比差异", "dependencies": ["s1", "s2"]},
            ],
        }
        plan = planner._parse_plan("p123", data)
        assert plan is not None
        assert plan.goal == "对比两份合同"
        assert len(plan.steps) == 3
        assert plan.steps[2].dependencies == ["s1", "s2"]

    def test_parse_plan_empty_steps_returns_none(self):
        planner = self._make_planner()
        assert planner._parse_plan("p1", {"goal": "x", "steps": []}) is None

    @pytest.mark.asyncio
    async def test_plan_user_client_failure_raises_instead_of_single_step_fallback(self):
        """个人模型端点失败不得降级成单步计划继续跑（后续调用只会同样失败）。"""
        from app.agent.config import AgentConfig
        from app.agent.planner import Planner
        from app.core.llm_failures import UserLLMRequestError, mark_user_llm_client

        client = MagicMock()
        client.chat.completions.create = AsyncMock(side_effect=TimeoutError("down"))
        mark_user_llm_client(client)
        planner = Planner(client, AgentConfig())

        with pytest.raises(UserLLMRequestError):
            # replan_feedback 强制走 LLM 规划路径（跳过规则模板）
            async for _ in planner.plan("hello", replan_feedback="缺少证据"):
                pass

    @pytest.mark.asyncio
    async def test_plan_server_client_failure_keeps_single_step_fallback(self):
        """服务端默认模型失败保持既有降级：单步计划继续（行为不变锚点）。"""
        from app.agent.config import AgentConfig
        from app.agent.planner import Planner

        client = MagicMock()
        client.chat.completions.create = AsyncMock(side_effect=TimeoutError("down"))
        planner = Planner(client, AgentConfig())

        events = [event async for event in planner.plan("hello", replan_feedback="缺少证据")]
        assert any(
            event.type == "plan_complete" and "使用默认计划" in event.content for event in events
        )

    def test_validate_dag_no_cycles(self):
        from app.agent.config import AgentConfig
        from app.agent.planner import Plan, Planner, PlanStep

        planner = Planner(None, AgentConfig())

        plan = Plan(
            id="p1",
            goal="test",
            steps=[
                PlanStep(id="s1", description="step 1", dependencies=[]),
                PlanStep(id="s2", description="step 2", dependencies=["s1"]),
                PlanStep(id="s3", description="step 3", dependencies=["s2"]),
            ],
        )
        # Should not raise
        planner._validate_dag(plan)
        assert plan.steps[0].dependencies == []

    def test_validate_dag_with_cycle_removes_deps(self):
        from app.agent.config import AgentConfig
        from app.agent.planner import Plan, Planner, PlanStep

        planner = Planner(None, AgentConfig())

        plan = Plan(
            id="p1",
            goal="cyclic",
            steps=[
                PlanStep(id="s1", description="step 1", dependencies=["s3"]),
                PlanStep(id="s2", description="step 2", dependencies=["s1"]),
                PlanStep(id="s3", description="step 3", dependencies=["s2"]),
            ],
        )
        planner._validate_dag(plan)
        # Cycle detected — all deps should be cleared
        assert all(s.dependencies == [] for s in plan.steps)

    def test_validate_dag_removes_invalid_refs(self):
        from app.agent.config import AgentConfig
        from app.agent.planner import Plan, Planner, PlanStep

        planner = Planner(None, AgentConfig())

        plan = Plan(
            id="p1",
            goal="invalid refs",
            steps=[
                PlanStep(id="s1", description="step 1", dependencies=["nonexistent"]),
                PlanStep(id="s2", description="step 2", dependencies=[]),
            ],
        )
        planner._validate_dag(plan)
        assert plan.steps[0].dependencies == []

    def test_plan_get_ready_steps(self):
        from app.agent.planner import Plan, PlanStep

        plan = Plan(
            id="p1",
            goal="test",
            steps=[
                PlanStep(id="s1", description="step 1", dependencies=[]),
                PlanStep(id="s2", description="step 2", dependencies=["s1"]),
                PlanStep(id="s3", description="step 3", dependencies=["s1"]),
                PlanStep(id="s4", description="step 4", dependencies=["s2", "s3"]),
            ],
        )
        ready = plan.get_ready_steps()
        assert len(ready) == 1
        assert ready[0].id == "s1"

    def test_plan_progress(self):
        from app.agent.planner import Plan, PlanStep

        plan = Plan(
            id="p1",
            goal="test",
            completed_steps=1,
            steps=[
                PlanStep(id="s1", description="s1", status="completed"),
                PlanStep(id="s2", description="s2", status="pending"),
            ],
        )
        assert plan.progress == 0.5
        assert not plan.is_complete

    def test_plan_is_complete(self):
        from app.agent.planner import Plan, PlanStep

        plan = Plan(
            id="p1",
            goal="test",
            completed_steps=2,
            steps=[
                PlanStep(id="s1", description="s1", status="completed"),
                PlanStep(id="s2", description="s2", status="skipped"),
            ],
        )
        assert plan.is_complete
        assert plan.progress == 1.0


# ── Executor ───────────────────────────────────────────────────────────────


class TestExecutor:
    """Executor: 步骤执行、重试."""

    @pytest.mark.asyncio
    async def test_execute_step_once_llm_error_returns_tool_error(self):
        """LLM 调用失败时返回 tool_error."""
        from app.agent.config import AgentConfig
        from app.agent.executor import Executor
        from app.agent.memory_bridge import AgentMemoryBridge
        from app.agent.planner import Plan, PlanStep

        mock_client = MagicMock()
        mock_client.chat.completions.create = AsyncMock(side_effect=Exception("API timeout"))

        memory = AgentMemoryBridge(agent_id="test", organization_id=1, user_id=0)
        executor = Executor(mock_client, AgentConfig(), memory)

        step = PlanStep(id="s1", description="test step")
        plan = Plan(id="p1", goal="test", steps=[step])

        events = []
        async for event in executor._execute_step_once(
            step=step,
            plan=plan,
            history=None,
            organization_id=1,
            user_id=0,
            enable_thinking=True,
        ):
            events.append(event)

        assert any(e.type == "tool_error" for e in events)

    @pytest.mark.asyncio
    async def test_execute_step_once_user_client_failure_raises_actionable_error(self):
        """个人模型端点失败：上抛 UserLLMRequestError，而不是 tool_error 降级。"""
        from app.agent.config import AgentConfig
        from app.agent.executor import Executor
        from app.agent.memory_bridge import AgentMemoryBridge
        from app.agent.planner import Plan, PlanStep
        from app.core.llm_failures import (
            USER_LLM_REQUEST_FAILED_MESSAGE,
            UserLLMRequestError,
            mark_user_llm_client,
        )

        mock_client = MagicMock()
        mock_client.chat.completions.create = AsyncMock(side_effect=TimeoutError("down"))
        mark_user_llm_client(mock_client)

        memory = AgentMemoryBridge(agent_id="test", organization_id=1, user_id=0)
        executor = Executor(mock_client, AgentConfig(), memory)
        from app.core.llm_failures import is_user_llm_client as _is_user

        assert _is_user(executor.client), "标记必须随客户端进入 Executor"
        step = PlanStep(id="s1", description="test step")
        plan = Plan(id="p1", goal="test", steps=[step])

        with pytest.raises(UserLLMRequestError) as exc_info:
            async for _ in executor._execute_step_once(
                step=step,
                plan=plan,
                history=None,
                organization_id=1,
                user_id=0,
                enable_thinking=True,
            ):
                pass
        assert str(exc_info.value) == USER_LLM_REQUEST_FAILED_MESSAGE

    @pytest.mark.asyncio
    async def test_synthesize_tool_results_user_client_failure_raises(self):
        """工具结果合成阶段个人模型失败：不得返回「找到以下信息」伪造成完成答案。"""
        from app.agent.config import AgentConfig
        from app.agent.executor import Executor
        from app.agent.memory_bridge import AgentMemoryBridge
        from app.core.llm_failures import UserLLMRequestError, mark_user_llm_client

        client = MagicMock()
        client.chat.completions.create = AsyncMock(side_effect=TimeoutError("down"))
        mark_user_llm_client(client)
        executor = Executor(
            client, AgentConfig(), AgentMemoryBridge(agent_id="t", organization_id=1, user_id=0)
        )

        with pytest.raises(UserLLMRequestError):
            await executor._synthesize_tool_results(
                step_description="查合同",
                tool_results=[{"tool": "search", "result": "命中内容"}],
                original_instruction="q",
                ctx=None,
            )

    @pytest.mark.asyncio
    async def test_synthesize_tool_results_server_client_failure_keeps_fallback(self):
        """服务端默认模型失败保持既有降级（返回首条工具结果摘要）。"""
        from app.agent.config import AgentConfig
        from app.agent.executor import Executor
        from app.agent.memory_bridge import AgentMemoryBridge

        client = MagicMock()
        client.chat.completions.create = AsyncMock(side_effect=TimeoutError("down"))
        executor = Executor(
            client, AgentConfig(), AgentMemoryBridge(agent_id="t", organization_id=1, user_id=0)
        )

        result = await executor._synthesize_tool_results(
            step_description="查合同",
            tool_results=[{"tool": "search", "result": "命中内容"}],
            original_instruction="q",
            ctx=None,
        )
        assert result.startswith("找到以下信息")

    def test_get_previous_results_empty(self):
        from app.agent.config import AgentConfig
        from app.agent.executor import Executor
        from app.agent.memory_bridge import AgentMemoryBridge

        mock_client = MagicMock()
        memory = AgentMemoryBridge(agent_id="test", organization_id=1, user_id=0)
        executor = Executor(mock_client, AgentConfig(), memory)
        assert executor._get_previous_results([]) == ""

    def test_get_step_tools_filters_disabled(self):
        from app.agent.config import AgentConfig
        from app.agent.executor import Executor
        from app.agent.memory_bridge import AgentMemoryBridge
        from app.agent.planner import PlanStep

        mock_client = MagicMock()
        memory = AgentMemoryBridge(agent_id="test", organization_id=1, user_id=0)
        cfg = AgentConfig(disabled_tools=["execute_python", "execute_sql"])
        executor = Executor(mock_client, cfg, memory)
        step = PlanStep(id="s1", description="test")
        tools = executor._get_step_tools(step)
        if tools:
            names = [t.get("function", {}).get("name") for t in tools]
            assert "execute_python" not in names
            assert "execute_sql" not in names

    def test_get_step_tools_keeps_canonical_prefix_order(self):
        """ADR-009 D4 变异点：恢复 tools.insert(0, tools.pop(i)) 按 hint 重排工具 → 本用例红。"""
        import app.agent.service  # noqa: F401 — ensure builtin tools are registered
        from app.agent.config import AgentConfig
        from app.agent.executor import Executor
        from app.agent.memory_bridge import AgentMemoryBridge
        from app.agent.planner import PlanStep

        mock_client = MagicMock()
        memory = AgentMemoryBridge(agent_id="test", organization_id=1, user_id=0)
        executor = Executor(mock_client, AgentConfig(), memory)
        tools_a = executor._get_step_tools(
            PlanStep(id="s1", description="test", tool_hint="search_knowledge_base")
        )
        tools_b = executor._get_step_tools(
            PlanStep(id="s2", description="test", tool_hint="list_documents")
        )
        names_a = [t.get("function", {}).get("name") for t in (tools_a or [])]
        names_b = [t.get("function", {}).get("name") for t in (tools_b or [])]
        assert len(names_a) > 1
        assert "search_knowledge_base" in names_a and "list_documents" in names_a
        assert names_a == sorted(names_a), "工具 schema 必须按规范名字典序固定（KV Cache 前缀稳定）"
        assert names_a == names_b, "不同 tool_hint 的步骤必须产生字节一致的工具顺序"


# ── Reflector ──────────────────────────────────────────────────────────────


class TestReflector:
    """Reflector: 快速通过检查、评估."""

    def test_quick_pass_all_completed(self):
        from app.agent.config import AgentConfig
        from app.agent.planner import Plan, PlanStep
        from app.agent.reflector import Reflector

        mock_client = MagicMock()
        reflector = Reflector(mock_client, AgentConfig())

        plan = Plan(
            id="p1",
            goal="simple",
            steps=[
                PlanStep(id="s1", description="s1", status="completed"),
            ],
        )
        results = {"s1": {"result": "done"}}
        assert reflector._quick_pass_check(plan, results) is True

    def test_quick_pass_with_failure(self):
        from app.agent.config import AgentConfig
        from app.agent.planner import Plan, PlanStep
        from app.agent.reflector import Reflector

        reflector = Reflector(MagicMock(), AgentConfig())

        plan = Plan(
            id="p1",
            goal="failing",
            steps=[
                PlanStep(id="s1", description="s1", status="failed"),
            ],
        )
        results = {}
        assert reflector._quick_pass_check(plan, results) is False

    def test_quick_pass_too_many_steps(self):
        from app.agent.config import AgentConfig
        from app.agent.planner import Plan, PlanStep
        from app.agent.reflector import Reflector

        reflector = Reflector(MagicMock(), AgentConfig())

        plan = Plan(
            id="p1",
            goal="many",
            steps=[PlanStep(id=f"s{i}", description=f"s{i}", status="completed") for i in range(5)],
        )
        results = {f"s{i}": {"result": "ok"} for i in range(5)}
        assert reflector._quick_pass_check(plan, results) is False

    def test_build_plan_summary(self):
        from app.agent.config import AgentConfig
        from app.agent.planner import Plan, PlanStep
        from app.agent.reflector import Reflector

        reflector = Reflector(MagicMock(), AgentConfig())

        plan = Plan(
            id="p1",
            goal="test",
            steps=[
                PlanStep(id="s1", description="step one", status="completed"),
                PlanStep(id="s2", description="step two", status="failed"),
            ],
        )
        summary = reflector._build_plan_summary(plan)
        assert "s1" in summary
        assert "s2" in summary
        assert "step one" in summary

    def test_extract_json_from_code_fence(self):
        from app.agent.config import AgentConfig
        from app.agent.reflector import Reflector

        reflector = Reflector(MagicMock(), AgentConfig())

        text = '```json\n{"decision": "pass", "achievement": 90}\n```'
        result = reflector._extract_json(text)
        assert result["decision"] == "pass"
        assert result["achievement"] == 90


# ── Memory Bridge ──────────────────────────────────────────────────────────


class TestMemoryBridge:
    """AgentMemoryBridge: 步骤结果存储、查询."""

    def bridge(self):
        """Helper: create a bridge with a unique namespace to avoid test pollution."""
        import uuid

        from app.agent.memory_bridge import AgentMemoryBridge

        return AgentMemoryBridge(
            agent_id=f"test-{uuid.uuid4().hex[:8]}", organization_id=1, user_id=0
        )

    def test_store_and_get_step_result(self):
        bridge = self.bridge()
        bridge.store_step_result(
            "s1", {"description": "search", "status": "completed", "result": "found"}
        )
        result = bridge.get_step_result("s1")
        assert result is not None
        assert result["description"] == "search"
        assert result["result"] == "found"

    def test_get_nonexistent_step_result(self):
        bridge = self.bridge()
        assert bridge.get_step_result("no_such_step") is None

    def test_get_all_results_empty(self):
        bridge = self.bridge()
        assert bridge.get_all_results() == {}

    def test_get_all_results_after_storing(self):
        bridge = self.bridge()
        bridge.store_step_result("s1", {"result": "data1"})
        bridge.store_step_result("s2", {"result": "data2"})
        results = bridge.get_all_results()
        assert len(results) == 2
        assert results["s1"]["result"] == "data1"

    def test_push_and_pop_task(self):
        bridge = self.bridge()
        bridge.push_task("s1", "do something")
        bridge.push_task("s2", "do another")
        task_wrapper = bridge.pop_task()
        assert task_wrapper is not None
        assert task_wrapper["task"]["step_id"] == "s2"
        assert bridge.pop_task()["task"]["step_id"] == "s1"
        assert bridge.pop_task() is None

    def test_reset_working_memory(self):
        from app.agent.memory_bridge import AgentMemoryBridge

        bridge = AgentMemoryBridge(agent_id="test", organization_id=1, user_id=0)
        bridge.store_step_result("s1", {"result": "data"})
        bridge.reset_working()
        assert bridge.get_all_results() == {}


# ── Phase 2C: Prefix-Stable Kernel & <10ms Intent Router ────────────────────


class TestPhase2CPrefixStabilityAndIntentRouter:
    """ADR-009 D4 变异点覆盖：工具排序、静态前缀锁定、<10ms 意图路由与快跳过门控。"""

    def test_registry_sorts_tools_canonically(self):
        """变异点：移除 list_tools / list_active_tools 的按名排序 → 返回插入顺序（红）。"""
        from app.agent.config import AgentConfig
        from app.agent.registry import ToolRegistry, ToolResult

        reg = ToolRegistry()

        async def _noop():
            return ToolResult.ok(data="ok")

        for name in ("z_tool", "a_tool", "m_tool"):
            reg.register(
                name=name,
                description=f"{name} desc",
                parameters={"type": "object", "properties": {}},
                handler=_noop,
            )

        assert [t.name for t in reg.list_tools()] == ["a_tool", "m_tool", "z_tool"]
        assert [t.name for t in reg.list_active_tools(AgentConfig())] == [
            "a_tool",
            "m_tool",
            "z_tool",
        ]
        assert [s["function"]["name"] for s in reg.build_tool_schemas(AgentConfig())] == [
            "a_tool",
            "m_tool",
            "z_tool",
        ]

    @pytest.mark.asyncio
    async def test_executor_static_prefix_identical_across_steps(self):
        """变异点：把 step_description/tool_hint/memory_context 插回静态前缀之前 → 前缀分叉（红）。"""
        from types import SimpleNamespace

        from app.agent.config import AgentConfig
        from app.agent.executor import EXECUTION_SYSTEM_PREFIX, Executor
        from app.agent.memory_bridge import AgentMemoryBridge
        from app.agent.planner import Plan, PlanStep

        captured: list[list[dict]] = []

        async def _create(*, messages, tools=None, **kwargs):
            captured.append(messages)
            msg = SimpleNamespace(content="done", tool_calls=None, role="assistant")
            return SimpleNamespace(
                choices=[SimpleNamespace(message=msg, finish_reason="stop")],
                usage=SimpleNamespace(prompt_tokens=1, completion_tokens=1),
            )

        client = MagicMock()
        client.chat.completions.create = _create
        cfg = AgentConfig(enable_planning=False, enable_reflection=False, enable_skills=False)
        mem = AgentMemoryBridge(agent_id="pfx", organization_id=1, user_id=0)
        ex = Executor(client, cfg, mem)

        s1 = PlanStep(
            id="s1", description="第一步：搜索财务数据", tool_hint="search_knowledge_base"
        )
        s2 = PlanStep(id="s2", description="第二步：列出合同清单", tool_hint="list_documents")
        plan = Plan(id="p-pfx", goal="g", steps=[s1, s2])

        ex.human_guidance = ""
        ex.document_context = ""
        async for _ in ex._execute_step_once(
            step=s1,
            plan=plan,
            history=None,
            organization_id=1,
            user_id=0,
            enable_thinking=False,
            error_context="",
        ):
            pass

        mem.store_step_result("s1", {"result": "前置结果 Alpha"})
        ex.human_guidance = "人工指导 Beta"
        ex.document_context = "引用文档 Gamma"
        async for _ in ex._execute_step_once(
            step=PlanStep(
                id="s2",
                description="第二步：列出合同清单",
                tool_hint="list_documents",
                dependencies=["s1"],
            ),
            plan=plan,
            history=None,
            organization_id=1,
            user_id=0,
            enable_thinking=False,
            error_context="上次错误 Delta",
        ):
            pass

        sys1 = captured[0][0]["content"]
        sys2 = captured[1][0]["content"]
        assert sys1.startswith(EXECUTION_SYSTEM_PREFIX)
        assert sys2.startswith(EXECUTION_SYSTEM_PREFIX)
        prefix_len = len(EXECUTION_SYSTEM_PREFIX)
        assert sys1[:prefix_len] == sys2[:prefix_len]
        tail2 = sys2[prefix_len:]
        assert "第二步：列出合同清单" in tail2
        assert "list_documents" in tail2
        assert "前置结果 Alpha" in tail2
        assert "人工指导 Beta" in tail2
        assert "引用文档 Gamma" in tail2
        assert "上次错误 Delta" in tail2

    def test_loop_build_messages_locks_static_prefix_before_dynamic_context(self):
        """变异点：memory_context/context_docs 排在 personality/skills_index 之前 → 前缀不一致（红）。"""
        from app.agent.config import AgentConfig
        from app.agent.loop import DEFAULT_SYSTEM_PROMPT, PERAgentLoop

        cfg = AgentConfig(enable_tools=False, enable_skills=False, personality="precise")
        loop = PERAgentLoop(openai_client=MagicMock(), config=cfg, organization_id=1, user_id=7)
        m1 = loop._build_messages(
            "问题一",
            history=None,
            context_docs=[{"id": "d1", "filename": "a.pdf", "content": "甲内容"}],
            memory_context="记忆一",
        )
        m2 = loop._build_messages(
            "问题二",
            history=None,
            context_docs=[{"id": "d2", "filename": "b.pdf", "content": "乙内容"}],
            memory_context="记忆二",
        )
        s1, s2 = m1[0]["content"], m2[0]["content"]
        assert s1.startswith(DEFAULT_SYSTEM_PROMPT)
        assert s2.startswith(DEFAULT_SYSTEM_PROMPT)
        dyn1 = min(s1.index("记忆一"), s1.index("a.pdf"))
        dyn2 = min(s2.index("记忆二"), s2.index("b.pdf"))
        assert dyn1 == dyn2
        assert s1[:dyn1] == s2[:dyn2]
        assert "请给出准确、简洁、直接的回答" in s1[:dyn1]

    @pytest.mark.asyncio
    async def test_synthesis_places_static_persona_and_policy_before_step_description(self):
        """变异点：把 step_description 放回 CANONICAL_POLICY_BLOCK 之前 → 静态前缀被打断（红）。"""
        from types import SimpleNamespace

        from app.agent import untrusted_content as untrusted
        from app.agent.config import AgentConfig
        from app.agent.executor import Executor
        from app.agent.memory_bridge import AgentMemoryBridge

        captured: list[list[dict]] = []

        async def _create(*, messages, **kwargs):
            captured.append(messages)
            msg = SimpleNamespace(content="合成完成", tool_calls=None, role="assistant")
            return SimpleNamespace(
                choices=[SimpleNamespace(message=msg, finish_reason="stop")],
                usage=SimpleNamespace(prompt_tokens=1, completion_tokens=1),
            )

        client = MagicMock()
        client.chat.completions.create = _create
        ex = Executor(
            client, AgentConfig(), AgentMemoryBridge(agent_id="s", organization_id=1, user_id=0)
        )
        await ex._synthesize_tool_results(
            step_description="独特步骤描述XYZ",
            tool_results=[{"tool": "search_knowledge_base", "result": "检索内容"}],
            original_instruction="q",
        )
        sys_content = captured[0][0]["content"]
        assert sys_content.index(untrusted.CANONICAL_POLICY_BLOCK) < sys_content.index(
            "独特步骤描述XYZ"
        )

    def test_planner_prompt_locks_static_rules_before_dynamic_tools_and_budget(self):
        """变异点：把 {tools_description} 或 {max_steps} 移回 UNTRUSTED_POLICY 之前 → 红。"""
        from app.agent import untrusted_content as untrusted
        from app.agent.planner import PLANNING_SYSTEM_PROMPT

        policy_end = PLANNING_SYSTEM_PROMPT.index(untrusted.UNTRUSTED_POLICY) + len(
            untrusted.UNTRUSTED_POLICY
        )
        assert PLANNING_SYSTEM_PROMPT.index("{tools_description}") > policy_end
        assert PLANNING_SYSTEM_PROMPT.index("{max_steps}") > policy_end
        p1 = PLANNING_SYSTEM_PROMPT.format(tools_description="TOOL_A", max_steps=3)
        p2 = PLANNING_SYSTEM_PROMPT.format(tools_description="TOOL_B\nTOOL_C", max_steps=8)
        assert p1[:policy_end] == p2[:policy_end]

    @pytest.mark.asyncio
    async def test_executor_and_loop_prefix_stable_with_skills_and_override(self, monkeypatch):
        """变异点：skills_index 移到动态段之后，或 override 分支前缀被动态段打断 → 红。"""
        from types import SimpleNamespace

        from app.agent import loop as loop_mod
        from app.agent.config import AgentConfig
        from app.agent.executor import Executor
        from app.agent.memory_bridge import AgentMemoryBridge
        from app.agent.planner import Plan, PlanStep

        monkeypatch.setattr(loop_mod, "build_skills_index", lambda **_kw: "SKILLS_STATIC_INDEX")
        monkeypatch.setattr(Executor, "_skills_index_text", lambda _self: "SKILLS_STATIC_INDEX")

        # loop._build_messages with enable_skills=True + system_prompt_override
        cfg_loop = AgentConfig(
            enable_tools=True,
            enable_skills=True,
            system_prompt_override="CUSTOM_OVERRIDE_PERSONA",
        )
        loop = loop_mod.PERAgentLoop(
            openai_client=MagicMock(), config=cfg_loop, organization_id=1, user_id=7
        )
        lm1 = loop._build_messages(
            "问题一",
            history=None,
            context_docs=[{"id": "d1", "filename": "a.pdf", "content": "甲"}],
            memory_context="记忆一",
        )[0]["content"]
        lm2 = loop._build_messages(
            "问题二",
            history=None,
            context_docs=[{"id": "d2", "filename": "b.pdf", "content": "乙"}],
            memory_context="记忆二",
        )[0]["content"]
        assert lm1.index("SKILLS_STATIC_INDEX") < lm1.index("记忆一") < lm1.index("a.pdf")
        dyn_l = min(lm1.index("记忆一"), lm1.index("a.pdf"))
        assert lm1[:dyn_l] == lm2[:dyn_l]

        # executor with enable_skills=True + system_prompt_override
        captured: list[list[dict]] = []

        async def _create(*, messages, tools=None, **kwargs):
            captured.append(messages)
            msg = SimpleNamespace(content="done", tool_calls=None, role="assistant")
            return SimpleNamespace(
                choices=[SimpleNamespace(message=msg, finish_reason="stop")],
                usage=SimpleNamespace(prompt_tokens=1, completion_tokens=1),
            )

        client = MagicMock()
        client.chat.completions.create = _create
        cfg_ex = AgentConfig(
            enable_planning=False,
            enable_reflection=False,
            enable_skills=True,
            system_prompt_override="CUSTOM_OVERRIDE_EXEC",
        )
        ex = Executor(
            client, cfg_ex, AgentMemoryBridge(agent_id="ov", organization_id=1, user_id=0)
        )
        plan = Plan(id="p-ov", goal="g", steps=[PlanStep(id="s1", description="步骤甲")])
        async for _ in ex._execute_step_once(
            step=PlanStep(id="s1", description="步骤甲", tool_hint="search_knowledge_base"),
            plan=plan,
            history=None,
            organization_id=1,
            user_id=0,
            enable_thinking=False,
        ):
            pass
        ex.human_guidance = "指导乙"
        async for _ in ex._execute_step_once(
            step=PlanStep(id="s2", description="步骤乙", tool_hint="list_documents"),
            plan=plan,
            history=None,
            organization_id=1,
            user_id=0,
            enable_thinking=False,
            error_context="错误乙",
        ):
            pass
        es1, es2 = captured[0][0]["content"], captured[1][0]["content"]
        assert (
            es1.index("CUSTOM_OVERRIDE_EXEC")
            < es1.index("SKILLS_STATIC_INDEX")
            < es1.index("步骤甲")
        )
        assert (
            es2.index("CUSTOM_OVERRIDE_EXEC")
            < es2.index("SKILLS_STATIC_INDEX")
            < es2.index("步骤乙")
        )
        assert es1[: es1.index("步骤甲")] == es2[: es2.index("步骤乙")]

    def test_intent_router_classification_and_latency_budget(self):
        """变异点：
        - file_export 被 analysis_framework 掩盖或删掉正则仍通过 → 本用例断言 exact reason（红）；
        - enable_tools=False 用问候语被掩盖 → 改用非问候事实问句（红）；
        - 超长输入先跑正则卡顿 → 100KB 输入必须 <50ms（红）；
        - has_history=True 仍 fast-skip → 红。
        """
        import time

        from app.agent.intent_router import classify_intent

        assert classify_intent("").route == "direct_chat"
        assert classify_intent("").reasons == ("empty_query",)
        assert classify_intent("你好").route == "direct_chat"
        assert classify_intent("谢谢！").skip_planning is True
        no_tools = classify_intent("公司差旅报销标准是多少？", enable_tools=False)
        assert no_tools.route == "direct_chat" and "tools_disabled" in no_tools.reasons

        simple = classify_intent("公司差旅报销标准是多少？")
        assert simple.route == "fast_rag"
        assert simple.skip_planning is True
        assert simple.confidence >= 0.80

        with_kb = classify_intent("公司差旅报销标准是多少？", has_kb=True)
        assert "kb_present" in with_kb.reasons and with_kb.confidence > simple.confidence

        with_hist = classify_intent("它的上限是多少？", has_history=True, has_kb=True)
        assert "has_history" in with_hist.reasons
        assert with_hist.skip_planning is False and with_hist.confidence < 0.80

        # 非问候简洁查询（无 factual hint）仍可走 fast_rag（0.82）
        concise_plain = classify_intent("年假顺延规则")
        assert concise_plain.route == "fast_rag" and concise_plain.confidence == 0.82

        # planning_mode=fine 与 has_referenced_docs 优先于问候语正则
        assert classify_intent("你好", planning_mode="fine").route == "agent_loop"
        assert classify_intent("你好", has_referenced_docs=True).route == "agent_loop"

        # 边界：160 字符仍为 fast_rag，161 字符转 agent_loop；1 个换行 vs 2 个换行
        assert classify_intent("a" * 160).route == "fast_rag"
        q161 = classify_intent("a" * 161)
        assert q161.route == "agent_loop" and "long_query" in q161.reasons
        assert classify_intent("第一行\n第二行").route == "fast_rag"
        multiline = classify_intent("第一行\n第二行\n第三行")
        assert multiline.route == "agent_loop" and "multi_line_prompt" in multiline.reasons

        agent_cases = [
            ("帮我导出一份季度 Excel 表格", {}, "file_export"),
            ("Export all Q3 reports to Excel", {}, "file_export"),
            ("对比A公司和B公司的营收表现", {}, "comparison"),
            ("请用 SWOT 框架分析这份方案", {}, "analysis_framework"),
            ("查看合同目录并定位第3条违约责任", {}, "structural_nav"),
            ("写一段 python 代码计算 IRR", {}, "code_or_sql"),
            ("执行 SQL 查询上月订单数", {}, "code_or_sql"),
            ("请委派子任务联网抓取网页", {}, "web_or_delegation"),
            ("删除过期的报销制度文件", {}, "mutating_or_action"),
            ("先搜索政策，再整理要点", {}, "multi_step"),
            ("列出所有文档", {}, "list_documents"),
            ("List all documents in the knowledge base", {}, "list_documents"),
            ("结合这份文档说明要点", {"has_referenced_docs": True}, "has_referenced_docs"),
            ("如何看待当前市场变化" + "？" + "背景说明" * 40, {}, "long_query"),
        ]
        for query, kw, expected_reason in agent_cases:
            decision = classify_intent(query, **kw)
            assert decision.route == "agent_loop", f"应走 agent_loop: {query!r} -> {decision}"
            assert decision.skip_planning is False
            assert expected_reason in decision.reasons, (
                f"期望命中原因 {expected_reason!r}，实际 {decision.reasons} ({query!r})"
            )

        t_huge = time.perf_counter()
        huge_decision = classify_intent("导出" * 50000 + "x")
        huge_ms = (time.perf_counter() - t_huge) * 1000
        assert huge_decision.route == "agent_loop" and "long_query" in huge_decision.reasons
        assert huge_ms < 50.0, f"100KB 输入必须先命中长度守门（实际 {huge_ms:.2f}ms）"

        t0 = time.perf_counter()
        for _ in range(100):
            d = classify_intent("公司差旅报销标准是多少？")
            assert d.latency_ms >= 0.0
        total_ms = (time.perf_counter() - t0) * 1000
        assert total_ms < 100.0, f"100 次路由判定必须 <100ms（实际 {total_ms:.2f}ms）"

    @pytest.mark.asyncio
    async def test_loop_intent_router_fast_skip_gate_and_safety_guards(self, monkeypatch):
        """变异点：
        - 未记录 intent_router 决策到 ctx.decisions → 红；
        - 开启开关后简单 fast_rag 仍调用 planner.plan → 红；
        - direct_chat 或 search_knowledge_base 禁用时仍填 tool_hint → 红；
        - replan_feedback / plan_approval_mode=always / planning_mode=fine / document_context / confidence<0.80 误跳过 planner → 红。
        """
        from types import SimpleNamespace

        import app.agent.service  # noqa: F401 — ensure builtin tools are registered
        from app.agent.config import AgentConfig
        from app.agent.exec_context import ExecutionContext
        from app.agent.intent_router import classify_intent
        from app.agent.loop import PERAgentLoop
        from app.core.config import ai as ai_config

        cfg = AgentConfig(enable_planning=True, enable_tools=True, planning_mode="normal")
        loop = PERAgentLoop(openai_client=MagicMock(), config=cfg, organization_id=1, user_id=7)
        planner_called = 0

        async def _fake_plan(**_kw):
            nonlocal planner_called
            planner_called += 1
            if False:  # pragma: no cover
                yield None

        loop.planner.plan = _fake_plan  # type: ignore[method-assign]
        loop._current_intent_decision = classify_intent("年假有多少天？")
        loop._current_document_context = None

        monkeypatch.setattr(ai_config, "intent_router_fast_skip_enabled", lambda: True)
        ctx = ExecutionContext(query="年假有多少天？")
        sink: list = []
        async for _ in loop._plan_once("年假有多少天？", None, "", ctx, sink):
            pass
        assert planner_called == 0, "开关开启且简单 fast_rag 必须跳过规划 LLM"
        assert len(sink) == 1 and len(sink[0].steps) == 1
        assert sink[0].steps[0].tool_hint == "search_knowledge_base"
        assert any(d.phase == "plan" and d.action == "intent_router_fast" for d in ctx.decisions)

        # direct_chat 快跳过必须 tool_hint=None
        loop._current_intent_decision = classify_intent("你好")
        sink_direct: list = []
        async for _ in loop._plan_once(
            "你好", None, "", ExecutionContext(query="你好"), sink_direct
        ):
            pass
        assert planner_called == 0 and sink_direct[0].steps[0].tool_hint is None

        # search_knowledge_base 被禁用时 fast_rag 不得输出悬挂 tool_hint
        loop.config = AgentConfig(
            enable_planning=True,
            enable_tools=True,
            planning_mode="normal",
            disabled_tools=["search_knowledge_base"],
        )
        loop._current_intent_decision = classify_intent("年假有多少天？")
        sink_disabled: list = []
        async for _ in loop._plan_once(
            "年假有多少天？", None, "", ExecutionContext(query="年假有多少天？"), sink_disabled
        ):
            pass
        assert planner_called == 0 and sink_disabled[0].steps[0].tool_hint is None

        # 恢复默认配置，验证全部阻断条件 → 必须调用 planner.plan
        loop.config = AgentConfig(enable_planning=True, enable_tools=True, planning_mode="normal")
        loop._current_intent_decision = classify_intent("年假有多少天？")

        async for _ in loop._plan_once(
            "年假有多少天？", None, "", ExecutionContext(query="q"), [], replan_feedback="补全条款"
        ):
            pass
        assert planner_called == 1

        loop.config = AgentConfig(
            enable_planning=True,
            enable_tools=True,
            planning_mode="normal",
            plan_approval_mode="always",
        )
        async for _ in loop._plan_once("年假有多少天？", None, "", ExecutionContext(query="q"), []):
            pass
        assert planner_called == 2

        loop.config = AgentConfig(enable_planning=True, enable_tools=True, planning_mode="fine")
        async for _ in loop._plan_once("年假有多少天？", None, "", ExecutionContext(query="q"), []):
            pass
        assert planner_called == 3

        loop.config = AgentConfig(enable_planning=True, enable_tools=True, planning_mode="normal")
        loop._current_document_context = "REF_DOC_CTX"
        async for _ in loop._plan_once("年假有多少天？", None, "", ExecutionContext(query="q"), []):
            pass
        assert planner_called == 4
        loop._current_document_context = None

        loop._current_intent_decision = classify_intent("它的上限是多少？", has_history=True)
        async for _ in loop._plan_once(
            "它的上限是多少？", None, "", ExecutionContext(query="q"), []
        ):
            pass
        assert planner_called == 5

        loop._current_intent_decision = classify_intent("年假有多少天？")
        monkeypatch.setattr(ai_config, "intent_router_fast_skip_enabled", lambda: False)
        async for _ in loop._plan_once("年假有多少天？", None, "", ExecutionContext(query="q"), []):
            pass
        assert planner_called == 6

        # PERAgentLoop.run() 入口必须记录 intent_router 决策（含非问候 tools_disabled）。
        async def _plain_create(**_kw):
            msg = SimpleNamespace(content="直接答复", tool_calls=None, role="assistant")
            return SimpleNamespace(
                choices=[SimpleNamespace(message=msg, finish_reason="stop")],
                usage=SimpleNamespace(prompt_tokens=1, completion_tokens=1),
            )

        run_client = MagicMock()
        run_client.chat.completions.create = _plain_create
        run_loop = PERAgentLoop(
            openai_client=run_client,
            config=AgentConfig(
                enable_planning=False,
                enable_reflection=False,
                enable_tools=False,
                enable_memory=False,
                enable_skills=False,
                enable_checkpoint=False,
            ),
            organization_id=1,
            user_id=7,
        )
        async for _ in run_loop.run("公司差旅报销标准是多少？"):
            pass
        assert run_loop.last_intent_decision is not None
        assert run_loop.last_intent_decision.route == "direct_chat"
        assert "tools_disabled" in run_loop.last_intent_decision.reasons
        assert any(
            d.phase == "intent_router" and d.action == "direct_chat"
            for d in run_loop.last_execution_context.decisions
        )

"""批次五十九：Agent 失败韧性（LLM failover / 错误分类 / 工具观察）。

对应任务书 A + B：
- Agent planner/executor/reflector/reviewer/final_synthesis（以及 loop/context
  两个运行期调用点）不再直接 ``client.chat.completions.create``，统一走
  ``app.core.llm_failfast.create_chat_completion``（保留流式与个人模型隔离）；
- StepRunner 把 5xx/429/不可达/建流前超时映射到可重试类别，400/422/404/409
  仍 terminal；不再把一切非超时异常压成 ``unexpected``；
- 可配置 deep→quick 模型降级（默认关闭，行为不变）；
- provider/model/failover 归因写入 ctx + run report + JSONL（仅 failover 行）；
- 工具失败 → 有界脱敏 tool-role 观察，只读/幂等工具允许一次模型恢复；
  mutating/非幂等不自动重试，未知错误码按工具风险分类；每步恢复预算 1。

变异点（对应测试转红）：
M1 任一调用点绕过 create_chat_completion → 静态调用点用例红；
M2 5xx/429 映射 fatal（unexpected）→ StepRunner/执行器重试用例红；
M3 400 被重试 → terminal 用例红；
M4 工具观察缺失/未脱敏/未带三字段 → 观察注入用例红；
M5 mutating 工具自动重试或恢复轮派发 → mutating 用例红；
M6 恢复预算被移除（每 attempt 都注入）→ 预算用例红；
M7 相同参数+错误未去重 → 去重用例红。
"""

from __future__ import annotations

import ast
import json
from pathlib import Path
from types import SimpleNamespace

import httpx
import openai
import pytest

from app.agent import executor as executor_module
from app.agent import registry as registry_module
from app.agent.config import AgentConfig
from app.agent.exec_context import ExecutionContext
from app.agent.executor import Executor
from app.agent.planner import Plan, PlanStep
from app.agent.registry import ToolRegistry, ToolResult
from app.agent.run_report import build_run_report, render_run_report_text
from app.agent.tool_observation import (
    build_tool_observation,
    classify_tool_failure,
    tool_allows_model_recovery,
)
from app.agent.usage import record_llm_usage
from app.core.config import settings
from app.core.llm_failfast import FailoverProvider, LLMAttribution
from app.core.step_runner import StepRunner

_BACKEND = Path(__file__).resolve().parents[2]
_AGENT_MODULES = (
    "app/agent/planner.py",
    "app/agent/executor.py",
    "app/agent/reflector.py",
    "app/agent/reviewer.py",
    "app/agent/final_synthesis.py",
    "app/agent/loop.py",
    "app/agent/context.py",
)


# ── helpers ──────────────────────────────────────────────────────────────


def _request(url: str = "http://llm.invalid/v1/chat/completions") -> httpx.Request:
    return httpx.Request("POST", url)


def _status_error(code: int, message: str = "boom") -> openai.APIStatusError:
    return openai.APIStatusError(
        message, response=httpx.Response(code, request=_request()), body=None
    )


def _response(*, content: str = "", tool_calls=None, model: str = "fake-model"):
    message = SimpleNamespace(content=content, tool_calls=tool_calls)
    return SimpleNamespace(
        choices=[SimpleNamespace(message=message)],
        usage=SimpleNamespace(prompt_tokens=3, completion_tokens=2),
        model=model,
    )


class RecordingLLM:
    """脚本化 LLM：记录每次调用的 messages/tools；tools=None 视为合成调用。"""

    def __init__(self, script):
        self.script = list(script)
        self.main_calls = 0
        self.calls: list[dict] = []
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

    async def _create(self, *, tools=None, messages=None, **kwargs):
        self.calls.append({"tools": tools, "messages": messages, "kwargs": kwargs})
        if tools is None:
            return _response(content="local synthesis")
        outcome = self.script[min(self.main_calls, len(self.script) - 1)]
        self.main_calls += 1
        if isinstance(outcome, BaseException):
            raise outcome
        if isinstance(outcome, str):
            return _response(content=outcome)
        calls = [
            SimpleNamespace(
                id=call_id,
                function=SimpleNamespace(name=name, arguments=json.dumps(args)),
            )
            for name, args, call_id in outcome
        ]
        return _response(tool_calls=calls)


class UnusedMemory:
    pass


def _config(**overrides):
    values = {
        "enable_tools": True,
        "enable_planning": False,
        "enable_reflection": False,
        "enable_memory": False,
        "enable_skills": False,
        "enable_experience": False,
        "enable_thinking": False,
        "disabled_tools": [],
        "max_retries_per_step": 1,
        "approval_mode": "never",
        "timeout": 5,
    }
    values.update(overrides)
    return AgentConfig(**values)


def _step_and_plan(tool_name="probe"):
    step = PlanStep(id="s1", description="batch59 probe", tool_hint=tool_name)
    step.status = "running"
    return step, Plan(id="p1", goal="batch59", steps=[step])


async def _run_with_retry(executor, tool_name="probe"):
    step, plan = _step_and_plan(tool_name)
    events = [
        event
        async for event in executor._execute_step_with_retry(
            step=step,
            plan=plan,
            history=None,
            organization_id=1,
            user_id=7,
            enable_thinking=False,
            ctx=None,
        )
    ]
    return events, step


def _register_probe(registry, name, *, outcomes=("ok",), semantic=None):
    state = {"calls": 0}

    async def handler(**_kwargs):
        state["calls"] += 1
        outcome = outcomes[min(state["calls"] - 1, len(outcomes) - 1)]
        if isinstance(outcome, ToolResult):
            return outcome
        if outcome == "timeout":
            return ToolResult.fail(code="timeout", message="boom timeout")
        return ToolResult.ok(data=f"{name}-ok")

    registry.register(
        name=name,
        description="batch59 probe",
        parameters={"type": "object", "properties": {}},
        handler=handler,
        semantic=semantic or {"type": "read_only", "idempotent": True, "retry_safe": True},
    )
    return state


@pytest.fixture
def local_registry(monkeypatch):
    registry = ToolRegistry()
    monkeypatch.setattr(executor_module, "tool_registry", registry)
    monkeypatch.setattr(registry_module, "tool_registry", registry)
    monkeypatch.setattr(executor_module, "compute_backoff", lambda *_args: 0.0)
    return registry


def _tool_role_messages(call: dict) -> list[dict]:
    return [m for m in (call.get("messages") or []) if m.get("role") == "tool"]


def _main_llm_calls(llm: RecordingLLM) -> list[dict]:
    """只保留带 tools 的主调用（tools=None 的合成调用不属于重试轮次）。"""
    return [call for call in llm.calls if call.get("tools") is not None]


# ── A1：Agent 调用点统一入口（静态断言）────────────────────────────────────


def _is_chat_completions_create(node: ast.AST) -> bool:
    """是否 ``<...>.chat.completions.create`` 调用（只认完整属性链）。"""
    if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
        return False
    if node.func.attr != "create":
        return False
    completions_attr = node.func.value
    if not isinstance(completions_attr, ast.Attribute) or completions_attr.attr != "completions":
        return False
    chat_attr = completions_attr.value
    return isinstance(chat_attr, ast.Attribute) and chat_attr.attr == "chat"


def test_agent_llm_call_sites_use_failover_entry():
    offenders: list[str] = []
    for rel in _AGENT_MODULES:
        tree = ast.parse((_BACKEND / rel).read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if _is_chat_completions_create(node):
                offenders.append(f"{rel}:{getattr(node, 'lineno', '?')}")
    assert offenders == [], f"Agent 主链路不得直接调用 client.chat.completions.create: {offenders}"

    # 每个模块必须真实引用统一入口（防止"删掉直接调用但也没接 failover"）。
    # allow_failover 是个人模型隔离的必需参数：缺任一模块即视为绕过契约，
    # 且不得被硬编码为 True（个人客户端必须显式禁用切换链）。
    for rel in _AGENT_MODULES:
        text = (_BACKEND / rel).read_text(encoding="utf-8")
        assert "create_chat_completion" in text, f"{rel} 未接入统一 LLM 入口"
        allow_lines = [line for line in text.splitlines() if "allow_failover" in line]
        assert allow_lines, f"{rel} 未显式声明 allow_failover"
        for line in allow_lines:
            assert "not " in line, f"{rel} 的 allow_failover 必须由个人模型判定，禁止硬编码: {line}"


# ── A2：StepRunner 错误分类矩阵 ──────────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("exc", "expected_type", "expected_attempts"),
    [
        (_status_error(500), "api_error", 2),
        (_status_error(429), "rate_limited", 2),
        (openai.APIConnectionError(request=_request()), "unreachable", 2),
        (_status_error(400), "validation_error", 1),
        (_status_error(422), "validation_error", 1),
        (_status_error(404), "not_found", 1),
        (_status_error(409), "conflict", 1),
    ],
)
async def test_step_runner_classifies_llm_errors(exc, expected_type, expected_attempts):
    attempts = {"n": 0}

    async def always_fail():
        attempts["n"] += 1
        raise exc

    result = await StepRunner(timeout=5, max_retries=1, step_id="cls").run(always_fail)

    assert result.success is False
    assert result.error_type == expected_type
    assert attempts["n"] == expected_attempts
    if expected_attempts == 2:
        assert result.recoverable is True
        assert result.attempts == 2
    else:
        assert result.recoverable is False
        assert result.attempts == 1


# ── A3：Executor 5xx/429 重试、400 不重试 ────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error", "expected_calls", "expected_retry"),
    [
        (_status_error(500), 2, True),
        (_status_error(429), 2, True),
        (_status_error(400), 1, False),
    ],
)
async def test_executor_llm_error_retry_matrix(
    local_registry, monkeypatch, error, expected_calls, expected_retry
):
    # 关闭统一入口内部的瞬时重试，让 5xx/429 真正到达 StepRunner/外层策略循环
    # （入口内的有限重试由 issue #467 套件独立钉住）。
    monkeypatch.setattr(settings, "LLM_TRANSIENT_MAX_RETRIES", 0)
    monkeypatch.setattr(settings, "LLM_TRANSIENT_RETRY_BACKOFF_SECONDS", 0.0)
    _register_probe(local_registry, "unused_probe")
    llm = RecordingLLM([error, "recovered"])
    executor = Executor(llm, _config(), UnusedMemory())

    events, step = await _run_with_retry(executor, "unused_probe")

    retry_events = [e for e in events if e.type == "thinking" and "重试步骤" in e.content]
    assert llm.main_calls == expected_calls
    assert bool(retry_events) is expected_retry, [
        (e.type, e.content) for e in events if e.type in ("thinking", "tool_error")
    ]
    assert step.status != "failed" if expected_retry else step.status == "failed"


# ── A4：deep→quick 降级可配，默认关闭 ────────────────────────────────────


def test_model_downgrade_default_off_and_env_switch(monkeypatch):
    config = AgentConfig(deep_think_model="deep-x", quick_think_model="quick-y")

    monkeypatch.setattr(settings, "AGENT_MODEL_DOWNGRADE_ENABLED", False)
    assert config.resolve_agent_model("deep") == "deep-x"
    assert config.resolve_agent_model("quick") == "quick-y"

    monkeypatch.setattr(settings, "AGENT_MODEL_DOWNGRADE_ENABLED", True)
    monkeypatch.setattr(settings, "AGENT_MODEL_DOWNGRADE_TARGET", "")
    assert config.resolve_agent_model("deep") == "quick-y"

    monkeypatch.setattr(settings, "AGENT_MODEL_DOWNGRADE_TARGET", "tiny-z")
    assert config.resolve_agent_model("deep") == "tiny-z"
    assert config.resolve_agent_model("quick") == "quick-y", "quick 角色不受降级影响"


# ── A5：provider/model/failover 归因持久化 ───────────────────────────────


def test_attribution_persists_to_ctx_report_and_failover_jsonl(tmp_path, monkeypatch):
    log_path = tmp_path / "llm_calls.jsonl"
    monkeypatch.setattr(settings, "LLM_CALL_LOG_ENABLED", True)
    monkeypatch.setattr(settings, "LLM_CALL_LOG_FILE", str(log_path))
    monkeypatch.setattr(settings, "LLM_CALL_LOG_PER_RUN", False)

    ctx = ExecutionContext(query="q", task_id="b59", request_id="req-b59")
    record_llm_usage(
        _response(model="provider-model"),
        ctx,
        attribution=LLMAttribution(provider="backup-a", model="provider-model", failover=True),
    )

    assert ctx.llm_attribution["providers"] == {"backup-a": 1}
    assert ctx.llm_attribution["models"] == {"provider-model": 1}
    assert ctx.llm_attribution["failover_calls"] == 1

    report = build_run_report(ctx, "out")
    assert report["llm_attribution"]["providers"] == {"backup-a": 1}
    assert report["llm_attribution"]["failover_calls"] == 1
    rendered = render_run_report_text(report)
    assert "backup-a=1" in rendered
    assert "failover=1" in rendered
    assert "provider-model=1" in rendered

    row = json.loads(log_path.read_text(encoding="utf-8").splitlines()[0])
    assert row["llm_provider"] == "backup-a"
    assert row["llm_failover"] is True
    assert "api_key" not in json.dumps(row).lower()
    assert "base_url" not in json.dumps(row).lower()


def test_primary_call_keeps_legacy_jsonl_key_set(tmp_path, monkeypatch):
    log_path = tmp_path / "llm_calls.jsonl"
    monkeypatch.setattr(settings, "LLM_CALL_LOG_ENABLED", True)
    monkeypatch.setattr(settings, "LLM_CALL_LOG_FILE", str(log_path))
    monkeypatch.setattr(settings, "LLM_CALL_LOG_PER_RUN", False)

    ctx = ExecutionContext(query="q", task_id="b59-primary")
    record_llm_usage(
        _response(model="primary-model"),
        ctx,
        attribution=LLMAttribution(provider="primary", model="primary-model", failover=False),
    )

    row = json.loads(log_path.read_text(encoding="utf-8").splitlines()[0])
    assert "llm_provider" not in row
    assert "llm_failover" not in row
    assert ctx.llm_attribution.get("failover_calls", 0) == 0
    assert ctx.llm_attribution["providers"] == {"primary": 1}


@pytest.mark.asyncio
async def test_executor_step_attribution_comes_from_explicit_sink(local_registry, monkeypatch):
    """归因必须经显式 attribution_sink 承接，不能依赖 Task 内 contextvar 传播。

    替身入口只写 sink、**不碰 contextvar**：若执行器不再传递或不再读取 sink，
    本用例在任何 Python 版本都 RED（3.12 的 wait_for 上下文传播不能兜底）。
    """
    _register_probe(local_registry, "unused_probe")
    seen: dict = {}

    async def fake_create(
        client, *, read_timeout, allow_failover=True, attribution_sink=None, **kwargs
    ):
        seen["sink"] = attribution_sink
        seen["allow_failover"] = allow_failover
        if isinstance(attribution_sink, dict):
            attribution_sink["attribution"] = LLMAttribution(
                provider="sink-provider", model="sink-model", failover=True
            )
        return _response(content="sink answer")

    monkeypatch.setattr(executor_module, "create_chat_completion", fake_create)
    executor = Executor(RecordingLLM([]), _config(), UnusedMemory())
    ctx = ExecutionContext(query="q", task_id="b59-sink")
    step, plan = _step_and_plan("unused_probe")

    events = [
        event
        async for event in executor._execute_step_once(
            step=step,
            plan=plan,
            history=None,
            organization_id=1,
            user_id=7,
            enable_thinking=False,
            ctx=ctx,
        )
    ]

    assert isinstance(seen.get("sink"), dict), "统一入口必须收到显式 attribution_sink"
    assert seen.get("allow_failover") is True, "服务端客户端允许 failover"
    assert any(event.type == "chunk" and event.content == "sink answer" for event in events)
    assert ctx.llm_attribution["providers"] == {"sink-provider": 1}
    assert ctx.llm_attribution["models"] == {"sink-model": 1}
    assert ctx.llm_attribution["failover_calls"] == 1


@pytest.mark.asyncio
async def test_user_key_client_disables_failover(local_registry, monkeypatch):
    """个人模型客户端必须显式 allow_failover=False（提示词不得跨租户外泄）。"""
    from app.core.llm_failures import mark_user_llm_client

    _register_probe(local_registry, "unused_probe")
    client = RecordingLLM(["user answer"])
    mark_user_llm_client(client)
    seen: dict = {}

    async def fake_create(
        client, *, read_timeout, allow_failover=True, attribution_sink=None, **kwargs
    ):
        seen["allow_failover"] = allow_failover
        if isinstance(attribution_sink, dict):
            attribution_sink["attribution"] = LLMAttribution(
                provider="primary", model="user-model", failover=False
            )
        return _response(content="user answer")

    monkeypatch.setattr(executor_module, "create_chat_completion", fake_create)
    executor = Executor(client, _config(), UnusedMemory())
    step, plan = _step_and_plan("unused_probe")

    events = [
        event
        async for event in executor._execute_step_once(
            step=step,
            plan=plan,
            history=None,
            organization_id=1,
            user_id=7,
            enable_thinking=False,
            ctx=None,
        )
    ]

    assert seen.get("allow_failover") is False, "个人模型客户端必须禁用 failover 链"
    assert any(event.type == "chunk" and event.content == "user answer" for event in events)


@pytest.mark.asyncio
async def test_executor_step_failover_switches_provider_end_to_end(local_registry, monkeypatch):
    """执行器主调用在 5xx 时真的切到备用 provider，并把 failover 归因落账。"""
    import app.core.llm_failfast as llm_failfast_mod

    _register_probe(local_registry, "unused_probe")
    primary = RecordingLLM([_status_error(500)])
    backup = RecordingLLM(["failover answer"])
    chain = (
        FailoverProvider(
            name="backup",
            base_url="http://backup.invalid/v1",
            api_key="sk-test-not-real",
            model="backup-model",
        ),
    )
    monkeypatch.setattr(settings, "LLM_TRANSIENT_MAX_RETRIES", 0)
    monkeypatch.setattr(settings, "LLM_TRANSIENT_RETRY_BACKOFF_SECONDS", 0.0)
    monkeypatch.setattr(llm_failfast_mod, "_failover_chain", lambda: chain)
    monkeypatch.setattr(llm_failfast_mod, "_get_provider_client", lambda provider: backup)
    monkeypatch.setattr(llm_failfast_mod, "_provider_cooldown_active", lambda key: False)
    monkeypatch.setattr(llm_failfast_mod, "_mark_provider_failure", lambda key: None)
    monkeypatch.setattr(llm_failfast_mod, "_clear_provider_failure", lambda key: None)

    executor = Executor(primary, _config(), UnusedMemory())
    ctx = ExecutionContext(query="q", task_id="b59-failover")
    step, plan = _step_and_plan("unused_probe")

    events = [
        event
        async for event in executor._execute_step_once(
            step=step,
            plan=plan,
            history=None,
            organization_id=1,
            user_id=7,
            enable_thinking=False,
            ctx=ctx,
        )
    ]

    assert primary.main_calls == 1
    assert backup.main_calls == 1
    assert any(event.type == "chunk" and event.content == "failover answer" for event in events)
    assert ctx.llm_attribution["providers"] == {"backup": 1}
    assert ctx.llm_attribution["failover_calls"] == 1


# ── B1：工具观察分类（纯函数）────────────────────────────────────────────


def test_tool_failure_classification_by_tool_risk(local_registry):
    _register_probe(local_registry, "safe_read")
    _register_probe(
        local_registry,
        "writer",
        semantic={"type": "mutating", "idempotent": False, "retry_safe": False},
    )

    assert tool_allows_model_recovery("safe_read") is True
    assert tool_allows_model_recovery("writer") is False
    assert tool_allows_model_recovery("ghost_tool") is False, "未注册工具 fail-closed"

    safe_unknown = classify_tool_failure("safe_read", "weird_code")
    assert safe_unknown.recoverable_by_model is True
    assert safe_unknown.runner_retry_type == "tool_error_recoverable"
    assert safe_unknown.recommended_next_action == "use_different_arguments_or_tool"

    writer_unknown = classify_tool_failure("writer", "weird_code")
    assert writer_unknown.recoverable_by_model is False
    assert writer_unknown.runner_retry_type == "weird_code"
    assert writer_unknown.recommended_next_action == "do_not_retry"

    blocked = classify_tool_failure("safe_read", "permission_denied")
    assert blocked.recoverable_by_model is False

    obs = build_tool_observation(
        tool_name="safe_read", error_type="timeout", detail="x" * 5000, arguments={"a": 1}
    )
    assert obs["recoverable_by_model"] is True
    assert len(obs["detail"]) <= 700  # 600 + "...[truncated]"
    assert obs["error_type"] == "timeout"
    assert obs["recommended_next_action"] == "retry_once_or_use_safer_tool"


# ── B2：只读工具失败 → tool-role 观察 + 一次恢复成功 ─────────────────────


@pytest.mark.parametrize(
    "tool_name",
    [
        "create_artifact",
        "delegate_subtask",
        "mcp_call",
        "execute_python",
        "execute_sql",
        "workspace",
    ],
)
def test_side_effecting_tools_are_never_model_recoverable(tool_name):
    """默认 semantic 曾是 read_only/idempotent；副作用工具必须显式声明。"""
    import app.agent.tools  # noqa: F401 — 触发全局注册

    assert tool_allows_model_recovery(tool_name) is False
    failure = classify_tool_failure(tool_name, "weird_failure")
    assert failure.recoverable_by_model is False
    assert failure.recommended_next_action == "do_not_retry"

    executor = Executor(RecordingLLM([]), _config(), UnusedMemory())
    metadata = executor._tool_retry_metadata(tool_name)
    assert metadata["retry_safe"] is False
    assert metadata["idempotent"] is False
    assert executor._retry_metadata_forbids_replay(metadata) is True

    sink: list = []
    observation = executor._observe_tool_failure(
        tool_name=tool_name,
        tool_call_id="c1",
        arguments={},
        arguments_text="{}",
        error_type="timeout",
        detail="boom",
        recovery_sink=sink,
    )
    assert observation["recoverable_by_model"] is False
    assert sink == [], "副作用工具不得进入恢复轮观察队列"


@pytest.mark.asyncio
async def test_safe_tool_failure_injects_tool_role_observation(local_registry):
    state = _register_probe(local_registry, "safe_search", outcomes=("timeout", "ok"))
    llm = RecordingLLM([[("safe_search", {}, "call-1")], "recovered answer"])
    executor = Executor(llm, _config(), UnusedMemory())

    events, step = await _run_with_retry(executor, "safe_search")

    assert state["calls"] == 1
    assert llm.main_calls == 2
    assert step.status != "failed"
    assert any(e.type == "chunk" and e.content == "recovered answer" for e in events)

    recovery_call = _main_llm_calls(llm)[1]
    tool_messages = _tool_role_messages(recovery_call)
    assert len(tool_messages) == 1
    payload = json.loads(tool_messages[0]["content"])
    assert payload["type"] == "tool_observation"
    assert payload["error_type"] == "timeout"
    assert payload["recoverable_by_model"] is True
    assert payload["recommended_next_action"]
    # 恢复轮只暴露只读/幂等工具。
    assert [t["function"]["name"] for t in recovery_call["tools"]] == ["safe_search"]


@pytest.mark.asyncio
async def test_duplicate_tool_failures_are_deduped_in_recovery_context(local_registry):
    """同一 attempt 内两个相同 (tool,args,error) 失败 → 只注入一条观察。"""
    _register_probe(local_registry, "safe_dup", outcomes=("timeout", "timeout", "ok"))
    llm = RecordingLLM(
        [
            [("safe_dup", {"q": "x"}, "call-a"), ("safe_dup", {"q": "x"}, "call-b")],
            "recovered",
        ]
    )
    executor = Executor(llm, _config(), UnusedMemory())

    await _run_with_retry(executor, "safe_dup")

    tool_messages = _tool_role_messages(_main_llm_calls(llm)[1])
    assert len(tool_messages) == 1, "相同 (tool,args,error) 只注入一次观察"
    # 去重键相同但调用 id 不同：注入的 tool 消息必须回应其中一个真实 call id。
    recovery_call = _main_llm_calls(llm)[1]
    assistant_calls = [msg for msg in recovery_call["messages"] if msg.get("role") == "assistant"]
    assert len(assistant_calls) == 1
    assert assistant_calls[0]["tool_calls"][0]["id"] in {"call-a", "call-b"}


@pytest.mark.asyncio
async def test_unknown_error_code_on_safe_tool_is_recoverable(local_registry):
    """未知错误码按工具风险分类：只读工具 → 允许一次恢复（不再一律 fatal）。"""
    state = _register_probe(
        local_registry,
        "safe_unknown_code",
        outcomes=(ToolResult.fail(code="weird_failure", message="odd failure"), "ok"),
    )
    llm = RecordingLLM([[("safe_unknown_code", {}, "c1")], "recovered from unknown"])
    executor = Executor(llm, _config(), UnusedMemory())

    events, step = await _run_with_retry(executor, "safe_unknown_code")

    assert state["calls"] == 1
    assert llm.main_calls == 2, "只读工具的未知错误码必须允许一次恢复重试"
    assert step.status != "failed"
    payload = json.loads(_tool_role_messages(_main_llm_calls(llm)[1])[0]["content"])
    assert payload["error_type"] == "weird_failure"
    assert payload["recoverable_by_model"] is True
    assert any(e.type == "chunk" and e.content == "recovered from unknown" for e in events)


# ── B3：mutating 工具失败不自动重试、观察标 do_not_retry ─────────────────


@pytest.mark.asyncio
async def test_mutating_tool_failure_is_not_retried(local_registry):
    state = _register_probe(
        local_registry,
        "writer_probe",
        outcomes=("timeout", "ok"),
        semantic={"type": "mutating", "idempotent": False, "retry_safe": False},
    )
    llm = RecordingLLM([[("writer_probe", {}, "write-1")], [("writer_probe", {}, "write-2")]])
    executor = Executor(llm, _config(max_retries_per_step=2), UnusedMemory())

    await _run_with_retry(executor, "writer_probe")

    assert state["calls"] == 1, "mutating 工具不得自动重试"
    assert llm.main_calls == 1, "不重放步骤 = 不再发起主 LLM 调用"
    synthesis_messages = llm.calls[-1]["messages"]
    synthesis_text = synthesis_messages[-1]["content"]
    assert '"recoverable_by_model": false' in synthesis_text, synthesis_text
    assert "do_not_retry" in synthesis_text


# ── B4：每步恢复预算 = 1；恢复轮阻断 mutating 幻觉调用 ───────────────────


@pytest.mark.asyncio
async def test_recovery_budget_injects_only_once(local_registry):
    state = _register_probe(local_registry, "safe_budget", outcomes=("timeout", "timeout", "ok"))
    llm = RecordingLLM(
        [
            [("safe_budget", {}, "c1")],
            [("safe_budget", {}, "c2")],
            "answer",
        ]
    )
    executor = Executor(llm, _config(max_retries_per_step=2), UnusedMemory())

    await _run_with_retry(executor, "safe_budget")

    assert state["calls"] == 2
    assert llm.main_calls == 3
    injected = [len(_tool_role_messages(call)) for call in _main_llm_calls(llm)]
    assert injected[1] == 1, "第一个重试 attempt 注入观察"
    assert injected[2] == 0, "恢复预算用尽后不得再次注入"


@pytest.mark.asyncio
async def test_recovery_round_blocks_mutating_hallucination(local_registry):
    _register_probe(local_registry, "safe_trigger", outcomes=("timeout", "ok"))
    writer_state = _register_probe(
        local_registry,
        "writer_hallucinated",
        outcomes=("ok",),
        semantic={"type": "mutating", "idempotent": False, "retry_safe": False},
    )
    llm = RecordingLLM(
        [
            [("safe_trigger", {}, "c1")],
            [("writer_hallucinated", {}, "c2")],
            "no recovery",
        ]
    )
    executor = Executor(llm, _config(max_retries_per_step=1), UnusedMemory())

    events, _step = await _run_with_retry(executor, "safe_trigger")

    assert writer_state["calls"] == 0, "恢复轮不得派发 mutating 工具"
    assert any(
        e.type == "tool_error" and e.error_type == "recovery_unsafe_tool_blocked" for e in events
    )


@pytest.mark.asyncio
async def test_executor_recovery_message_preserves_reasoning_content(local_registry):
    """DeepSeek 推理模型在多轮工具/恢复消息里必须保留 reasoning_content；缺失时不注入空键。"""
    msgs_with_rc = Executor._build_recovery_messages(
        [
            {
                "tool_call_id": "c1",
                "tool_name": "safe_search",
                "arguments": {"q": "x"},
                "arguments_text": '{"q": "x"}',
                "observation": {"tool": "safe_search", "error_type": "timeout"},
                "reasoning_content": "先检查检索关键词再重试",
            }
        ]
    )
    assert msgs_with_rc[0]["reasoning_content"] == "先检查检索关键词再重试"

    msgs_without_rc = Executor._build_recovery_messages(
        [
            {
                "tool_call_id": "c1",
                "tool_name": "safe_search",
                "arguments": {"q": "x"},
                "arguments_text": '{"q": "x"}',
                "observation": {"tool": "safe_search", "error_type": "timeout"},
            }
        ]
    )
    assert "reasoning_content" not in msgs_without_rc[0]

    _register_probe(local_registry, "safe_rc", outcomes=("timeout", "ok"))

    class _ReasoningRecordingLLM(RecordingLLM):
        async def _create(self, *, tools=None, messages=None, **kwargs):
            self.calls.append({"tools": tools, "messages": messages, "kwargs": kwargs})
            if tools is None:
                return _response(content="local synthesis")
            outcome = self.script[min(self.main_calls, len(self.script) - 1)]
            self.main_calls += 1
            if isinstance(outcome, str):
                return _response(content=outcome)
            calls = [
                SimpleNamespace(
                    id=call_id,
                    function=SimpleNamespace(name=name, arguments=json.dumps(args)),
                )
                for name, args, call_id in outcome
            ]
            msg = SimpleNamespace(
                content="",
                tool_calls=calls,
                reasoning_content="首轮推理思考过程：先查 safe_rc",
            )
            return SimpleNamespace(
                choices=[SimpleNamespace(message=msg)],
                usage=SimpleNamespace(prompt_tokens=3, completion_tokens=2),
                model="deepseek-v4-flash",
            )

    llm = _ReasoningRecordingLLM([[("safe_rc", {}, "rc-1")], "recovered with rc"])
    executor = Executor(llm, _config(), UnusedMemory())
    await _run_with_retry(executor, "safe_rc")

    recovery_call = _main_llm_calls(llm)[1]
    assistant_msgs = [m for m in recovery_call["messages"] if m.get("role") == "assistant"]
    assert len(assistant_msgs) == 1
    assert assistant_msgs[0].get("reasoning_content") == "首轮推理思考过程：先查 safe_rc"


def test_cached_prompt_tokens_jsonl_omits_zero_and_records_positive(tmp_path, monkeypatch):
    """cached_prompt_tokens 必须走通 ExecutionContext -> JSONL -> read_llm_calls，且 0 不破坏 10 键旧契约。"""
    from app.agent.llm_call_log import build_llm_call_record
    from app.agent.llm_call_reader import read_llm_calls

    for bad in (None, 0, -5, True, False):
        assert "cached_prompt_tokens" not in build_llm_call_record(
            task_id="t", request_id="r", cached_prompt_tokens=bad
        )
    assert (
        build_llm_call_record(task_id="t", request_id="r", cached_prompt_tokens=128)[
            "cached_prompt_tokens"
        ]
        == 128
    )

    log_path = tmp_path / "llm_calls.jsonl"
    monkeypatch.setattr(settings, "LLM_CALL_LOG_ENABLED", True)
    monkeypatch.setattr(settings, "LLM_CALL_LOG_FILE", str(log_path))
    monkeypatch.setattr(settings, "LLM_CALL_LOG_PER_RUN", False)

    ctx = ExecutionContext(query="q", task_id="cache-e2e")
    resp_zero = SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content="ok", tool_calls=None))],
        usage=SimpleNamespace(prompt_tokens=100, completion_tokens=10, prompt_cache_hit_tokens=0),
        model="deepseek-v4-flash",
    )
    resp_hit = SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content="ok", tool_calls=None))],
        usage=SimpleNamespace(prompt_tokens=100, completion_tokens=10, prompt_cache_hit_tokens=80),
        model="deepseek-v4-flash",
    )
    record_llm_usage(resp_zero, ctx)
    record_llm_usage(resp_hit, ctx)

    rows = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines()]
    assert len(rows) == 2
    assert "cached_prompt_tokens" not in rows[0]
    assert len(rows[0]) == 10
    assert rows[1]["cached_prompt_tokens"] == 80

    projected = read_llm_calls(task_id="cache-e2e")
    assert len(projected) == 2
    assert "cached_prompt_tokens" not in projected[0]
    assert len(projected[0]) == 10
    assert projected[1]["cached_prompt_tokens"] == 80


@pytest.mark.asyncio
async def test_executor_routes_tier_for_thinking_and_synthesis(local_registry):
    """Executor enable_thinking=True 走 reasoning 档、合成走 utility 档、False 走 standard 档。"""
    _register_probe(local_registry, "safe_tier", outcomes=("ok",))
    cfg = _config(quick_think_model="deepseek-v4-flash")

    llm_think = RecordingLLM([[("safe_tier", {}, "t1")]])
    executor = Executor(llm_think, cfg, UnusedMemory())
    step, plan = _step_and_plan("safe_tier")
    _ = [
        e
        async for e in executor._execute_step_once(
            step=step,
            plan=plan,
            history=None,
            organization_id=1,
            user_id=7,
            enable_thinking=True,
            ctx=None,
        )
    ]
    assert llm_think.calls[0]["kwargs"].get("extra_body") == {"thinking": {"type": "enabled"}}
    assert llm_think.calls[1]["kwargs"].get("extra_body") == {"thinking": {"type": "disabled"}}

    llm_std = RecordingLLM(["direct answer"])
    executor_std = Executor(llm_std, cfg, UnusedMemory())
    step2, plan2 = _step_and_plan("safe_tier")
    _ = [
        e
        async for e in executor_std._execute_step_once(
            step=step2,
            plan=plan2,
            history=None,
            organization_id=1,
            user_id=7,
            enable_thinking=False,
            ctx=None,
        )
    ]
    assert "extra_body" not in llm_std.calls[0]["kwargs"]

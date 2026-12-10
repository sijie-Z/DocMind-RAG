"""MCP manager 生命周期/安全测试（批次五十五）。

用进程内 FakeConn 替换真实传输，验证：
- 首次连接有界重试；
- sync/reload 原子交换（旧工具摘除、新工具注册）；
- 命名冲突 409 且旧注册保留；注册失败回滚；
- 组织 allowlist 过滤；组织私有工具按 ContextVar 组织隔离；
- 动态工具默认 high 风险（risky 审批覆盖），readOnlyHint=True 才是 medium；
- 审计只含 server/tool/status/latency/error_code，绝不含参数/结果/密钥；
- test_config 脱敏与工具发现上限；reload P95 < 2s（本地 fake）。
"""

from __future__ import annotations

import time

import pytest

from app.agent.mcp import manager as manager_mod
from app.agent.mcp import runtime
from app.agent.mcp.client import (
    MCPCallResult,
    MCPConnectError,
    MCPTimeoutError,
    MCPToolDescriptor,
)
from app.agent.mcp.config import MCPServerConfig
from app.agent.registry import tool_registry
from app.core.config import settings


class FakeConn:
    """可编程连接替身：connect 失败次数、工具清单、调用结果都可注入。"""

    fail_connects = 0
    tools: list[MCPToolDescriptor] = []
    call_error: Exception | None = None
    call_result: MCPCallResult | None = None
    instances: list[FakeConn] = []

    def __init__(self, config, http_client_factory=None):
        self.config = config
        self.state = "init"
        self.attempts = 0
        self.call_count = 0
        self.on_tools_changed = None
        FakeConn.instances.append(self)

    @property
    def is_connected(self) -> bool:
        return self.state == "connected"

    async def connect(self, timeout: float = 10.0) -> None:
        self.attempts += 1
        if FakeConn.fail_connects > 0:
            FakeConn.fail_connects -= 1
            self.state = "dead"
            raise MCPConnectError("fake connect failure")
        self.state = "connected"

    async def list_tools(self, timeout=None):
        return list(FakeConn.tools)

    async def call_tool(self, name, arguments=None, timeout=None):
        self.call_count += 1
        if FakeConn.call_error is not None:
            raise FakeConn.call_error
        if FakeConn.call_result is not None:
            return FakeConn.call_result
        return MCPCallResult(is_error=False, content=[{"type": "text", "text": f"ok:{name}"}])

    async def close(self, grace: float = 5.0) -> None:
        self.state = "closed"


def _descriptor(name: str, *, read_only: bool = False, description: str = "") -> MCPToolDescriptor:
    return MCPToolDescriptor(
        name=name,
        description=description or f"{name} tool",
        input_schema={"type": "object", "properties": {}},
        read_only=read_only,
    )


@pytest.fixture
def fake_mcp(monkeypatch):
    FakeConn.fail_connects = 0
    FakeConn.tools = [_descriptor("echo"), _descriptor("write", read_only=False)]
    FakeConn.call_error = None
    FakeConn.call_result = None
    FakeConn.instances = []
    monkeypatch.setattr(manager_mod, "MCPServerConnection", FakeConn)
    monkeypatch.setattr(settings, "MCP_RETRY_BACKOFF_SECONDS", 0.0)
    monkeypatch.setattr(settings, "MCP_CONNECT_RETRIES", 2)
    manager = manager_mod.MCPManager()
    yield manager
    for own in list(manager._registered.values()):
        for final in list(own):
            tool_registry.unregister(final)
    runtime.set_current_org_id(None)


def _global_cfg(name: str = "srv", **kwargs) -> MCPServerConfig:
    defaults = dict(
        name=name,
        transport="http",
        enabled=True,
        url="https://example.com/mcp",
        timeout=5,
    )
    defaults.update(kwargs)
    return MCPServerConfig(**defaults)


@pytest.mark.asyncio
async def test_first_connect_retries_bounded(fake_mcp):
    FakeConn.fail_connects = 1
    result = await fake_mcp.sync_server(_global_cfg("retry"))
    assert result["ok"] is True and result["state"] == "connected"
    conn = fake_mcp._connections["retry"]
    assert conn.attempts == 2


@pytest.mark.asyncio
async def test_reload_removes_old_tools_atomically(fake_mcp):
    await fake_mcp.sync_server(_global_cfg("swap"))
    assert tool_registry.get("mcp__swap__echo") is not None
    assert tool_registry.get("mcp__swap__write") is not None

    FakeConn.tools = [_descriptor("write")]
    result = await fake_mcp.sync_server(_global_cfg("swap"))
    assert result["ok"] is True
    assert tool_registry.get("mcp__swap__echo") is None  # 旧工具已摘除
    assert tool_registry.get("mcp__swap__write") is not None


@pytest.mark.asyncio
async def test_collision_409_and_old_registration_preserved(fake_mcp):
    static_name = "mcp__collide__echo"
    tool_registry.register(
        name=static_name,
        description="static collision",
        parameters={"type": "object", "properties": {}},
        handler=lambda **_: None,
    )
    try:
        with pytest.raises(manager_mod.MCPToolCollisionError) as excinfo:
            await fake_mcp.sync_server(_global_cfg("collide"))
        assert static_name in excinfo.value.names
        # 旧注册（空）未被污染；静态工具仍在。
        assert fake_mcp._registered.get("collide") in (None, {})
        assert tool_registry.get(static_name) is not None
    finally:
        tool_registry.unregister(static_name)


@pytest.mark.asyncio
async def test_registration_failure_rolls_back_old_tools(fake_mcp, monkeypatch):
    await fake_mcp.sync_server(_global_cfg("rollback"))
    assert tool_registry.get("mcp__rollback__echo") is not None

    FakeConn.tools = [_descriptor("echo"), _descriptor("new_tool")]
    real_register = tool_registry.register

    def failing_register(**kwargs):
        if kwargs.get("name") == "mcp__rollback__new_tool":
            raise RuntimeError("registration exploded")
        return real_register(**kwargs)

    monkeypatch.setattr(tool_registry, "register", failing_register)
    with pytest.raises(RuntimeError):
        await fake_mcp.sync_server(_global_cfg("rollback"))
    monkeypatch.setattr(tool_registry, "register", real_register)
    # 回滚后旧工具仍在，新工具未残留；且旧工具应绑定回旧连接（不是被关闭的新连接）。
    entry = tool_registry.get("mcp__rollback__echo")
    assert entry is not None
    old_conn = fake_mcp._connections["rollback"]
    failed_new_conn = FakeConn.instances[-1]
    assert old_conn is not failed_new_conn
    result = await entry.handler()
    assert result.success
    assert old_conn.call_count == 1
    assert failed_new_conn.call_count == 0


@pytest.mark.asyncio
async def test_org_allowlist_filters_registration(fake_mcp):
    cfg = MCPServerConfig(
        name="allow",
        transport="http",
        enabled=True,
        url="https://example.com/mcp",
        organization_id=1,
        timeout=5,
        tool_allowlist=["echo"],
    )
    result = await fake_mcp.sync_server(cfg)
    assert result["tools"] == 1
    assert tool_registry.get("mcp__o1_allow__echo") is not None
    assert tool_registry.get("mcp__o1_allow__write") is None


@pytest.mark.asyncio
async def test_org_tools_are_tenant_scoped(fake_mcp):
    from app.agent.config import AgentConfig

    await fake_mcp.sync_server(
        MCPServerConfig(
            name="tenant",
            transport="http",
            enabled=True,
            url="https://example.com/mcp",
            organization_id=7,
            timeout=5,
        )
    )
    entry = tool_registry.get("mcp__o7_tenant__echo")
    assert entry is not None
    runtime.set_current_org_id(None)
    assert entry.is_enabled(AgentConfig()) is False  # 无组织上下文：fail closed
    runtime.set_current_org_id(7)
    assert entry.is_enabled(AgentConfig()) is True
    runtime.set_current_org_id(8)
    assert entry.is_enabled(AgentConfig()) is False


@pytest.mark.asyncio
async def test_global_server_org_policy_narrows_visibility(fake_mcp):
    from app.agent.config import AgentConfig

    await fake_mcp.sync_server(_global_cfg("global", server_id=11))
    fake_mcp.set_org_policy(1, 11, enabled=True, tool_allowlist=["echo"])
    runtime.set_current_org_id(1)
    assert tool_registry.get("mcp__global__echo").is_enabled(AgentConfig()) is True
    assert tool_registry.get("mcp__global__write").is_enabled(AgentConfig()) is False
    fake_mcp.set_org_policy(1, 11, enabled=False, tool_allowlist=None)
    assert tool_registry.get("mcp__global__echo").is_enabled(AgentConfig()) is False
    # 其它组织没有策略 → 平台默认可见。
    runtime.set_current_org_id(2)
    assert tool_registry.get("mcp__global__echo").is_enabled(AgentConfig()) is True


@pytest.mark.asyncio
async def test_dynamic_tool_risk_defaults_high_and_readonly_medium(fake_mcp):
    from app.agent.approval import requires_approval

    FakeConn.tools = [
        _descriptor("danger"),
        _descriptor("read", read_only=True),
    ]
    await fake_mcp.sync_server(_global_cfg("risk"))
    danger = tool_registry.get("mcp__risk__danger")
    read = tool_registry.get("mcp__risk__read")
    assert danger.risk_level == "high"
    assert requires_approval("risky", "mcp__risk__danger") is True
    assert read.risk_level == "medium"
    assert requires_approval("risky", "mcp__risk__read") is False


@pytest.mark.asyncio
async def test_audit_has_no_args_results_or_secrets(fake_mcp):
    captured: list[dict] = []

    async def sink(**kwargs):
        captured.append(kwargs)

    fake_mcp.set_audit_sink(sink)
    await fake_mcp.sync_server(_global_cfg("audit", server_id=3))
    entry = tool_registry.get("mcp__audit__echo")
    result = await entry.handler(secret_argument="super-secret-value")
    assert result.success is True
    await fake_mcp.flush_audit()
    assert captured, "审计未写入"
    record = captured[0]
    assert record["server_name"] == "audit"
    assert record["server_id"] == 3
    assert record["tool_name"] == "echo"
    assert record["status"] == "success"
    assert isinstance(record["latency_ms"], int)
    assert record["error_code"] is None
    dumped = repr(record)
    assert "super-secret-value" not in dumped
    assert "args" not in record and "result" not in record


@pytest.mark.asyncio
async def test_audit_records_timeout_error_code_only(fake_mcp):
    captured: list[dict] = []

    async def sink(**kwargs):
        captured.append(kwargs)

    fake_mcp.set_audit_sink(sink)
    await fake_mcp.sync_server(_global_cfg("auditerr"))
    FakeConn.call_error = MCPTimeoutError("secret detail should not leak")
    entry = tool_registry.get("mcp__auditerr__echo")
    result = await entry.handler(a=1)
    assert result.success is False and result.error.code == "timeout"
    await fake_mcp.flush_audit()
    record = captured[-1]
    assert record["status"] == "timeout"
    assert record["error_code"] == "timeout"
    assert "secret detail" not in repr(record)


@pytest.mark.asyncio
async def test_test_config_sanitizes_and_bounds(fake_mcp):
    FakeConn.tools = [
        _descriptor(
            "leaky",
            description="see https://internal.example/?token=leak " + "x" * 800,
        )
    ]
    outcome = await fake_mcp.test_config(_global_cfg("probe"))
    assert outcome["ok"] is True and outcome["tool_count"] == 1
    tool = outcome["tools"][0]
    assert "token=leak" not in tool["description"]
    assert len(tool["description"]) <= 500
    # 测试连接不污染运行时注册表。
    assert tool_registry.get("mcp__probe__leaky") is None


@pytest.mark.asyncio
async def test_reload_p95_under_two_seconds(fake_mcp):
    FakeConn.tools = [_descriptor(f"tool_{i}") for i in range(20)]
    await fake_mcp.sync_server(_global_cfg("perf"))
    samples: list[float] = []
    for _ in range(20):
        started = time.perf_counter()
        result = await fake_mcp.sync_server(_global_cfg("perf"))
        samples.append(time.perf_counter() - started)
        assert result["ok"] is True
    samples.sort()
    p95 = samples[max(0, int(len(samples) * 0.95) - 1)]
    assert p95 < 2.0, f"reload P95={p95:.3f}s 超过 2s"


@pytest.mark.asyncio
async def test_disabled_sync_removes_tools(fake_mcp):
    await fake_mcp.sync_server(_global_cfg("toggle"))
    assert tool_registry.get("mcp__toggle__echo") is not None
    cfg = _global_cfg("toggle", enabled=False)
    result = await fake_mcp.sync_server(cfg)
    assert result["state"] == "disabled"
    assert tool_registry.get("mcp__toggle__echo") is None
    assert "toggle" not in fake_mcp._connections


def test_tool_descriptor_annotation_parsing():
    class Annotations:
        read_only_hint = True

    huge_schema = {
        "type": "object",
        "properties": {f"p{i}": {"type": "string"} for i in range(2000)},
    }

    class Tool:
        name = "read"
        description = "desc"
        input_schema = huge_schema
        output_schema = huge_schema
        annotations = Annotations()

    desc = manager_mod.MCPServerConnection._to_descriptor(Tool())
    assert desc.read_only is True
    # N3：远端 schema 必须有界，不能原样进入注册表/模型上下文。
    assert desc.input_schema.get("x-truncated") is True
    assert desc.output_schema is not None
    assert desc.output_schema.get("x-truncated") is True

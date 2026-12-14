"""Unit tests for tool input/output JSON Schema validation."""

import asyncio

import pytest

from app.agent.registry import ToolRegistry
from app.agent.schema_validation import prepare_arguments, validate_against_schema


def test_valid_object_passes():
    ok, _ = validate_against_schema(
        {"name": "DocMind", "count": 3},
        {
            "type": "object",
            "properties": {
                "name": {"type": "string", "minLength": 1},
                "count": {"type": "integer"},
            },
            "required": ["name"],
        },
    )
    assert ok is True


def test_missing_required_property_fails():
    ok, reason = validate_against_schema(
        {"count": 3},
        {
            "type": "object",
            "properties": {"name": {"type": "string"}},
            "required": ["name"],
        },
    )
    assert ok is False
    assert "missing required property" in reason


def test_type_mismatch_fails():
    ok, reason = validate_against_schema(
        "hello",
        {"type": "integer"},
    )
    assert ok is False
    assert "expected type" in reason


def test_array_items_validation():
    ok, reason = validate_against_schema(
        [1, 2, "x"],
        {"type": "array", "items": {"type": "integer"}},
    )
    assert ok is False
    assert "item 2" in reason


def test_enum_and_additional_properties():
    ok, reason = validate_against_schema(
        {"status": "unknown", "extra": 1},
        {
            "type": "object",
            "properties": {"status": {"type": "string", "enum": ["ok", "error"]}},
            "additionalProperties": False,
        },
    )
    assert ok is False
    assert "unexpected properties" in reason or "enum" in reason


@pytest.mark.asyncio
async def test_registry_rejects_output_schema_mismatch():
    registry = ToolRegistry()

    async def dummy_handler(value: int, **_ctx):
        return {"value": value}

    registry.register(
        name="test_tool",
        description="test",
        parameters={"type": "object", "properties": {"value": {"type": "integer"}}},
        handler=dummy_handler,
        output_schema={
            "type": "object",
            "properties": {"value": {"type": "string"}},
            "required": ["value"],
        },
    )

    result = await registry.execute_detailed("test_tool", {"value": 1})

    assert result.success is False
    assert result.error is not None
    assert result.error.code == "validation_error"


# ── 批次八十二：工具入参 schema / defaults / 结构化错误 ────────────────────


def _object_schema(properties: dict, *, required: list[str] | None = None) -> dict:
    return {
        "type": "object",
        "properties": properties,
        "required": required or [],
        "additionalProperties": False,
    }


@pytest.mark.parametrize(
    ("schema", "value", "expected_code", "expected_path"),
    [
        (
            _object_schema({"payload": {"type": "string"}}, required=["payload"]),
            {},
            "missing_required",
            "$.payload",
        ),
        (
            _object_schema({"payload": {"type": "string"}}, required=["payload"]),
            {"payload": 1},
            "type_mismatch",
            "$.payload",
        ),
        (
            _object_schema({"payload": {"type": "string", "enum": ["abc"]}}),
            {"payload": "x"},
            "enum_mismatch",
            "$.payload",
        ),
        (
            _object_schema({"payload": {"type": "string", "minLength": 3}}),
            {"payload": "ab"},
            "string_too_short",
            "$.payload",
        ),
        (
            _object_schema({"payload": {"type": "string", "maxLength": 3}}),
            {"payload": "abcd"},
            "string_too_long",
            "$.payload",
        ),
        (
            _object_schema({"payload": {"type": "string", "pattern": "^a"}}),
            {"payload": "bbb"},
            "pattern_mismatch",
            "$.payload",
        ),
        (
            _object_schema({"payload": {"type": "array", "items": {"type": "integer"}}}),
            {"payload": [1, "x"]},
            "type_mismatch",
            "$.payload[1]",
        ),
        (
            _object_schema({"payload": {"type": "string"}}),
            {"payload": "ok", "extra": 1},
            "unexpected_property",
            "$.extra",
        ),
    ],
)
def test_prepare_arguments_reports_structured_paths(schema, value, expected_code, expected_path):
    prepared = prepare_arguments(value, schema)
    assert prepared.errors, "该输入必须被拒绝"
    assert prepared.errors[0].code == expected_code, prepared.error_dicts()
    assert expected_path in {issue.path for issue in prepared.errors}


def test_prepare_arguments_supports_refs_defaults_and_additional_props():
    schema = {
        "type": "object",
        "$defs": {
            "tag": {
                "type": "object",
                "properties": {"name": {"type": "string", "minLength": 1}},
                "required": ["name"],
                "additionalProperties": False,
            }
        },
        "properties": {
            "tags": {"type": "array", "items": {"$ref": "#/$defs/tag"}},
            "limit": {"type": "integer", "minimum": 1, "default": 3},
        },
        "additionalProperties": False,
    }
    original = {"tags": [{"name": "a"}]}
    prepared = prepare_arguments(original, schema)
    assert prepared.ok, prepared.error_dicts()
    assert prepared.value == {"tags": [{"name": "a"}], "limit": 3}
    assert original == {"tags": [{"name": "a"}]}, "prepare 不得改写调用方参数"

    bad = prepare_arguments({"tags": [{"name": "", "unknown": 1}]}, schema)
    assert not bad.ok
    paths = {issue.path for issue in bad.errors}
    assert "$.tags[0].name" in paths
    assert "$.tags[0].unknown" in paths


def _sample_for_schema(schema: dict) -> object:
    """Create a minimally valid value for a (sub)schema (test helper only)."""

    if not isinstance(schema, dict):
        return None
    enum = schema.get("enum")
    if isinstance(enum, list) and enum:
        return enum[0]
    if "default" in schema:
        return schema["default"]
    expected = schema.get("type")
    if isinstance(expected, list):
        expected = next((item for item in expected if item != "null"), "null")
    if expected == "object" or "properties" in schema:
        properties = schema.get("properties") if isinstance(schema.get("properties"), dict) else {}
        return {
            name: _sample_for_schema(properties.get(name, {}))
            for name in schema.get("required", [])
            if name in properties
        }
    if expected == "array":
        items = schema.get("items")
        count = int(schema.get("minItems", 1) or 1)
        if isinstance(items, list):
            return [_sample_for_schema(item) for item in items]
        return [_sample_for_schema(items or {}) for _ in range(count)]
    if expected == "integer":
        minimum = schema.get("minimum", 1)
        return int(minimum if isinstance(minimum, (int, float)) else 1)
    if expected == "number":
        minimum = schema.get("minimum", 1.0)
        return float(minimum if isinstance(minimum, (int, float)) else 1.0)
    if expected == "boolean":
        return True
    if expected == "null":
        return None
    length = int(schema.get("minLength", 1) or 0)
    return "x" * max(1, length)


def test_all_registered_tool_schemas_are_object_schemas():
    import app.agent.service  # noqa: F401 — 注册 core tools
    from app.agent.registry import tool_registry

    tools = tool_registry.list_tools(include_hidden=True)
    assert tools, "注册表为空（工具模块未被导入）"
    for entry in tools:
        schema = entry.parameters
        assert isinstance(schema, dict), f"{entry.name}: parameters 必须是 dict"
        assert schema.get("type") == "object", f"{entry.name}: 必须声明 object schema"
        properties = schema.get("properties", {})
        assert isinstance(properties, dict), f"{entry.name}: properties 必须是 dict"
        required = schema.get("required", [])
        assert isinstance(required, list), f"{entry.name}: required 必须是 list"
        assert set(required) <= set(properties), (
            f"{entry.name}: required 含未声明属性 {set(required) - set(properties)}"
        )


def test_all_registered_tools_accept_generated_valid_arguments():
    import app.agent.service  # noqa: F401 — 注册 core tools
    from app.agent.registry import tool_registry

    for entry in tool_registry.list_tools(include_hidden=True):
        sample = _sample_for_schema(entry.parameters)
        assert isinstance(sample, dict)
        prepared = tool_registry.prepare_tool_call(entry.name, sample)
        assert prepared.errors == (), f"{entry.name}: 合法样例被拒绝 {prepared.error_dicts()}"


@pytest.mark.asyncio
async def test_registry_rejects_invalid_arguments_without_calling_handler():
    registry = ToolRegistry()
    calls: list[dict] = []

    async def handler(payload: str, **_ctx):
        calls.append({"payload": payload})
        return "ok"

    registry.register(
        name="strict_tool",
        description="strict",
        parameters={
            "type": "object",
            "properties": {"payload": {"type": "string", "minLength": 2}},
            "required": ["payload"],
            "additionalProperties": False,
        },
        handler=handler,
    )

    result = await registry.execute_detailed("strict_tool", {"payload": "x"})
    assert result.success is False
    assert result.error is not None and result.error.code == "invalid_arguments"
    assert calls == [], "校验失败不得执行 handler"
    assert result.error.raw["errors"][0]["path"] == "$.payload"

    missing = await registry.execute_detailed("strict_tool", {})
    assert missing.error.code == "invalid_arguments"
    assert calls == []


@pytest.mark.asyncio
async def test_registry_applies_schema_and_alias_defaults():
    import app.agent.service  # noqa: F401 — 注册真实工具
    from app.agent.registry import tool_registry

    prepared = tool_registry.prepare_tool_call("calculate", {"expression": "1+1"})
    assert prepared.ok
    assert prepared.name == "utility"
    assert prepared.arguments["operation"] == "calculate"
    assert prepared.arguments["expression"] == "1+1"
    assert prepared.arguments["output_format"] == "json"
    assert prepared.arguments["input_format"] == "auto"

    prepared_search = tool_registry.prepare_tool_call("search_knowledge_base", {"query": "q"})
    assert prepared_search.ok
    assert prepared_search.arguments["mode"] == "hybrid"
    assert prepared_search.arguments["top_k"] == 5


@pytest.mark.asyncio
async def test_registry_handler_exception_is_sanitized_structured_failure():
    registry = ToolRegistry()

    async def boom(**_ctx):
        raise RuntimeError("secret-detail-DO-NOT-LEAK")

    registry.register(
        name="boom_tool",
        description="boom",
        parameters={"type": "object", "properties": {}},
        handler=boom,
    )
    result = await registry.execute_detailed("boom_tool", {})
    assert result.success is False
    assert result.error is not None and result.error.code == "unknown"
    assert "secret-detail-DO-NOT-LEAK" not in result.error.message
    assert "Traceback" not in str(result)
    assert "RuntimeError" in result.error.message


@pytest.mark.asyncio
async def test_registry_timeout_cancels_handler_without_background_leak():
    registry = ToolRegistry()
    cancelled = asyncio.Event()

    async def slow(**_ctx):
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            cancelled.set()
            raise
        return "late"

    registry.register(
        name="slow_tool",
        description="slow",
        parameters={"type": "object", "properties": {}},
        handler=slow,
        timeout=1.0,
    )
    result = await registry.execute_detailed("slow_tool", {})
    assert result.success is False
    assert result.error is not None and result.error.code == "timeout"
    # 硬超时路径不再等待取消完成；取消信号会在下一次事件循环被投递。
    await asyncio.wait_for(cancelled.wait(), timeout=1.0)
    assert "Traceback" not in str(result)


@pytest.mark.asyncio
async def test_registry_timeout_is_hard_bound_when_handler_swallows_cancel():
    """handler 吞掉 CancelledError 也不得越过超时上限（硬超时，不无限等待）。"""
    registry = ToolRegistry()
    release = asyncio.Event()
    finished = asyncio.Event()

    async def stubborn(**_ctx):
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            # 吞掉取消：旧实现会在 wait_for 里一直等这个协程结束。
            await release.wait()
        finished.set()
        return "late"

    registry.register(
        name="stubborn_tool",
        description="stubborn",
        parameters={"type": "object", "properties": {}},
        handler=stubborn,
        timeout=1.0,
    )
    start = asyncio.get_running_loop().time()
    result = await registry.execute_detailed("stubborn_tool", {})
    elapsed = asyncio.get_running_loop().time() - start
    assert result.success is False
    assert result.error is not None and result.error.code == "timeout"
    assert elapsed < 2.5, f"硬超时未生效，耗时 {elapsed:.2f}s"
    release.set()
    await asyncio.wait_for(finished.wait(), timeout=1.0)


def test_mutating_tool_semantics_match_recovery_and_approval():
    import app.agent.service  # noqa: F401 — 注册 core tools
    from app.agent import approval
    from app.agent.registry import tool_registry
    from app.agent.tool_observation import tool_allows_model_recovery

    for name in ("execute_python", "workspace", "terminal_send"):
        entry = tool_registry.get(name)
        assert entry is not None, name
        assert entry.semantic.get("type") == "mutating", f"{name} 必须声明 mutating"
        assert entry.semantic.get("idempotent") is False, f"{name} 不得声明幂等"
        assert tool_allows_model_recovery(name) is False
    # SELECT-only 仍是 read_only，但重放并非无成本/无竞争：不得自动恢复。
    sql_entry = tool_registry.get("execute_sql")
    assert sql_entry is not None
    assert sql_entry.semantic.get("type") == "read_only"
    assert sql_entry.semantic.get("idempotent") is False
    assert tool_allows_model_recovery("execute_sql") is False
    assert approval.tool_risk_level("execute_python") == "high"
    assert approval.tool_risk_level("execute_sql") == "high"


def test_invalid_arguments_classification_matches_tool_risk():
    """复审：invalid_arguments 与 fatal policy 一致——确定性失败，不声称可恢复。"""
    import app.agent.service  # noqa: F401 — 注册 core tools
    from app.agent.retry_policy import get_policy
    from app.agent.tool_observation import classify_tool_failure

    for tool_name in ("search_knowledge_base", "execute_python"):
        failure = classify_tool_failure(tool_name, "invalid_arguments")
        assert failure.recoverable_by_model is False, tool_name
        assert failure.runner_retry_type == "invalid_arguments"
        assert failure.recommended_next_action == "do_not_retry"
    assert get_policy("invalid_arguments").retryable is False


# ── 批次八十二复审：validator 边界 / 硬超时 ────────────────────────────────


def test_deep_recursive_ref_arguments_fail_closed():
    """深递归 $ref + 深参数：必须返回 invalid_arguments，不得 RecursionError 逃逸。"""
    schema = {
        "type": "object",
        "properties": {"node": {"$ref": "#/$defs/node"}},
        "$defs": {
            "node": {
                "type": "object",
                "properties": {"child": {"$ref": "#/$defs/node"}},
            }
        },
    }
    deep: dict = {}
    cursor = deep
    for _ in range(200):
        cursor["child"] = {}
        cursor = cursor["child"]
    prepared = prepare_arguments({"node": deep}, schema)
    assert not prepared.ok
    assert any(issue.code == "max_depth_exceeded" for issue in prepared.errors), (
        prepared.error_dicts()
    )


def test_cyclic_and_unresolvable_refs_fail_closed():
    cyclic = {
        "$ref": "#/$defs/a",
        "$defs": {"a": {"$ref": "#/$defs/a"}},
    }
    prepared = prepare_arguments({}, cyclic)
    assert not prepared.ok
    assert prepared.errors[0].code == "schema_error"

    missing = {"type": "object", "properties": {"x": {"$ref": "#/$defs/nope"}}}
    prepared_missing = prepare_arguments({"x": 1}, missing)
    assert not prepared_missing.ok
    assert any(issue.code == "schema_error" for issue in prepared_missing.errors)


def test_enum_is_type_aware_for_bool_vs_int():
    schema = {"type": "object", "properties": {"n": {"enum": [0, 1]}}}
    bad = prepare_arguments({"n": True}, schema)
    assert not bad.ok and bad.errors[0].code == "enum_mismatch"
    assert prepare_arguments({"n": 1}, schema).ok


def test_defaults_apply_through_combinators():
    all_of = {
        "type": "object",
        "allOf": [{"properties": {"a": {"type": "integer", "default": 1}}}],
    }
    prepared_all = prepare_arguments({}, all_of)
    assert prepared_all.ok, prepared_all.error_dicts()
    assert prepared_all.value == {"a": 1}

    one_of = {
        "type": "object",
        "oneOf": [
            {"type": "object", "properties": {"s": {"type": "string", "default": "x"}}},
            {"type": "array", "items": {"type": "string"}},
        ],
    }
    prepared_one = prepare_arguments({}, one_of)
    assert prepared_one.ok, prepared_one.error_dicts()
    assert prepared_one.value == {"s": "x"}

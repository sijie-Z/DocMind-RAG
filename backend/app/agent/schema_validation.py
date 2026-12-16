"""Lightweight JSON Schema validation for DocMind tool inputs and outputs.

The validator intentionally stays dependency-free and covers the JSON Schema
subset actually declared by the built-in tools plus the MCP ``inputSchema``
surface:

* ``type`` (single value or list), ``required``, ``properties``,
  ``additionalProperties`` (bool or schema), ``enum`` / ``const``
* ``minimum`` / ``maximum`` (plus ``min`` / ``max`` aliases),
  ``minLength`` / ``maxLength``, ``pattern``
* ``items`` (schema or tuple form), ``minItems`` / ``maxItems``,
  ``minProperties`` / ``maxProperties``
* ``allOf`` / ``anyOf`` / ``oneOf`` and local ``$ref`` pointers
  (``#/$defs/...`` / ``#/definitions/...`` / arbitrary local JSON pointer)

Two public entry points:

``validate_against_schema(value, schema) -> (ok, reason)``
    Legacy string-only contract, kept for tool *output* validation and MCP.
    Reason wording is preserved for existing consumers.

``prepare_arguments(value, schema) -> ArgumentPreparation``
    Tool *input* validation. Returns a deep-copied value with schema
    ``default`` values applied (recursively) plus structured, path-aware
    errors. Validation never mutates the caller's dict and never executes the
    tool handler.
"""

from __future__ import annotations

import copy
import re
from dataclasses import dataclass, field
from typing import Any

_UNSET = object()
_UNRESOLVED = object()
# 深度上限：明确 fail-closed，避免恶意/异常深参数触发 RecursionError 逃逸。
_MAX_VALIDATION_DEPTH = 64
# V4-H2：单次校验最多访问的 schema 节点数 + _is_valid 记忆化，防止嵌套
# anyOf/oneOf + 本地 $ref 造成指数放大把同步事件循环冻结。超限 fail-closed
# 为 schema_error，绝不把"校验不了"当成"通过"。
_MAX_VALIDATION_NODES = 10_000


class _ValidationBudgetExceeded(Exception):
    """Internal signal: schema traversal exceeded the node budget."""


class _ValidationContext:
    __slots__ = ("nodes", "memo")

    def __init__(self) -> None:
        self.nodes = 0
        # (id(value), id(schema), frozenset(ref_stack)) -> validity result
        self.memo: dict[tuple[int, int, frozenset[str]], bool] = {}

    def tick(self) -> None:
        self.nodes += 1
        if self.nodes > _MAX_VALIDATION_NODES:
            raise _ValidationBudgetExceeded


@dataclass(frozen=True)
class SchemaIssue:
    """One structured schema violation (JSONPath-ish location + reason)."""

    path: str
    reason: str
    code: str = "schema_violation"

    def to_dict(self) -> dict[str, str]:
        return {"path": self.path, "reason": self.reason, "code": self.code}


@dataclass
class ArgumentPreparation:
    """Result of default application + validation for tool arguments."""

    value: Any
    errors: list[SchemaIssue] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.errors

    def error_dicts(self) -> list[dict[str, str]]:
        return [issue.to_dict() for issue in self.errors]

    def summary(self, *, limit: int = 3) -> str:
        """Compact human-readable summary (paths only, values never included)."""

        parts = [f"{issue.path}: {issue.reason}" for issue in self.errors[:limit]]
        extra = len(self.errors) - limit
        if extra > 0:
            parts.append(f"... 另有 {extra} 处")
        return "; ".join(parts)


def prepare_arguments(value: Any, schema: dict[str, Any] | None) -> ArgumentPreparation:
    """Apply schema defaults to a copy of ``value`` and validate it.

    The input is never mutated: callers doing approval / ledger work keep the
    exact dict they captured. Non-dict values are copied as-is and validated
    (tool callers normally reject non-object arguments before this point).
    """

    normalized = _safe_copy(value)
    if not isinstance(schema, dict):
        return ArgumentPreparation(value=normalized)
    errors: list[SchemaIssue] = []
    apply_ctx = _ValidationContext()
    try:
        normalized = _apply_defaults(normalized, schema, "$", schema, apply_ctx)
    except _ValidationBudgetExceeded:
        errors.append(SchemaIssue("$", "schema validation budget exceeded", "schema_error"))
        return ArgumentPreparation(value=normalized, errors=errors)
    except RecursionError:
        # 深参数/深 schema：默认值应用超限不致命，校验阶段会给出结构化错误。
        pass
    except Exception:  # noqa: BLE001 — schema quirks must not crash the call path
        pass
    validate_ctx = _ValidationContext()
    try:
        _validate_value(normalized, schema, "$", schema, errors, set(), 0, validate_ctx)
    except _ValidationBudgetExceeded:
        errors.append(SchemaIssue("$", "schema validation budget exceeded", "schema_error"))
    except RecursionError:
        errors.append(SchemaIssue("$", "argument nesting too deep", "max_depth_exceeded"))
    except Exception:  # noqa: BLE001 — validator failure must fail closed, not escape
        errors.append(SchemaIssue("$", "schema validation failed", "schema_error"))
    return ArgumentPreparation(value=normalized, errors=errors)


def validate_against_schema(value: Any, schema: dict[str, Any]) -> tuple[bool, str]:
    """Validate ``value`` against a JSON Schema subset.

    Returns ``(True, "")`` on success or ``(False, reason)`` on failure. The
    reason string is the legacy contract (``"missing required property ..."``,
    ``"expected type ..."``, ``"item N: ..."``) used by output validation and
    MCP error mapping.
    """

    if not isinstance(schema, dict):
        return True, ""
    errors: list[SchemaIssue] = []
    ctx = _ValidationContext()
    try:
        _validate_value(value, schema, "$", schema, errors, set(), 0, ctx)
    except _ValidationBudgetExceeded:
        return False, "schema validation budget exceeded"
    except RecursionError:
        return False, "argument nesting too deep"
    except Exception:  # noqa: BLE001 — output validation is fail-closed too
        return False, "schema validation failed"
    if not errors:
        return True, ""
    return False, _legacy_reason(errors[0])


# ──────────────────────────────────────────────────────────────────────────────
# Default application
# ──────────────────────────────────────────────────────────────────────────────


def _safe_copy(value: Any) -> Any:
    try:
        return copy.deepcopy(value)
    except Exception:  # noqa: BLE001 — defensive: fall back to shallow dict copy
        if isinstance(value, dict):
            return dict(value)
        if isinstance(value, list):
            return list(value)
        return value


def _apply_defaults(
    value: Any,
    schema: Any,
    path: str,
    root: dict[str, Any],
    ctx: _ValidationContext | None = None,
) -> Any:
    if ctx is None:
        ctx = _ValidationContext()
    ctx.tick()
    schema = _resolve_ref(schema, root)
    if schema is _UNRESOLVED or not isinstance(schema, dict):
        return value

    # 组合器：allOf 全部应用；anyOf/oneOf 仅在恰好一个分支与当前值类型
    # 匹配时应用（避免凭空给互斥分支注入 default）。
    all_of = schema.get("allOf")
    if isinstance(all_of, list):
        for branch in all_of:
            value = _apply_defaults(value, branch, path, root, ctx)
    for keyword in ("anyOf", "oneOf"):
        branches = schema.get(keyword)
        if isinstance(branches, list):
            branch = _select_default_branch(value, branches, root, ctx)
            if branch is not None:
                value = _apply_defaults(value, branch, path, root, ctx)

    if isinstance(value, dict):
        properties = schema.get("properties")
        if isinstance(properties, dict):
            for name, prop_schema in properties.items():
                prop_schema = _resolve_ref(prop_schema, root)
                if prop_schema is _UNRESOLVED:
                    continue
                if name in value:
                    value[name] = _apply_defaults(
                        value[name], prop_schema, _child_path(path, name), root, ctx
                    )
                elif isinstance(prop_schema, dict) and "default" in prop_schema:
                    value[name] = _apply_defaults(
                        _safe_copy(prop_schema["default"]),
                        prop_schema,
                        _child_path(path, name),
                        root,
                        ctx,
                    )
        additional = schema.get("additionalProperties")
        if isinstance(additional, dict):
            known = set(properties) if isinstance(properties, dict) else set()
            for name in list(value):
                if name not in known:
                    value[name] = _apply_defaults(
                        value[name], additional, _child_path(path, name), root, ctx
                    )
    elif isinstance(value, list):
        items = schema.get("items")
        if isinstance(items, dict):
            for index, item in enumerate(value):
                value[index] = _apply_defaults(item, items, f"{path}[{index}]", root, ctx)
        elif isinstance(items, list):
            for index, item_schema in enumerate(items):
                if index < len(value):
                    value[index] = _apply_defaults(
                        value[index], item_schema, f"{path}[{index}]", root, ctx
                    )
    return value


def _select_default_branch(
    value: Any,
    branches: list[Any],
    root: dict[str, Any],
    ctx: _ValidationContext | None = None,
) -> Any | None:
    """Return the single branch whose declared type matches ``value`` (or None)."""

    if ctx is None:
        ctx = _ValidationContext()
    candidates: list[Any] = []
    for branch in branches:
        ctx.tick()
        resolved = _resolve_ref(branch, root)
        if resolved is _UNRESOLVED or not isinstance(resolved, dict):
            continue
        expected = resolved.get("type")
        if expected is None:
            candidates.append(resolved)
            continue
        allowed = expected if isinstance(expected, list) else [expected]
        if any(_matches_type(value, item) for item in allowed):
            candidates.append(resolved)
    return candidates[0] if len(candidates) == 1 else None


# ──────────────────────────────────────────────────────────────────────────────
# Validation core
# ──────────────────────────────────────────────────────────────────────────────


def _validate_value(
    value: Any,
    schema: Any,
    path: str,
    root: dict[str, Any],
    errors: list[SchemaIssue],
    ref_stack: set[str],
    depth: int = 0,
    ctx: _ValidationContext | None = None,
) -> None:
    if ctx is None:
        ctx = _ValidationContext()
    if depth > _MAX_VALIDATION_DEPTH:
        errors.append(SchemaIssue(path, "argument nesting too deep", "max_depth_exceeded"))
        return
    ctx.tick()
    schema = _resolve_ref(schema, root, ref_stack)
    if schema is _UNRESOLVED:
        # 不可解析的 $ref：fail-closed，绝不把"校验不了"当成"通过"。
        errors.append(SchemaIssue(path, "unresolvable $ref in schema", "schema_error"))
        return
    if not isinstance(schema, dict):
        return

    # ── Boolean/combinator schemas ──
    if "allOf" in schema and isinstance(schema["allOf"], list):
        for option in schema["allOf"]:
            _validate_value(value, option, path, root, errors, ref_stack, depth + 1, ctx)

    if "anyOf" in schema and isinstance(schema["anyOf"], list):
        if not any(
            _is_valid(value, option, root, ref_stack, depth + 1, ctx) for option in schema["anyOf"]
        ):
            errors.append(SchemaIssue(path, "value does not match anyOf", "anyof_mismatch"))
            return

    if "oneOf" in schema and isinstance(schema["oneOf"], list):
        matches = 0
        for option in schema["oneOf"]:
            if _is_valid(value, option, root, ref_stack, depth + 1, ctx):
                matches += 1
        if matches != 1:
            errors.append(
                SchemaIssue(
                    path,
                    f"value matches {matches} oneOf branches (expected exactly 1)",
                    "oneof_mismatch",
                )
            )
            return

    expected = schema.get("type")
    if expected is not None:
        allowed_types = expected if isinstance(expected, list) else [expected]
        if not any(_matches_type(value, item) for item in allowed_types):
            errors.append(
                SchemaIssue(
                    path,
                    f"expected type '{_format_types(allowed_types)}', got {type(value).__name__}",
                    "type_mismatch",
                )
            )
            return

    if "enum" in schema and isinstance(schema["enum"], list):
        if not any(_json_equal(value, option) for option in schema["enum"]):
            # 不回显实际参数值（可能含查询正文/密钥），只报告违反的 schema 位置。
            errors.append(SchemaIssue(path, "value not in enum", "enum_mismatch"))

    if "const" in schema and not _json_equal(value, schema["const"]):
        errors.append(SchemaIssue(path, "value does not equal const", "const_mismatch"))

    if isinstance(value, str):
        _validate_string(value, schema, path, errors)
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        _validate_number(value, schema, path, errors)
    if isinstance(value, dict):
        _validate_object(value, schema, path, root, errors, ref_stack, depth, ctx)
    if isinstance(value, list):
        _validate_array(value, schema, path, root, errors, ref_stack, depth, ctx)


def _validate_string(
    value: str, schema: dict[str, Any], path: str, errors: list[SchemaIssue]
) -> None:
    if "minLength" in schema and len(value) < schema["minLength"]:
        errors.append(
            SchemaIssue(
                path,
                f"string shorter than minLength={schema['minLength']}",
                "string_too_short",
            )
        )
    if "maxLength" in schema and len(value) > schema["maxLength"]:
        errors.append(
            SchemaIssue(
                path,
                f"string longer than maxLength={schema['maxLength']}",
                "string_too_long",
            )
        )
    pattern = schema.get("pattern")
    if isinstance(pattern, str):
        try:
            matched = re.search(pattern, value) is not None
        except re.error:
            errors.append(SchemaIssue(path, f"invalid schema pattern {pattern!r}", "schema_error"))
        else:
            if not matched:
                errors.append(
                    SchemaIssue(
                        path,
                        f"string does not match pattern {pattern!r}",
                        "pattern_mismatch",
                    )
                )


def _validate_number(
    value: int | float, schema: dict[str, Any], path: str, errors: list[SchemaIssue]
) -> None:
    minimum = schema.get("minimum", schema.get("min", _UNSET))
    maximum = schema.get("maximum", schema.get("max", _UNSET))
    if minimum is not _UNSET and isinstance(minimum, (int, float)) and value < minimum:
        errors.append(SchemaIssue(path, f"value below minimum={minimum}", "below_minimum"))
    if maximum is not _UNSET and isinstance(maximum, (int, float)) and value > maximum:
        errors.append(SchemaIssue(path, f"value above maximum={maximum}", "above_maximum"))
    exclusive_minimum = schema.get("exclusiveMinimum")
    if isinstance(exclusive_minimum, (int, float)) and value <= exclusive_minimum:
        errors.append(
            SchemaIssue(
                path,
                f"value not greater than exclusiveMinimum={exclusive_minimum}",
                "below_exclusive_minimum",
            )
        )
    exclusive_maximum = schema.get("exclusiveMaximum")
    if isinstance(exclusive_maximum, (int, float)) and value >= exclusive_maximum:
        errors.append(
            SchemaIssue(
                path,
                f"value not less than exclusiveMaximum={exclusive_maximum}",
                "above_exclusive_maximum",
            )
        )


def _validate_object(
    value: dict[str, Any],
    schema: dict[str, Any],
    path: str,
    root: dict[str, Any],
    errors: list[SchemaIssue],
    ref_stack: set[str],
    depth: int,
    ctx: _ValidationContext,
) -> None:
    required = schema.get("required")
    if isinstance(required, list):
        for name in required:
            if isinstance(name, str) and name not in value:
                errors.append(
                    SchemaIssue(
                        _child_path(path, name),
                        f"missing required property '{name}'",
                        "missing_required",
                    )
                )

    properties = schema.get("properties")
    known = set(properties) if isinstance(properties, dict) else set()
    additional = schema.get("additionalProperties")
    if additional is False:
        for name in value:
            if name not in known:
                errors.append(
                    SchemaIssue(
                        _child_path(path, name),
                        f"unexpected properties: {name}",
                        "unexpected_property",
                    )
                )
    elif isinstance(additional, dict):
        for name, item in value.items():
            if name not in known:
                _validate_value(
                    item,
                    additional,
                    _child_path(path, name),
                    root,
                    errors,
                    ref_stack,
                    depth + 1,
                    ctx,
                )

    if isinstance(properties, dict):
        for name, prop_schema in properties.items():
            if name in value:
                _validate_value(
                    value[name],
                    prop_schema,
                    _child_path(path, name),
                    root,
                    errors,
                    ref_stack,
                    depth + 1,
                    ctx,
                )

    if "minProperties" in schema and len(value) < schema["minProperties"]:
        errors.append(
            SchemaIssue(
                path,
                f"object has fewer than minProperties={schema['minProperties']}",
                "object_too_small",
            )
        )
    if "maxProperties" in schema and len(value) > schema["maxProperties"]:
        errors.append(
            SchemaIssue(
                path,
                f"object has more than maxProperties={schema['maxProperties']}",
                "object_too_large",
            )
        )


def _validate_array(
    value: list[Any],
    schema: dict[str, Any],
    path: str,
    root: dict[str, Any],
    errors: list[SchemaIssue],
    ref_stack: set[str],
    depth: int,
    ctx: _ValidationContext,
) -> None:
    if "minItems" in schema and len(value) < schema["minItems"]:
        errors.append(
            SchemaIssue(
                path,
                f"array shorter than minItems={schema['minItems']}",
                "array_too_short",
            )
        )
    if "maxItems" in schema and len(value) > schema["maxItems"]:
        errors.append(
            SchemaIssue(
                path,
                f"array longer than maxItems={schema['maxItems']}",
                "array_too_long",
            )
        )
    items = schema.get("items")
    if isinstance(items, dict):
        for index, item in enumerate(value):
            _validate_value(
                item, items, f"{path}[{index}]", root, errors, ref_stack, depth + 1, ctx
            )
    elif isinstance(items, list):
        for index, item_schema in enumerate(items):
            if index < len(value):
                _validate_value(
                    value[index],
                    item_schema,
                    f"{path}[{index}]",
                    root,
                    errors,
                    ref_stack,
                    depth + 1,
                    ctx,
                )


# ──────────────────────────────────────────────────────────────────────────────
# Helpers
# ──────────────────────────────────────────────────────────────────────────────


def _is_valid(
    value: Any,
    schema: Any,
    root: dict[str, Any],
    ref_stack: set[str],
    depth: int = 0,
    ctx: _ValidationContext | None = None,
) -> bool:
    if ctx is None:
        ctx = _ValidationContext()
    key = (id(value), id(schema), frozenset(ref_stack))
    cached = ctx.memo.get(key)
    if cached is not None:
        return cached
    probe: list[SchemaIssue] = []
    _validate_value(value, schema, "$", root, probe, set(ref_stack), depth, ctx)
    result = not probe
    ctx.memo[key] = result
    return result


def _resolve_ref(schema: Any, root: dict[str, Any], ref_stack: set[str] | None = None) -> Any:
    """Resolve one local ``$ref``; unresolved/cyclic refs fail closed upstream."""

    if not isinstance(schema, dict):
        return schema
    ref = schema.get("$ref")
    if not isinstance(ref, str) or not ref.startswith("#"):
        return schema
    stack = ref_stack if ref_stack is not None else set()
    if ref in stack:
        return _UNRESOLVED
    target = _resolve_pointer(root, ref[1:])
    if target is None:
        return _UNRESOLVED
    stack = set(stack)
    stack.add(ref)
    merged = _resolve_ref(target, root, stack)
    if merged is _UNRESOLVED:
        return _UNRESOLVED
    if isinstance(merged, dict) and len(schema) > 1:
        # draft-07 ignores siblings; merging keeps our own annotations useful.
        merged = {**merged, **{k: v for k, v in schema.items() if k != "$ref"}}
    return merged


def _resolve_pointer(root: Any, pointer: str) -> Any:
    if pointer in ("", "/"):
        return root
    node = root
    for raw_part in pointer.lstrip("/").split("/"):
        part = raw_part.replace("~1", "/").replace("~0", "~")
        if isinstance(node, dict) and part in node:
            node = node[part]
        elif isinstance(node, list) and part.isdigit() and int(part) < len(node):
            node = node[int(part)]
        else:
            return None
    return node


def _matches_type(value: Any, expected: Any) -> bool:
    if not isinstance(expected, str):
        return True
    if expected == "object":
        return isinstance(value, dict)
    if expected == "array":
        return isinstance(value, list)
    if expected == "string":
        return isinstance(value, str)
    if expected == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if expected == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if expected == "boolean":
        return isinstance(value, bool)
    if expected == "null":
        return value is None
    # Unknown type keyword: do not reject data (forward compatibility).
    return True


def _json_equal(left: Any, right: Any) -> bool:
    """Type-aware equality (``True == 1`` must not satisfy ``enum: [1]``)."""

    if isinstance(left, bool) or isinstance(right, bool):
        return isinstance(left, bool) and isinstance(right, bool) and left == right
    return left == right


def _format_types(allowed_types: list[Any]) -> str:
    return "|".join(str(item) for item in allowed_types)


def _child_path(parent: str, key: str) -> str:
    if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key):
        return f"{parent}.{key}"
    return f"{parent}[{key!r}]"


def _legacy_reason(issue: SchemaIssue) -> str:
    """Format one issue with the pre-existing string contract."""

    if issue.code in ("missing_required", "unexpected_property"):
        return issue.reason
    suffix = issue.path
    if suffix == "$":
        return issue.reason
    # Last path segment: ``$.a.b[0]`` → int 0 / ``$.a.b`` → "b".
    match = re.match(r"^(.*)\[(\d+)\]$", suffix)
    if match:
        return f"item {match.group(2)}: {issue.reason}"
    tail = suffix.rsplit(".", 1)[-1]
    if tail and tail != suffix:
        return f"property '{tail}': {issue.reason}"
    return issue.reason


__all__ = [
    "ArgumentPreparation",
    "SchemaIssue",
    "prepare_arguments",
    "validate_against_schema",
]

"""Safe AST-based expression evaluator, JSON path extractor, template renderer, and regex helper.

Used by ``ConditionNodeExecutor`` and ``TransformNodeExecutor`` in ``workflow_engine``
without invoking Python ``eval`` / ``exec`` / arbitrary attribute or method access.
"""

from __future__ import annotations

import ast
import json
import math
import operator
import re
from collections.abc import Callable, Mapping
from typing import Any

import regex as _regex

MAX_EXPR_LENGTH = 1024
MAX_AST_NODES = 128
MAX_AST_DEPTH = 16
MAX_REPEAT_LEN = 10_000
MAX_INT_BITS = 1024
MAX_INT_STR_LENGTH = 315
MAX_POWER_EXP = 128
MAX_POWER_BITS = MAX_INT_BITS
MAX_SHIFT_BITS = 64
MAX_ROUND_NDIGITS = 100
MAX_PATH_LENGTH = 512
MAX_INDEX_DIGITS = 10
MAX_TEMPLATE_LENGTH = 8192
MAX_TEMPLATE_OUTPUT_LENGTH = 65_536
MAX_REGEX_PATTERN_LENGTH = 256
MAX_REGEX_INPUT_LENGTH = 100_000
MAX_REGEX_QUANTIFIER = 1000
MAX_REGEX_QUANTIFIER_PRODUCT = 10_000
MAX_EQ_DEPTH = 32
REGEX_TIMEOUT_SECONDS = 0.2

_TEMPLATE_VAR_RE = re.compile(r"\{\{\s*([^{}]+?)\s*\}\}")
_UNESCAPE_RE = re.compile(r"\\(.)")
_DIGITS_RE = re.compile(r"\d+")
_VERBOSE_FLAG_RE = re.compile(r"\(\?[A-Za-z0-9-]*x[A-Za-z0-9-]*[:)]")
_PATH_TOKEN_RE = re.compile(
    r"""
    (?:\.(?P<dot_index>\d+)(?=\.|\[|$))
    | (?:\.(?P<dot_key>[^\s.\[\]$"'\\]+))
    | (?:\[(?P<index>-?\d+)\])
    | (?:\['(?P<squote>(?:\\.|[^'\\])*)'\])
    | (?:\["(?P<dquote>(?:\\.|[^"\\])*)"\])
    | (?P<head_key>[^\s.\[\]$"'\\]+)
    """,
    re.VERBOSE,
)

_UNARY_OPS: dict[type[ast.unaryop], Callable[[Any], Any]] = {
    ast.Not: operator.not_,
    ast.UAdd: operator.pos,
    ast.USub: operator.neg,
    ast.Invert: operator.invert,
}

_COMPARE_OPS: dict[type[ast.cmpop], Callable[[Any, Any], bool]] = {
    ast.Eq: operator.eq,
    ast.NotEq: operator.ne,
    ast.Lt: operator.lt,
    ast.LtE: operator.le,
    ast.Gt: operator.gt,
    ast.GtE: operator.ge,
    ast.In: lambda a, b: a in b,
    ast.NotIn: lambda a, b: a not in b,
    ast.Is: operator.is_,
    ast.IsNot: operator.is_not,
}

_BITWISE_BIN_OPS: dict[type[ast.operator], Callable[[int, int], int]] = {
    ast.BitAnd: operator.and_,
    ast.BitOr: operator.or_,
    ast.BitXor: operator.xor,
}


class WorkflowExpressionError(ValueError):
    """Raised when a workflow expression, JSON path, regex, or template is invalid or unsafe."""


def _is_private_name(name: str) -> bool:
    return name.startswith("_")


def _is_real_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _check_numeric_result(value: Any) -> Any:
    if isinstance(value, complex):
        raise WorkflowExpressionError("Complex numbers are not allowed")
    if isinstance(value, float):
        if not math.isfinite(value):
            raise WorkflowExpressionError("Non-finite numeric result is not allowed")
        return value
    if isinstance(value, int) and not isinstance(value, bool):
        if abs(value).bit_length() > MAX_INT_BITS:
            raise WorkflowExpressionError("Integer exceeds safe size limit")
        return value
    return value


def _public_eq(left: Any, right: Any, _depth: int = 0) -> bool:
    if _depth > MAX_EQ_DEPTH:
        raise WorkflowExpressionError("Comparison nesting exceeds limit")
    if isinstance(left, Mapping) and isinstance(right, Mapping):
        left_raw = left._data if isinstance(left, _PublicMappingView) else left
        right_raw = right._data if isinstance(right, _PublicMappingView) else right
        left_keys = {k for k in left_raw if not (isinstance(k, str) and _is_private_name(k))}
        right_keys = {k for k in right_raw if not (isinstance(k, str) and _is_private_name(k))}
        if left_keys != right_keys:
            return False
        return all(_public_eq(left_raw[k], right_raw[k], _depth + 1) for k in left_keys)
    if (isinstance(left, list) and isinstance(right, list)) or (
        isinstance(left, tuple) and isinstance(right, tuple)
    ):
        if len(left) != len(right):
            return False
        return all(_public_eq(a, b, _depth + 1) for a, b in zip(left, right, strict=True))
    return bool(left == right)


class _PublicMappingView(Mapping[Any, Any]):
    """Read-only mapping view hiding ``_``-prefixed keys across truthiness, len, and equality."""

    __slots__ = ("_data",)

    def __init__(self, data: Mapping[Any, Any]) -> None:
        self._data = data._data if isinstance(data, _PublicMappingView) else data

    def __getitem__(self, key: Any) -> Any:
        if isinstance(key, str) and _is_private_name(key):
            raise KeyError(key)
        return _wrap_public(self._data[key])

    def __iter__(self):
        for key in self._data:
            if not (isinstance(key, str) and _is_private_name(key)):
                yield key

    def __len__(self) -> int:
        return sum(1 for key in self._data if not (isinstance(key, str) and _is_private_name(key)))

    def __bool__(self) -> bool:
        return any(not (isinstance(key, str) and _is_private_name(key)) for key in self._data)

    def __contains__(self, key: object) -> bool:
        if isinstance(key, str) and _is_private_name(key):
            return False
        return key in self._data

    def __eq__(self, other: object) -> Any:
        if isinstance(other, Mapping):
            return _public_eq(self, other)
        return NotImplemented


def _wrap_public(value: Any) -> Any:
    if isinstance(value, Mapping) and not isinstance(value, _PublicMappingView):
        return _PublicMappingView(value)
    return value


def _raw_container_id(obj: Any) -> int:
    return id(obj._data) if isinstance(obj, _PublicMappingView) else id(obj)


def strip_private_data(obj: Any, _ancestors: set[int] | None = None) -> Any:
    """Cycle-safe recursive copy dropping ``_``-prefixed keys without 10KB size caps."""
    if isinstance(obj, (Mapping, list, tuple)):
        ancestors = _ancestors if _ancestors is not None else set()
        raw_id = _raw_container_id(obj)
        if raw_id in ancestors:
            raise WorkflowExpressionError("Cyclic container is not allowed")
        ancestors.add(raw_id)
        try:
            if isinstance(obj, Mapping):
                raw_map = obj._data if isinstance(obj, _PublicMappingView) else obj
                return {
                    k: strip_private_data(v, ancestors)
                    for k, v in raw_map.items()
                    if not (isinstance(k, str) and _is_private_name(k))
                }
            cleaned = [strip_private_data(item, ancestors) for item in obj]
            return tuple(cleaned) if isinstance(obj, tuple) else cleaned
        finally:
            ancestors.remove(raw_id)
    return obj


def _measure_size(obj: Any, limit: int = MAX_REPEAT_LEN, _ancestors: set[int] | None = None) -> int:
    """Measure expanded tree size without deduplicating shared aliases (catches list-mult bombs)."""
    if obj is None or isinstance(obj, bool):
        return 1
    if isinstance(obj, (int, float, complex)):
        _check_numeric_result(obj)
        return 1
    if isinstance(obj, str):
        size = len(obj)
        if size > limit:
            raise WorkflowExpressionError("Value exceeds maximum size limit")
        return max(1, size)
    if isinstance(obj, (list, tuple, Mapping)):
        ancestors = _ancestors if _ancestors is not None else set()
        obj_id = _raw_container_id(obj)
        if obj_id in ancestors:
            raise WorkflowExpressionError("Cyclic container is not allowed")
        ancestors.add(obj_id)
        try:
            total = 1
            if isinstance(obj, Mapping):
                raw_map = obj._data if isinstance(obj, _PublicMappingView) else obj
                for key, value in raw_map.items():
                    total += _measure_size(key, limit, ancestors)
                    if total > limit:
                        raise WorkflowExpressionError("Value exceeds maximum size limit")
                    total += _measure_size(value, limit, ancestors)
                    if total > limit:
                        raise WorkflowExpressionError("Value exceeds maximum size limit")
            else:
                for item in obj:
                    total += _measure_size(item, limit, ancestors)
                    if total > limit:
                        raise WorkflowExpressionError("Value exceeds maximum size limit")
            return total
        finally:
            ancestors.remove(obj_id)
    raise WorkflowExpressionError(f"Unsupported value type: {type(obj).__name__}")


def _strip_private_keys(
    obj: Any, limit: int = MAX_REPEAT_LEN, _ancestors: set[int] | None = None
) -> Any:
    """Recursively drop ``_``-prefixed mapping keys and validate JSON-safe types and size."""
    cleaned, _ = _strip_private_keys_with_size(obj, limit, _ancestors)
    return cleaned


def _strip_private_keys_with_size(
    obj: Any, limit: int, _ancestors: set[int] | None = None
) -> tuple[Any, int]:
    if obj is None or isinstance(obj, bool):
        return obj, 1
    if isinstance(obj, (int, float, complex)):
        _check_numeric_result(obj)
        return obj, 1
    if isinstance(obj, str):
        size = len(obj)
        if size > limit:
            raise WorkflowExpressionError("Value exceeds maximum size limit")
        return obj, max(1, size)
    if isinstance(obj, (list, tuple, Mapping)):
        ancestors = _ancestors if _ancestors is not None else set()
        obj_id = _raw_container_id(obj)
        if obj_id in ancestors:
            raise WorkflowExpressionError("Cyclic container is not allowed")
        ancestors.add(obj_id)
        try:
            total = 1
            if isinstance(obj, Mapping):
                raw_map = obj._data if isinstance(obj, _PublicMappingView) else obj
                cleaned_dict: dict[str, Any] = {}
                for key, value in raw_map.items():
                    if isinstance(key, str) and _is_private_name(key):
                        continue
                    if not isinstance(key, str):
                        raise WorkflowExpressionError("Dict keys must be strings")
                    cleaned_key, k_size = _strip_private_keys_with_size(key, limit, ancestors)
                    total += k_size
                    if total > limit:
                        raise WorkflowExpressionError("Value exceeds maximum size limit")
                    cleaned_val, v_size = _strip_private_keys_with_size(value, limit, ancestors)
                    total += v_size
                    if total > limit:
                        raise WorkflowExpressionError("Value exceeds maximum size limit")
                    cleaned_dict[cleaned_key] = cleaned_val
                return cleaned_dict, total
            cleaned_items: list[Any] = []
            for item in obj:
                cleaned_item, i_size = _strip_private_keys_with_size(item, limit, ancestors)
                total += i_size
                if total > limit:
                    raise WorkflowExpressionError("Value exceeds maximum size limit")
                cleaned_items.append(cleaned_item)
            return (tuple(cleaned_items) if isinstance(obj, tuple) else cleaned_items), total
        finally:
            ancestors.remove(obj_id)
    raise WorkflowExpressionError(f"Unsupported value type: {type(obj).__name__}")


def _safe_len(value: Any) -> int:
    if not isinstance(value, (str, list, tuple, Mapping)):
        raise WorkflowExpressionError("len() expects a string, sequence, or mapping")
    if isinstance(value, Mapping):
        return sum(1 for key in value if not (isinstance(key, str) and _is_private_name(key)))
    return len(value)


def _safe_str(value: Any) -> str:
    cleaned = _strip_private_keys(value, MAX_REPEAT_LEN)
    rendered = str(cleaned)
    if len(rendered) > MAX_REPEAT_LEN:
        raise WorkflowExpressionError("str() result exceeds maximum length")
    return rendered


def _safe_int(value: Any) -> int:
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return _check_numeric_result(value)
    if isinstance(value, float):
        if not math.isfinite(value):
            raise WorkflowExpressionError("Non-finite numeric result is not allowed")
        return _check_numeric_result(int(value))
    if isinstance(value, str):
        stripped = value.strip()
        if len(stripped) > MAX_INT_STR_LENGTH:
            raise WorkflowExpressionError("Integer exceeds safe size limit")
        return _check_numeric_result(int(stripped))
    raise WorkflowExpressionError("int() expects a numeric or string value")


def _safe_float(value: Any) -> float:
    if isinstance(value, bool):
        return float(value)
    if isinstance(value, (int, float, str)):
        result = float(value)
        if not math.isfinite(result):
            raise WorkflowExpressionError("Non-finite numeric result is not allowed")
        return result
    raise WorkflowExpressionError("float() expects a numeric or string value")


def _safe_bool(value: Any) -> bool:
    return bool(value)


def _safe_abs(value: Any) -> int | float:
    if not _is_real_number(value):
        raise WorkflowExpressionError("abs() expects a numeric value")
    return _check_numeric_result(abs(value))


def _safe_minmax(name: str, fn: Callable[..., Any], *args: Any) -> Any:
    if not args:
        raise WorkflowExpressionError(f"{name}() expects at least one argument")
    if len(args) == 1:
        seq = args[0]
        if not isinstance(seq, (list, tuple, str)):
            raise WorkflowExpressionError(f"{name}() single argument must be a sequence")
        if not seq or len(seq) > MAX_REPEAT_LEN:
            raise WorkflowExpressionError(f"{name}() sequence length is invalid")
        return fn(seq)
    if len(args) > MAX_REPEAT_LEN:
        raise WorkflowExpressionError(f"{name}() received too many arguments")
    return fn(args)


def _safe_str_op(name: str, fn: Callable[[str], Any]) -> Callable[[Any], Any]:
    def _wrapper(value: Any) -> Any:
        if not isinstance(value, str):
            raise WorkflowExpressionError(f"{name}() expects a string")
        return fn(value)

    return _wrapper


def _safe_contains(container: Any, item: Any) -> bool:
    if isinstance(container, Mapping):
        if isinstance(item, str) and _is_private_name(item):
            raise WorkflowExpressionError("Private key access is not allowed")
        try:
            return item in container
        except TypeError as exc:
            raise WorkflowExpressionError(f"contains() failed: {exc}") from exc
    if isinstance(container, (list, tuple)):
        return any(_public_eq(item, elem) for elem in container)
    if isinstance(container, str):
        try:
            return item in container
        except TypeError as exc:
            raise WorkflowExpressionError(f"contains() failed: {exc}") from exc
    return False


def _safe_startswith(value: Any, prefix: Any) -> bool:
    if not isinstance(value, str) or not isinstance(prefix, str):
        raise WorkflowExpressionError("startswith() expects string arguments")
    return value.startswith(prefix)


def _safe_endswith(value: Any, suffix: Any) -> bool:
    if not isinstance(value, str) or not isinstance(suffix, str):
        raise WorkflowExpressionError("endswith() expects string arguments")
    return value.endswith(suffix)


def _safe_split(value: Any, sep: Any = None, maxsplit: int = -1) -> list[str]:
    if not isinstance(value, str):
        raise WorkflowExpressionError("split() expects a string")
    if len(value) > MAX_REPEAT_LEN:
        raise WorkflowExpressionError("split() input exceeds maximum length")
    if sep is not None and not isinstance(sep, str):
        raise WorkflowExpressionError("split() separator must be a string or None")
    if not isinstance(maxsplit, int) or isinstance(maxsplit, bool):
        raise WorkflowExpressionError("split() maxsplit must be an integer")
    if maxsplit > MAX_REPEAT_LEN:
        raise WorkflowExpressionError("split() maxsplit exceeds maximum length")
    result = value.split(sep, maxsplit)
    if len(result) > MAX_REPEAT_LEN:
        raise WorkflowExpressionError("split() result exceeds maximum length")
    return result


def _safe_join(sep: Any, items: Any) -> str:
    if not isinstance(sep, str):
        raise WorkflowExpressionError("join() separator must be a string")
    if not isinstance(items, (list, tuple)):
        raise WorkflowExpressionError("join() expects a sequence of strings")
    if len(items) > MAX_REPEAT_LEN:
        raise WorkflowExpressionError("join() items exceed maximum length")
    parts: list[str] = []
    total = 0
    for idx, item in enumerate(items):
        if not isinstance(item, str):
            raise WorkflowExpressionError("join() items must be strings")
        total += len(item) + (len(sep) if idx > 0 else 0)
        if total > MAX_REPEAT_LEN:
            raise WorkflowExpressionError("join() result exceeds maximum length")
        parts.append(item)
    return sep.join(parts)


def _safe_get(obj: Any, key: Any, default: Any = None) -> Any:
    if isinstance(key, str) and _is_private_name(key):
        raise WorkflowExpressionError("Private key access is not allowed")
    if isinstance(obj, Mapping):
        try:
            return _wrap_public(obj.get(key, default))
        except TypeError as exc:
            raise WorkflowExpressionError(f"get() key error: {exc}") from exc
    if isinstance(obj, (list, tuple)) and isinstance(key, int) and not isinstance(key, bool):
        if -len(obj) <= key < len(obj):
            return _wrap_public(obj[key])
        return _wrap_public(default)
    return _wrap_public(default)


def _safe_keys(obj: Any) -> list[Any]:
    if not isinstance(obj, Mapping):
        raise WorkflowExpressionError("keys() expects a mapping")
    return [key for key in obj if not (isinstance(key, str) and _is_private_name(key))]


def _safe_values(obj: Any) -> list[Any]:
    if not isinstance(obj, Mapping):
        raise WorkflowExpressionError("values() expects a mapping")
    return [
        _wrap_public(value)
        for key, value in obj.items()
        if not (isinstance(key, str) and _is_private_name(key))
    ]


def _safe_coalesce(*args: Any) -> Any:
    for value in args:
        if value is not None:
            return value
    return None


def _safe_round(value: Any, ndigits: int | None = None) -> Any:
    if not _is_real_number(value):
        raise WorkflowExpressionError("round() expects a numeric value")
    _check_numeric_result(value)
    if ndigits is None:
        return _check_numeric_result(round(value))
    if not isinstance(ndigits, int) or isinstance(ndigits, bool):
        raise WorkflowExpressionError("round() ndigits must be an integer")
    if abs(ndigits) > MAX_ROUND_NDIGITS:
        raise WorkflowExpressionError(
            f"round() ndigits must be within [-{MAX_ROUND_NDIGITS}, {MAX_ROUND_NDIGITS}]"
        )
    return _check_numeric_result(round(value, ndigits))


_SAFE_FUNCTIONS: dict[str, Callable[..., Any]] = {
    "len": _safe_len,
    "str": _safe_str,
    "int": _safe_int,
    "float": _safe_float,
    "bool": _safe_bool,
    "abs": _safe_abs,
    "min": lambda *args: _safe_minmax("min", min, *args),
    "max": lambda *args: _safe_minmax("max", max, *args),
    "round": _safe_round,
    "lower": _safe_str_op("lower", str.lower),
    "upper": _safe_str_op("upper", str.upper),
    "strip": _safe_str_op("strip", str.strip),
    "contains": _safe_contains,
    "startswith": _safe_startswith,
    "endswith": _safe_endswith,
    "split": _safe_split,
    "join": _safe_join,
    "get": _safe_get,
    "keys": _safe_keys,
    "values": _safe_values,
    "coalesce": _safe_coalesce,
}

_ALLOWED_NODE_TYPES = (
    ast.Expression,
    ast.Constant,
    ast.Name,
    ast.Load,
    ast.BoolOp,
    ast.And,
    ast.Or,
    ast.UnaryOp,
    ast.Not,
    ast.UAdd,
    ast.USub,
    ast.Invert,
    ast.BinOp,
    ast.Add,
    ast.Sub,
    ast.Mult,
    ast.Div,
    ast.FloorDiv,
    ast.Mod,
    ast.Pow,
    ast.LShift,
    ast.RShift,
    ast.BitAnd,
    ast.BitOr,
    ast.BitXor,
    ast.Compare,
    ast.Eq,
    ast.NotEq,
    ast.Lt,
    ast.LtE,
    ast.Gt,
    ast.GtE,
    ast.In,
    ast.NotIn,
    ast.Is,
    ast.IsNot,
    ast.IfExp,
    ast.Subscript,
    ast.Slice,
    ast.Attribute,
    ast.List,
    ast.Tuple,
    ast.Dict,
    ast.Call,
)


def _validate_ast(tree: ast.AST) -> None:
    count = 0

    def _walk(node: ast.AST, depth: int) -> None:
        nonlocal count
        count += 1
        if count > MAX_AST_NODES:
            raise WorkflowExpressionError(f"Expression exceeds max AST nodes ({MAX_AST_NODES})")
        if depth > MAX_AST_DEPTH:
            raise WorkflowExpressionError(f"Expression exceeds max AST depth ({MAX_AST_DEPTH})")
        if isinstance(node, ast.Call) and node.keywords:
            raise WorkflowExpressionError("Keyword arguments are not allowed")
        if not isinstance(node, _ALLOWED_NODE_TYPES):
            raise WorkflowExpressionError(f"Unsupported expression syntax: {type(node).__name__}")
        for child in ast.iter_child_nodes(node):
            _walk(child, depth + 1)

    _walk(tree, 0)


def _eval_seq_mult(seq: str | list[Any] | tuple[Any, ...], count: Any) -> Any:
    if isinstance(count, bool) or not isinstance(count, int):
        raise WorkflowExpressionError("Sequence repeat count must be an integer")
    repeat = max(count, 0)
    if repeat > MAX_REPEAT_LEN:
        raise WorkflowExpressionError("Repeated sequence exceeds maximum length")
    unit_size = len(seq) if isinstance(seq, str) else _measure_size(seq, MAX_REPEAT_LEN)
    if unit_size * repeat > MAX_REPEAT_LEN:
        raise WorkflowExpressionError("Repeated sequence exceeds maximum length")
    return seq * repeat


def _eval_binop(op: ast.operator, left: Any, right: Any) -> Any:
    if isinstance(op, ast.Add):
        if isinstance(left, (str, list, tuple)) and isinstance(right, type(left)):
            left_size = len(left) if isinstance(left, str) else _measure_size(left, MAX_REPEAT_LEN)
            right_size = (
                len(right) if isinstance(right, str) else _measure_size(right, MAX_REPEAT_LEN)
            )
            if left_size + right_size > MAX_REPEAT_LEN:
                raise WorkflowExpressionError("Concatenation result exceeds maximum length")
            return left + right
        if not _is_real_number(left) or not _is_real_number(right):
            raise WorkflowExpressionError("Arithmetic operator expects numeric operands")
        _check_numeric_result(left)
        _check_numeric_result(right)
        return _check_numeric_result(left + right)

    if isinstance(op, ast.Sub):
        if not _is_real_number(left) or not _is_real_number(right):
            raise WorkflowExpressionError("Arithmetic operator expects numeric operands")
        _check_numeric_result(left)
        _check_numeric_result(right)
        return _check_numeric_result(left - right)

    if isinstance(op, ast.Mult):
        if isinstance(left, (str, list, tuple)):
            return _eval_seq_mult(left, right)
        if isinstance(right, (str, list, tuple)):
            return _eval_seq_mult(right, left)
        if not _is_real_number(left) or not _is_real_number(right):
            raise WorkflowExpressionError("Arithmetic operator expects numeric operands")
        _check_numeric_result(left)
        _check_numeric_result(right)
        return _check_numeric_result(left * right)

    if isinstance(op, (ast.Div, ast.FloorDiv, ast.Mod)):
        if not _is_real_number(left) or not _is_real_number(right):
            raise WorkflowExpressionError("Arithmetic operator expects numeric operands")
        _check_numeric_result(left)
        _check_numeric_result(right)
        if right == 0:
            raise WorkflowExpressionError("Division or modulo by zero")
        if isinstance(op, ast.Div):
            return _check_numeric_result(left / right)
        if isinstance(op, ast.FloorDiv):
            return _check_numeric_result(left // right)
        return _check_numeric_result(left % right)

    if isinstance(op, ast.Pow):
        if not _is_real_number(left) or not _is_real_number(right):
            raise WorkflowExpressionError("Power operator expects numeric operands")
        _check_numeric_result(left)
        _check_numeric_result(right)
        if left == 0 and right < 0:
            raise WorkflowExpressionError("Zero cannot be raised to a negative power")
        if left < 0 and not (isinstance(right, int) or float(right).is_integer()):
            raise WorkflowExpressionError("Complex exponentiation is not allowed")
        if abs(right) > MAX_POWER_EXP:
            raise WorkflowExpressionError("Exponent exceeds safe limit")
        if abs(left) > 1 and right > 0:
            estimated_bits = right * math.log2(abs(left))
            if estimated_bits > MAX_POWER_BITS:
                raise WorkflowExpressionError("Power result exceeds safe size limit")
        return _check_numeric_result(left**right)

    if isinstance(op, (ast.LShift, ast.RShift)):
        if (
            not isinstance(left, int)
            or not isinstance(right, int)
            or isinstance(left, bool)
            or isinstance(right, bool)
        ):
            raise WorkflowExpressionError("Bit shift expects integer operands")
        if right < 0 or right > MAX_SHIFT_BITS:
            raise WorkflowExpressionError("Shift count exceeds safe limit")
        if isinstance(op, ast.LShift):
            if left != 0 and abs(left).bit_length() + right > MAX_POWER_BITS:
                raise WorkflowExpressionError("Shift result exceeds safe size limit")
            return _check_numeric_result(left << right)
        return _check_numeric_result(left >> right)

    fn = _BITWISE_BIN_OPS.get(type(op))
    if fn is None:
        raise WorkflowExpressionError(f"Unsupported binary operator: {type(op).__name__}")
    if (
        not isinstance(left, int)
        or not isinstance(right, int)
        or isinstance(left, bool)
        or isinstance(right, bool)
    ):
        raise WorkflowExpressionError("Bitwise operator expects integer operands")
    return _check_numeric_result(fn(left, right))


def _eval_node(node: ast.AST, env: Mapping[str, Any]) -> Any:
    if isinstance(node, ast.Expression):
        return _eval_node(node.body, env)

    if isinstance(node, ast.Constant):
        if node.value is None or isinstance(node.value, (bool, int, float, str)):
            return _check_numeric_result(node.value)
        raise WorkflowExpressionError(f"Unsupported constant type: {type(node.value).__name__}")

    if isinstance(node, ast.Name):
        if not isinstance(node.ctx, ast.Load):
            raise WorkflowExpressionError("Only load context is allowed")
        if _is_private_name(node.id):
            raise WorkflowExpressionError(f"Private identifier not allowed: {node.id}")
        if node.id in env:
            return _wrap_public(env[node.id])
        raise WorkflowExpressionError(f"Unknown identifier: {node.id}")

    if isinstance(node, ast.BoolOp):
        if isinstance(node.op, ast.And):
            result: Any = True
            for value_node in node.values:
                result = _eval_node(value_node, env)
                if not result:
                    return result
            return result
        if isinstance(node.op, ast.Or):
            result = False
            for value_node in node.values:
                result = _eval_node(value_node, env)
                if result:
                    return result
            return result
        raise WorkflowExpressionError(f"Unsupported boolean operator: {type(node.op).__name__}")

    if isinstance(node, ast.UnaryOp):
        fn = _UNARY_OPS.get(type(node.op))
        if fn is None:
            raise WorkflowExpressionError(f"Unsupported unary operator: {type(node.op).__name__}")
        operand = _eval_node(node.operand, env)
        if isinstance(node.op, ast.Invert) and (
            not isinstance(operand, int) or isinstance(operand, bool)
        ):
            raise WorkflowExpressionError("Bitwise invert expects an integer")
        if isinstance(node.op, (ast.UAdd, ast.USub)) and not _is_real_number(operand):
            raise WorkflowExpressionError("Unary arithmetic operator expects a numeric operand")
        return _check_numeric_result(fn(operand))

    if isinstance(node, ast.BinOp):
        left = _eval_node(node.left, env)
        right = _eval_node(node.right, env)
        return _eval_binop(node.op, left, right)

    if isinstance(node, ast.Compare):
        left = _eval_node(node.left, env)
        for op, comparator in zip(node.ops, node.comparators, strict=True):
            fn = _COMPARE_OPS.get(type(op))
            if fn is None:
                raise WorkflowExpressionError(f"Unsupported comparator: {type(op).__name__}")
            right = _eval_node(comparator, env)
            if (
                isinstance(op, (ast.In, ast.NotIn))
                and isinstance(right, Mapping)
                and isinstance(left, str)
                and _is_private_name(left)
            ):
                raise WorkflowExpressionError("Private key access is not allowed")
            if isinstance(op, ast.Eq):
                matched = _public_eq(left, right)
            elif isinstance(op, ast.NotEq):
                matched = not _public_eq(left, right)
            elif isinstance(op, (ast.In, ast.NotIn)) and isinstance(right, (list, tuple)):
                found = any(_public_eq(left, elem) for elem in right)
                matched = found if isinstance(op, ast.In) else not found
            elif isinstance(op, (ast.Is, ast.IsNot)):
                raw_left = left._data if isinstance(left, _PublicMappingView) else left
                raw_right = right._data if isinstance(right, _PublicMappingView) else right
                matched = bool(fn(raw_left, raw_right))
            else:
                matched = bool(fn(left, right))
            if not matched:
                return False
            left = right
        return True

    if isinstance(node, ast.IfExp):
        return (
            _eval_node(node.body, env)
            if _eval_node(node.test, env)
            else _eval_node(node.orelse, env)
        )

    if isinstance(node, ast.Attribute):
        if _is_private_name(node.attr):
            raise WorkflowExpressionError(f"Private attribute access not allowed: {node.attr}")
        target = _eval_node(node.value, env)
        if not isinstance(target, Mapping):
            raise WorkflowExpressionError("Attribute access is only allowed on mappings")
        if node.attr not in target:
            raise WorkflowExpressionError(f"Missing mapping key: {node.attr}")
        return _wrap_public(target[node.attr])

    if isinstance(node, ast.Subscript):
        if not isinstance(node.ctx, ast.Load):
            raise WorkflowExpressionError("Only load subscript is allowed")
        target = _eval_node(node.value, env)
        if isinstance(node.slice, ast.Slice):
            if not isinstance(target, (str, list, tuple)):
                raise WorkflowExpressionError("Slicing is only allowed on sequences")
            lower = _eval_node(node.slice.lower, env) if node.slice.lower is not None else None
            upper = _eval_node(node.slice.upper, env) if node.slice.upper is not None else None
            step = _eval_node(node.slice.step, env) if node.slice.step is not None else None
            for bound in (lower, upper, step):
                if bound is not None and (not isinstance(bound, int) or isinstance(bound, bool)):
                    raise WorkflowExpressionError("Slice bounds must be integers")
            if step == 0:
                raise WorkflowExpressionError("Slice step cannot be zero")
            return target[lower:upper:step]

        key = _eval_node(node.slice, env)
        if isinstance(key, str) and _is_private_name(key):
            raise WorkflowExpressionError("Private key access is not allowed")
        if isinstance(target, Mapping):
            if key not in target:
                raise WorkflowExpressionError(f"Missing mapping key: {key!r}")
            return _wrap_public(target[key])
        if isinstance(target, (str, list, tuple)):
            if not isinstance(key, int) or isinstance(key, bool):
                raise WorkflowExpressionError("Sequence index must be an integer")
            if not (-len(target) <= key < len(target)):
                raise WorkflowExpressionError("Sequence index out of range")
            return _wrap_public(target[key])
        raise WorkflowExpressionError("Subscript is only allowed on mappings and sequences")

    if isinstance(node, ast.List):
        if len(node.elts) > MAX_REPEAT_LEN:
            raise WorkflowExpressionError("List literal exceeds maximum length")
        return [_eval_node(elt, env) for elt in node.elts]

    if isinstance(node, ast.Tuple):
        if len(node.elts) > MAX_REPEAT_LEN:
            raise WorkflowExpressionError("Tuple literal exceeds maximum length")
        return tuple(_eval_node(elt, env) for elt in node.elts)

    if isinstance(node, ast.Dict):
        if len(node.keys) > MAX_REPEAT_LEN:
            raise WorkflowExpressionError("Dict literal exceeds maximum length")
        result_dict: dict[str, Any] = {}
        for k_node, v_node in zip(node.keys, node.values, strict=True):
            if k_node is None:
                raise WorkflowExpressionError("Dict unpacking is not allowed")
            key = _eval_node(k_node, env)
            if not isinstance(key, str):
                raise WorkflowExpressionError("Dict keys must be strings")
            if _is_private_name(key):
                raise WorkflowExpressionError("Private key access is not allowed")
            result_dict[key] = _eval_node(v_node, env)
        return result_dict

    if isinstance(node, ast.Call):
        if node.keywords:
            raise WorkflowExpressionError("Keyword arguments are not allowed")
        if isinstance(node.func, ast.Name):
            if _is_private_name(node.func.id) or node.func.id not in _SAFE_FUNCTIONS:
                raise WorkflowExpressionError(f"Function call not allowed: {node.func.id}")
            fn = _SAFE_FUNCTIONS[node.func.id]
            args = [_eval_node(arg, env) for arg in node.args]
            return fn(*args)
        if isinstance(node.func, ast.Attribute) and node.func.attr == "get":
            if not (1 <= len(node.args) <= 2):
                raise WorkflowExpressionError("Mapping.get() expects 1 or 2 positional arguments")
            target = _eval_node(node.func.value, env)
            if not isinstance(target, Mapping):
                raise WorkflowExpressionError("Method .get() is only allowed on mappings")
            args = [_eval_node(arg, env) for arg in node.args]
            return _safe_get(target, *args)
        raise WorkflowExpressionError("Only whitelisted functions and Mapping.get() may be called")

    raise WorkflowExpressionError(f"Unsupported expression node: {type(node).__name__}")


def safe_eval_expr(expr: str, env: Mapping[str, Any]) -> Any:
    """Safely evaluate a bounded Python-subset expression against ``env``."""
    if not isinstance(expr, str):
        raise WorkflowExpressionError("Expression must be a string")
    stripped = expr.strip()
    if not stripped:
        raise WorkflowExpressionError("Expression cannot be empty")
    if len(expr) > MAX_EXPR_LENGTH:
        raise WorkflowExpressionError(f"Expression exceeds max length ({MAX_EXPR_LENGTH})")
    try:
        tree = ast.parse(stripped, mode="eval")
    except SyntaxError as exc:
        raise WorkflowExpressionError(f"Invalid expression syntax: {exc.msg}") from exc
    _validate_ast(tree)
    try:
        result = _eval_node(tree, env)
        return _strip_private_keys(result, MAX_REPEAT_LEN)
    except WorkflowExpressionError:
        raise
    except (TypeError, ValueError, KeyError, IndexError, ZeroDivisionError, OverflowError) as exc:
        raise WorkflowExpressionError(f"Expression evaluation failed: {exc}") from exc


def _validate_regex_quantifiers(pattern: str) -> None:
    """Reject verbose ``(?x)`` flags and large/nested numeric quantifiers before ``regex.compile``."""
    length = len(pattern)
    # Pass 1: independently scan for inline (?x) flags so literal {...} cannot jump over them (C-R4-1).
    j = 0
    while j < length:
        if pattern[j] == "\\":
            j += 2
            continue
        if pattern[j] == "(" and _VERBOSE_FLAG_RE.match(pattern, j):
            raise WorkflowExpressionError("正则不支持 (?x) 宽松空白模式")
        j += 1

    # Pass 2: validate numeric quantifiers and cumulative product unconditionally.
    i = 0
    product = 1
    while i < length:
        ch = pattern[i]
        if ch == "\\":
            i += 2
            continue
        if ch == "{":
            close = pattern.find("}", i + 1)
            if close != -1:
                inner_open = pattern.find("{", i + 1, close)
                if inner_open != -1:
                    i = inner_open
                    continue
                nums = _DIGITS_RE.findall(pattern[i + 1 : close])
                if nums:
                    bound = 1
                    for tok in nums:
                        if len(tok) > 4:
                            raise WorkflowExpressionError("正则量词数值超出安全上限")
                        val = int(tok)
                        if val > MAX_REGEX_QUANTIFIER:
                            raise WorkflowExpressionError("正则量词数值超出安全上限")
                        bound = max(bound, val)
                    product *= bound
                    if product > MAX_REGEX_QUANTIFIER_PRODUCT:
                        raise WorkflowExpressionError("正则嵌套/累积量词超出安全上限")
                i = close + 1
                continue
        i += 1


def safe_regex_extract(pattern: str, text: str, *, timeout: float = REGEX_TIMEOUT_SECONDS) -> str:
    """Extract regex match safely with compile quantifier guards, timeout ReDoS guard, and group compat."""
    if not isinstance(pattern, str) or not pattern:
        raise WorkflowExpressionError("regex_extract 需要非空正则表达式")
    if len(pattern) > MAX_REGEX_PATTERN_LENGTH:
        raise WorkflowExpressionError(f"正则表达式长度超出上限 ({MAX_REGEX_PATTERN_LENGTH})")
    if not isinstance(text, str):
        raise WorkflowExpressionError("正则匹配输入必须是字符串")
    if len(text) > MAX_REGEX_INPUT_LENGTH:
        raise WorkflowExpressionError(f"正则匹配输入长度超出上限 ({MAX_REGEX_INPUT_LENGTH})")
    _validate_regex_quantifiers(pattern)
    try:
        compiled = _regex.compile(pattern)
    except _regex.error as exc:
        raise WorkflowExpressionError(f"无效的正则表达式: {exc}") from exc
    try:
        match = compiled.search(text, timeout=timeout)
    except TimeoutError as exc:
        raise WorkflowExpressionError("正则匹配超时，请简化表达式") from exc
    if match is None:
        return ""
    if compiled.groups == 1:
        group_val = match.group(1)
        return "" if group_val is None else group_val
    return match.group(0)


def _unescape_quoted_key(raw: str) -> str:
    return _UNESCAPE_RE.sub(r"\1", raw)


def _parse_json_path(path: str) -> list[tuple[str, str | int]] | None:
    if len(path) > MAX_PATH_LENGTH:
        return None
    text = path.strip()
    if not text:
        return None
    if text == "$":
        return []
    if text.startswith("$"):
        text = text[1:]
        if not text:
            return []
        if not text.startswith((".", "[")):
            return None

    segments: list[tuple[str, str | int]] = []
    pos = 0
    while pos < len(text):
        match = _PATH_TOKEN_RE.match(text, pos)
        if not match or match.end() == pos:
            return None
        if pos > 0 and match.group("head_key") is not None:
            return None
        if match.group("dot_index") is not None:
            raw_idx = match.group("dot_index")
            if len(raw_idx) > MAX_INDEX_DIGITS:
                return None
            segments.append(("dot_index", int(raw_idx)))
        elif match.group("dot_key") is not None:
            segments.append(("key", match.group("dot_key")))
        elif match.group("head_key") is not None:
            segments.append(("key", match.group("head_key")))
        elif match.group("index") is not None:
            raw_idx = match.group("index")
            if len(raw_idx.lstrip("-")) > MAX_INDEX_DIGITS:
                return None
            segments.append(("index", int(raw_idx)))
        elif match.group("squote") is not None:
            segments.append(("key", _unescape_quoted_key(match.group("squote"))))
        elif match.group("dquote") is not None:
            segments.append(("key", _unescape_quoted_key(match.group("dquote"))))
        pos = match.end()
    return segments


def _traverse_json_segments(
    data: Any,
    segments: list[tuple[str, str | int]],
    *,
    allow_private: bool = False,
    strip_result: bool = True,
) -> tuple[bool, Any]:
    current = data
    for kind, token in segments:
        if (
            not allow_private
            and kind == "key"
            and isinstance(token, str)
            and _is_private_name(token)
        ):
            return False, None
        if kind == "dot_index":
            assert isinstance(token, int)
            if isinstance(current, (list, tuple)):
                if not (-len(current) <= token < len(current)):
                    return False, None
                current = current[token]
            elif isinstance(current, Mapping):
                str_key = str(token)
                if str_key not in current:
                    return False, None
                current = current[str_key]
            else:
                return False, None
        elif kind == "key":
            if not isinstance(current, Mapping) or token not in current:
                return False, None
            current = current[token]
        else:
            assert isinstance(token, int)
            if not isinstance(current, (list, tuple)) or not (
                -len(current) <= token < len(current)
            ):
                return False, None
            current = current[token]
    return True, current if (allow_private or not strip_result) else strip_private_data(current)


def extract_json_path(data: Any, path: str, *, allow_private: bool = False) -> tuple[bool, Any]:
    """Extract a value using a simple JSON path (``$``, ``$.a.b``, ``$.items[0].name``, ``$.items.0.name``).

    Returns ``(found, value)``. Missing segments, invalid syntax, or private keys (unless allowed)
    return ``(False, None)``.
    """
    if not isinstance(path, str):
        return False, None
    segments = _parse_json_path(path)
    if segments is None:
        return False, None
    return _traverse_json_segments(data, segments, allow_private=allow_private)


def _serialize_template_value(value: Any) -> str:
    if value is None:
        return ""
    cleaned = _strip_private_keys(value, MAX_TEMPLATE_OUTPUT_LENGTH)
    if isinstance(cleaned, (dict, list, tuple)):
        try:
            rendered = json.dumps(cleaned, ensure_ascii=False)
        except (TypeError, ValueError) as exc:
            raise WorkflowExpressionError(
                f"Template value is not JSON-serializable: {exc}"
            ) from exc
    else:
        rendered = str(cleaned)
    if len(rendered) > MAX_TEMPLATE_OUTPUT_LENGTH:
        raise WorkflowExpressionError("Rendered template exceeds maximum output length")
    return rendered


def render_safe_template(template: str, env: Mapping[str, Any]) -> str:
    """Render ``{{path.to.value}}`` placeholders safely against ``env`` with streaming size bounds."""
    if not isinstance(template, str):
        raise WorkflowExpressionError("Template must be a string")
    if len(template) > MAX_TEMPLATE_LENGTH:
        raise WorkflowExpressionError(f"Template exceeds max length ({MAX_TEMPLATE_LENGTH})")

    parts: list[str] = []
    total_len = 0
    last_end = 0
    cache: dict[str, str] = {}

    for match in _TEMPLATE_VAR_RE.finditer(template):
        literal = template[last_end : match.start()]
        total_len += len(literal)
        if total_len > MAX_TEMPLATE_OUTPUT_LENGTH:
            raise WorkflowExpressionError("Rendered template exceeds maximum output length")
        if literal:
            parts.append(literal)

        raw_path = match.group(1).strip()
        if raw_path in cache:
            rep = cache[raw_path]
        else:
            segments = _parse_json_path(raw_path)
            if not segments:
                raise WorkflowExpressionError(f"Invalid template placeholder: {raw_path!r}")
            for kind, token in segments:
                if kind == "key" and isinstance(token, str) and _is_private_name(token):
                    raise WorkflowExpressionError(
                        f"Template path must not access private key: {token}"
                    )
            found, value = _traverse_json_segments(
                env, segments, allow_private=False, strip_result=False
            )
            rep = _serialize_template_value(value) if found else ""
            cache[raw_path] = rep

        total_len += len(rep)
        if total_len > MAX_TEMPLATE_OUTPUT_LENGTH:
            raise WorkflowExpressionError("Rendered template exceeds maximum output length")
        if rep:
            parts.append(rep)
        last_end = match.end()

    tail = template[last_end:]
    total_len += len(tail)
    if total_len > MAX_TEMPLATE_OUTPUT_LENGTH:
        raise WorkflowExpressionError("Rendered template exceeds maximum output length")
    if tail:
        parts.append(tail)
    return "".join(parts)

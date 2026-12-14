"""工具失败 → 同轮模型观察（批次五十九）。

契约来源：``_scratch/orchestration/batch59_taskbook_resilience.md`` §B。

问题：工具失败此前只产出 ``tool_error`` SSE 事件与原始结果文本；模型下一次
看到的是"工具结果"整体，无法区分「可改参数再试」与「绝不能重试的副作用
失败」。本模块把失败收敛为**有界、脱敏、结构化**的观察：

    {"type": "tool_observation", "tool": <canonical>,
     "error_type": ..., "recoverable_by_model": bool,
     "recommended_next_action": ..., "detail": <≤600 chars>, "signature": ...}

安全性：
- ``recoverable_by_model`` 只对**只读且幂等/retry_safe**的工具为 True；
  mutating / 非幂等 / 未知注册项一律 False（fail-closed）——模型不得被引导
  "再试一次"造成重复副作用。
- 未知错误码按工具风险分类：只读工具 → 允许一次模型恢复（换参数/换只读
  工具）；mutating → terminal。
- ``detail`` 走 ``log_safe`` 截断，控制字符转义；不新增任何工具结果之外的
  信息（该文本本来就会进入模型上下文）。
- 每步恢复预算 = 1（``RECOVERY_BUDGET_PER_STEP``）；相同 (tool, args, error)
  通过 ``signature`` 去重，防止同一失败被反复注入。
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Any

from app.core.log_safety import log_safe

# 单条观察 detail 的最大字符数（进入下一轮 prompt 的硬上限）。
MAX_OBSERVATION_DETAIL_CHARS = 600
# 每步最多注入几次"模型恢复"上下文（attempt 1 一次；重试预算本身另有上限）。
RECOVERY_BUDGET_PER_STEP = 1

# 这些错误码即使来自只读工具也不引导模型恢复：权限/审批/配置/预算类，
# 换参数或换工具在该 run 内不会变好。
_NON_RECOVERABLE_CODES = frozenset(
    {
        "permission_denied",
        "auth_required",
        "auth_expired",
        "approval_denied",
        "approval_unavailable",
        "approval_timeout",
        "hook_denied",
        "tool_not_allowed",
        "tool_disabled",
        "tool_gated",
        "budget_exceeded",
        "doom_loop_detected",
        "circuit_open",
        "invalid_configuration",
        # 批次八十二复审：invalid_arguments 与 retry_policy fatal 保持一致——
        # 确定性失败，不进入模型恢复轮（否则 recoverable=True 但 fatal 永不重试）。
        "invalid_arguments",
    }
)

# 参数类失败：只读工具可让模型改参数；mutating 工具不自动重试。
_ARGUMENT_CODES = frozenset({"validation_error", "serialization_error", "ambiguous_input"})

# 瞬时可重试码：只读工具允许一次恢复；mutating 由重放门禁阻断。
_TRANSIENT_CODES = frozenset(
    {
        "timeout",
        "rate_limited",
        "rate_limit",
        "api_error",
        "unreachable",
        "connection_error",
        "interrupted",
        "idle_timeout",
        "empty_response",
    }
)

_RECOMMENDED_ACTIONS = {
    "transient": "retry_once_or_use_safer_tool",
    "arguments": "fix_arguments",
    "not_found": "choose_different_tool_or_parameters",
    "non_recoverable": "do_not_retry",
    "unknown_safe": "use_different_arguments_or_tool",
}


@dataclass(frozen=True)
class ToolFailureClass:
    """一次工具失败的恢复语义（纯数据，可单测）。"""

    error_type: str
    recoverable_by_model: bool
    # executor 重试循环应使用的 retry_policy 错误码（未知码会被归类）。
    runner_retry_type: str
    recommended_next_action: str


def _canonical_and_semantic(tool_name: str) -> tuple[str, dict[str, Any]]:
    """返回 (canonical name, semantic dict)；注册表不可用/未注册时 semantic={}。"""
    try:
        from app.agent.registry import canonical_tool_name, tool_registry

        canonical = canonical_tool_name(tool_name or "")
        entry = tool_registry.get(canonical)
    except Exception:  # noqa: BLE001 — 观测层不得因注册表异常打断执行
        return (tool_name or "", {})
    semantic = getattr(entry, "semantic", None) if entry is not None else None
    return (canonical, semantic if isinstance(semantic, dict) else {})


def tool_allows_model_recovery(tool_name: str) -> bool:
    """该工具失败后是否允许模型在同一步内恢复（换参数/换只读工具）。

    fail-closed：未注册工具、mutating、非幂等、``retry_safe=False`` 全部 False。
    """
    _canonical, semantic = _canonical_and_semantic(tool_name)
    if not semantic:
        return False
    if semantic.get("type") != "read_only":
        return False
    if semantic.get("idempotent") is False:
        return False
    return semantic.get("retry_safe") is not False


def classify_tool_failure(tool_name: str, error_type: str | None) -> ToolFailureClass:
    """按工具风险 + 错误码给出恢复语义与 runner 重试错误码。

    未知错误码不再一律 fatal：只读/幂等工具 → ``tool_error_recoverable``
    （允许一次恢复）；mutating/非幂等 → 原码（``get_policy`` 默认 fatal）。
    """
    code = (error_type or "unknown").strip() or "unknown"
    canonical, _semantic = _canonical_and_semantic(tool_name)
    safe = tool_allows_model_recovery(canonical)

    if code in _NON_RECOVERABLE_CODES:
        return ToolFailureClass(code, False, code, _RECOMMENDED_ACTIONS["non_recoverable"])
    if code in _ARGUMENT_CODES:
        if safe:
            return ToolFailureClass(code, True, code, _RECOMMENDED_ACTIONS["arguments"])
        return ToolFailureClass(code, False, code, _RECOMMENDED_ACTIONS["non_recoverable"])
    if code == "not_found":
        if safe:
            return ToolFailureClass(code, True, code, _RECOMMENDED_ACTIONS["not_found"])
        return ToolFailureClass(code, False, code, _RECOMMENDED_ACTIONS["non_recoverable"])
    if code in _TRANSIENT_CODES:
        if safe:
            return ToolFailureClass(code, True, code, _RECOMMENDED_ACTIONS["transient"])
        return ToolFailureClass(code, False, code, _RECOMMENDED_ACTIONS["non_recoverable"])
    # 未知错误码：按工具风险分类（批次五十九要求）。
    if safe:
        return ToolFailureClass(
            code, True, "tool_error_recoverable", _RECOMMENDED_ACTIONS["unknown_safe"]
        )
    return ToolFailureClass(code, False, code, _RECOMMENDED_ACTIONS["non_recoverable"])


def observation_signature(tool_name: str, arguments: Any, error_type: str | None) -> str:
    """相同工具 + 相同参数 + 相同错误码 → 同一去重键（sha256 前缀）。"""
    canonical, _semantic = _canonical_and_semantic(tool_name)
    if isinstance(arguments, str):
        args_text = arguments
    else:
        try:
            args_text = json.dumps(arguments, sort_keys=True, ensure_ascii=False, default=str)
        except (TypeError, ValueError):
            args_text = str(arguments)
    payload = f"{canonical}\n{args_text}\n{(error_type or 'unknown').strip()}"
    return "sha256:" + hashlib.sha256(payload.encode("utf-8", "replace")).hexdigest()[:16]


def build_tool_observation(
    *,
    tool_name: str,
    error_type: str | None,
    detail: Any,
    failure: ToolFailureClass | None = None,
    arguments: Any = None,
) -> dict[str, Any]:
    """构造进入模型上下文的结构化观察（有界、脱敏、无密钥/URL）。"""
    canonical, _semantic = _canonical_and_semantic(tool_name)
    failure = failure or classify_tool_failure(canonical, error_type)
    detail_text = ""
    if detail is not None:
        try:
            detail_text = log_safe(str(detail), max_len=MAX_OBSERVATION_DETAIL_CHARS)
        except Exception:  # noqa: BLE001 — 异常对象的 __str__ 也可能抛错
            detail_text = type(detail).__name__
    return {
        "type": "tool_observation",
        "tool": canonical or (tool_name or ""),
        "error_type": failure.error_type,
        "recoverable_by_model": bool(failure.recoverable_by_model),
        "recommended_next_action": failure.recommended_next_action,
        "detail": detail_text,
        "signature": observation_signature(canonical or tool_name, arguments, failure.error_type),
    }


def render_tool_observation(observation: dict[str, Any]) -> str:
    """把观察序列化为 JSON 文本（tool-role content / 合成提示词共用的稳定形状）。"""
    try:
        return json.dumps(observation, ensure_ascii=False, sort_keys=True)
    except (TypeError, ValueError):  # pragma: no cover - 观察字段均为标量
        return json.dumps(
            {
                "type": "tool_observation",
                "tool": str(observation.get("tool", "")),
                "error_type": str(observation.get("error_type", "unknown")),
                "recoverable_by_model": bool(observation.get("recoverable_by_model")),
                "recommended_next_action": str(
                    observation.get("recommended_next_action", "do_not_retry")
                ),
            },
            ensure_ascii=False,
        )

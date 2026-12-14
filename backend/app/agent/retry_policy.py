"""Retry Policy — configurable retry decision engine for Agent tool calls.

Design contract (§2 in agent-reliability-design.md):
    Error → classify → lookup policy → decide repeat/adapt/reset/refresh/fatal
    Each policy carries: retryable, action, max_retries, backoff_fn, jitter, cap.
"""

from __future__ import annotations

import random
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Literal

RetryAction = Literal["repeat", "adapt_request", "reset_transport", "refresh_auth", "fatal"]


@dataclass
class RetryPolicy:
    """What to do when a ToolResult carries a specific error_type.

    action  variants:
        repeat          — same request, different time (timeout / rate_limit / 5xx)
        adapt_request   — mutate the request payload before retry
        reset_transport  — rebuild the HTTP / subprocess client
        refresh_auth    — refresh credentials, then replay
        fatal           — never retry (not_found / permission_denied / etc.)
    """

    retryable: bool
    action: RetryAction = "repeat"
    max_retries: int = 3
    backoff: Callable[[int], float] = field(default=lambda n: 0.5 * (2**n))
    jitter_ratio: float = 0.2  # ±20 % — breaks synchronised retry storms
    max_delay_seconds: float = 30.0  # hard cap for computed delay


def compute_backoff(policy: RetryPolicy, attempt: int) -> float:
    """Return a jittered sleep duration in seconds."""
    base = policy.backoff(attempt)
    base = min(base, policy.max_delay_seconds)
    if base <= 0:
        return 0.0
    jitter = random.uniform(-policy.jitter_ratio, policy.jitter_ratio)
    return max(0.0, min(policy.max_delay_seconds, base * (1.0 + jitter)))


# ── Policy registry ────────────────────────────────────────────────────
# Keyed by ToolResult.error_type (22 types from design doc §13.3 + grok audit).

RETRY_POLICIES: dict[str, RetryPolicy] = {
    # ── retryable: repeat ──
    "timeout": RetryPolicy(
        retryable=True,
        max_retries=3,
        backoff=lambda n: 0.5 * (2**n),
    ),
    "rate_limited": RetryPolicy(
        retryable=True,
        max_retries=2,
        backoff=lambda n: min(60 + 30 * n, 300),
    ),
    "api_error": RetryPolicy(
        retryable=True,
        max_retries=3,
        backoff=lambda n: 1.0 * (2**n),
    ),
    "idle_timeout": RetryPolicy(
        retryable=True,
        max_retries=2,
        backoff=lambda n: 2.0 * (2**n),
    ),
    # ── retryable: reset_transport ──
    "unreachable": RetryPolicy(
        retryable=True,
        action="reset_transport",
        max_retries=5,
        backoff=lambda n: 2.0 * (2**n),
    ),
    "interrupted": RetryPolicy(
        retryable=True,
        action="reset_transport",
        max_retries=3,
        backoff=lambda n: 1.0 * (2**n),
    ),
    "connection_error": RetryPolicy(
        retryable=True,
        action="reset_transport",
        max_retries=5,
        backoff=lambda n: 2.0 * (2**n),
    ),
    # ── retryable: adapt_request ──
    "payload_too_large": RetryPolicy(
        retryable=True,
        action="adapt_request",
        max_retries=2,
    ),
    "context_length_exceeded": RetryPolicy(
        retryable=True,
        action="adapt_request",
        max_retries=2,
    ),
    "image_processing_error": RetryPolicy(
        retryable=True,
        action="adapt_request",
        max_retries=2,
    ),
    # ── retryable: refresh_auth ──
    "auth_expired_refreshable": RetryPolicy(
        retryable=True,
        action="refresh_auth",
        max_retries=2,
        backoff=lambda n: 1.0 * (2**n),
    ),
    # ── fatal (never retry) ──
    "not_found": RetryPolicy(
        retryable=False,
        action="fatal",
    ),
    "hook_error": RetryPolicy(
        retryable=False,
        action="fatal",
    ),
    "permission_denied": RetryPolicy(
        retryable=False,
        action="fatal",
    ),
    # 工具声明了 requires_auth 但调用方没带组织上下文 —— 重试不会让它变好
    "auth_required": RetryPolicy(
        retryable=False,
        action="fatal",
    ),
    "validation_error": RetryPolicy(
        retryable=False,
        action="fatal",
    ),
    # 批次八十二：入参不符合声明 schema —— 确定性失败；只读工具允许模型改参数
    # 恢复（见 tool_observation._ARGUMENT_CODES），非只读工具按 fatal 处理。
    "invalid_arguments": RetryPolicy(
        retryable=False,
        action="fatal",
    ),
    "auth_expired": RetryPolicy(
        retryable=False,
        action="fatal",
    ),
    "budget_exceeded": RetryPolicy(
        retryable=False,
        action="fatal",
    ),
    "ambiguous_input": RetryPolicy(
        retryable=False,
        action="fatal",
    ),
    "permanent_transport_error": RetryPolicy(
        retryable=False,
        action="fatal",
    ),
    "empty_response": RetryPolicy(
        retryable=False,
        action="fatal",
    ),
    "serialization_error": RetryPolicy(
        retryable=False,
        action="fatal",
    ),
    "max_tokens_truncation": RetryPolicy(
        retryable=False,
        action="fatal",
    ),
    "invalid_configuration": RetryPolicy(
        retryable=False,
        action="fatal",
    ),
    "doom_loop_detected": RetryPolicy(
        retryable=False,
        action="fatal",
    ),
    # LLM 跨请求熔断开启（issue #242 第 7 条）：OPEN 期内本步重试必然被门拒绝——
    # 重试只是白付探测成本；fatal → executor 直接走既有降级/fallback 路径。
    "circuit_open": RetryPolicy(
        retryable=False,
        action="fatal",
    ),
    # HITL：人工拒绝（approval_denied）不是"执行失败"——粘滞拒绝下重试同一
    # (tool, args) 毫无意义；fatal → 走既有 fallback/降级链路，结构化失败喂给
    # 反思器继续/收敛（见 app/agent/approval.py）。
    "approval_denied": RetryPolicy(
        retryable=False,
        action="fatal",
    ),
    # 审批服务不可用（暂停无法持久化 → 需审批调用一律未执行）：重试同样不会
    # 变好，fatal 同 deny。
    "approval_unavailable": RetryPolicy(
        retryable=False,
        action="fatal",
    ),
    # Registry fallback for an unclassified handler exception. Declared explicitly
    # (same shape as the get_policy fallback) so the registry's own codes are all
    # visible in this table rather than resolving silently through the default.
    "unknown": RetryPolicy(
        retryable=False,
        action="fatal",
    ),
    # Alias: the registry emits "rate_limited"; this spelling appeared in an
    # earlier contract. Keep both so a mismatch cannot silently become fatal.
    "rate_limit": RetryPolicy(
        retryable=True,
        action="repeat",
        max_retries=2,
    ),
    # ── 批次五十九：LLM 端点错误码（classify_llm_exception）──────────────
    # 400/422/404/409/401/403/其它 4xx 都是调用方错误：换 provider 或重试只会
    # 重复同样的失败，保持 terminal 语义（与批次四十七 failover 矩阵一致）。
    "conflict": RetryPolicy(retryable=False, action="fatal"),
    "auth_error": RetryPolicy(retryable=False, action="fatal"),
    "http_client_error": RetryPolicy(retryable=False, action="fatal"),
    # 只读/幂等工具的**未知错误码**：按工具风险分类后进入此码，允许一次
    # 模型恢复（换参数/换只读工具）。恢复预算由 executor 每步一次兜底；
    # 单个未知码若是真实 terminal，最多也只多一次只读调用。
    "tool_error_recoverable": RetryPolicy(
        retryable=True,
        action="repeat",
        max_retries=1,
        backoff=lambda n: 0.2 * (2**n),
    ),
}


def get_policy(error_type: str) -> RetryPolicy:
    """Lookup with unknown-fallback."""
    return RETRY_POLICIES.get(error_type, RetryPolicy(retryable=False, action="fatal"))

"""个人 AI 模型（用户自带 provider/key）失败的共享契约。

RAG 与 Agent 两条链路共用同一错误码与可操作文案：上游失败必须以 error
事件外发（带机器码，前端四语化），不得把诊断文案当成回答落库。
"""

from __future__ import annotations

import asyncio
from typing import Any

USER_LLM_REQUEST_FAILED_CODE = "USER_LLM_REQUEST_FAILED"
USER_LLM_REQUEST_FAILED_MESSAGE = (
    "个人模型调用失败。请在个人设置的 AI 模型设置中检查 API Key / Base URL，或稍后重试。"
)

# 个人模型客户端的一次性标记：由 llm_settings_service 创建客户端时打上，
# Agent 的 planner/executor 等在异常处理里据此区分「用户配置问题」与
# 「服务端默认模型问题」——只有前者才给可操作文案并中止运行。
USER_LLM_CLIENT_ATTR = "_docmind_user_llm"


class UserLLMRequestError(RuntimeError):
    """个人模型上游失败；聊天/Agent 层据此发 error 事件，不得把诊断当作回答落库。"""


def mark_user_llm_client(client: Any) -> None:
    """给 per-user 客户端打标；失败不影响调用（标记只是增强）。"""
    if client is None:
        return
    try:
        setattr(client, USER_LLM_CLIENT_ATTR, True)
    except Exception:  # noqa: BLE001 - 个别客户端可能禁止属性写入
        return


def is_user_llm_client(client: Any) -> bool:
    # 严格 `is True`：MagicMock/代理对象对未知属性的自动返回值是 truthy，
    # 用 bool(getattr(...)) 会把「未标记」误判成个人模型。
    return getattr(client, USER_LLM_CLIENT_ATTR, False) is True


def is_provider_call_error(exc: BaseException) -> bool:
    """是否为「模型端点调用」类异常（鉴权/连接/超时/限流/HTTP 状态）。

    解析/落盘等下游错误不算：它们不该被提示成「检查 API Key」。
    """
    import httpx
    import openai

    if isinstance(exc, (asyncio.TimeoutError, TimeoutError, httpx.HTTPError)):
        return True
    return isinstance(exc, openai.OpenAIError)


# ── 批次五十九：LLM 异常 → StepRunner/retry_policy 的稳定错误码 ─────────────
# 契约（与 retry_policy 表联动）：
# - 5xx / 429 / 连接不可达 / 连接已建立后的传输中断 / 建流前超时 → 可重试；
# - 400 / 422 / 404 / 409 / 其它 4xx → terminal（不重试、不换 provider）；
# - 返回 ``None`` 表示「不是 LLM 端点异常」，由 StepRunner 走原有未知分支。
def classify_llm_exception(exc: BaseException) -> tuple[str, bool] | None:
    """把 LLM 端点异常映射为 ``(error_type, recoverable)``；非 LLM 异常返回 None。

    ``error_type`` 必须是 ``app.agent.retry_policy.RETRY_POLICIES`` 的键（或
    StepRunner 的通用错误码）。这里是**唯一**分类点：StepRunner 不再把所有非
    超时异常一律压成 ``unexpected``（那会让 5xx 被默认策略判成 fatal）。
    """
    import httpx
    import openai

    from app.core.llm_failfast import (
        LLMFailoverExhaustedError,
        LLMUnreachableError,
        is_llm_unreachable_error,
    )

    if isinstance(exc, LLMUnreachableError):
        return "unreachable", True
    if isinstance(exc, LLMFailoverExhaustedError):
        # 聚合错误只携带固定类别；按「最可恢复」的类别给策略，重试会重新
        # 走完整故障切换链（外层步骤重试预算才是真正的上限）。
        categories = {category for _provider, category in exc.attempts}
        if "rate_limit" in categories:
            return "rate_limited", True
        if "server_error" in categories:
            return "api_error", True
        if "unreachable" in categories:
            return "unreachable", True
        if categories & {"connection", "timeout"}:
            return "connection_error", True
        # auth/permission/config/cooldown：重试同一请求不会变好。
        if "auth" in categories:
            return "auth_error", False
        if "permission" in categories:
            return "permission_denied", False
        return "api_error", True
    if isinstance(exc, openai.AuthenticationError):
        return "auth_error", False
    if isinstance(exc, openai.PermissionDeniedError):
        return "permission_denied", False
    if isinstance(exc, openai.RateLimitError):
        return "rate_limited", True
    if isinstance(exc, openai.APITimeoutError):
        # 建流前/非流式读超时：可重试（读预算已耗只是一次尝试的成本）。
        return "timeout", True
    if isinstance(exc, openai.APIConnectionError):
        if is_llm_unreachable_error(exc):
            return "unreachable", True
        # 连接已建立后的传输中断（RemoteProtocolError/ReadError/...）。
        return "connection_error", True
    if isinstance(exc, openai.APIStatusError):
        status = exc.status_code
        if status >= 500:
            return "api_error", True
        if status == 408:
            return "timeout", True
        if status == 429:
            return "rate_limited", True
        if status in (400, 422):
            return "validation_error", False
        if status == 404:
            return "not_found", False
        if status == 409:
            return "conflict", False
        if status == 401:
            return "auth_error", False
        if status == 403:
            return "permission_denied", False
        # 其余 4xx：调用方错误，换 provider 只会重复同样的失败。
        return "http_client_error", False
    if isinstance(exc, (asyncio.TimeoutError, TimeoutError)):
        return "timeout", True
    if isinstance(exc, httpx.HTTPError):
        return "connection_error", True
    return None

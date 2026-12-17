"""Unified LLM gateway — model capability routing, thinking control, stream usage and cache metrics.

All production chat/reasoning/utility LLM calls route through :func:`gateway_chat_completion`,
which enriches request kwargs (thinking toggles by tier, streaming ``include_usage`` with
safe 400 fallback) and delegates transport/fast-fail/failover to :mod:`app.core.llm_failfast`.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Literal

import openai

from app.core import llm_failfast
from app.core.llm_failures import is_user_llm_client

logger = logging.getLogger(__name__)

LLMTier = Literal["utility", "standard", "reasoning"]

_DEEPSEEK_THINKING_MARKERS = ("v4", "flash", "reasoner", "r1", "thinking", "v3.2")


@dataclass(frozen=True)
class ModelProfile:
    """Normalized provider/model capability profile for gateway routing."""

    family: Literal["deepseek", "openai", "qwen", "generic"]
    thinking_param_style: Literal["none", "deepseek"] = "none"
    supports_stream_usage: bool = True
    requires_reasoning_content_on_tool_turns: bool = False
    cache_usage_style: Literal["none", "deepseek", "openai"] = "none"


@dataclass(frozen=True)
class UsageMetrics:
    """Provider-normalized token and KV prefix-cache usage snapshot."""

    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    cached_prompt_tokens: int = 0
    uncached_prompt_tokens: int = 0
    reasoning_tokens: int = 0

    @property
    def cache_hit_ratio(self) -> float:
        if self.prompt_tokens <= 0:
            return 0.0
        return min(1.0, self.cached_prompt_tokens / self.prompt_tokens)


def resolve_model_profile(model: str | None) -> ModelProfile:
    """Resolve model capability profile from a raw model identifier.

    Unknown or test model names fall back conservatively to ``generic`` with no
    provider-specific payload mutations.
    """
    name = model.strip().lower() if isinstance(model, str) else ""
    if "/" in name:
        name = name.rsplit("/", 1)[-1]

    if name.startswith("deepseek-"):
        if any(marker in name for marker in _DEEPSEEK_THINKING_MARKERS):
            return ModelProfile(
                family="deepseek",
                thinking_param_style="deepseek",
                supports_stream_usage=True,
                requires_reasoning_content_on_tool_turns=True,
                cache_usage_style="deepseek",
            )
        return ModelProfile(
            family="deepseek",
            thinking_param_style="none",
            supports_stream_usage=True,
            requires_reasoning_content_on_tool_turns=False,
            cache_usage_style="deepseek",
        )

    if name.startswith(("gpt-", "o1", "o3", "o4")):
        return ModelProfile(
            family="openai",
            thinking_param_style="none",
            supports_stream_usage=True,
            requires_reasoning_content_on_tool_turns=False,
            cache_usage_style="openai",
        )

    if name.startswith("qwen"):
        return ModelProfile(
            family="qwen",
            thinking_param_style="none",
            supports_stream_usage=True,
            requires_reasoning_content_on_tool_turns=False,
            cache_usage_style="none",
        )

    return ModelProfile(
        family="generic",
        thinking_param_style="none",
        supports_stream_usage=True,
        requires_reasoning_content_on_tool_turns=False,
        cache_usage_style="none",
    )


def _read_attr(obj: Any, key: str) -> Any:
    if obj is None:
        return None
    if isinstance(obj, Mapping):
        return obj.get(key)
    return getattr(obj, key, None)


def _nonneg_int(value: Any) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return value
    return None


def extract_usage_metrics(response_or_chunk: Any) -> UsageMetrics:
    """Extract normalized token counts and cache hit metrics from a completion or stream chunk.

    Strict type checks ensure MagicMock objects or malformed fields safely resolve to ``0``
    without triggering fake ``int(MagicMock()) == 1`` coercion.
    """
    usage = _read_attr(response_or_chunk, "usage")
    if usage is None:
        return UsageMetrics()

    prompt_tokens = _nonneg_int(_read_attr(usage, "prompt_tokens")) or 0
    completion_tokens = _nonneg_int(_read_attr(usage, "completion_tokens")) or 0
    raw_total = _nonneg_int(_read_attr(usage, "total_tokens"))
    total_tokens = raw_total if raw_total is not None else prompt_tokens + completion_tokens

    ds_hit = _nonneg_int(_read_attr(usage, "prompt_cache_hit_tokens"))
    ds_miss = _nonneg_int(_read_attr(usage, "prompt_cache_miss_tokens"))
    prompt_details = _read_attr(usage, "prompt_tokens_details")
    oai_cached = _nonneg_int(_read_attr(prompt_details, "cached_tokens"))

    if ds_hit is not None and (ds_hit > 0 or oai_cached is None):
        cached_prompt_tokens = ds_hit
    elif oai_cached is not None:
        cached_prompt_tokens = oai_cached
    else:
        cached_prompt_tokens = 0
    cached_prompt_tokens = min(cached_prompt_tokens, prompt_tokens) if prompt_tokens > 0 else 0

    if ds_miss is not None:
        uncached_prompt_tokens = ds_miss
    else:
        uncached_prompt_tokens = max(0, prompt_tokens - cached_prompt_tokens)

    completion_details = _read_attr(usage, "completion_tokens_details")
    reasoning_tokens = _nonneg_int(_read_attr(completion_details, "reasoning_tokens")) or 0

    return UsageMetrics(
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        total_tokens=total_tokens,
        cached_prompt_tokens=cached_prompt_tokens,
        uncached_prompt_tokens=uncached_prompt_tokens,
        reasoning_tokens=reasoning_tokens,
    )


def build_thinking_kwargs(
    model: str | None,
    tier: LLMTier,
    existing_extra_body: Mapping[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Compute non-mutating ``extra_body`` thinking parameters for ``tier``.

    Returns ``None`` when no injection is needed (standard tier, non-thinking model, or
    unknown model). Preserves any explicit ``"thinking"`` configuration supplied by caller.
    """
    profile = resolve_model_profile(model)
    if profile.thinking_param_style != "deepseek":
        return None
    if tier == "utility":
        thinking_type = "disabled"
    elif tier == "reasoning":
        thinking_type = "enabled"
    else:
        return None

    updated = dict(existing_extra_body) if isinstance(existing_extra_body, Mapping) else {}
    if "thinking" not in updated:
        updated["thinking"] = {"type": thinking_type}
    return updated


def normalize_assistant_tool_message(
    tool_calls: list[dict[str, Any]],
    *,
    content: str = "",
    reasoning_content: str | None = None,
) -> dict[str, Any]:
    """Build an OpenAI-compatible assistant message preserving optional ``reasoning_content``."""
    message: dict[str, Any] = {
        "role": "assistant",
        "content": content,
        "tool_calls": list(tool_calls),
    }
    if isinstance(reasoning_content, str) and reasoning_content != "":
        message["reasoning_content"] = reasoning_content
    return message


def adapt_kwargs_for_failover_model(
    kwargs: dict[str, Any],
    target_model: str | None,
    *,
    primary_model: str | None = None,
) -> dict[str, Any]:
    """Strip DeepSeek-only payload fields when failing over to non-DeepSeek backup models."""
    del primary_model
    adapted = dict(kwargs)
    target_profile = resolve_model_profile(target_model)

    raw_extra = adapted.get("extra_body")
    if (
        target_profile.thinking_param_style != "deepseek"
        and isinstance(raw_extra, Mapping)
        and "thinking" in raw_extra
    ):
        cleaned_extra = {k: v for k, v in raw_extra.items() if k != "thinking"}
        if cleaned_extra:
            adapted["extra_body"] = cleaned_extra
        else:
            adapted.pop("extra_body", None)

    raw_messages = adapted.get("messages")
    if not target_profile.requires_reasoning_content_on_tool_turns and isinstance(
        raw_messages, list
    ):
        if any(isinstance(msg, Mapping) and "reasoning_content" in msg for msg in raw_messages):
            adapted["messages"] = [
                {k: v for k, v in msg.items() if k != "reasoning_content"}
                if isinstance(msg, Mapping) and "reasoning_content" in msg
                else msg
                for msg in raw_messages
            ]

    return adapted


def _strip_thinking_from_kwargs(call_kwargs: dict[str, Any]) -> dict[str, Any]:
    updated = dict(call_kwargs)
    raw_extra = updated.get("extra_body")
    if isinstance(raw_extra, Mapping):
        cleaned_extra = {k: v for k, v in raw_extra.items() if k != "thinking"}
        if cleaned_extra:
            updated["extra_body"] = cleaned_extra
        else:
            updated.pop("extra_body", None)
    return updated


async def gateway_chat_completion(
    client: Any,
    *,
    read_timeout: float,
    tier: LLMTier = "standard",
    allow_failover: bool = True,
    attribution_sink: dict[str, Any] | None = None,
    include_stream_usage: bool = True,
    _transport: Any = None,
    **kwargs: Any,
):
    """Execute a chat completion through the unified gateway.

    Applies tier-based thinking parameters and streaming usage collection while delegating
    connection fast-fail and provider failover to :func:`app.core.llm_failfast.create_chat_completion`.
    """
    call_kwargs = dict(kwargs)
    raw_caller_extra = call_kwargs.get("extra_body")
    caller_extra = raw_caller_extra if isinstance(raw_caller_extra, Mapping) else None
    caller_supplied_thinking = bool(caller_extra and "thinking" in caller_extra)

    extra_body = build_thinking_kwargs(
        call_kwargs.get("model"),
        tier,
        caller_extra,
    )
    injected_thinking = extra_body is not None and not caller_supplied_thinking
    if extra_body is not None:
        call_kwargs["extra_body"] = extra_body

    profile = resolve_model_profile(call_kwargs.get("model"))
    injected_stream_options = False
    if (
        call_kwargs.get("stream") is True
        and include_stream_usage
        and profile.supports_stream_usage
        and "stream_options" not in call_kwargs
    ):
        call_kwargs["stream_options"] = {"include_usage": True}
        injected_stream_options = True

    transport = _transport if _transport is not None else llm_failfast.create_chat_completion
    effective_allow_failover = bool(allow_failover) and not is_user_llm_client(client)
    transport_meta: dict[str, Any] = {
        "read_timeout": read_timeout,
        "allow_failover": effective_allow_failover,
    }
    if attribution_sink is not None:
        transport_meta["attribution_sink"] = attribution_sink

    for _ in range(2):
        try:
            return await transport(client, **transport_meta, **call_kwargs)
        except openai.APIStatusError as exc:
            if getattr(exc, "status_code", None) != 400:
                raise
            err_text = str(exc).lower()
            if injected_stream_options and (
                "stream_options" in err_text or "include_usage" in err_text
            ):
                logger.warning(
                    "LLM endpoint rejected stream_options (HTTP 400); "
                    "retrying once without stream_options"
                )
                call_kwargs = dict(call_kwargs)
                call_kwargs.pop("stream_options", None)
                injected_stream_options = False
                continue
            if injected_thinking and "thinking" in err_text:
                logger.warning(
                    "LLM endpoint rejected thinking parameter (HTTP 400); "
                    "retrying once without injected thinking"
                )
                call_kwargs = _strip_thinking_from_kwargs(call_kwargs)
                injected_thinking = False
                continue
            raise
    return await transport(client, **transport_meta, **call_kwargs)

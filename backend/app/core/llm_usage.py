"""LLM provider 用量的请求级归因上下文（安全审计 H-05 / M-10）。

背景：检索期查询分解 / HyDE / LLM rerank、文档背景摘要与 GraphRAG 抽取都会
用服务端 key 真实调用 LLM，但 provider 返回的 ``usage`` 在业务代码里被丢弃，
组织月度预算（``token_usage_records`` 聚合）看不到这些成本。

用法：调用方在发起 LLM 调用前用 ``llm_usage_attribution(...)`` 设置归因，
provider 返回后用 ``record_response_usage(resp, model=...)`` 记账。上下文变量
按 asyncio 任务隔离（并发请求互不串号），无归因时记账自动跳过——旧调用方
零改动、零行为变化。

记账是旁路：任何异常只 warning，绝不影响检索/解析主流程。
"""

import logging
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any, Iterator

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class LLMUsageAttribution:
    """一次 LLM 调用的成本归属。

    ``user_id`` 可为 None：``token_usage_records.user_id`` 非空，因此无真实
    用户上下文的调用（纯内部任务）不写库；有用户时按 org/user 归因。
    """

    organization_id: int | None
    user_id: int | None
    source: str
    feature: str | None = None
    task_id: str | None = None
    request_id: str | None = None


_attribution: ContextVar[LLMUsageAttribution | None] = ContextVar(
    "llm_usage_attribution", default=None
)

# 子进程/隔离执行用的用量收集器：命中时只追加记录、不直接写库，由父进程
# 统一回放入库（批次七十五复审：spawn 子进程不继承 contextvars）。
_usage_sink: ContextVar[list[dict[str, Any]] | None] = ContextVar("llm_usage_sink", default=None)


@contextmanager
def collect_usage_records() -> Iterator[list[dict[str, Any]]]:
    """在代码块内收集 LLM 用量记录（不写库）；退出后返回收集列表。"""
    records: list[dict[str, Any]] = []
    token = _usage_sink.set(records)
    try:
        yield records
    finally:
        _usage_sink.reset(token)


async def replay_usage_records(records: list[dict[str, Any]] | None) -> None:
    """把子进程收集的用量记录回放到父进程 DB（旁路失败不抛）。"""
    if not records:
        return
    try:
        from app.api.v1.endpoints.token_usage import record_token_usage
    except Exception:  # noqa: BLE001 — 记账旁路
        logger.warning("LLM 用量回放不可用（不影响解析结果）")
        return
    for record in records:
        try:
            await record_token_usage(db=None, **record)  # type: ignore[arg-type]
        except Exception:  # noqa: BLE001
            logger.warning("LLM 用量回放失败（不影响解析结果）")


def current_llm_usage_attribution() -> LLMUsageAttribution | None:
    return _attribution.get()


@contextmanager
def llm_usage_attribution(attribution: LLMUsageAttribution) -> Iterator[None]:
    """在代码块内启用归因；退出时恢复外层值（支持嵌套）。"""
    token = _attribution.set(attribution)
    try:
        yield
    finally:
        _attribution.reset(token)


def _usage_tokens(response: Any) -> tuple[int, int]:
    usage = getattr(response, "usage", None)
    if usage is None:
        return 0, 0
    try:
        input_tokens = int(getattr(usage, "prompt_tokens", 0) or 0)
        output_tokens = int(getattr(usage, "completion_tokens", 0) or 0)
    except (TypeError, ValueError):
        return 0, 0
    return max(0, input_tokens), max(0, output_tokens)


def _current_request_id() -> str | None:
    try:
        from app.core.request_id import get_request_id

        return get_request_id()
    except Exception:  # noqa: BLE001 — 无请求上下文/旧运行环境
        return None


async def _write_usage_counts(
    input_tokens: int,
    output_tokens: int,
    *,
    model: str | None,
    source: str,
    organization_id: int | None,
    user_id: int | None,
    feature: str | None = None,
    task_id: str | None = None,
    request_id: str | None = None,
) -> None:
    if user_id is None:
        return
    if input_tokens <= 0 and output_tokens <= 0:
        return
    effective_request_id = request_id or _current_request_id()
    sink = _usage_sink.get()
    if sink is not None:
        sink.append(
            {
                "user_id": user_id,
                "organization_id": organization_id,
                "model": model or "unknown",
                "source": source,
                "input_tokens": input_tokens,
                "output_tokens": output_tokens,
                "task_id": task_id,
                "request_id": effective_request_id,
                "feature": feature or source,
            }
        )
        return
    try:
        from app.api.v1.endpoints.token_usage import record_token_usage

        await record_token_usage(
            db=None,  # type: ignore[arg-type] — record_token_usage 使用独立 session
            user_id=user_id,
            organization_id=organization_id,
            model=model or "unknown",
            source=source,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            task_id=task_id,
            request_id=effective_request_id,
            feature=feature or source,
        )
    except Exception:  # noqa: BLE001 — 记账旁路绝不能反噬主流程
        # CodeQL：固定文案、无参数（异常文本可能含请求/凭据）。
        logger.warning("LLM 用量归因写库失败（不影响主流程）")


async def _write_usage(
    response: Any,
    *,
    model: str | None,
    source: str,
    organization_id: int | None,
    user_id: int | None,
    feature: str | None = None,
    task_id: str | None = None,
    request_id: str | None = None,
) -> None:
    input_tokens, output_tokens = _usage_tokens(response)
    await _write_usage_counts(
        input_tokens,
        output_tokens,
        model=model,
        source=source,
        organization_id=organization_id,
        user_id=user_id,
        feature=feature,
        task_id=task_id,
        request_id=request_id,
    )


async def record_response_usage(
    response: Any,
    *,
    model: str | None,
    source: str | None = None,
) -> None:
    """把 provider 返回的 ``usage`` 写入 ``token_usage_records``（旁路失败不抛）。

    - 无归因 / 无 user_id / usage 为 0：静默跳过（不伪造用量）；
    - ``source`` 缺省用归因里的 source；request_id 优先归因值，否则读请求
      contextvar（HTTP 请求内的分解/重排自动带上 run 归因）。
    """
    attribution = _attribution.get()
    if attribution is None:
        return
    await _write_usage(
        response,
        model=model,
        source=source or attribution.source,
        organization_id=attribution.organization_id,
        user_id=attribution.user_id,
        feature=attribution.feature,
        task_id=attribution.task_id,
        request_id=attribution.request_id,
    )


async def record_usage_tokens(
    *,
    input_tokens: int,
    output_tokens: int = 0,
    model: str | None,
    source: str | None = None,
    feature: str | None = None,
    task_id: str | None = None,
    request_id: str | None = None,
) -> None:
    """显式 token 数版本（provider 只回 usage 计数、不回 OpenAI 形状时使用）。

    无归因 / user_id / 计数为 0：静默跳过。Zhipu rerank 等非 chat/embedding
    provider 返回的是 ``usage.total_tokens``，无法交给 ``record_response_usage``
    的 ``prompt_tokens`` 读取器。
    """
    attribution = _attribution.get()
    if attribution is None:
        return
    try:
        input_count = max(0, int(input_tokens or 0))
        output_count = max(0, int(output_tokens or 0))
    except (TypeError, ValueError):
        return
    await _write_usage_counts(
        input_count,
        output_count,
        model=model,
        source=source or attribution.source,
        organization_id=attribution.organization_id,
        user_id=attribution.user_id,
        feature=feature or attribution.feature,
        task_id=attribution.task_id,
        request_id=attribution.request_id,
    )


async def record_response_usage_for(
    response: Any,
    *,
    model: str | None,
    source: str,
    organization_id: int | None,
    user_id: int | None,
    feature: str | None = None,
    task_id: str | None = None,
    request_id: str | None = None,
) -> None:
    """显式归因版本（后台/服务层调用，无需请求级上下文）。"""
    await _write_usage(
        response,
        model=model,
        source=source,
        organization_id=organization_id,
        user_id=user_id,
        feature=feature,
        task_id=task_id,
        request_id=request_id,
    )

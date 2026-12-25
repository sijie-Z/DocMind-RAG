"""LLM 连接级快速失败（issue #467）。

故障注入 QA（2026-10-22）确认：LLM 端点不可达时，RAG 聊天要 ~11s 才暴露错误——
查询改写 1.2s + 重排 LLM 兜底 8s + openai SDK 对连接错误的默认重试与退避 ≈2s。
本模块把「连接阶段未建立」与「服务慢 / 连接已建立后的瞬时中断」区分开，让真正
不可达在 3s 内走降级：

- ``is_llm_unreachable_error``：只把**连接阶段未建立**的失败判为不可达——
  ``APIConnectionError`` 中 cause 链为 ``ConnectError`` / ``ConnectTimeout`` /
  ``ProxyError`` / ``gaierror`` 的（连接被拒 / DNS 失败 / 主机不可达 / 代理不可达），
  以及无 cause 的通用 ``APIConnectionError``（SDK 泛化包装，保守按不可达）。
  连接已建立后的瞬时中断（``RemoteProtocolError`` / ``ReadError`` / ``WriteError``
  / ``EndOfStream``）与读/写/连接池超时、以及**任何未识别的 cause 链**都属于
  **可恢复故障**：不判不可达、不写负缓存、保留有限重试——否则一次 keep-alive
  断连会被放大成数秒的用户可见故障。
- ``create_chat_completion``：单次 chat completion 调用。
  * 连接阶段使用独立短超时（``LLM_CONNECT_TIMEOUT_SECONDS``，默认 1.0s，低于
    改写站 1.2s 外层预算，保证首个串行调用点也能判定并写入负缓存），不占用
    读阶段预算——死主机（SYN 被丢弃）不再拖满 8s 读超时；
  * SDK 级重试关闭（``max_retries=0``），重试由本函数按失败类型决定，
    避免与 SDK 内部重试叠加放大退避时间；
  * 不可达 → 立即抛 ``LLMUnreachableError``，零重试；
  * 读/写/连接池超时 → 原样上抛，零重试（读阶段已花掉完整预算，重试只会成倍拖慢）；
  * 连接已建立后的瞬时中断 + HTTP 408/409/429/5xx → 经
    ``LLM_TRANSIENT_MAX_RETRIES`` 有限重试后上抛。

调用方（RAG 查询改写 / 查询分解 / HyDE / 重排 LLM 兜底 / 流式生成入口）捕获
``LLMUnreachableError`` 后直接走既有降级/错误路径，不再等满读超时。

进程级负缓存按**端点**（``client.base_url``）区分：一次判定不可达后在
``LLM_UNREACHABLE_COOLDOWN_SECONDS``（默认 5s）内，同一端点的调用直接快速失败
——同一 RAG 请求内改写 → 重排 → 生成是串行的，若每个调用点各等一次连接超时，
总耗时仍会成倍放大。任一调用成功即清除；0 关闭。多 worker 部署下每进程一份
（与 executor 熔断器同语义）；不同 base_url 的客户端互不影响（例如 chat 端点
与 /rerank 端点不会互相封锁）。

变异点（对应测试转红）：
- M1：``is_llm_unreachable_error`` 把 ``APITimeoutError``（ReadTimeout）判为
  不可达 → ``test_read_timeout_is_not_unreachable`` 红；
- M2：调用方未传 ``max_retries=0``（SDK 继续重试连接错误）→
  ``test_unreachable_raises_domain_error_without_sdk_retry`` 与
  ``test_rewrite_connection_error_does_not_retry`` 的调用次数/耗时上界红；
- M3：连接阶段未使用独立短超时 → ``test_connect_timeout_comes_from_settings``
  与 ``test_connect_timeout_is_independent_of_read_budget`` 红（断言
  ``with_options`` 收到的 timeout.connect）；
- M4：瞬时故障不重试（含 5xx 与连接已建立后的传输中断）→
  ``test_transient_status_error_is_retried`` /
  ``test_post_connect_transport_error_is_retried_not_unreachable`` 红；
- M5：不可达负缓存缺失、未按端点区分或读超时也写入缓存 →
  ``test_unreachable_mark_short_circuits_next_call`` /
  ``test_unreachable_mark_is_scoped_per_endpoint`` /
  ``test_read_timeout_does_not_mark_endpoint_unreachable`` 红。

LLM 自动故障切换（批次四十七，``LLM_FAILOVER_ENABLED``，默认关闭）：
- 默认关闭时 ``create_chat_completion`` 仍走上面描述的同一条单调用路径——
  链不解析、provider 客户端不构造、熔断器不读写（行为与修前一致）。
- 开启后，主调用（传入的 client/model）先按上述 fast-fail/有限重试语义执行；
  若失败类别属于 **auth(401) / permission(403) / rate_limit(429) / 5xx /
  连接不可达 / 建流前超时**，按 ``LLM_FAILOVER_CHAIN`` 顺序尝试备用
  ``AsyncOpenAI`` 客户端（按 provider 懒构造并缓存）。400/422 等调用方错误
  **不切换**：无论出现在主调用还是任一备用 provider 上，都立即原样上抛，
  不再尝试后续 provider（链上调用方错误的终态语义由
  ``test_chain_provider_caller_error_is_terminal`` 钉住）。
- 每个备用 provider 成功后按 ``name+base_url`` 清除熔断；失败后在
  ``LLM_FAILOVER_COOLDOWN_SECONDS`` 内被跳过（按 provider 隔离，互不封锁）。
  主 provider 的既有端点负缓存（``LLM_UNREACHABLE_COOLDOWN_SECONDS``）保持
  原语义不变，两者不互相替代。
- 全部失败（含冷却跳过）→ :class:`LLMFailoverExhaustedError`，只携带
  ``(provider, 类别)``，**不含密钥、响应体或原始异常文本**（也不链接原始
  异常，避免 traceback 把上游响应体带进日志）。
- 实际使用的 provider/model 通过 contextvar
  (:func:`get_last_llm_attribution`) 暴露，并写结构化 ``llm_failover`` 日志
  事件（from→to / 原因类别 / 耗时）。现有 usage 结构不携带 provider 字段，
  归因暂以 contextvar + 日志表达（阅读方：聊天/用量/审计可在同一任务上下文
  中读取；跨任务不传播）。
- **流式限制（明确文档化）**：只有**建流前**的失败（``await create(...)``
  抛出）会切换 provider。一旦返回流对象、开始产出 token，后续中断不会切到
  别的 provider——跨 provider 的对话中途迁移不在本批范围（重发请求会重复
  计费并可能产生不一致的半段回答）。调用方应把中途失败当普通流错误处理。

failover 变异点（批次四十七，对应测试转红）：
- F1：``_failover_category`` 对 400/422 也返回类别 → 不切换矩阵测试红；
- F2：主调用失败后不尝试链 → 401/403/429/5xx/不可达/超时矩阵红；
- F3：全部失败直接抛原始异常（或聚合异常链接原始异常）→ 聚合/无密钥泄露
  测试红；
- F4：熔断不按 provider 隔离 / 成功不清除 → 熔断跳过/隔离/恢复测试红；
- F5：备用 provider 沿用主 model 而不覆盖为 provider.model → 归因测试红；
- F6：``LLM_FAILOVER_ENABLED=false`` 时仍解析链或仍访问 provider 客户端 →
  默认关闭兼容测试红。
"""

from __future__ import annotations

import asyncio
import contextvars
import inspect
import json
import logging
import time
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Any

import httpx
import openai

from app.core.config import settings

logger = logging.getLogger(__name__)

# 连接阶段未建立的证据（按 cause 类名匹配，同时覆盖 httpx 与 SDK 内置的
# httpx2；这些名字只用于**异常 cause 链**，不会匹配包在 APIConnectionError
# 之外的裸异常）。
_CONNECT_PHASE_CAUSE_NAMES = frozenset(
    {
        "ConnectError",
        "ConnectTimeout",
        "ProxyError",
        "gaierror",
        "ConnectionRefusedError",
    }
)

# 状态码口径与 openai SDK 的 `_should_retry` 一致（408/409/429/5xx）；未实现
# SDK 的 Retry-After / x-should-retry 头语义——标准 OpenAI 兼容端点不会设置
# 这些头，若未来需要可在此扩展。
_TRANSIENT_STATUS_CODES = frozenset({408, 409, 429})

_MAX_BACKOFF_SECONDS = 4.0

# 进程级「端点不可达」负缓存（issue #467）：key = client.base_url。
# 一次连接级失败后，在 LLM_UNREACHABLE_COOLDOWN_SECONDS 内同一端点的调用直接
# 快速失败——同一请求内改写 → 重排 → 生成是串行的，若每个调用点各等一次连接
# 超时，总耗时仍会成倍放大。TTL 很短（默认 5s）且仅在真正判定为不可达时写入；
# 任一调用成功即清除。多 worker 部署下每进程一份（与 executor 熔断器同语义）。
_unreachable_until: dict[str, float] = {}


def _endpoint_key(client) -> str:
    """负缓存键：优先 client.base_url；测试替身无 base_url 时归入占位桶。"""
    base_url = getattr(client, "base_url", None)
    return str(base_url) if base_url else "<unknown>"


def _mark_unreachable(endpoint: str) -> None:
    cooldown = float(settings.LLM_UNREACHABLE_COOLDOWN_SECONDS)
    if cooldown > 0:
        _unreachable_until[endpoint] = time.monotonic() + cooldown


def _clear_unreachable(endpoint: str) -> None:
    _unreachable_until.pop(endpoint, None)


def _unreachable_cooldown_active(endpoint: str) -> bool:
    return _unreachable_until.get(endpoint, 0.0) > time.monotonic()


class LLMUnreachableError(RuntimeError):
    """LLM 端点连接级不可达（issue #467）。

    调用方应直接走降级路径（本地改写 / 原始查询 / 原序重排），不要继续等待
    或重试——连接未建立的失败在当次请求内重试必然还是失败。
    """

    error_type = "llm_unreachable"


def _cause_chain(exc: BaseException | None, max_depth: int = 8) -> Iterator[BaseException]:
    """迭代异常的 cause/context 链（去环、限深）。"""
    seen: set[int] = set()
    current = exc
    while current is not None and id(current) not in seen and len(seen) < max_depth:
        seen.add(id(current))
        yield current
        current = current.__cause__ or current.__context__


def _cause_names(exc: BaseException | None) -> set[str]:
    return {type(cause).__name__ for cause in _cause_chain(exc)}


def is_llm_unreachable_error(exc: BaseException) -> bool:
    """判定异常是否属于「连接阶段不可达」（issue #467）。

    契约：
    - ``APITimeoutError``：只有 cause 链明确为 ConnectError/ConnectTimeout/
      ProxyError/DNS 失败（连接阶段未建立）才算不可达——**读/写/连接池超时是
      可恢复的慢，不算**；无 cause 时保守判为可恢复。
    - 其它 ``APIConnectionError``：cause 链为连接阶段错误，或无 cause（SDK 泛化
      包装「Connection error.」）→ 不可达；连接已建立后的传输中断
      （RemoteProtocolError/ReadError/WriteError/EndOfStream）以及**任何未识别的
      cause** → 可恢复（宁可多一次重试，也不误杀健康端点）。
    - 其它异常（含 APIStatusError 5xx/429）→ False（瞬时故障，走重试策略）。
    """
    if not isinstance(exc, openai.APIConnectionError):
        return False
    cause_names = _cause_names(exc.__cause__ or exc.__context__)
    if isinstance(exc, openai.APITimeoutError):
        return bool(cause_names & _CONNECT_PHASE_CAUSE_NAMES)
    # 白名单：只认连接阶段证据或 SDK 的「无 cause 泛化包装」；其余一律可恢复。
    return bool(cause_names & _CONNECT_PHASE_CAUSE_NAMES) or not cause_names


def _build_timeout(read_timeout: float) -> httpx.Timeout:
    """连接阶段短超时 + 读/写阶段沿用调用方预算（互不侵占）。"""
    connect = float(settings.LLM_CONNECT_TIMEOUT_SECONDS)
    read = max(0.1, float(read_timeout))
    return httpx.Timeout(connect=connect, read=read, write=read, pool=read)


def _is_transient_status(exc: openai.APIStatusError) -> bool:
    return exc.status_code in _TRANSIENT_STATUS_CODES or exc.status_code >= 500


def _backoff_seconds(retries_taken: int) -> float:
    backoff = float(settings.LLM_TRANSIENT_RETRY_BACKOFF_SECONDS) * (2 ** (retries_taken - 1))
    return min(backoff, _MAX_BACKOFF_SECONDS)


# ──────────────────────────────────────────────────────────────
# LLM 自动故障切换（批次四十七）
# ──────────────────────────────────────────────────────────────

# 触发类别（聚合错误/日志只出现这些固定标签，绝不带原始异常文本）。
_CATEGORY_UNREACHABLE = "unreachable"
_CATEGORY_AUTH = "auth"
_CATEGORY_PERMISSION = "permission"
_CATEGORY_RATE_LIMIT = "rate_limit"
_CATEGORY_TIMEOUT = "timeout"
_CATEGORY_CONNECTION = "connection"
_CATEGORY_SERVER_ERROR = "server_error"
_CATEGORY_COOLDOWN = "cooldown"
_CATEGORY_CONFIG_ERROR = "config_error"


@dataclass(frozen=True)
class FailoverProvider:
    """链上的一个备用 provider；``api_key`` 是密钥，绝不出现在日志/异常里。"""

    name: str
    base_url: str
    # repr=False：防御性，避免将来有人 print/log provider 对象时把密钥带出去。
    api_key: str = field(repr=False)
    model: str
    timeout_seconds: float | None = None


@dataclass(frozen=True)
class LLMAttribution:
    """一次成功 chat completion 实际使用的 provider/model（批次四十七归因）。"""

    provider: str
    model: str
    failover: bool


# 实际 provider 归因：contextvar 按任务隔离，聊天请求内同步读取安全。
_llm_attribution: contextvars.ContextVar[LLMAttribution | None] = contextvars.ContextVar(
    "llm_attribution", default=None
)


def get_last_llm_attribution() -> LLMAttribution | None:
    """返回本任务上下文最近一次成功调用实际使用的 provider/model。

    failover 关闭时始终是 ``provider="primary"``。跨任务不传播（contextvar
    语义）；需要跨任务归因的调用方应在请求内读取后随业务记录落库/落日志。
    """
    return _llm_attribution.get()


class LLMFailoverExhaustedError(RuntimeError):
    """主调用与备用链全部失败（或冷却跳过）后的聚合错误（批次四十七）。

    只携带 ``attempts``：``[(provider 标签, 固定类别), ...]``。**消息与属性
    都不含密钥、响应体或原始异常文本**；也不链接原始异常（避免 traceback
    把上游响应体带进日志）。类别是 :func:`_failover_category` 的固定标签。
    """

    error_type = "llm_failover_exhausted"

    def __init__(self, attempts: list[tuple[str, str]]) -> None:
        self.attempts: tuple[tuple[str, str], ...] = tuple(attempts)
        detail = ", ".join(f"{name}={category}" for name, category in self.attempts)
        super().__init__(f"LLM failover exhausted ({detail})")


# 链解析结果缓存：key = 原始配置字符串。非法配置每个不同取值只告警一次；
# 测试改配置后可清空（``_failover_parse_cache.clear()``）。
_failover_parse_cache: dict[str, tuple[FailoverProvider, ...] | None] = {}
# 备用 provider 的 AsyncOpenAI 客户端，按 (name, base_url, api_key) 懒构造并缓存。
_provider_clients: dict[tuple[str, str, str], Any] = {}
# provider 熔断：key = "name|base_url"；值为 monotonic 截止时间。
_provider_unavailable_until: dict[str, float] = {}


def _failover_chain_config_raw() -> str:
    value = getattr(settings, "LLM_FAILOVER_CHAIN", "") or ""
    # 兼容 SecretStr 形态（防御性：当前字段是 str）。
    get_secret = getattr(value, "get_secret_value", None)
    if callable(get_secret):
        value = get_secret()
    return str(value)


def _parse_failover_chain(raw: str) -> tuple[FailoverProvider, ...] | None:
    """解析并严格校验 ``LLM_FAILOVER_CHAIN``；非法即整链禁用（返回 None）。

    告警/日志只报字段名、条目下标和原因，**绝不回显原始 JSON**——非法内容
    里可能包含被截断/拼错的密钥。
    """
    text = (raw or "").strip()
    if not text:
        logger.warning("llm_failover disabled: LLM_FAILOVER_CHAIN is empty")
        return None
    try:
        data = json.loads(text)
    except (TypeError, ValueError):
        logger.warning("llm_failover disabled: LLM_FAILOVER_CHAIN is not valid JSON")
        return None
    if not isinstance(data, list) or not data:
        logger.warning("llm_failover disabled: LLM_FAILOVER_CHAIN must be a non-empty JSON array")
        return None
    providers: list[FailoverProvider] = []
    for index, item in enumerate(data):
        if not isinstance(item, dict):
            logger.warning(
                "llm_failover disabled: LLM_FAILOVER_CHAIN entry #%d must be an object", index
            )
            return None
        name = item.get("name")
        base_url = item.get("base_url")
        api_key = item.get("api_key")
        model = item.get("model")
        if not all(
            isinstance(value, str) and value.strip() for value in (name, base_url, api_key, model)
        ):
            logger.warning(
                "llm_failover disabled: LLM_FAILOVER_CHAIN entry #%d requires non-empty "
                "string name/base_url/api_key/model",
                index,
            )
            return None
        timeout_raw = item.get("timeout_seconds")
        if timeout_raw is None:
            timeout_seconds: float | None = None
        elif (
            isinstance(timeout_raw, bool)
            or not isinstance(timeout_raw, (int, float))
            or not timeout_raw > 0
        ):
            logger.warning(
                "llm_failover disabled: LLM_FAILOVER_CHAIN entry #%d timeout_seconds "
                "must be a positive number",
                index,
            )
            return None
        else:
            timeout_seconds = float(timeout_raw)
        if len(name.strip()) > 128:
            logger.warning(
                "llm_failover disabled: LLM_FAILOVER_CHAIN entry #%d name too long", index
            )
            return None
        providers.append(
            FailoverProvider(
                name=name.strip(),
                base_url=base_url.strip(),
                api_key=api_key,
                model=model.strip(),
                timeout_seconds=timeout_seconds,
            )
        )
    return tuple(providers)


def _failover_chain() -> tuple[FailoverProvider, ...] | None:
    """当前生效的备用链；关闭/非法/空链一律 None（等价于功能关闭）。"""
    if not bool(getattr(settings, "LLM_FAILOVER_ENABLED", False)):
        return None
    raw = _failover_chain_config_raw()
    if raw not in _failover_parse_cache:
        _failover_parse_cache[raw] = _parse_failover_chain(raw)
    return _failover_parse_cache[raw]


def _provider_key(provider: FailoverProvider) -> str:
    """熔断键：按 provider name + base_url 隔离（同 provider 不同 key 视为同一路由）。"""
    return f"{provider.name}|{provider.base_url}"


def _provider_cooldown_active(key: str) -> bool:
    return _provider_unavailable_until.get(key, 0.0) > time.monotonic()


def _mark_provider_failure(key: str) -> None:
    cooldown = float(getattr(settings, "LLM_FAILOVER_COOLDOWN_SECONDS", 60.0))
    if cooldown > 0:
        _provider_unavailable_until[key] = time.monotonic() + cooldown


def _clear_provider_failure(key: str) -> None:
    _provider_unavailable_until.pop(key, None)


def _build_provider_client(provider: FailoverProvider):
    """构造备用 provider 的 SDK 客户端（测试可 monkeypatch 本函数注入替身）。"""
    return openai.AsyncOpenAI(api_key=provider.api_key, base_url=provider.base_url)


def _get_provider_client(provider: FailoverProvider):
    key = (provider.name, provider.base_url, provider.api_key)
    client = _provider_clients.get(key)
    if client is None:
        client = _build_provider_client(provider)
        _provider_clients[key] = client
    return client


async def close_failover_clients() -> None:
    """关闭并清空缓存的备用 provider 客户端（绑定当前事件循环的 httpx 池）。

    worker 进程内 supervisor 跨 ``asyncio.run`` 复用本模块时，必须在旧循环
    关闭前释放客户端；下一次循环按需重新构造。
    """
    clients = list(_provider_clients.values())
    _provider_clients.clear()
    for client in clients:
        close = getattr(client, "close", None)
        if not callable(close):
            continue
        try:
            result = close()
            if inspect.isawaitable(result):
                await result
        except Exception as e:  # noqa: BLE001 - 关闭失败只告警，不阻断收口
            logger.warning("llm_failover_client_close_failed type=%s", type(e).__name__)


def _failover_category(exc: BaseException) -> str | None:
    """把异常映射为固定类别；None = 调用方错误/未知，**不切换**。

    触发（批次四十七契约）：401、403、429、5xx、连接不可达（含连接阶段
    超时导致的 ``LLMUnreachableError``）、建流前超时、连接已建立后的传输中断。
    不触发：400/422 及其它 4xx（请求参数、内容策略等调用方错误）——换
    provider 只会重复同样的失败，还可能把真实错误信息掩盖成聚合错误。
    """
    if isinstance(exc, LLMUnreachableError):
        return _CATEGORY_UNREACHABLE
    if isinstance(exc, openai.AuthenticationError):
        return _CATEGORY_AUTH
    if isinstance(exc, openai.PermissionDeniedError):
        return _CATEGORY_PERMISSION
    if isinstance(exc, openai.RateLimitError):
        return _CATEGORY_RATE_LIMIT
    if isinstance(exc, openai.APITimeoutError):
        return _CATEGORY_TIMEOUT
    if isinstance(exc, openai.APIConnectionError):
        return _CATEGORY_CONNECTION
    if isinstance(exc, openai.APIStatusError):
        if exc.status_code >= 500:
            return _CATEGORY_SERVER_ERROR
        if exc.status_code == 408:
            return _CATEGORY_TIMEOUT
    return None


def _safe_model_name(kwargs: dict[str, Any]) -> str:
    model = kwargs.get("model")
    return model if isinstance(model, str) else ""


def _record_attribution(attribution: LLMAttribution, sink: dict[str, Any] | None) -> None:
    """写 contextvar +（可选）跨任务 sink。

    ``StepRunner`` 用 ``asyncio.wait_for`` 把调用包进独立 Task，Task 内对
    contextvar 的写入不会回传到调用方上下文——executor 主调用点因此还必须
    用可变 dict 承接归因（批次五十九评审发现，不能只在 contextvar）。
    """
    _llm_attribution.set(attribution)
    if sink is not None:
        try:
            sink["attribution"] = attribution
        except Exception:  # noqa: BLE001 — 归因 sink 不得打断主调用
            pass


async def _create_with_failover(
    client,
    *,
    read_timeout: float,
    chain,
    attribution_sink: dict[str, Any] | None = None,
    **kwargs: Any,
):
    """主调用 + 备用链执行器（仅在 failover 开启时进入）。语义见模块 docstring。"""
    started = time.monotonic()
    primary_model = _safe_model_name(kwargs)
    attempts: list[tuple[str, str]] = []
    _llm_attribution.set(None)
    if attribution_sink is not None:
        attribution_sink.pop("attribution", None)

    try:
        result = await _create_single(client, read_timeout=read_timeout, **kwargs)
    except Exception as primary_exc:  # noqa: BLE001 - 分类后才决定是否切换
        category = _failover_category(primary_exc)
        if category is None:
            # 调用方错误（400/422 等）：不切换，保持原有异常语义。
            raise
        attempts.append(("primary", category))
        logger.warning(
            "llm_failover event=primary_failed reason=%s model=%s elapsed_ms=%.1f",
            category,
            primary_model,
            (time.monotonic() - started) * 1000.0,
        )
    else:
        _record_attribution(
            LLMAttribution(provider="primary", model=primary_model, failover=False),
            attribution_sink,
        )
        return result

    for provider in chain:
        key = _provider_key(provider)
        if _provider_cooldown_active(key):
            attempts.append((provider.name, _CATEGORY_COOLDOWN))
            continue
        provider_started = time.monotonic()
        try:
            provider_client = _get_provider_client(provider)
        except Exception as exc:  # noqa: BLE001 - 单个 provider 配置错误不中断整链
            _mark_provider_failure(key)
            attempts.append((provider.name, _CATEGORY_CONFIG_ERROR))
            logger.warning(
                "llm_failover event=provider_failed provider=%s reason=%s error=%s",
                provider.name,
                _CATEGORY_CONFIG_ERROR,
                type(exc).__name__,
            )
            continue
        provider_kwargs = dict(kwargs)
        provider_kwargs["model"] = provider.model
        from app.core.llm_gateway import adapt_kwargs_for_failover_model

        provider_kwargs = adapt_kwargs_for_failover_model(
            provider_kwargs, provider.model, primary_model=primary_model
        )
        provider_read_timeout = (
            provider.timeout_seconds if provider.timeout_seconds is not None else read_timeout
        )
        try:
            result = await _create_single(
                provider_client, read_timeout=provider_read_timeout, **provider_kwargs
            )
        except Exception as provider_exc:  # noqa: BLE001 - 分类后决定继续/上抛
            category = _failover_category(provider_exc)
            if category is None:
                # 调用方错误（400/422 等）在链上同样是终态：继续换 provider 只会
                # 重复同样的失败并掩盖真实错误。立即原样上抛，**不尝试后续
                # provider**——主调用与所有备用 provider 同一语义（评审 S1）。
                raise
            _mark_provider_failure(key)
            attempts.append((provider.name, category))
            logger.warning(
                "llm_failover event=provider_failed provider=%s reason=%s model=%s elapsed_ms=%.1f",
                provider.name,
                category,
                provider.model,
                (time.monotonic() - provider_started) * 1000.0,
            )
            continue
        _clear_provider_failure(key)
        _record_attribution(
            LLMAttribution(provider=provider.name, model=provider.model, failover=True),
            attribution_sink,
        )
        logger.info(
            "llm_failover event=switched from=primary to=%s reason=%s from_model=%s "
            "to_model=%s elapsed_ms=%.1f",
            provider.name,
            attempts[0][1],
            primary_model,
            provider.model,
            (time.monotonic() - started) * 1000.0,
        )
        return result

    logger.error(
        "llm_failover event=exhausted attempts=%s elapsed_ms=%.1f",
        ",".join(f"{name}:{category}" for name, category in attempts),
        (time.monotonic() - started) * 1000.0,
    )
    # 故意不链接原始异常：聚合错误必须只含分类，不能把上游响应体/密钥经
    # traceback 带出去（要求原文：categories only, no secrets/raw bodies）。
    raise LLMFailoverExhaustedError(attempts) from None


async def _create_single(client, *, read_timeout: float, **kwargs: Any):
    """单次调用 ``client.chat.completions.create``，带连接级 fast-fail。

    ``client`` 需为 openai ``AsyncOpenAI``（或其 ``with_options`` 视图）。
    返回 SDK 的 chat completion 对象；异常语义见模块 docstring。
    重试策略（变异点 M2/M4）：
    - 连接类不可达（``LLMUnreachableError``）零重试；
    - 可恢复超时零重试（已花掉完整读预算）；
    - 连接已建立后的瞬时中断与 408/409/429/5xx 按
      ``LLM_TRANSIENT_MAX_RETRIES`` 重试（指数退避）。
    """
    endpoint = _endpoint_key(client)
    if _unreachable_cooldown_active(endpoint):
        # 同请求内后续调用点 / 冷却窗口内的下一请求：直接失败，不再触达网络。
        raise LLMUnreachableError(
            "LLM endpoint recently detected unreachable (cooldown active; skip call)"
        )
    timeout = _build_timeout(read_timeout)
    # SDK 级重试关闭：连接类错误必须零重试；瞬时故障由下方循环控制——
    # 两套重试叠加会让退避时间成倍放大（issue #467 的 11s 路径之一）。
    # 鸭子类型客户端（单测替身 / 非 SDK 适配器）没有 with_options 时保持原对象：
    # 语义不变（调用方本就依赖其自身超时/重试），不能因此把测试或适配器打死。
    # 用**类**上的 with_options 判定，而不是实例属性：MagicMock 对任意属性都
    # 返回可调用替身，会把真实配置的 create 替身挡在 with_options 副本后面。
    with_options = getattr(type(client), "with_options", None)
    if callable(with_options):
        fast_client = client.with_options(max_retries=0, timeout=timeout)
    else:
        fast_client = client
    max_retries = max(0, int(settings.LLM_TRANSIENT_MAX_RETRIES))
    retries_taken = 0
    while True:
        try:
            result = await fast_client.chat.completions.create(**kwargs)
            _clear_unreachable(endpoint)
            return result
        except openai.APITimeoutError as exc:
            if is_llm_unreachable_error(exc):
                _mark_unreachable(endpoint)
                raise LLMUnreachableError(
                    f"LLM endpoint unreachable (connect phase timeout): {exc}"
                ) from exc
            # 读/写/连接池超时：可恢复的慢，不重试也不误判（调用方原降级路径）。
            raise
        except openai.APIConnectionError as exc:
            if is_llm_unreachable_error(exc):
                _mark_unreachable(endpoint)
                raise LLMUnreachableError(f"LLM endpoint unreachable: {exc}") from exc
            # 连接已建立后的瞬时中断（RemoteProtocolError/ReadError/...）：
            # 与 5xx 共用有限重试预算；SDK 默认也会重试这类错误。
            if retries_taken < max_retries:
                retries_taken += 1
                await asyncio.sleep(_backoff_seconds(retries_taken))
                continue
            raise
        except openai.APIStatusError as exc:
            if retries_taken < max_retries and _is_transient_status(exc):
                retries_taken += 1
                await asyncio.sleep(_backoff_seconds(retries_taken))
                continue
            raise


async def create_chat_completion(
    client,
    *,
    read_timeout: float,
    allow_failover: bool = True,
    attribution_sink: dict[str, Any] | None = None,
    **kwargs: Any,
):
    """调用 ``client.chat.completions.create``，带连接级 fast-fail 与可选故障切换。

    failover 关闭（默认）时，本函数与修前完全同路径：直接执行
    :func:`_create_single`，不解析链、不构造备用客户端、不读写熔断器。
    failover 开启时，主调用仍用传入的 ``client``/``kwargs``（含 ``model``）
    并保持既有 fast-fail/有限重试语义；仅在触发类别（401/403/429/5xx/不可达/
    建流前超时）下按链顺序切换，备用 provider 使用自己的 ``model`` 与
    ``timeout_seconds``（缺省沿用 ``read_timeout``）。流式调用同样适用——
    只要 ``await`` 尚在建立流对象，失败即可切换；返回流之后的中断不切换。

    ``allow_failover=False``（批次五十九）：调用方显式禁用切换链。用于**个人
    模型客户端**（用户自带 key/base URL）——把用户提示词切到服务端备用
    provider 属于跨租户数据外泄，必须只保留连接级 fast-fail / 有限重试。
    ``attribution_sink``（批次五十九）：可选可变 dict；成功时写入
    ``sink["attribution"] = LLMAttribution``。用于 ``asyncio.wait_for`` 等
    跨 Task 边界（Task 内 contextvar 写入不会回传到调用方）。两个参数都不会
    透传给 SDK。
    """
    chain = _failover_chain() if allow_failover else None
    if chain is None:
        result = await _create_single(client, read_timeout=read_timeout, **kwargs)
        _record_attribution(
            LLMAttribution(provider="primary", model=_safe_model_name(kwargs), failover=False),
            attribution_sink,
        )
        return result
    return await _create_with_failover(
        client,
        read_timeout=read_timeout,
        chain=chain,
        attribution_sink=attribution_sink,
        **kwargs,
    )

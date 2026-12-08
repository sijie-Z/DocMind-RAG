"""批次四十七：LLM 自动故障切换（``app/core/llm_failfast.py``）单元契约。

修前行为：只有静态默认模型 + 连接级 fail-fast/有限重试；provider 401/403/
429/5xx/不可达时直接失败，RAG 生成无任何自动切换。

修复后契约：
- ``LLM_FAILOVER_ENABLED`` 默认 false：``create_chat_completion`` 与修前同路径
  （不解析链、不构造 provider 客户端、不读写熔断器），异常语义逐字不变；
- 开启后主调用（传入 client/model）先走既有 fast-fail/有限重试；仅在
  auth(401)/permission(403)/rate_limit(429)/5xx/连接不可达/建流前超时时按
  ``LLM_FAILOVER_CHAIN`` 顺序切换；400/422 等调用方错误不切换；
- 全部失败 => ``LLMFailoverExhaustedError``，只含 (provider, 类别)，不含
  密钥/响应体/原始异常文本，且不链接原始异常；
- 熔断按 provider(name+base_url) 隔离：失败后 cooldown 内跳过，成功清除；
- 流式：建流前失败可切换；返回流对象后的中断不切换（文档化限制）；
- 实际 provider/model 经 contextvar 归因，并写结构化 ``llm_failover`` 日志；
- 配置非法/空链 => 告警并保持关闭，不崩溃；密钥不进日志/审计/--dump-config。

变异点（对应测试转红）：
F1 ``_failover_category`` 对 400/422 返回类别 → caller-error 用例红；
F2 主调用失败后不尝试链 → trigger 矩阵用例红；
F3 聚合异常链接原始异常/带原始文本 → aggregate/no-secret 用例红；
F4 熔断不隔离/成功不清除 → breaker 用例红；
F5 备用 provider 未覆盖 model/timeout → model/timeout 用例红；
F6 failover 关闭时仍解析链/构造客户端 → default-disabled 用例红。
"""

import contextlib
import json
import logging
from types import SimpleNamespace

import httpx
import openai
import pytest

import app.core.llm_failfast as llm_failfast_mod
from app.core.config import Settings, settings
from app.core.config.loader import mask_secrets
from app.core.llm_failfast import (
    LLMFailoverExhaustedError,
    create_chat_completion,
    get_last_llm_attribution,
)

_SECRET = "sk-b47-super-secret-do-not-log"
_RAW_BODY = "raw-upstream-body-do-not-propagate"


@pytest.fixture(autouse=True)
def _isolate_failover_state(monkeypatch):
    """进程级状态（负缓存/熔断/provider 客户端/链解析缓存）按用例隔离。"""
    llm_failfast_mod._unreachable_until.clear()
    llm_failfast_mod._provider_unavailable_until.clear()
    llm_failfast_mod._provider_clients.clear()
    llm_failfast_mod._failover_parse_cache.clear()
    # 主调用的瞬时重试在 failover 契约测试中关掉，避免把 5xx 用例放大成
    # “初始 + 重试”并掩盖切换次数（重试语义由 issue #467 套件独立钉住）。
    monkeypatch.setattr(settings, "LLM_TRANSIENT_MAX_RETRIES", 0)
    monkeypatch.setattr(settings, "LLM_TRANSIENT_RETRY_BACKOFF_SECONDS", 0.0)
    yield
    llm_failfast_mod._unreachable_until.clear()
    llm_failfast_mod._provider_unavailable_until.clear()
    llm_failfast_mod._provider_clients.clear()
    llm_failfast_mod._failover_parse_cache.clear()


def _request(url: str = "http://llm.invalid/v1/chat/completions") -> httpx.Request:
    return httpx.Request("POST", url)


def _status_error(code: int, message: str = "boom") -> openai.APIStatusError:
    return openai.APIStatusError(
        message, response=httpx.Response(code, request=_request()), body=None
    )


def _error_cls(code: int, message: str = "boom") -> openai.APIStatusError:
    response = httpx.Response(code, request=_request())
    cls = {
        400: openai.BadRequestError,
        401: openai.AuthenticationError,
        403: openai.PermissionDeniedError,
        422: openai.UnprocessableEntityError,
        429: openai.RateLimitError,
        500: openai.InternalServerError,
    }[code]
    return cls(message, response=response, body=None)


def _timeout_error(cause: BaseException) -> openai.APITimeoutError:
    try:
        raise openai.APITimeoutError(request=_request()) from cause
    except openai.APITimeoutError as exc:
        return exc


def _provider(
    name: str = "provider-a",
    base_url: str = "http://provider-a.invalid/v1",
    model: str = "provider-a-model",
    timeout_seconds: float | None = None,
    api_key: str = _SECRET,
) -> dict:
    item = {"name": name, "base_url": base_url, "api_key": api_key, "model": model}
    if timeout_seconds is not None:
        item["timeout_seconds"] = timeout_seconds
    return item


def _configure(monkeypatch, providers, *, enabled: bool = True, cooldown: float = 60.0):
    monkeypatch.setattr(settings, "LLM_FAILOVER_ENABLED", enabled)
    monkeypatch.setattr(
        settings, "LLM_FAILOVER_CHAIN", json.dumps(providers) if providers is not None else ""
    )
    monkeypatch.setattr(settings, "LLM_FAILOVER_COOLDOWN_SECONDS", cooldown)


def _install_provider_clients(monkeypatch, mapping: dict[str, object]):
    monkeypatch.setattr(
        llm_failfast_mod,
        "_build_provider_client",
        lambda provider: mapping[provider.base_url],
    )


class _View:
    """``with_options`` 副本：与生产 SDK 一样，重试/超时只作用于副本。"""

    def __init__(self, parent):
        self._parent = parent
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

    async def _create(self, **kwargs):
        return await self._parent._create(**kwargs)


class _FakeClient:
    """最小 SDK 形状：记录调用，按脚本返回/抛出；可指定 base_url 隔离负缓存。"""

    def __init__(self, results, base_url: str = "http://llm.invalid/v1"):
        self._results = list(results)
        self.base_url = base_url
        self.attempts = 0
        self.with_options_calls: list[dict] = []
        self.create_calls: list[dict] = []
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

    async def _create(self, **kwargs):
        self.create_calls.append(kwargs)
        result = self._results[min(self.attempts, len(self._results) - 1)]
        self.attempts += 1
        if isinstance(result, BaseException):
            raise result
        return result

    def with_options(self, **kwargs):
        self.with_options_calls.append(kwargs)
        return _View(self)


def _ok(content: str = "ok") -> SimpleNamespace:
    return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=content))])


class _DeltaStream:
    def __init__(self, contents: list[str]):
        self._contents = list(contents)
        self.closed = False

    def __aiter__(self):
        async def _gen():
            for content in self._contents:
                yield SimpleNamespace(
                    choices=[SimpleNamespace(delta=SimpleNamespace(content=content))]
                )

        return _gen()

    async def close(self):
        self.closed = True


class _MidStreamBroken:
    def __aiter__(self):
        async def _gen():
            yield SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content="半"))])
            raise RuntimeError("mid-stream disconnect")

        return _gen()


@contextlib.contextmanager
def _capture_failover_logs(caplog):
    with caplog.at_level(logging.DEBUG, logger="app.core.llm_failfast"):
        yield caplog


# ── 配置：默认关闭 / 非法配置安全降级 / 密钥打码 ──────────────────────


def test_config_defaults_are_disabled():
    fields = Settings.model_fields
    assert fields["LLM_FAILOVER_ENABLED"].default is False
    assert fields["LLM_FAILOVER_CHAIN"].default == ""
    assert fields["LLM_FAILOVER_COOLDOWN_SECONDS"].default == pytest.approx(60.0)


@pytest.mark.asyncio
async def test_default_disabled_does_not_parse_or_touch_chain(monkeypatch, caplog):
    """F6 判别：开关关闭时即使链配置合法，也不构造 provider 客户端/不切换。"""
    _configure(monkeypatch, [_provider()], enabled=False)

    def _boom(provider):  # pragma: no cover - 被调用即红
        raise AssertionError(f"failover disabled but provider client built: {provider.name}")

    monkeypatch.setattr(llm_failfast_mod, "_build_provider_client", _boom)
    primary = _FakeClient([_status_error(503)], base_url="http://primary.invalid/v1")

    with pytest.raises(openai.APIStatusError):
        await create_chat_completion(primary, read_timeout=5.0, model="primary-model", messages=[])

    assert primary.attempts == 1, "关闭时保持既有语义（本次关掉了瞬时重试）"
    assert llm_failfast_mod._provider_unavailable_until == {}
    assert llm_failfast_mod._provider_clients == {}
    assert "llm_failover" not in caplog.text, "feature 关闭不应产生 failover 日志"


@pytest.mark.asyncio
async def test_default_disabled_success_returns_primary_result(monkeypatch):
    _configure(monkeypatch, [_provider()], enabled=False)
    sentinel = object()
    primary = _FakeClient([sentinel], base_url="http://primary.invalid/v1")

    result = await create_chat_completion(
        primary, read_timeout=5.0, model="primary-model", messages=[]
    )

    assert result is sentinel
    attribution = get_last_llm_attribution()
    assert attribution is not None
    assert (attribution.provider, attribution.model, attribution.failover) == (
        "primary",
        "primary-model",
        False,
    )


@pytest.mark.parametrize(
    "chain",
    [
        "not-json",
        "",
        "[]",
        "{}",
        '[{"name": "only-name"}]',
        '[{"name":"a","base_url":"http://a/v1","api_key":"k","model":"m","timeout_seconds":0}]',
        '[{"name":"a","base_url":"http://a/v1","api_key":"k","model":"m","timeout_seconds":true}]',
    ],
)
@pytest.mark.asyncio
async def test_invalid_chain_disables_feature_with_warning(monkeypatch, caplog, chain):
    monkeypatch.setattr(settings, "LLM_FAILOVER_ENABLED", True)
    monkeypatch.setattr(settings, "LLM_FAILOVER_CHAIN", chain)
    monkeypatch.setattr(settings, "LLM_FAILOVER_COOLDOWN_SECONDS", 60.0)
    monkeypatch.setattr(
        llm_failfast_mod,
        "_build_provider_client",
        lambda provider: pytest.fail("invalid chain must not build provider clients"),
    )
    primary = _FakeClient([_status_error(500)], base_url="http://primary.invalid/v1")

    with caplog.at_level(logging.WARNING, logger="app.core.llm_failfast"):
        with pytest.raises(openai.APIStatusError):
            await create_chat_completion(
                primary, read_timeout=5.0, model="primary-model", messages=[]
            )

    assert "llm_failover disabled" in caplog.text, "非法配置必须告警并保持关闭"
    assert chain == "" or chain not in caplog.text, "告警不得回显原始链内容（可能含密钥）"


def test_mask_secrets_hides_failover_chain():
    masked = mask_secrets({"LLM_FAILOVER_CHAIN": json.dumps([_provider()])})
    assert masked["LLM_FAILOVER_CHAIN"] == "***"
    assert _SECRET not in json.dumps(masked)


def test_provider_repr_does_not_leak_api_key():
    provider = llm_failfast_mod.FailoverProvider(
        name="a", base_url="http://a.invalid/v1", api_key=_SECRET, model="m"
    )
    assert _SECRET not in repr(provider)


def test_yaml_layer_rejects_plaintext_failover_chain():
    """YAML/patch 层禁止明文密钥：链只能经环境变量/.env 提供。"""
    from app.core.config.schema import ConfigError, validate_settings_map

    with pytest.raises(ConfigError):
        validate_settings_map({"LLM_FAILOVER_CHAIN": json.dumps([_provider()])}, origin="test")
    # ${...} 占位符（部署侧插值）仍允许。
    validate_settings_map({"LLM_FAILOVER_CHAIN": "${LLM_FAILOVER_CHAIN}"}, origin="test")


# ── 触发矩阵：401/403/429/5xx/不可达/建流前超时 → 切换并成功 ────────────


@pytest.mark.parametrize(
    "primary_error",
    [
        pytest.param(_error_cls(401, "auth failed"), id="401-auth"),
        pytest.param(_error_cls(403, "forbidden"), id="403-permission"),
        pytest.param(_error_cls(429, "rate limited"), id="429-rate-limit"),
        pytest.param(_status_error(500), id="500-server"),
        pytest.param(_status_error(503), id="503-server"),
        pytest.param(_status_error(408), id="408-timeout-status"),
        pytest.param(openai.APIConnectionError(request=_request()), id="unreachable"),
        pytest.param(_timeout_error(httpx.ReadTimeout("slow")), id="pre-stream-timeout"),
    ],
)
@pytest.mark.asyncio
async def test_trigger_categories_fall_back_and_succeed(monkeypatch, caplog, primary_error):
    _configure(monkeypatch, [_provider()])
    primary = _FakeClient([primary_error], base_url="http://primary.invalid/v1")
    provider_client = _FakeClient([_ok("fallback")], base_url="http://provider-a.invalid/v1")
    _install_provider_clients(monkeypatch, {"http://provider-a.invalid/v1": provider_client})

    with _capture_failover_logs(caplog):
        result = await create_chat_completion(
            primary, read_timeout=5.0, model="primary-model", messages=[]
        )

    assert result.choices[0].message.content == "fallback"
    assert primary.attempts == 1
    assert provider_client.attempts == 1
    assert primary.create_calls[0]["model"] == "primary-model"
    assert provider_client.create_calls[0]["model"] == "provider-a-model", (
        "F5：备用 provider 必须使用自己的 model"
    )
    attribution = get_last_llm_attribution()
    assert attribution is not None
    assert (attribution.provider, attribution.model, attribution.failover) == (
        "provider-a",
        "provider-a-model",
        True,
    )
    assert "llm_failover event=switched" in caplog.text
    assert _SECRET not in caplog.text


@pytest.mark.parametrize(
    "primary_error",
    [
        pytest.param(_error_cls(400, "bad request"), id="400-bad-request"),
        pytest.param(_error_cls(422, "unprocessable"), id="422-unprocessable"),
        pytest.param(_error_cls(400, "content policy"), id="400-content-policy"),
    ],
)
@pytest.mark.asyncio
async def test_caller_errors_do_not_fail_over(monkeypatch, primary_error):
    """F1 判别：400/422 是调用方错误，换 provider 只会重复失败。"""
    _configure(monkeypatch, [_provider()])
    provider_client = _FakeClient([_ok()], base_url="http://provider-a.invalid/v1")
    _install_provider_clients(monkeypatch, {"http://provider-a.invalid/v1": provider_client})
    primary = _FakeClient([primary_error], base_url="http://primary.invalid/v1")

    with pytest.raises(type(primary_error)):
        await create_chat_completion(primary, read_timeout=5.0, model="primary-model", messages=[])

    assert provider_client.attempts == 0, "调用方错误不得切换 provider"
    assert primary.attempts == 1


@pytest.mark.parametrize(
    "caller_error",
    [
        pytest.param(_error_cls(400, "bad request"), id="400"),
        pytest.param(_error_cls(422, "unprocessable"), id="422"),
    ],
)
@pytest.mark.asyncio
async def test_chain_provider_caller_error_is_terminal(monkeypatch, caller_error):
    """S1 判别：链上任一备用 provider 的调用方错误都是终态。

    主调用先以可切换错误（503）失败后尝试 A；A 返回 400/422 时必须原样上抛，
    **不得继续尝试 B**——继续只会重复同样的失败，并把真实错误掩盖成聚合错误。
    """
    chain = [
        _provider(name="a", base_url="http://provider-a.invalid/v1"),
        _provider(name="b", base_url="http://provider-b.invalid/v1"),
    ]
    _configure(monkeypatch, chain)
    primary = _FakeClient([_status_error(503)], base_url="http://primary.invalid/v1")
    a = _FakeClient([caller_error], base_url="http://provider-a.invalid/v1")
    b = _FakeClient([_ok("must-not-be-called")], base_url="http://provider-b.invalid/v1")
    _install_provider_clients(
        monkeypatch,
        {"http://provider-a.invalid/v1": a, "http://provider-b.invalid/v1": b},
    )

    with pytest.raises(type(caller_error)):
        await create_chat_completion(primary, read_timeout=5.0, model="primary-model", messages=[])

    assert a.attempts == 1, "A 的调用方错误必须原样暴露"
    assert b.attempts == 0, "链上 provider 的调用方错误必须终止整链，不得尝试后续 provider"
    assert get_last_llm_attribution() is None, "失败调用不得留下成功归因"


# ── 全链失败：聚合错误，只含类别，不含密钥/正文 ────────────────────────


@pytest.mark.asyncio
async def test_all_providers_fail_returns_aggregate_without_secrets(monkeypatch, caplog):
    """F3 判别：聚合异常只含 (provider, 类别)，不链接原始异常。"""
    chain = [
        _provider(name="a", base_url="http://provider-a.invalid/v1"),
        _provider(name="b", base_url="http://provider-b.invalid/v1"),
    ]
    _configure(monkeypatch, chain)
    primary = _FakeClient([_status_error(500)], base_url="http://primary.invalid/v1")
    a = _FakeClient([_error_cls(429, _RAW_BODY)], base_url="http://provider-a.invalid/v1")
    b = _FakeClient([_error_cls(401, _RAW_BODY)], base_url="http://provider-b.invalid/v1")
    _install_provider_clients(
        monkeypatch,
        {"http://provider-a.invalid/v1": a, "http://provider-b.invalid/v1": b},
    )

    with caplog.at_level(logging.DEBUG, logger="app.core.llm_failfast"):
        with pytest.raises(LLMFailoverExhaustedError) as caught:
            await create_chat_completion(
                primary, read_timeout=5.0, model="primary-model", messages=[]
            )

    exc = caught.value
    assert exc.attempts == (
        ("primary", "server_error"),
        ("a", "rate_limit"),
        ("b", "auth"),
    )
    text = f"{exc} {exc!r}"
    assert "server_error" in text and "rate_limit" in text and "auth" in text
    assert _SECRET not in text, "聚合异常不得泄露密钥"
    assert _RAW_BODY not in text, "聚合异常不得携带上游响应体"
    assert exc.__cause__ is None, "不得链接原始异常（traceback 会带出响应体）"
    assert _SECRET not in caplog.text
    assert _RAW_BODY not in caplog.text
    assert "llm_failover event=exhausted" in caplog.text


# ── 熔断：跳过 / 隔离 / 成功清除 ───────────────────────────────────────


@pytest.mark.asyncio
async def test_circuit_breaker_skips_failed_provider_but_not_others(monkeypatch):
    """F4 判别：A 失败后 cooldown 内跳过 A，但 B 仍被尝试（按 provider 隔离）。"""
    chain = [
        _provider(name="a", base_url="http://provider-a.invalid/v1"),
        _provider(name="b", base_url="http://provider-b.invalid/v1"),
    ]
    _configure(monkeypatch, chain, cooldown=60.0)
    primary = _FakeClient([_status_error(500)], base_url="http://primary.invalid/v1")
    a = _FakeClient([_status_error(500)], base_url="http://provider-a.invalid/v1")
    b = _FakeClient([_ok("from-b")], base_url="http://provider-b.invalid/v1")
    _install_provider_clients(
        monkeypatch,
        {"http://provider-a.invalid/v1": a, "http://provider-b.invalid/v1": b},
    )

    first = await create_chat_completion(
        primary, read_timeout=5.0, model="primary-model", messages=[]
    )
    assert first.choices[0].message.content == "from-b"
    assert a.attempts == 1 and b.attempts == 1
    assert get_last_llm_attribution().provider == "b"

    second = await create_chat_completion(
        primary, read_timeout=5.0, model="primary-model", messages=[]
    )
    assert second.choices[0].message.content == "from-b"
    assert a.attempts == 1, "cooldown 内必须跳过失败的 provider A"
    assert b.attempts == 2, "B 不受 A 的熔断影响（按 provider 隔离）"


@pytest.mark.asyncio
async def test_circuit_breaker_success_clears(monkeypatch):
    """provider 冷却到期后成功一次 → 熔断标记清除。"""
    _configure(monkeypatch, [_provider()], cooldown=60.0)
    primary = _FakeClient([_status_error(500)], base_url="http://primary.invalid/v1")
    a = _FakeClient([_status_error(500), _ok("recovered")], base_url="http://provider-a.invalid/v1")
    _install_provider_clients(monkeypatch, {"http://provider-a.invalid/v1": a})
    key = "provider-a|http://provider-a.invalid/v1"

    with pytest.raises(LLMFailoverExhaustedError):
        await create_chat_completion(primary, read_timeout=5.0, model="primary-model", messages=[])
    assert key in llm_failfast_mod._provider_unavailable_until

    # 手动让冷却到期（不 sleep，避免用例变慢/抖动）。
    llm_failfast_mod._provider_unavailable_until[key] = 0.0
    result = await create_chat_completion(
        primary, read_timeout=5.0, model="primary-model", messages=[]
    )
    assert result.choices[0].message.content == "recovered"
    assert key not in llm_failfast_mod._provider_unavailable_until, "成功必须清除熔断"


@pytest.mark.asyncio
async def test_circuit_breaker_cooldown_skip_is_in_aggregate(monkeypatch):
    _configure(monkeypatch, [_provider()], cooldown=60.0)
    primary = _FakeClient([_status_error(500)], base_url="http://primary.invalid/v1")
    a = _FakeClient([_status_error(503)], base_url="http://provider-a.invalid/v1")
    _install_provider_clients(monkeypatch, {"http://provider-a.invalid/v1": a})

    with pytest.raises(LLMFailoverExhaustedError):
        await create_chat_completion(primary, read_timeout=5.0, model="primary-model", messages=[])

    with pytest.raises(LLMFailoverExhaustedError) as caught:
        await create_chat_completion(primary, read_timeout=5.0, model="primary-model", messages=[])

    assert caught.value.attempts == (("primary", "server_error"), ("provider-a", "cooldown"))
    assert a.attempts == 1, "冷却窗口内不得触达该 provider"


# ── 流式：建流前切换；建流后中断不切换 ─────────────────────────────────


@pytest.mark.asyncio
async def test_stream_pre_creation_failure_falls_back(monkeypatch):
    _configure(monkeypatch, [_provider()])
    stream = _DeltaStream(["答", "案"])
    primary = _FakeClient([_status_error(503)], base_url="http://primary.invalid/v1")
    a = _FakeClient([stream], base_url="http://provider-a.invalid/v1")
    _install_provider_clients(monkeypatch, {"http://provider-a.invalid/v1": a})

    result = await create_chat_completion(
        primary, read_timeout=5.0, model="primary-model", messages=[], stream=True
    )

    assert result is stream
    assert primary.create_calls[0]["stream"] is True
    assert a.create_calls[0]["stream"] is True
    assert get_last_llm_attribution().failover is True


@pytest.mark.asyncio
async def test_mid_stream_interruption_does_not_switch_provider(monkeypatch):
    """文档化限制：返回流对象后不再切换（批次四十七不做对话中途迁移）。"""
    _configure(monkeypatch, [_provider()])
    broken = _MidStreamBroken()
    primary = _FakeClient([broken], base_url="http://primary.invalid/v1")
    a = _FakeClient([_DeltaStream(["never"])], base_url="http://provider-a.invalid/v1")
    _install_provider_clients(monkeypatch, {"http://provider-a.invalid/v1": a})

    result = await create_chat_completion(
        primary, read_timeout=5.0, model="primary-model", messages=[], stream=True
    )
    assert result is broken
    assert a.attempts == 0, "建流成功后不得预先切换"

    with pytest.raises(RuntimeError, match="mid-stream disconnect"):
        async for _ in result:
            pass
    assert a.attempts == 0, "中途中断不得触发 provider 切换"


# ── provider 客户端缓存 / 超时覆盖 ─────────────────────────────────────


@pytest.mark.asyncio
async def test_provider_timeout_overrides_caller_read_timeout(monkeypatch):
    _configure(monkeypatch, [_provider(timeout_seconds=3.5)])
    primary = _FakeClient([_status_error(500)], base_url="http://primary.invalid/v1")
    a = _FakeClient([_ok()], base_url="http://provider-a.invalid/v1")
    _install_provider_clients(monkeypatch, {"http://provider-a.invalid/v1": a})

    await create_chat_completion(primary, read_timeout=8.0, model="primary-model", messages=[])

    assert primary.with_options_calls[0]["timeout"].read == pytest.approx(8.0)
    assert a.with_options_calls[0]["timeout"].read == pytest.approx(3.5)


@pytest.mark.asyncio
async def test_provider_client_is_built_lazily_and_cached(monkeypatch):
    _configure(monkeypatch, [_provider()])
    primary = _FakeClient([_status_error(500)], base_url="http://primary.invalid/v1")
    a = _FakeClient([_ok(), _ok()], base_url="http://provider-a.invalid/v1")
    builds: list[str] = []

    def _build(provider):
        builds.append(provider.name)
        return a

    monkeypatch.setattr(llm_failfast_mod, "_build_provider_client", _build)

    await create_chat_completion(primary, read_timeout=5.0, model="primary-model", messages=[])
    await create_chat_completion(primary, read_timeout=5.0, model="primary-model", messages=[])

    assert builds == ["provider-a"], "provider 客户端必须懒构造且按配置缓存复用"


# ── 调用点接线：查询改写 / 重排兜底 / chat_stream 生成 ─────────────────


@pytest.mark.asyncio
async def test_query_rewrite_call_site_uses_failover(monkeypatch):
    from app.rag.query_processor import rewrite_query_llm

    monkeypatch.setattr(settings, "RAG_ENABLE_QUERY_REWRITE", True)
    _configure(monkeypatch, [_provider()])
    primary = _FakeClient([_status_error(503)], base_url="http://primary.invalid/v1")
    a = _FakeClient(
        [_ok(json.dumps({"queries": ["变体一", "变体二"]}))],
        base_url="http://provider-a.invalid/v1",
    )
    _install_provider_clients(monkeypatch, {"http://provider-a.invalid/v1": a})

    result = await rewrite_query_llm("原始问题", primary, "primary-model")

    assert result == ["原始问题", "变体一", "变体二"]
    assert a.attempts == 1, "改写调用点必须经 create_chat_completion 自动获得切换"


@pytest.mark.asyncio
async def test_rerank_fallback_call_site_uses_failover(monkeypatch):
    from app.rag.reranker import _rerank_llm

    _configure(monkeypatch, [_provider()])
    hits = [
        {"chunk_id": "d1_c1", "filename": "a.md", "content": "第一段"},
        {"chunk_id": "d2_c2", "filename": "b.md", "content": "第二段"},
    ]
    primary = _FakeClient([_status_error(500)], base_url="http://primary.invalid/v1")
    a = _FakeClient(
        [_ok(json.dumps([{"index": 2, "score": 9}, {"index": 1, "score": 3}]))],
        base_url="http://provider-a.invalid/v1",
    )
    _install_provider_clients(monkeypatch, {"http://provider-a.invalid/v1": a})

    ordered, reason = await _rerank_llm("查询", hits, top_n=2, llm_client=primary)

    assert reason is None
    assert [hit["chunk_id"] for hit in ordered] == ["d2_c2", "d1_c1"]
    assert a.attempts == 1


@pytest.mark.asyncio
async def test_chat_stream_generation_call_site_uses_failover(monkeypatch):
    from app.rag.pipeline import RAGPipeline

    _configure(monkeypatch, [_provider()])
    primary = _FakeClient([_status_error(503)], base_url="http://primary.invalid/v1")
    stream = _DeltaStream(["故障", "切换", "成功"])
    a = _FakeClient([stream], base_url="http://provider-a.invalid/v1")
    _install_provider_clients(monkeypatch, {"http://provider-a.invalid/v1": a})
    pipeline = RAGPipeline(openai_client=primary)

    chunks = [
        chunk
        async for chunk in pipeline.chat_stream(
            "问题", [], enable_compression=False, enable_masking=False
        )
    ]

    assert chunks == ["故障", "切换", "成功"]
    assert a.attempts == 1
    assert primary.create_calls[0]["stream"] is True
    assert a.create_calls[0]["stream"] is True
    assert get_last_llm_attribution().failover is True

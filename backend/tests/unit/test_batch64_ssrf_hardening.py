"""批次六十四 / 安全审计 H-02、H-03：单一加固出站抓取（SSRF）回归。

覆盖共享 ``ConnectorFetcher.fetch_bytes`` 与两个调用入口：

- 工作流 ``APICallNodeExecutor``（H-02）；
- Agent ``web_search(action=fetch)`` / ``fetch_webpage``（H-03，默认仅 HTTPS、
  流式 2 MB 上限）。

拒绝面：IPv4-mapped / compatible / translated IPv6、NAT64、CGNAT、0.0.0.0、
链路本地、组播/保留地址；重定向；超大响应（流式读取时中止，不在整包入内存
后再检查）；DNS 只解析一次并钉扎（rebinding 第二次解析结果不被使用）。

变异判别：
- 去掉 ``fetch_bytes`` 的 ``redirect_blocked`` → 重定向用例红；
- 去掉流式大小计数 → 超限用例红（并且用例保证不返回 200）；
- 绕过 IP 校验/IP 钉扎（例如改回旧 ``_PRIVATE_NETWORKS``）→ mapped/NAT64/
  CGNAT 用例红；
- Agent 抓取改回 HTTP → HTTPS 用例红。
"""

import httpx
import pytest

from app.agent.tools import web_search as web_search_module
from app.schemas.workflow import WorkflowNode
from app.services.connector_fetch import ConnectorFetcher, ConnectorFetchError
from app.services.workflow_engine import APICallNodeExecutor

PUBLIC_IP = "93.184.216.34"
MAX_BYTES = 2 * 1024 * 1024


async def _resolver_public(host: str, port: int) -> list[str]:
    return [PUBLIC_IP]


def _fetcher(handler, *, resolver=_resolver_public, max_bytes: int = MAX_BYTES) -> ConnectorFetcher:
    return ConnectorFetcher(
        resolver=resolver,
        transport=httpx.MockTransport(handler),
        timeout_seconds=2,
        total_timeout_seconds=5,
        max_bytes=max_bytes,
        max_redirects=0,
    )


def _node(url: str, *, method: str = "GET", **data) -> WorkflowNode:
    return WorkflowNode(
        id="api1",
        type="api_call",
        data={"url": url, "method": method, **data},
        position={"x": 0, "y": 0},
    )


def _state() -> dict:
    return {"input": {}, "context": {}, "node_outputs": {}, "errors": []}


def _use_fetcher(monkeypatch, fetcher) -> None:
    monkeypatch.setattr(APICallNodeExecutor, "_build_fetcher", lambda self, timeout: fetcher)


# ── 共享抓取器：非全球 IP / 内嵌 IPv4 一律拒绝 ─────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "url",
    [
        "https://[::ffff:169.254.169.254]/latest/meta-data/",  # IPv4-mapped 元数据
        "https://[::ffff:127.0.0.1]/",  # IPv4-mapped 回环
        "https://[::ffff:8.8.8.8]/",  # IPv4-mapped 公网也拒绝（栈语义不透明）
        "https://[::127.0.0.1]/",  # IPv4-compatible 回环
        "https://[::ffff:0:7f00:1]/",  # IPv4-translated
        "https://[64:ff9b::a9fe:a9fe]/",  # NAT64 内嵌 169.254.169.254
        "https://[64:ff9b:1::1]/",  # NAT64 另一前缀
        "https://100.64.0.1/",  # CGNAT
        "https://0.0.0.0/",  # unspecified
        "https://[fe80::1]/",  # link-local
        "https://[ff02::1]/",  # multicast
        "https://[fc00::1]/",  # unique-local
        "https://169.254.169.254/",  # 云元数据 IPv4
    ],
)
async def test_fetch_bytes_blocks_non_global_literal_ips(url):
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:  # pragma: no cover - 不应到达
        calls.append(str(request.url))
        return httpx.Response(200, text="should not happen")

    fetcher = _fetcher(handler)
    with pytest.raises(ConnectorFetchError) as exc:
        await fetcher.fetch_bytes(url)
    assert exc.value.code == "blocked_host"
    assert calls == [], "非全球地址必须在发起任何出站请求前拒绝"


@pytest.mark.asyncio
async def test_fetch_bytes_blocks_private_dns_resolution_before_request():
    calls: list[str] = []

    async def private_resolver(host: str, port: int) -> list[str]:
        return [PUBLIC_IP, "10.0.0.5"]

    def handler(request: httpx.Request) -> httpx.Response:  # pragma: no cover
        calls.append(str(request.url))
        return httpx.Response(200, text="nope")

    fetcher = _fetcher(handler, resolver=private_resolver)
    with pytest.raises(ConnectorFetchError) as exc:
        await fetcher.fetch_bytes("https://example.com/")
    assert exc.value.code == "blocked_host"
    assert calls == []


@pytest.mark.asyncio
async def test_fetch_bytes_dns_rebinding_resolves_exactly_once():
    """解析一次 + 连接固定：第二次解析（若发生）返回私网也不被使用。"""
    resolutions: list[str] = []

    async def rebinding_resolver(host: str, port: int) -> list[str]:
        resolutions.append(host)
        return [PUBLIC_IP] if len(resolutions) == 1 else ["10.0.0.5"]

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"content-type": "text/plain"}, content=b"pinned")

    fetcher = _fetcher(handler, resolver=rebinding_resolver)
    result = await fetcher.fetch_bytes("https://example.com/")
    assert result.status_code == 200
    assert resolutions == ["example.com"], "连接前不得再次 DNS 解析"


@pytest.mark.asyncio
async def test_fetch_bytes_rejects_redirect_without_second_request():
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        return httpx.Response(
            302, headers={"location": "https://169.254.169.254/latest/meta-data/"}
        )

    fetcher = _fetcher(handler)
    with pytest.raises(ConnectorFetchError) as exc:
        await fetcher.fetch_bytes("https://example.com/")
    assert exc.value.code == "redirect_blocked"
    assert len(calls) == 1, "不得跟随重定向发起第二跳"


@pytest.mark.asyncio
async def test_fetch_bytes_streaming_size_cap_aborts():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"content-type": "application/octet-stream"},
            content=b"A" * (MAX_BYTES + 1),
        )

    fetcher = _fetcher(handler)
    with pytest.raises(ConnectorFetchError) as exc:
        await fetcher.fetch_bytes("https://example.com/big")
    assert exc.value.code == "too_large"
    assert str(MAX_BYTES) in exc.value.message


@pytest.mark.asyncio
async def test_fetch_bytes_requires_https_when_requested():
    fetcher = _fetcher(lambda request: httpx.Response(200))
    with pytest.raises(ConnectorFetchError) as exc:
        await fetcher.fetch_bytes("http://example.com/", require_https=True)
    assert exc.value.code == "invalid_scheme"


@pytest.mark.asyncio
async def test_fetch_bytes_production_transport_connects_to_validated_ip(monkeypatch):
    """传输层级回归：生产 pinned transport 的 connect_tcp 收到的必须是已校验 IP。

    不使用 ``httpx.MockTransport``（它绕过 httpcore，无法证明连接目标被钉扎）。
    这里 mock ``httpcore.AnyIOBackend.connect_tcp``，让真实 pinned 传输走到
    连接层：解析器只被调用一次，connect_tcp 的 host 必须是解析出的公网 IP，
    而不是原始 hostname（二次解析结果）。

    变异：把 ``_PinnedAsyncHTTPTransport`` 换成普通 ``httpx.AsyncHTTPTransport``
    → connect_tcp 收到 "example.com"（DNS 由 httpcore 自行解析）→ 本用例红。
    """
    import httpcore

    resolutions: list[str] = []

    async def resolver(host: str, port: int) -> list[str]:
        resolutions.append(host)
        return [PUBLIC_IP] if len(resolutions) == 1 else ["10.0.0.5"]

    captured: dict[str, object] = {}

    async def fake_connect(self, host, port, timeout=None, local_address=None, socket_options=None):  # noqa: ANN001
        captured["host"] = host
        captured["port"] = port
        raise RuntimeError("stop before real socket")

    monkeypatch.setattr(httpcore.AnyIOBackend, "connect_tcp", fake_connect)
    fetcher = ConnectorFetcher(
        resolver=resolver,
        timeout_seconds=2,
        total_timeout_seconds=5,
        max_bytes=1024,
    )
    with pytest.raises(Exception):  # noqa: B017 — 连接在 fake_connect 处被主动中断
        await fetcher.fetch_bytes("https://example.com/")

    assert captured["host"] == PUBLIC_IP, "connect_tcp 必须连接已校验 IP，而非 hostname"
    assert captured["port"] == 443
    assert resolutions == ["example.com"], "连接前不得二次 DNS 解析"


@pytest.mark.asyncio
async def test_fetch_bytes_public_url_works_with_method_and_body():
    seen: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["method"] = request.method
        seen["body"] = request.content
        return httpx.Response(
            201, headers={"content-type": "application/json"}, content=b'{"ok": true}'
        )

    fetcher = _fetcher(handler)
    result = await fetcher.fetch_bytes(
        "https://example.com/api", method="POST", content=b'{"x": 1}'
    )
    assert result.status_code == 201
    assert result.content_type.startswith("application/json")
    assert result.body == b'{"ok": true}'
    assert seen == {"method": "POST", "body": b'{"x": 1}'}


# ── 工作流 api_call（H-02）────────────────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "url",
    [
        "http://[::ffff:169.254.169.254]/latest/meta-data/",
        "http://[64:ff9b::a9fe:a9fe]/",
        "http://100.64.0.1/",
        "http://0.0.0.0/",
        "http://169.254.169.254/",
        "http://[fe80::1]/",
        "http://[ff02::1]/",
    ],
)
async def test_workflow_api_call_rejects_ssrf_literals(url):
    executor = APICallNodeExecutor(_node(url), {})
    with pytest.raises(ValueError):
        await executor.execute(_state())


@pytest.mark.asyncio
async def test_workflow_api_call_blocks_redirect(monkeypatch):
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        return httpx.Response(302, headers={"location": "https://internal.example/"})

    _use_fetcher(monkeypatch, _fetcher(handler))
    executor = APICallNodeExecutor(_node("https://example.com/api"), {})

    with pytest.raises(ValueError, match="拒绝"):
        await executor.execute(_state())
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_workflow_api_call_streaming_size_cap(monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"content-type": "application/octet-stream"},
            content=b"A" * (MAX_BYTES + 1),
        )

    _use_fetcher(monkeypatch, _fetcher(handler))
    executor = APICallNodeExecutor(_node("https://example.com/big"), {})

    with pytest.raises(ValueError, match="大小上限"):
        await executor.execute(_state())


@pytest.mark.asyncio
async def test_workflow_api_call_dns_rebinding_resolves_once(monkeypatch):
    resolutions: list[str] = []

    async def rebinding_resolver(host: str, port: int) -> list[str]:
        resolutions.append(host)
        return [PUBLIC_IP] if len(resolutions) == 1 else ["10.0.0.5"]

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, headers={"content-type": "application/json"}, content=b'{"status": "ok"}'
        )

    _use_fetcher(monkeypatch, _fetcher(handler, resolver=rebinding_resolver))
    executor = APICallNodeExecutor(_node("https://example.com/api"), {})
    result = await executor.execute(_state())

    output = result["node_outputs"]["api1"]
    assert output["status_code"] == 200
    assert output["response"] == {"status": "ok"}
    assert resolutions == ["example.com"]


@pytest.mark.asyncio
async def test_workflow_api_call_public_url_still_works(monkeypatch):
    seen: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["method"] = request.method
        return httpx.Response(
            200, headers={"content-type": "application/json"}, content=b'{"value": 42}'
        )

    _use_fetcher(monkeypatch, _fetcher(handler))
    executor = APICallNodeExecutor(
        _node("https://example.com/api", method="POST", body='{"q": "x"}'), {}
    )
    result = await executor.execute(_state())

    assert seen["method"] == "POST"
    assert result["context"]["api_result"] == {"value": 42}


# ── Agent web_search(action=fetch) / fetch_webpage（H-03）──────────────────


@pytest.fixture
def allow_rate_limit(monkeypatch):
    from unittest.mock import AsyncMock

    monkeypatch.setattr(web_search_module, "_check_rate_limit", AsyncMock(return_value=True))


@pytest.mark.asyncio
async def test_agent_fetch_defaults_to_https(allow_rate_limit):
    fetcher = _fetcher(lambda request: httpx.Response(200, text="ok"))
    result = await web_search_module._fetch_webpage_impl("http://example.com/", 1, fetcher=fetcher)
    assert result.success is False
    assert "https" in result.error.message.lower()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "url",
    [
        "https://[::ffff:169.254.169.254]/latest/meta-data/",
        "https://[64:ff9b::a9fe:a9fe]/",
        "https://100.64.0.1/",
        "https://0.0.0.0/",
    ],
)
async def test_agent_fetch_blocks_ssrf_literals(allow_rate_limit, url):
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:  # pragma: no cover
        calls.append(str(request.url))
        return httpx.Response(200, text="nope")

    result = await web_search_module._fetch_webpage_impl(url, 1, fetcher=_fetcher(handler))
    assert result.success is False
    assert calls == []


@pytest.mark.asyncio
async def test_agent_fetch_blocks_redirect(allow_rate_limit):
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        return httpx.Response(302, headers={"location": "https://internal.example/"})

    result = await web_search_module._fetch_webpage_impl(
        "https://example.com/", 1, fetcher=_fetcher(handler)
    )
    assert result.success is False
    assert "重定向" in result.error.message
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_agent_fetch_streaming_size_cap(allow_rate_limit, monkeypatch):
    monkeypatch.setattr(web_search_module, "WEB_FETCH_MAX_BYTES", 64)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, headers={"content-type": "text/html"}, content=b"<html>" + b"A" * 100
        )

    result = await web_search_module._fetch_webpage_impl(
        "https://example.com/", 1, fetcher=_fetcher(handler)
    )
    assert result.success is False
    assert "大小上限" in result.error.message


@pytest.mark.asyncio
async def test_agent_fetch_public_page_still_works(allow_rate_limit):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"content-type": "text/html; charset=utf-8"},
            content=b"<html><body><article>Hello public page</article></body></html>",
        )

    result = await web_search_module._fetch_webpage_impl(
        "https://example.com/article", 1, fetcher=_fetcher(handler)
    )
    assert isinstance(result, str)
    # 批次七十：抓取正文带 spotlight 边界（内容语义不变）。
    assert result.startswith('<untrusted source="web"')
    assert "Content from https://example.com/article" in result
    assert "Hello public page" in result


@pytest.mark.asyncio
async def test_agent_fetch_dns_rebinding_resolves_once(allow_rate_limit):
    resolutions: list[str] = []

    async def rebinding_resolver(host: str, port: int) -> list[str]:
        resolutions.append(host)
        return [PUBLIC_IP] if len(resolutions) == 1 else ["10.0.0.5"]

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, headers={"content-type": "text/html"}, content=b"<html><body>pinned</body></html>"
        )

    result = await web_search_module._fetch_webpage_impl(
        "https://example.com/", 1, fetcher=_fetcher(handler, resolver=rebinding_resolver)
    )
    assert isinstance(result, str)
    assert resolutions == ["example.com"]


def test_agent_fetch_cap_is_2mb():
    assert web_search_module.WEB_FETCH_MAX_BYTES == 2 * 1024 * 1024

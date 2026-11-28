"""URL/网站连接器 SSRF/抓取边界测试（批次二十）。

覆盖任务书 SSRF 套件：127.0.0.0/8、10/8、172.16/12、192.168/16、
169.254/16（云元数据）、100.100.100.200（阿里云元数据）、NAT64、
IPv4-mapped IPv6、::1、302→元数据、非 http、超大响应、错误 Content-Type、
超时；以及 DNS 全解析（任一地址私网即拒绝）、逐跳重定向校验。
"""

from __future__ import annotations

import asyncio
import time

import httpcore
import httpx
import pytest

from app.services.connector_fetch import (
    ConnectorFetcher,
    ConnectorFetchError,
    _PinnedAsyncHTTPTransport,
    _PinnedNetworkBackend,
    extract_text,
    parse_connector_url,
)

PUBLIC_IP = "93.184.216.34"
PUBLIC_IP_2 = "93.184.216.35"


async def _resolver_public(host: str, port: int) -> list[str]:
    return [PUBLIC_IP]


async def _resolver_public_2(host: str, port: int) -> list[str]:
    return [PUBLIC_IP_2]


def _fetcher(handler, *, resolver=_resolver_public, **kwargs) -> ConnectorFetcher:
    return ConnectorFetcher(
        resolver=resolver,
        transport=httpx.MockTransport(handler),
        timeout_seconds=2,
        max_bytes=1024,
        **kwargs,
    )


# ── URL 语法/字面量校验（不触发 DNS/网络）────────────────────────────


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1/",
        "http://127.1.2.3/",
        "http://10.0.0.5/",
        "http://172.16.0.1/",
        "http://172.31.255.255/",
        "http://192.168.1.10/",
        "http://169.254.169.254/latest/meta-data/",
        "http://100.100.100.200/",
        "http://[::1]/",
        "http://[64:ff9b::127.0.0.1]/",
        "http://[64:ff9b::8.8.8.8]/",
        "http://[64:ff9b:1::1]/",
        "http://[::ffff:169.254.169.254]/",
        "http://localhost/",
        "http://metadata.google.internal/",
        "ftp://example.com/",
        "file:///etc/passwd",
        "javascript:alert(1)",
        "http://example.com:8080/",
        "https://example.com:80/",
        "http://user:pass@example.com/",
        "http://example.com\\@127.0.0.1/",
        "",
    ],
)
def test_unsafe_url_rejected(url):
    with pytest.raises(ConnectorFetchError):
        parse_connector_url(url)


def test_localhost_only_with_explicit_test_switch():
    with pytest.raises(ConnectorFetchError):
        parse_connector_url("http://127.0.0.1:8000/")
    with pytest.raises(ConnectorFetchError):
        parse_connector_url("http://localhost:8000/")
    assert (
        parse_connector_url("http://127.0.0.1:8000/", allow_localhost=True).normalized
        == "http://127.0.0.1:8000/"
    )
    assert (
        parse_connector_url("http://localhost:8000/a", allow_localhost=True).normalized
        == "http://localhost:8000/a"
    )
    # 测试开关只放开回环，不放开其它私网/元数据地址。
    for bad in ("http://10.0.0.1/", "http://169.254.169.254/", "http://192.168.0.1/"):
        with pytest.raises(ConnectorFetchError):
            parse_connector_url(bad, allow_localhost=True)


def test_url_normalization_for_dedup():
    parsed = parse_connector_url("HTTP://Example.COM:80/a/../b?x=1#frag")
    assert parsed.normalized == "http://example.com/a/../b?x=1"
    assert parse_connector_url("https://example.com:443/").normalized == "https://example.com/"
    assert parse_connector_url("https://example.com").normalized == "https://example.com/"


# ── DNS 全解析 ─────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_dns_any_private_address_blocks_before_connect():
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:  # pragma: no cover - 不应到达
        calls.append(str(request.url))
        return httpx.Response(200, text="should not happen")

    async def mixed(_host: str, _port: int) -> list[str]:
        return [PUBLIC_IP, "10.0.0.5"]

    fetcher = _fetcher(handler, resolver=mixed)
    with pytest.raises(ConnectorFetchError) as exc:
        await fetcher.fetch("https://example.com/")
    assert exc.value.code == "blocked_host"
    assert calls == [], "DNS 校验失败不得发起任何出站请求"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "address",
    [
        "127.0.0.1",
        "10.1.2.3",
        "172.16.3.4",
        "192.168.9.9",
        "169.254.169.254",
        "100.100.100.200",
        "::1",
        "64:ff9b::a9fe:a9fe",
    ],
)
async def test_dns_private_results_blocked(address):
    async def resolver(_host: str, _port: int) -> list[str]:
        return [address]

    fetcher = _fetcher(lambda request: httpx.Response(200), resolver=resolver)
    with pytest.raises(ConnectorFetchError) as exc:
        await fetcher.fetch("https://example.com/")
    assert exc.value.code == "blocked_host"


@pytest.mark.asyncio
async def test_dns_empty_result_fails_closed():
    async def resolver(_host: str, _port: int) -> list[str]:
        return []

    fetcher = _fetcher(lambda request: httpx.Response(200), resolver=resolver)
    with pytest.raises(ConnectorFetchError) as exc:
        await fetcher.fetch("https://example.com/")
    assert exc.value.code == "dns_failed"


@pytest.mark.parametrize(
    "address",
    [
        "fec0::1",  # deprecated IPv6 site-local
        "::7f00:1",  # IPv4-compatible form of 127.0.0.1
        "::ffff:0:7f00:1",  # IPv4-translated form of 127.0.0.1
    ],
)
def test_ipv6_special_ranges_blocked_literal_and_shared_guard(address):
    """字面量 IP 路径与共享 is_disallowed_ip 都必须拒绝特殊 IPv6 形式。"""
    from app.core.outbound_url import is_disallowed_ip

    with pytest.raises(ConnectorFetchError):
        parse_connector_url(f"http://[{address}]/")
    assert is_disallowed_ip(address) is True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "address",
    ["fec0::1", "::7f00:1", "::ffff:0:7f00:1"],
)
async def test_ipv6_special_ranges_blocked_from_dns(address):
    """DNS 解析结果路径与字面量路径同等拒绝。"""

    async def resolver(_host: str, _port: int) -> list[str]:
        return [address]

    fetcher = _fetcher(lambda request: httpx.Response(200), resolver=resolver)
    with pytest.raises(ConnectorFetchError) as exc:
        await fetcher.fetch("https://example.com/")
    assert exc.value.code == "blocked_host"


@pytest.mark.asyncio
async def test_dns_rebinding_only_validated_resolution_is_used(monkeypatch):
    """resolver 第一次返回公网、第二次返回私网也无法绕过：只校验/固定一次。"""
    calls: list[str] = []

    async def rebinding_resolver(host: str, _port: int) -> list[str]:
        calls.append(host)
        return [PUBLIC_IP] if len(calls) == 1 else ["10.0.0.5"]

    fetcher = _fetcher(
        lambda request: httpx.Response(
            200, headers={"content-type": "text/plain"}, content=b"pinned body"
        ),
        resolver=rebinding_resolver,
    )
    result = await fetcher.fetch("https://example.com/")
    assert result.status_code == 200
    assert calls == ["example.com"], "连接前不得再次 DNS 解析"


@pytest.mark.asyncio
async def test_pinned_backend_connects_to_validated_ip(monkeypatch):
    """传输层实际 connect 目标是已校验 IP，而非 hostname 的二次解析结果。"""
    captured: dict[str, str] = {}

    async def fake_connect(self, host, port, timeout=None, local_address=None, socket_options=None):
        captured["host"] = host
        raise RuntimeError("stop before real socket")

    monkeypatch.setattr(httpcore.AnyIOBackend, "connect_tcp", fake_connect)
    backend = _PinnedNetworkBackend()
    backend.pin("example.com", 443, PUBLIC_IP)
    with pytest.raises(RuntimeError):
        await backend.connect_tcp("example.com", 443)
    assert captured["host"] == PUBLIC_IP


@pytest.mark.asyncio
async def test_pinned_backend_fails_closed_for_unvalidated_host():
    backend = _PinnedNetworkBackend()
    with pytest.raises(httpcore.ConnectError):
        await backend.connect_tcp("evil.example.com", 443)


def test_pinned_transport_pool_uses_pinned_backend():
    """生产传输层（无注入 transport 时）确实把 httpcore 池接到 pinning backend。"""
    backend = _PinnedNetworkBackend()
    transport = _PinnedAsyncHTTPTransport(backend)
    assert transport._pool._network_backend is backend


# ── 重定向逐跳校验 ─────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_redirect_to_metadata_blocked_without_second_request():
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        return httpx.Response(302, headers={"location": "http://169.254.169.254/latest/meta-data/"})

    fetcher = _fetcher(handler)
    with pytest.raises(ConnectorFetchError) as exc:
        await fetcher.fetch("https://example.com/")
    assert exc.value.code == "blocked_host"
    assert len(calls) == 1, "重定向目标必须在校验阶段被拒绝，不得发起第二跳"


@pytest.mark.asyncio
async def test_redirect_to_nonstandard_port_and_scheme_blocked():
    responses = iter(
        [
            httpx.Response(302, headers={"location": "http://example.com:8080/"}),
            httpx.Response(302, headers={"location": "file:///etc/passwd"}),
        ]
    )

    def handler(request: httpx.Request) -> httpx.Response:
        return next(responses)

    fetcher = _fetcher(handler)
    for _ in range(2):
        with pytest.raises(ConnectorFetchError):
            await fetcher.fetch("https://example.com/")


@pytest.mark.asyncio
async def test_redirect_within_public_hosts_allowed_and_revalidated():
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        if len(calls) == 1:
            return httpx.Response(302, headers={"location": "https://example.org/page"})
        return httpx.Response(
            200,
            headers={"content-type": "text/html; charset=utf-8"},
            content=b"<html><head><title>Hi</title></head><body><article>Hello world</article></body></html>",
        )

    fetcher = _fetcher(handler)
    result = await fetcher.fetch("https://example.com/")
    assert result.status_code == 200
    assert result.title == "Hi"
    assert "Hello world" in (result.text or "")
    assert len(calls) == 2


@pytest.mark.asyncio
async def test_redirect_loop_bounded():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"location": "https://example.com/loop"})

    fetcher = _fetcher(handler, max_redirects=3)
    with pytest.raises(ConnectorFetchError) as exc:
        await fetcher.fetch("https://example.com/")
    assert exc.value.code == "redirect_blocked"


# ── 大小 / Content-Type / 超时 / 304 ───────────────────────────────


@pytest.mark.asyncio
async def test_oversize_response_rejected():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"content-type": "text/plain"},
            content=b"a" * 2048,
        )

    fetcher = _fetcher(handler)  # max_bytes=1024
    with pytest.raises(ConnectorFetchError) as exc:
        await fetcher.fetch("https://example.com/")
    assert exc.value.code == "too_large"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "content_type",
    ["application/pdf", "image/png", "application/octet-stream", "text/xml", ""],
)
async def test_content_type_whitelist(content_type):
    def handler(request: httpx.Request) -> httpx.Response:
        headers = {"content-type": content_type} if content_type else {}
        return httpx.Response(200, headers=headers, content=b"hello world")

    fetcher = _fetcher(handler)
    with pytest.raises(ConnectorFetchError) as exc:
        await fetcher.fetch("https://example.com/")
    assert exc.value.code == "content_type"


@pytest.mark.asyncio
async def test_timeout_bounded_failure():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("simulated", request=request)

    fetcher = _fetcher(handler)
    with pytest.raises(ConnectorFetchError) as exc:
        await fetcher.fetch("https://example.com/")
    assert exc.value.code == "timeout"


@pytest.mark.asyncio
async def test_m07_async_client_configured_with_timeout(monkeypatch):
    """不仅模拟 ReadTimeout：AsyncClient 必须实际收到统一 timeout 配置。"""
    captured: dict[str, object] = {}
    real_client = httpx.AsyncClient

    def recording_client(*args, **kwargs):
        captured.update(kwargs)
        return real_client(*args, **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", recording_client)
    fetcher = ConnectorFetcher(
        resolver=_resolver_public,
        transport=httpx.MockTransport(
            lambda request: httpx.Response(
                200, headers={"content-type": "text/plain"}, content=b"ok body text"
            )
        ),
        timeout_seconds=7,
        max_bytes=1024,
    )
    result = await fetcher.fetch("https://example.com/")
    assert result.status_code == 200

    timeout = captured["timeout"]
    assert isinstance(timeout, httpx.Timeout)
    for attribute in ("connect", "read", "write", "pool"):
        assert getattr(timeout, attribute) == 7
    assert captured["follow_redirects"] is False
    assert captured["verify"] is True


@pytest.mark.asyncio
async def test_tls_or_connection_error_bounded_failure():
    """证书校验失败/连接失败统一为有界 network_error（不得静默成功）。"""

    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("certificate verify failed", request=request)

    fetcher = _fetcher(handler)
    with pytest.raises(ConnectorFetchError) as exc:
        await fetcher.fetch("https://example.com/")
    assert exc.value.code == "network_error"


class _SlowByteStream(httpx.AsyncByteStream):
    async def __aiter__(self):
        for _ in range(60):
            await asyncio.sleep(0.05)
            yield b"x"


@pytest.mark.asyncio
async def test_total_timeout_bounds_slow_trickle(monkeypatch):
    """per-op timeout 之外，总时长上限必须包住慢滴流读取。"""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"content-type": "text/plain"},
            stream=_SlowByteStream(),
        )

    fetcher = ConnectorFetcher(
        resolver=_resolver_public,
        transport=httpx.MockTransport(handler),
        timeout_seconds=10,
        total_timeout_seconds=1,
        max_bytes=1024 * 1024,
    )
    started = time.monotonic()
    with pytest.raises(ConnectorFetchError) as exc:
        await fetcher.fetch("https://example.com/")
    elapsed = time.monotonic() - started
    assert exc.value.code == "timeout"
    assert elapsed < 3.0, f"总时长上限未生效（{elapsed:.1f}s）"


@pytest.mark.asyncio
async def test_etag_304_no_content_returns_not_modified():
    seen: dict[str, str | None] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["if-none-match"] = request.headers.get("if-none-match")
        seen["if-modified-since"] = request.headers.get("if-modified-since")
        return httpx.Response(
            304, headers={"etag": '"v1"', "last-modified": "Wed, 21 Oct 2026 07:28:00 GMT"}
        )

    fetcher = _fetcher(handler)
    result = await fetcher.fetch(
        "https://example.com/",
        etag='"v1"',
        last_modified="Wed, 21 Oct 2026 07:28:00 GMT",
    )
    assert result.not_modified is True
    assert result.text is None and result.sha256 is None
    assert seen["if-none-match"] == '"v1"'
    assert seen["if-modified-since"] == "Wed, 21 Oct 2026 07:28:00 GMT"


@pytest.mark.asyncio
async def test_404_marked_not_found():
    fetcher = _fetcher(lambda request: httpx.Response(404))
    with pytest.raises(ConnectorFetchError) as exc:
        await fetcher.fetch("https://example.com/gone")
    assert exc.value.code == "http_404"
    assert exc.value.not_found is True


# ── HTML/text 抽取 ─────────────────────────────────────────────────


def test_html_parser_drops_scripts_and_keeps_article():
    html = (
        "<html><head><title>T</title></head><body>"
        "<nav>menu</nav><script>evil()</script>"
        "<article><h1>Heading</h1><p>Body text</p></article>"
        "<footer>foot</footer></body></html>"
    )
    text, title = extract_text(html.encode(), content_type="text/html; charset=utf-8")
    assert title == "T"
    assert "Body text" in text and "Heading" in text
    assert "evil()" not in text and "menu" not in text and "foot" not in text


def test_plain_text_decoded_with_charset():
    text, title = extract_text("你好，世界".encode("gbk"), content_type="text/plain; charset=gbk")
    assert title is None
    assert text == "你好，世界"

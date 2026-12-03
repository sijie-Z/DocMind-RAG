"""批次二十三：sitemap 解析/发现 + 原始字节抓取测试。

覆盖任务书 M2 验收点：urlset、sitemapindex（含嵌套深度）、命名空间、
重复/非法 loc、DOCTYPE/ENTITY 拒绝（含实体膨胀载荷）、空 sitemap、超页数/
超文件数、HTML Content-Type 拒绝、大小上限、超时、SSRF 逐跳/DNS 校验复用。
"""

from __future__ import annotations

import asyncio
import gzip
import threading
import time

import httpx
import pytest

from app.services import connector_sitemap as sitemap_module
from app.services.connector_fetch import (
    SITEMAP_CONTENT_TYPES,
    ConnectorFetcher,
    ConnectorFetchError,
    RawFetchResult,
    build_default_fetcher,
    build_default_sitemap_fetcher,
    decompress_gzip_bounded,
)
from app.services.connector_sitemap import (
    MAX_SITEMAP_DEPTH,
    discover_sitemap,
    parse_sitemap_bytes,
)

PUBLIC_IP = "93.184.216.34"
ENTRY = "https://example.com/sitemap.xml"


class FakeRawFetcher:
    """按 URL 返回预置 XML 字节或异常；记录抓取顺序。"""

    def __init__(self, files: dict[str, object]) -> None:
        self.files = files
        self.calls: list[str] = []

    async def fetch_raw(
        self, url, *, allowed_content_types=SITEMAP_CONTENT_TYPES, max_bytes=None, accept=""
    ):
        self.calls.append(url)
        result = self.files[url]
        if isinstance(result, Exception):
            raise result
        assert isinstance(result, bytes)
        return RawFetchResult(
            final_url=url,
            status_code=200,
            etag=None,
            last_modified=None,
            content_type="application/xml",
            body=result,
        )


def _urlset(*locs: str) -> bytes:
    body = "".join(f"<url><loc>{loc}</loc></url>" for loc in locs)
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
        f"{body}</urlset>"
    ).encode()


def _index(*locs: str) -> bytes:
    body = "".join(f"<sitemap><loc>{loc}</loc></sitemap>" for loc in locs)
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
        f"{body}</sitemapindex>"
    ).encode()


# ── 解析：urlset / 命名空间 / 归一化去重 ─────────────────────────────


@pytest.mark.asyncio
async def test_urlset_namespaced_normalizes_and_dedupes_in_order():
    raw = (
        b'<?xml version="1.0"?>'
        b'<sm:urlset xmlns:sm="http://www.sitemaps.org/schemas/sitemap/0.9">'
        b"<sm:url><sm:loc>https://example.com/b</sm:loc></sm:url>"
        b"<sm:url><sm:loc>https://example.com/a#frag</sm:loc></sm:url>"
        b"<sm:url><sm:loc>HTTPS://EXAMPLE.COM:443/b</sm:loc></sm:url>"
        b"</sm:urlset>"
    )
    fetcher = FakeRawFetcher({ENTRY: raw})
    result = await discover_sitemap(ENTRY, fetcher=fetcher)
    assert result.urls == ["https://example.com/b", "https://example.com/a"]
    assert result.sitemap_files == [ENTRY]
    assert result.ignored_invalid == 0


@pytest.mark.asyncio
async def test_namespaced_root_without_prefix():
    raw = (
        b'<urlset xmlns="urn:custom-namespace"><url><loc>https://example.com/x</loc></url></urlset>'
    )
    result = await discover_sitemap(ENTRY, fetcher=FakeRawFetcher({ENTRY: raw}))
    assert result.urls == ["https://example.com/x"]


@pytest.mark.asyncio
async def test_invalid_locs_ignored_and_counted():
    raw = _urlset(
        "ftp://example.com/file",
        "http://127.0.0.1/private",
        "not-a-url",
        "https://example.com/ok",
    )
    result = await discover_sitemap(ENTRY, fetcher=FakeRawFetcher({ENTRY: raw}))
    assert result.urls == ["https://example.com/ok"]
    assert result.ignored_invalid == 3


@pytest.mark.asyncio
async def test_duplicate_locs_within_urlset_deduped():
    raw = _urlset("https://example.com/a", "https://example.com/a/", "https://example.com/a")
    result = await discover_sitemap(ENTRY, fetcher=FakeRawFetcher({ENTRY: raw}))
    assert result.urls == ["https://example.com/a", "https://example.com/a/"]


# ── sitemapindex：展开 / 深度 / 文件数 ──────────────────────────────


@pytest.mark.asyncio
async def test_index_expands_children_and_dedupes_pages():
    child_a = "https://example.com/sitemap-a.xml"
    child_b = "https://example.com/sitemap-b.xml"
    fetcher = FakeRawFetcher(
        {
            ENTRY: _index(child_a, child_b),
            child_a: _urlset("https://example.com/a1", "https://example.com/shared"),
            child_b: _urlset("https://example.com/shared", "https://example.com/b1"),
        }
    )
    result = await discover_sitemap(ENTRY, fetcher=fetcher)
    assert result.urls == [
        "https://example.com/a1",
        "https://example.com/shared",
        "https://example.com/b1",
    ]
    assert result.sitemap_files == [ENTRY, child_a, child_b]


@pytest.mark.asyncio
async def test_nested_index_at_depth_limit_fails():
    child_index = "https://example.com/nested.xml"
    fetcher = FakeRawFetcher(
        {
            ENTRY: _index(child_index),
            child_index: _index("https://example.com/leaf.xml"),
        }
    )
    with pytest.raises(ConnectorFetchError) as exc:
        await discover_sitemap(ENTRY, fetcher=fetcher)
    assert exc.value.code == "sitemap_depth"
    assert MAX_SITEMAP_DEPTH == 2


@pytest.mark.asyncio
async def test_index_file_limit_fails_not_truncates():
    children = [f"https://example.com/s{i}.xml" for i in range(3)]
    files: dict[str, object] = {ENTRY: _index(*children)}
    for child in children:
        files[child] = _urlset("https://example.com/page")
    fetcher = FakeRawFetcher(files)
    with pytest.raises(ConnectorFetchError) as exc:
        await discover_sitemap(ENTRY, fetcher=fetcher, max_files=2)
    assert exc.value.code == "sitemap_too_many_files"
    # 超限在入队前失败：只抓了入口，不会先抓/排队超限的子文件。
    assert fetcher.calls == [ENTRY]


@pytest.mark.asyncio
async def test_index_child_amplification_rejected_before_enqueue():
    """index 列举 1000 个子文件：入队前按文件上限失败，不做 1000 次抓取。"""
    children = [f"https://example.com/s{i}.xml" for i in range(1000)]
    fetcher = FakeRawFetcher({ENTRY: _index(*children)})
    with pytest.raises(ConnectorFetchError) as exc:
        await discover_sitemap(ENTRY, fetcher=fetcher)
    assert exc.value.code == "sitemap_too_many_files"
    assert fetcher.calls == [ENTRY]


@pytest.mark.asyncio
async def test_index_duplicate_children_deduped_before_limit_check():
    """重复子 loc 只计一次，不应因为重复枚举把文件数撑爆。"""
    child = "https://example.com/child.xml"
    fetcher = FakeRawFetcher(
        {ENTRY: _index(child, child, child), child: _urlset("https://example.com/page")}
    )
    result = await discover_sitemap(ENTRY, fetcher=fetcher)
    assert result.sitemap_files == [ENTRY, child]
    assert fetcher.calls == [ENTRY, child]


# ── 页面数上限 / 空 sitemap ─────────────────────────────────────────


@pytest.mark.asyncio
async def test_page_limit_fails():
    raw = _urlset(*(f"https://example.com/p{i}" for i in range(3)))
    with pytest.raises(ConnectorFetchError) as exc:
        await discover_sitemap(ENTRY, fetcher=FakeRawFetcher({ENTRY: raw}), max_pages=2)
    assert exc.value.code == "sitemap_too_many_pages"


@pytest.mark.asyncio
async def test_page_limit_exact_boundary_accepted():
    raw = _urlset(*(f"https://example.com/p{i}" for i in range(2)))
    result = await discover_sitemap(ENTRY, fetcher=FakeRawFetcher({ENTRY: raw}), max_pages=2)
    assert len(result.urls) == 2


@pytest.mark.asyncio
async def test_empty_urlset_is_sitemap_empty():
    with pytest.raises(ConnectorFetchError) as exc:
        await discover_sitemap(ENTRY, fetcher=FakeRawFetcher({ENTRY: _urlset()}))
    assert exc.value.code == "sitemap_empty"


@pytest.mark.asyncio
async def test_all_invalid_locs_is_sitemap_empty():
    raw = _urlset("ftp://example.com/x", "http://10.0.0.1/")
    with pytest.raises(ConnectorFetchError) as exc:
        await discover_sitemap(ENTRY, fetcher=FakeRawFetcher({ENTRY: raw}))
    assert exc.value.code == "sitemap_empty"


@pytest.mark.asyncio
async def test_empty_index_is_sitemap_empty():
    with pytest.raises(ConnectorFetchError) as exc:
        await discover_sitemap(ENTRY, fetcher=FakeRawFetcher({ENTRY: _index()}))
    assert exc.value.code == "sitemap_empty"


# ── XML 安全：DOCTYPE / ENTITY / 畸形 / 错误根元素 ──────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "payload",
    [
        # 经典 XXE
        b'<?xml version="1.0"?><!DOCTYPE urlset [<!ENTITY xxe SYSTEM "file:///etc/passwd">]>'
        b"<urlset><url><loc>&xxe;</loc></url></urlset>",
        # 实体膨胀（billion laughs 精简版）
        b'<!DOCTYPE lolz [<!ENTITY lol "lol"><!ENTITY lol2 "&lol;&lol;&lol;">]>'
        b"<urlset><url><loc>https://example.com/&lol2;</loc></url></urlset>",
        # 小写形式同样拒绝
        b'<!doctype urlset [<!entity x NTITY "x">]><urlset></urlset>',
    ],
)
async def test_doctype_and_entity_payloads_rejected_before_parse(payload):
    with pytest.raises(ConnectorFetchError) as exc:
        parse_sitemap_bytes(payload)
    assert exc.value.code == "sitemap_doctype"


def test_entity_declaration_without_doctype_rejected():
    """孤立的 <!ENTITY（畸形但常见攻击载荷）也在解析前被拒绝，不触发崩溃。"""
    with pytest.raises(ConnectorFetchError) as exc:
        parse_sitemap_bytes(b"<!ENTITY xxe SYSTEM 'file:///etc/passwd'><urlset></urlset>")
    assert exc.value.code == "sitemap_doctype"


@pytest.mark.asyncio
async def test_element_bomb_rejected_before_tree_build():
    """小字节数、海量节点：必须在 defusedxml 建树前按元素上限失败且足够快。"""
    bomb = b"<urlset>" + b"<url><loc>https://example.com/x</loc></url>" * 60_000 + b"</urlset>"
    assert len(bomb) < 10_000_000  # 低于 CONNECTOR_SITEMAP_MAX_BYTES 默认上限
    started = time.monotonic()
    with pytest.raises(ConnectorFetchError) as exc:
        await discover_sitemap(ENTRY, fetcher=FakeRawFetcher({ENTRY: bomb}), max_elements=50_000)
    elapsed = time.monotonic() - started
    assert exc.value.code == "sitemap_too_many_elements"
    assert elapsed < 5.0, f"元素上限未在建树前生效（{elapsed:.1f}s）"


@pytest.mark.asyncio
async def test_parse_runs_off_the_event_loop_thread(monkeypatch):
    """解析必须 through asyncio.to_thread，不得同步阻塞事件循环线程。"""
    loop_thread = threading.current_thread()
    seen: list[threading.Thread] = []
    real_parse = sitemap_module.parse_sitemap_bytes

    def recording_parse(raw, **kwargs):
        seen.append(threading.current_thread())
        return real_parse(raw, **kwargs)

    monkeypatch.setattr(sitemap_module, "parse_sitemap_bytes", recording_parse)
    result = await discover_sitemap(
        ENTRY, fetcher=FakeRawFetcher({ENTRY: _urlset("https://example.com/x")})
    )
    assert result.urls == ["https://example.com/x"]
    assert seen and seen[0] is not loop_thread


def test_utf16_doctype_rejected_by_defusedxml():
    """UTF-16 编码可绕过字节级正则；defusedxml forbid_dtd 必须兜底为同一错误码。"""
    payload = (
        '<?xml version="1.0" encoding="utf-16"?>'
        '<!DOCTYPE urlset [<!ENTITY xxe SYSTEM "file:///etc/passwd">]>'
        "<urlset><url><loc>https://example.com/x</loc></url></urlset>"
    ).encode("utf-16")
    with pytest.raises(ConnectorFetchError) as exc:
        parse_sitemap_bytes(payload)
    assert exc.value.code == "sitemap_doctype"


def test_utf16_doctype_without_entity_rejected_by_defusedxml():
    """DOCTYPE-only（无 ENTITY）：只有 forbid_dtd=True 才能拦住，钉住该参数。"""
    payload = (
        '<?xml version="1.0" encoding="utf-16"?>'
        "<!DOCTYPE urlset>"
        "<urlset><url><loc>https://example.com/x</loc></url></urlset>"
    ).encode("utf-16")
    with pytest.raises(ConnectorFetchError) as exc:
        parse_sitemap_bytes(payload)
    assert exc.value.code == "sitemap_doctype"


@pytest.mark.parametrize(
    "raw",
    [
        b"<urlset><url><loc>https://example.com/x</loc>",  # 未闭合
        b"\xff\xfe\x00garbage",
        b"",
    ],
)
def test_malformed_xml_maps_to_bounded_parse_error(raw):
    with pytest.raises(ConnectorFetchError) as exc:
        parse_sitemap_bytes(raw)
    assert exc.value.code == "sitemap_parse"


def test_wrong_root_element_rejected():
    with pytest.raises(ConnectorFetchError) as exc:
        parse_sitemap_bytes(b"<html><body>not a sitemap</body></html>")
    assert exc.value.code == "sitemap_invalid_root"


def test_parse_urlset_ignores_non_url_children_and_missing_loc():
    doc = parse_sitemap_bytes(
        b"<urlset><image:image xmlns:image='urn:x'/>"
        b"<url><lastmod>2026-01-01</lastmod></url>"
        b"<url><loc> https://example.com/a </loc></url></urlset>"
    )
    assert doc.kind == "urlset"
    assert doc.locs == ("https://example.com/a",)


# ── 原始字节抓取：白名单 / 大小 / 超时 / SSRF 复用 ──────────────────


async def _resolver_public(host: str, port: int) -> list[str]:
    return [PUBLIC_IP]


def _raw_fetcher(handler, *, resolver=_resolver_public, **kwargs) -> ConnectorFetcher:
    return ConnectorFetcher(
        resolver=resolver,
        transport=httpx.MockTransport(handler),
        timeout_seconds=2,
        max_bytes=1024,
        **kwargs,
    )


@pytest.mark.asyncio
async def test_fetch_raw_returns_bytes_for_xml():
    seen: dict[str, str | None] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["accept"] = request.headers.get("accept")
        seen["if-none-match"] = request.headers.get("if-none-match")
        return httpx.Response(
            200,
            headers={"content-type": "application/xml; charset=utf-8"},
            content=b"<urlset></urlset>",
        )

    fetcher = _raw_fetcher(handler)
    result = await fetcher.fetch_raw("https://example.com/sitemap.xml")
    assert result.body == b"<urlset></urlset>"
    assert result.content_type.startswith("application/xml")
    assert seen["if-none-match"] is None
    assert "application/xml" in (seen["accept"] or "")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "content_type", ["text/html", "application/octet-stream", "application/pdf"]
)
async def test_fetch_raw_rejects_html_and_non_whitelisted(content_type):
    fetcher = _raw_fetcher(
        lambda request: httpx.Response(
            200, headers={"content-type": content_type}, content=b"<html></html>"
        )
    )
    with pytest.raises(ConnectorFetchError) as exc:
        await fetcher.fetch_raw("https://example.com/sitemap.xml")
    assert exc.value.code == "content_type"


@pytest.mark.asyncio
async def test_fetch_raw_accepts_text_xml_and_text_plain():
    for content_type in ("text/xml", "text/plain"):
        fetcher = _raw_fetcher(
            lambda request, ct=content_type: httpx.Response(
                200, headers={"content-type": ct}, content=b"<urlset></urlset>"
            )
        )
        result = await fetcher.fetch_raw("https://example.com/sitemap.xml")
        assert result.body == b"<urlset></urlset>"


@pytest.mark.asyncio
async def test_fetch_raw_custom_max_bytes_overrides_fetcher_limit():
    big = b"a" * 1500
    fetcher = _raw_fetcher(  # fetcher 默认 max_bytes=1024
        lambda request: httpx.Response(200, headers={"content-type": "text/xml"}, content=big)
    )
    result = await fetcher.fetch_raw("https://example.com/sitemap.xml", max_bytes=2048)
    assert len(result.body) == 1500
    with pytest.raises(ConnectorFetchError) as exc:
        await fetcher.fetch_raw("https://example.com/sitemap.xml", max_bytes=512)
    assert exc.value.code == "too_large"


@pytest.mark.asyncio
async def test_fetch_raw_redirect_to_metadata_blocked_without_second_request():
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        return httpx.Response(302, headers={"location": "http://169.254.169.254/latest/meta-data/"})

    fetcher = _raw_fetcher(handler)
    with pytest.raises(ConnectorFetchError) as exc:
        await fetcher.fetch_raw("https://example.com/sitemap.xml")
    assert exc.value.code == "blocked_host"
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_fetch_raw_private_dns_blocked():
    async def resolver(_host: str, _port: int) -> list[str]:
        return ["10.0.0.5"]

    fetch = _raw_fetcher(lambda request: httpx.Response(200), resolver=resolver)
    with pytest.raises(ConnectorFetchError) as exc:
        await fetch.fetch_raw("https://example.com/sitemap.xml")
    assert exc.value.code == "blocked_host"


class _SlowByteStream(httpx.AsyncByteStream):
    async def __aiter__(self):
        for _ in range(60):
            await asyncio.sleep(0.05)
            yield b"x"


@pytest.mark.asyncio
async def test_fetch_raw_total_timeout_bounds_slow_trickle():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"content-type": "text/xml"},
            stream=_SlowByteStream(),
        )

    fetcher = ConnectorFetcher(
        resolver=_resolver_public,
        transport=httpx.MockTransport(handler),
        timeout_seconds=10,
        total_timeout_seconds=1,
        max_bytes=1024 * 1024,
    )
    with pytest.raises(ConnectorFetchError) as exc:
        await fetcher.fetch_raw("https://example.com/sitemap.xml")
    assert exc.value.code == "timeout"


@pytest.mark.asyncio
async def test_fetch_raw_304_is_bounded_error():
    fetcher = _raw_fetcher(lambda request: httpx.Response(304))
    with pytest.raises(ConnectorFetchError) as exc:
        await fetcher.fetch_raw("https://example.com/sitemap.xml")
    assert exc.value.code == "unexpected_304"


@pytest.mark.asyncio
async def test_fetch_raw_404_marked_not_found():
    fetcher = _raw_fetcher(lambda request: httpx.Response(404))
    with pytest.raises(ConnectorFetchError) as exc:
        await fetcher.fetch_raw("https://example.com/sitemap.xml")
    assert exc.value.code == "http_404" and exc.value.not_found is True


# ── 批次三十二：.xml.gz 有界解压 / 识别 / 解压后安全上限 ─────────────

GZ_ENTRY = "https://example.com/sitemap.xml.gz"


def _gz(data: bytes, level: int = 9) -> bytes:
    return gzip.compress(data, level)


def _gzip_fetcher(handler, *, max_bytes: int = 10_000_000, **kwargs) -> ConnectorFetcher:
    return ConnectorFetcher(
        resolver=_resolver_public,
        transport=httpx.MockTransport(handler),
        timeout_seconds=2,
        max_bytes=max_bytes,
        **kwargs,
    )


@pytest.mark.asyncio
async def test_discover_sitemap_urlset_from_xml_gz():
    raw = _urlset("https://example.com/a", "https://example.com/b")
    fetcher = _gzip_fetcher(
        lambda request: httpx.Response(
            200, headers={"content-type": "application/xml"}, content=_gz(raw)
        )
    )
    result = await discover_sitemap(GZ_ENTRY, fetcher=fetcher)
    assert result.urls == ["https://example.com/a", "https://example.com/b"]
    assert result.sitemap_files == [GZ_ENTRY]


@pytest.mark.asyncio
async def test_discover_sitemap_index_expands_gz_child():
    index_url = "https://example.com/sitemap.xml"
    child = "https://example.com/child.xml.gz"
    plain_index = _index(child)
    gz_child = _gz(_urlset("https://example.com/a", "https://example.com/b"))
    fetcher = _gzip_fetcher(
        lambda request: httpx.Response(
            200,
            headers={"content-type": "application/xml"},
            content=plain_index if str(request.url) == index_url else gz_child,
        )
    )
    result = await discover_sitemap(index_url, fetcher=fetcher)
    assert result.urls == ["https://example.com/a", "https://example.com/b"]
    assert result.sitemap_files == [index_url, child]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "content_type",
    ["application/gzip", "application/x-gzip", "application/octet-stream"],
)
async def test_fetch_raw_detects_gzip_by_content_type_plus_magic(content_type):
    plain = _urlset("https://example.com/x")
    fetcher = _gzip_fetcher(
        lambda request: httpx.Response(
            200, headers={"content-type": content_type}, content=_gz(plain)
        )
    )
    result = await fetcher.fetch_raw("https://example.com/sitemap.xml")
    assert result.body == plain


@pytest.mark.asyncio
@pytest.mark.parametrize("url", ["https://example.com/sitemap.xml", GZ_ENTRY])
@pytest.mark.parametrize(
    "content_type",
    ["application/gzip", "application/x-gzip", "application/octet-stream"],
)
async def test_typed_gzip_without_magic_still_content_type_error(url, content_type):
    """声称 gzip/octet-stream 但 body 无 magic：不得放行任意二进制流。"""
    fetcher = _gzip_fetcher(
        lambda request: httpx.Response(
            200, headers={"content-type": content_type}, content=b"<urlset></urlset>"
        )
    )
    with pytest.raises(ConnectorFetchError) as exc:
        await fetcher.fetch_raw(url)
    assert exc.value.code == "content_type"


@pytest.mark.asyncio
async def test_gz_url_suffix_with_plain_body_is_gzip_invalid():
    """`.gz` URL 即按 gzip 处理；body 无 magic 时是损坏 gzip，而不是成功。"""
    fetcher = _gzip_fetcher(
        lambda request: httpx.Response(
            200, headers={"content-type": "text/xml"}, content=b"<urlset></urlset>"
        )
    )
    with pytest.raises(ConnectorFetchError) as exc:
        await fetcher.fetch_raw(GZ_ENTRY)
    assert exc.value.code == "sitemap_gzip_invalid"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "payload",
    [
        b"\x1f\x8bnot a gzip stream",
        _gz(_urlset("https://example.com/x"))[:-6],  # 截断：缺少 trailer
    ],
    ids=["corrupt", "truncated"],
)
async def test_corrupt_or_truncated_gzip_maps_to_bounded_error(payload):
    fetcher = _gzip_fetcher(
        lambda request: httpx.Response(
            200, headers={"content-type": "application/xml"}, content=payload
        )
    )
    with pytest.raises(ConnectorFetchError) as exc:
        await fetcher.fetch_raw(GZ_ENTRY)
    assert exc.value.code == "sitemap_gzip_invalid"


@pytest.mark.asyncio
async def test_gzip_bomb_fails_bounded_by_decompressed_limit():
    """小 wire、大解压：在解压上限处失败（sitemap_too_large），不 OOM。"""
    bomb = _gz(b"<urlset>" + b"A" * 5_000_000)
    assert len(bomb) < 10_000_000
    fetcher = _gzip_fetcher(
        lambda request: httpx.Response(
            200, headers={"content-type": "application/gzip"}, content=bomb
        )
    )
    started = time.monotonic()
    with pytest.raises(ConnectorFetchError) as exc:
        await fetcher.fetch_raw(GZ_ENTRY, max_decompressed_bytes=1024)
    elapsed = time.monotonic() - started
    assert exc.value.code == "sitemap_too_large"
    assert "1024" in exc.value.message
    assert elapsed < 5.0, f"解压上限未在有界时间内生效（{elapsed:.1f}s）"


@pytest.mark.asyncio
async def test_decompressed_limit_exact_boundary_accepted():
    plain = _urlset("https://example.com/x")
    fetcher = _gzip_fetcher(
        lambda request: httpx.Response(
            200, headers={"content-type": "application/xml"}, content=_gz(plain)
        )
    )
    result = await fetcher.fetch_raw(GZ_ENTRY, max_decompressed_bytes=len(plain))
    assert result.body == plain
    with pytest.raises(ConnectorFetchError) as exc:
        await fetcher.fetch_raw(GZ_ENTRY, max_decompressed_bytes=len(plain) - 1)
    assert exc.value.code == "sitemap_too_large"


@pytest.mark.asyncio
async def test_wire_limit_still_applies_to_compressed_bytes():
    """gzip 支持不得绕过 wire 上限：压缩后字节超限仍是既有 too_large。"""
    plain = _urlset("https://example.com/x")
    wire = _gz(plain)
    assert len(wire) > 16
    fetcher = _gzip_fetcher(
        lambda request: httpx.Response(
            200, headers={"content-type": "application/xml"}, content=wire
        )
    )
    with pytest.raises(ConnectorFetchError) as exc:
        await fetcher.fetch_raw(GZ_ENTRY, max_bytes=16)
    assert exc.value.code == "too_large"


@pytest.mark.asyncio
async def test_decompressed_doctype_is_rejected_by_existing_pipeline():
    payload = (
        b'<?xml version="1.0"?><!DOCTYPE urlset [<!ENTITY xxe SYSTEM "file:///etc/passwd">]>'
        b"<urlset><url><loc>&xxe;</loc></url></urlset>"
    )
    fetcher = _gzip_fetcher(
        lambda request: httpx.Response(
            200, headers={"content-type": "application/xml"}, content=_gz(payload)
        )
    )
    with pytest.raises(ConnectorFetchError) as exc:
        await discover_sitemap(GZ_ENTRY, fetcher=fetcher)
    assert exc.value.code == "sitemap_doctype"


@pytest.mark.asyncio
async def test_decompressed_entity_declaration_is_rejected():
    payload = b"<!ENTITY xxe SYSTEM 'file:///etc/passwd'><urlset></urlset>"
    fetcher = _gzip_fetcher(
        lambda request: httpx.Response(
            200, headers={"content-type": "application/xml"}, content=_gz(payload)
        )
    )
    with pytest.raises(ConnectorFetchError) as exc:
        await discover_sitemap(GZ_ENTRY, fetcher=fetcher)
    assert exc.value.code == "sitemap_doctype"


@pytest.mark.asyncio
async def test_decompressed_element_bomb_still_hits_element_cap():
    bomb_xml = b"<" * 50_001
    fetcher = _gzip_fetcher(
        lambda request: httpx.Response(
            200, headers={"content-type": "application/xml"}, content=_gz(bomb_xml)
        )
    )
    with pytest.raises(ConnectorFetchError) as exc:
        await discover_sitemap(GZ_ENTRY, fetcher=fetcher, max_elements=50_000)
    assert exc.value.code == "sitemap_too_many_elements"


@pytest.mark.asyncio
async def test_decompressed_file_limit_still_enforced():
    children = [f"https://example.com/s{i}.xml.gz" for i in range(3)]
    fetcher = _gzip_fetcher(
        lambda request: httpx.Response(
            200,
            headers={"content-type": "application/xml"},
            content=_gz(_index(*children)),
        )
    )
    with pytest.raises(ConnectorFetchError) as exc:
        await discover_sitemap(GZ_ENTRY, fetcher=fetcher, max_files=2)
    assert exc.value.code == "sitemap_too_many_files"


@pytest.mark.asyncio
async def test_decompressed_page_limit_still_enforced():
    raw = _urlset(*(f"https://example.com/p{i}" for i in range(3)))
    fetcher = _gzip_fetcher(
        lambda request: httpx.Response(
            200, headers={"content-type": "application/xml"}, content=_gz(raw)
        )
    )
    with pytest.raises(ConnectorFetchError) as exc:
        await discover_sitemap(GZ_ENTRY, fetcher=fetcher, max_pages=2)
    assert exc.value.code == "sitemap_too_many_pages"


@pytest.mark.asyncio
async def test_configured_decompressed_limit_is_used_by_fetch_raw(monkeypatch):
    from app.core.config import settings

    plain = _urlset("https://example.com/x")
    monkeypatch.setattr(settings, "CONNECTOR_SITEMAP_MAX_DECOMPRESSED_BYTES", len(plain) - 1)
    fetcher = _gzip_fetcher(
        lambda request: httpx.Response(
            200, headers={"content-type": "application/xml"}, content=_gz(plain)
        )
    )
    with pytest.raises(ConnectorFetchError) as exc:
        await fetcher.fetch_raw(GZ_ENTRY)
    assert exc.value.code == "sitemap_too_large"


def test_decompress_gzip_bounded_rejects_concatenated_members():
    """串联 member 会让剩余输入被反复复制（放大风险），一律拒绝。"""
    combined = _gz(b"<a/>") + _gz(b"<b/>")
    with pytest.raises(ConnectorFetchError) as exc:
        decompress_gzip_bounded(combined, max_bytes=1024)
    assert exc.value.code == "sitemap_gzip_invalid"


def test_decompress_gzip_bounded_tolerates_zero_padding():
    assert decompress_gzip_bounded(_gz(b"<a/>") + b"\x00" * 8, max_bytes=1024) == b"<a/>"


def test_decompress_gzip_bounded_rejects_empty_body():
    with pytest.raises(ConnectorFetchError) as exc:
        decompress_gzip_bounded(b"", max_bytes=1024)
    assert exc.value.code == "sitemap_gzip_invalid"


# ── 配置接线：专用 sitemap 抓取器只改字节上限 ───────────────────────


def test_build_default_sitemap_fetcher_uses_sitemap_byte_limit(monkeypatch):
    from app.core.config import settings

    monkeypatch.setattr(settings, "CONNECTOR_MAX_BYTES", 2_000_000)
    monkeypatch.setattr(settings, "CONNECTOR_SITEMAP_MAX_BYTES", 10_000_000)
    assert build_default_fetcher()._max_bytes == 2_000_000
    assert build_default_sitemap_fetcher()._max_bytes == 10_000_000


def test_sitemap_defaults_match_plan():
    from app.core.config import settings

    assert settings.CONNECTOR_SITEMAP_MAX_PAGES == 200
    assert settings.CONNECTOR_SITEMAP_MAX_FILES == 5
    assert settings.CONNECTOR_SITEMAP_MAX_BYTES == 10_000_000
    assert settings.CONNECTOR_SITEMAP_MAX_DECOMPRESSED_BYTES == 20_000_000
    assert settings.CONNECTOR_SITEMAP_MAX_ELEMENTS == 50_000

"""URL/网站连接器的安全抓取（批次二十 MVP）。

独立于 agent 的 ``web_search`` 工具（后者面向聊天临时抓取，语义/上限/返回形态
不同），本模块只服务定时数据源同步：

- **仅 http/https 且只允许标准端口**：http→80、https→443；显式
  ``CONNECTOR_ALLOW_LOCALHOST`` 时仅对 ``localhost/127.0.0.1/::1`` 放开任意端口；
- **DNS 全解析校验**：解析出的每一个地址都必须是全球可路由地址；任一私网/
  回环/链路本地/保留/组播/云元数据/NAT64 地址即拒绝（不连接）；
- **不自动跟随重定向**：手动最多 ``max_redirects`` 跳，每跳重新做 URL 与 DNS
  校验（防 302→169.254.169.254）；
- **流式读取 + 字节上限**：超过上限立即中止，不把超大响应读进内存；
- **Content-Type 白名单**：仅 text/html、text/plain、application/xhtml+xml；
- **超时/证书**：httpx 默认证书校验开启，统一超时上限；
- **sitemap gzip（批次三十二）**：仅 ``fetch_raw`` 路径支持 ``.xml.gz``/gzip
  响应；使用有界流式解压（wire 与解压后字节分别设上限），非 gzip magic 的
  octet-stream 与损坏 gzip 一律有界失败，页面抓取路径不受影响。

可测性：``resolver`` 与 ``transport`` 可注入（生产默认 ``socket.getaddrinfo``
与真实网络）；测试无需出站。
"""

from __future__ import annotations

import asyncio
import hashlib
import ipaddress
import re
import socket
import zlib
from dataclasses import dataclass, replace
from typing import Awaitable, Callable, Protocol, TypeVar
from urllib.parse import urljoin, urlsplit

import httpcore
import httpx

from app.models.knowledge_source import MAX_NORMALIZED_URL_LENGTH

DEV_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
METADATA_HOSTS = frozenset(
    {
        "metadata",
        "metadata.google.internal",
        "metadata.goog",
        "instance-data",
        "instance-data.ec2.internal",
        "metadata.azure.internal",
    }
)
FORBIDDEN_HOST_SUFFIXES = (".localhost",)

# NAT64 前缀：即使内嵌 IPv4 是公网地址也一律拒绝（避免绕过私网/元数据判定）。
NAT64_NETWORKS = (
    ipaddress.ip_network("64:ff9b::/96"),
    ipaddress.ip_network("64:ff9b:1::/48"),
)
# IPv4-compatible / IPv4-translated IPv6：ipaddress 不把 ::7f00:1 识别为
# ipv4_mapped，但它们在部分内核/栈里等价于对应 IPv4 地址，一律拒绝。
IPV4_COMPATIBLE_NETWORK = ipaddress.ip_network("::/96")
IPV4_TRANSLATED_NETWORK = ipaddress.ip_network("::ffff:0:0/96")

ALLOWED_CONTENT_TYPES = frozenset({"text/html", "text/plain", "application/xhtml+xml"})
# sitemap 原始响应白名单（批次二十三）：明确不含 text/html——普通网页即使
# 伪装成 XML 也不得被当成 sitemap 解析。text/plain 覆盖部分服务器用纯文本
# 提供 sitemap 的情况。
SITEMAP_CONTENT_TYPES = frozenset({"application/xml", "text/xml", "text/plain"})
# sitemap gzip 支持（批次三十二）：URL 路径以 .xml.gz/.gz 结尾，或 Content-Type
# 属于本集合**且**响应体以 gzip magic（1f 8b）开头时按 gzip 处理。
# octet-stream 必须同时通过 magic 校验才放行——绝不能把任意二进制流当 sitemap。
SITEMAP_GZIP_CONTENT_TYPES = frozenset(
    {"application/gzip", "application/x-gzip", "application/octet-stream"}
)
SITEMAP_RAW_CONTENT_TYPES = SITEMAP_CONTENT_TYPES | SITEMAP_GZIP_CONTENT_TYPES
GZIP_MAGIC = b"\x1f\x8b"
SITEMAP_ACCEPT = "application/xml,text/xml,text/plain;q=0.9"
PAGE_ACCEPT = "text/html,application/xhtml+xml,text/plain;q=0.9"
REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})

Resolver = Callable[[str, int], Awaitable[list[str]]]
T = TypeVar("T")


class ConnectorFetchError(Exception):
    """抓取失败（稳定错误码 + 有界文案；调用方落到 item.error）。"""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        status_code: int | None = None,
        not_found: bool = False,
    ) -> None:
        self.code = code
        self.message = message
        self.status_code = status_code
        self.not_found = not_found
        super().__init__(message)


@dataclass(frozen=True)
class ParsedConnectorUrl:
    scheme: str
    host: str
    port: int
    path: str
    query: str
    normalized: str

    @property
    def is_dev_host(self) -> bool:
        return self.host in DEV_HOSTS


@dataclass(frozen=True)
class FetchResult:
    """一次成功抓取的结果；``not_modified`` 为真时 ``text``/``sha256`` 为 None。"""

    final_url: str
    status_code: int
    etag: str | None
    last_modified: str | None
    content_type: str | None
    text: str | None
    title: str | None
    sha256: str | None
    not_modified: bool = False


@dataclass(frozen=True)
class RawFetchResult:
    """原始字节抓取结果（批次二十三）：与 ``FetchResult`` 共用同一条请求循环。

    批次三十二：``fetch_raw`` 对 gzip sitemap 返回**解压后**的 ``body``（受
    ``CONNECTOR_SITEMAP_MAX_DECOMPRESSED_BYTES`` 约束），``content_type`` 仍
    保留响应头原值；``not_modified`` 为真时 ``body`` 为空。
    """

    final_url: str
    status_code: int
    etag: str | None
    last_modified: str | None
    content_type: str | None
    body: bytes
    not_modified: bool = False


@dataclass(frozen=True)
class GuardedHttpResult:
    """通用加固出站请求的结果（批次六十四 / H-02、H-03）。

    与 ``RawFetchResult`` 的区别：不跟随重定向、不强制 2xx、允许任意方法，
    供工作流 ``api_call`` 与 Agent 网页抓取复用同一条 pinned/streaming 链路。
    ``body`` 已在读取过程中受 ``max_bytes`` 约束（超限即中止）。
    """

    final_url: str
    status_code: int
    content_type: str | None
    body: bytes


class RawFetcher(Protocol):
    """只依赖原始字节抓取的最小协议（测试可注入任意实现）。"""

    async def fetch_raw(
        self,
        raw_url: str,
        *,
        allowed_content_types: frozenset[str] = SITEMAP_RAW_CONTENT_TYPES,
        max_bytes: int | None = None,
        max_decompressed_bytes: int | None = None,
        accept: str = SITEMAP_ACCEPT,
    ) -> RawFetchResult: ...


def _host_display(host: str) -> str:
    return f"[{host}]" if ":" in host else host


def _default_port(scheme: str) -> int:
    return 443 if scheme == "https" else 80


def _is_blocked_ip(address: str, *, allow_loopback: bool = False) -> bool:
    """地址是否禁止出站；解析失败按禁止处理（fail closed）。"""
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return True
    if ip.version == 6:
        # 批次六十四 / H-02：IPv4-mapped IPv6 一律拒绝（即使内嵌 IPv4 是公网
        # 地址）——部分网络栈会把它等价成 IPv4 再连接，语义不透明且可被用于
        # 绕过基于 IPv6 网段的判断；正常 DNS 解析不会返回 mapped 形式。
        if ip.ipv4_mapped is not None:
            return True
        if any(ip in network for network in NAT64_NETWORKS):
            return True
        if ip in IPV4_COMPATIBLE_NETWORK or ip in IPV4_TRANSLATED_NETWORK:
            return True
    if allow_loopback and ip.is_loopback:
        return False
    return (
        not ip.is_global
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or getattr(ip, "is_site_local", False)
        or ip.is_unspecified
    )


def _preferred_address(addresses: list[str]) -> str:
    """优先 IPv4，避免纯 IPv6 环境差异；所有地址都已通过校验。"""
    for address in addresses:
        if ":" not in address:
            return address
    return addresses[0]


class _PinnedNetworkBackend(httpcore.AnyIOBackend):
    """连接固定到已校验 IP，杜绝校验后 httpx 二次 DNS 解析的 rebinding 窗口。

    httpcore 只在 TCP 连接阶段调用本方法；HTTPS 的 TLS 握手仍由继承的
    ``connect_tls`` 用原始 hostname 作为 SNI/证书校验名，因此不会降级证书校验。
    """

    def __init__(self) -> None:
        self._pins: dict[tuple[str, int], str] = {}

    def pin(self, host: str, port: int, ip: str) -> None:
        self._pins[(host.lower().rstrip("."), int(port))] = ip

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options=None,
    ) -> httpcore.AsyncNetworkStream:
        key = (str(host).lower().rstrip("."), int(port))
        pinned_ip = self._pins.get(key)
        if pinned_ip is None:
            # fail closed：未经 validate_target 的 host 一律不连。
            raise httpcore.ConnectError("no pinned address for host")
        return await super().connect_tcp(
            pinned_ip,
            port,
            timeout=timeout,
            local_address=local_address,
            socket_options=socket_options,
        )


class _PinnedAsyncHTTPTransport(httpx.AsyncHTTPTransport):
    """httpx 传输层：用 ``_PinnedNetworkBackend`` 替换默认 DNS 解析连接。"""

    def __init__(self, backend: _PinnedNetworkBackend, *, verify: bool = True) -> None:
        # trust_env=True 只用于让 httpx 构造尊重 SSL_CERT_FILE 等证书环境；
        # 下面会用直连 pool 替换掉可能由 HTTP_PROXY 产生的 proxy pool。
        super().__init__(verify=verify, trust_env=True)
        old_pool = self._pool
        self._pool = httpcore.AsyncConnectionPool(
            ssl_context=old_pool._ssl_context,
            max_connections=old_pool._max_connections,
            max_keepalive_connections=old_pool._max_keepalive_connections,
            keepalive_expiry=old_pool._keepalive_expiry,
            http1=old_pool._http1,
            http2=old_pool._http2,
            network_backend=backend,
        )


def parse_connector_url(
    raw: str, *, allow_localhost: bool = False, require_https: bool = False
) -> ParsedConnectorUrl:
    """解析并做纯语法/字面量校验；不解析 DNS。

    返回的 ``normalized`` 用于去重与落库：scheme/host 小写、去默认端口、
    去 fragment、空路径归一为 ``/``（query 保留）。

    ``require_https=True``：批次六十四 / H-03，Agent 网页抓取默认只允许 HTTPS。
    """
    value = (raw or "").strip()
    if not value:
        raise ConnectorFetchError("invalid_url", "URL 不能为空")
    if any(ord(ch) < 0x20 for ch in value) or "\\" in value:
        raise ConnectorFetchError("invalid_url", "URL 含非法控制字符或反斜杠")
    try:
        parts = urlsplit(value)
    except ValueError as exc:
        raise ConnectorFetchError("invalid_url", "URL 无法解析") from exc

    scheme = (parts.scheme or "").lower()
    if scheme not in {"http", "https"}:
        raise ConnectorFetchError("invalid_scheme", "仅支持 http/https")
    if require_https and scheme != "https":
        raise ConnectorFetchError("invalid_scheme", "仅支持 https")
    if parts.username or parts.password:
        raise ConnectorFetchError("invalid_url", "URL 不得包含 userinfo")

    host = (parts.hostname or "").strip().lower().rstrip(".")
    if not host:
        raise ConnectorFetchError("invalid_url", "URL 缺少主机名")
    if any(host.endswith(suffix) for suffix in FORBIDDEN_HOST_SUFFIXES):
        raise ConnectorFetchError("blocked_host", "目标主机被禁止")

    dev_exception = bool(allow_localhost) and host in DEV_HOSTS
    if not dev_exception:
        if host in DEV_HOSTS or host in METADATA_HOSTS:
            raise ConnectorFetchError("blocked_host", "目标主机为本机/元数据地址，拒绝出站")
        try:
            literal_ip = ipaddress.ip_address(host)
        except ValueError:
            literal_ip = None
        if literal_ip is not None and _is_blocked_ip(str(literal_ip)):
            raise ConnectorFetchError("blocked_host", "目标地址为私网/保留地址，拒绝出站")

    try:
        explicit_port = parts.port
    except ValueError as exc:
        raise ConnectorFetchError("invalid_url", "URL 端口非法") from exc
    port = explicit_port or _default_port(scheme)
    if dev_exception:
        if port <= 0 or port > 65535:
            raise ConnectorFetchError("invalid_url", "URL 端口非法")
    else:
        if port != _default_port(scheme):
            raise ConnectorFetchError("invalid_port", "仅允许 http:80 / https:443")
        if scheme == "http" and explicit_port not in (None, 80):
            raise ConnectorFetchError("invalid_port", "仅允许 http:80 / https:443")

    path = parts.path or "/"
    query = parts.query
    normalized = f"{scheme}://{_host_display(host)}"
    if port != _default_port(scheme):
        normalized += f":{port}"
    normalized += path
    if query:
        normalized += f"?{query}"
    if len(normalized) > MAX_NORMALIZED_URL_LENGTH:
        raise ConnectorFetchError("url_too_long", "URL 过长")

    return ParsedConnectorUrl(
        scheme=scheme, host=host, port=port, path=path, query=query, normalized=normalized
    )


def _decode_body(raw: bytes, content_type: str | None) -> str:
    charset = None
    if content_type:
        for part in content_type.split(";")[1:]:
            key, _, value = part.strip().partition("=")
            if key.strip().lower() == "charset":
                charset = value.strip().strip("\"'")
                break
    for encoding in (charset, "utf-8"):
        if not encoding:
            continue
        try:
            return raw.decode(encoding)
        except (LookupError, UnicodeDecodeError):
            continue
    return raw.decode("utf-8", errors="replace")


def _extract_html_text(html: str) -> tuple[str, str]:
    """返回 (正文, title)。缺少 lxml 时退回 html.parser（两套依赖都缺失则报错）。"""
    try:
        from bs4 import BeautifulSoup

        try:
            soup = BeautifulSoup(html, "lxml")
        except Exception:
            soup = BeautifulSoup(html, "html.parser")
        title = soup.title.get_text(strip=True) if soup.title else ""
        for tag in soup(
            ["script", "style", "noscript", "nav", "footer", "header", "aside", "form", "svg"]
        ):
            tag.decompose()
        root = soup.find("article") or soup.find("main") or soup.body or soup
        text = root.get_text("\n", strip=True)
        return re.sub(r"\n{3,}", "\n\n", text).strip(), title
    except ImportError as exc:
        raise ConnectorFetchError(
            "extract_unavailable", "HTML 解析依赖缺失（beautifulsoup4/lxml）"
        ) from exc


def extract_text(raw: bytes, *, content_type: str) -> tuple[str, str | None]:
    """按 Content-Type 抽取正文；返回 (text, title)。"""
    media_type = (content_type or "").split(";")[0].strip().lower()
    decoded = _decode_body(raw, content_type)
    if media_type == "text/plain":
        text = decoded.replace("\r\n", "\n").replace("\r", "\n").strip()
        return text, None
    text, title = _extract_html_text(decoded)
    return text, title or None


def _content_media_type(content_type: str | None) -> str:
    return (content_type or "").split(";")[0].strip().lower()


def _default_max_decompressed_bytes() -> int:
    """gzip 解压上限：调用时读取配置（便于测试 monkeypatch）。"""
    from app.core.config import settings

    return max(1, int(settings.CONNECTOR_SITEMAP_MAX_DECOMPRESSED_BYTES))


def _has_gzip_url_suffix(url: str) -> bool:
    """URL 路径是否以 ``.gz`` 结尾（覆盖 ``.xml.gz``；大小写不敏感）。"""
    try:
        return urlsplit(url).path.lower().endswith(".gz")
    except ValueError:
        return False


def decompress_gzip_bounded(raw: bytes, *, max_bytes: int) -> bytes:
    """有界 gzip 解压：边解压边计数，超过 ``max_bytes`` 立即失败。

    只使用 ``zlib.decompressobj(16 + zlib.MAX_WBITS)`` 逐块解压（绝不对无界
    数据调用 ``gzip.decompress``）：每次最多请求剩余额度 + 1 字节，因此解压
    输出峰值内存受 ``max_bytes`` 约束，压缩炸弹（小 wire 大解压）在超限的第一个
    字节即被拒绝。只接受单个 gzip member——串联 member 会让“小 wire、多次
    member”反复复制剩余输入，形成另一种放大；尾随零填充可容忍。截断/格式错误/
    多余尾随数据统一映射为 ``sitemap_gzip_invalid``。
    """
    limit = max(1, int(max_bytes))
    if not raw:
        raise ConnectorFetchError("sitemap_gzip_invalid", "gzip 响应体为空")
    output = bytearray()
    pending = raw
    decompressor = zlib.decompressobj(16 + zlib.MAX_WBITS)
    try:
        while pending:
            chunk = decompressor.decompress(pending, limit + 1 - len(output))
            output.extend(chunk)
            if len(output) > limit:
                raise ConnectorFetchError(
                    "sitemap_too_large",
                    f"sitemap 解压后超过大小上限 {limit} 字节",
                )
            pending = decompressor.unconsumed_tail
        # 输入耗尽后继续在同样额度内榨干内部缓冲（不得无限读取）。
        while True:
            chunk = decompressor.decompress(b"", limit + 1 - len(output))
            output.extend(chunk)
            if len(output) > limit:
                raise ConnectorFetchError(
                    "sitemap_too_large",
                    f"sitemap 解压后超过大小上限 {limit} 字节",
                )
            if not chunk:
                break
        if not decompressor.eof:
            raise ConnectorFetchError("sitemap_gzip_invalid", "gzip 数据不完整")
        if decompressor.unused_data.strip(b"\x00"):
            raise ConnectorFetchError("sitemap_gzip_invalid", "gzip 含多余尾随数据")
    except zlib.error as exc:
        raise ConnectorFetchError("sitemap_gzip_invalid", "gzip 数据格式错误") from exc
    return bytes(output)


class ConnectorFetcher:
    """生产抓取器；``resolver``/``transport`` 可注入用于测试。"""

    def __init__(
        self,
        *,
        resolver: Resolver | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        timeout_seconds: float = 15.0,
        total_timeout_seconds: float = 30.0,
        max_bytes: int = 2_000_000,
        allow_localhost: bool = False,
        max_redirects: int = 5,
        require_https: bool = False,
        user_agent: str = "DocMind-Connector/1.0",
    ) -> None:
        self._resolver = resolver or self._default_resolver
        self._transport = transport
        self._timeout = timeout_seconds
        self._total_timeout = max(1.0, float(total_timeout_seconds))
        self._max_bytes = max(1, int(max_bytes))
        self._allow_localhost = allow_localhost
        self._max_redirects = max(0, int(max_redirects))
        self._require_https = bool(require_https)
        self._user_agent = user_agent

    @staticmethod
    async def _default_resolver(host: str, port: int) -> list[str]:
        try:
            infos = await asyncio.to_thread(socket.getaddrinfo, host, port, type=socket.SOCK_STREAM)
        except (socket.gaierror, OSError) as exc:
            raise ConnectorFetchError("dns_failed", "主机名解析失败") from exc
        addresses: list[str] = []
        for _family, _type, _proto, _canon, sockaddr in infos:
            address = str(sockaddr[0])
            if address not in addresses:
                addresses.append(address)
        return addresses

    def parse(self, raw: str, *, require_https: bool | None = None) -> ParsedConnectorUrl:
        return parse_connector_url(
            raw,
            allow_localhost=self._allow_localhost,
            require_https=self._require_https if require_https is None else require_https,
        )

    async def validate_target(self, target: ParsedConnectorUrl) -> str:
        """DNS 全解析 + 逐地址校验；返回用于连接固定的已校验 IP。"""
        dev_exception = self._allow_localhost and target.is_dev_host
        try:
            literal_ip = ipaddress.ip_address(target.host)
        except ValueError:
            literal_ip = None
        if literal_ip is not None:
            if _is_blocked_ip(str(literal_ip), allow_loopback=dev_exception):
                raise ConnectorFetchError("blocked_host", "目标地址不在允许范围")
            return str(literal_ip)
        addresses = await self._resolver(target.host, target.port)
        if not addresses:
            raise ConnectorFetchError("dns_failed", "主机名解析结果为空")
        for address in addresses:
            if _is_blocked_ip(str(address), allow_loopback=dev_exception):
                raise ConnectorFetchError("blocked_host", "目标域名解析到私网/保留地址，拒绝出站")
        return _preferred_address([str(address) for address in addresses])

    async def _guarded(self, operation: Callable[[], Awaitable[T]]) -> T:
        """统一超时/网络异常映射（页面抓取与原始字节抓取共用）。

        总时长上限包住 DNS/重定向/读取/抽取；慢滴流不能靠 per-op timeout 逃逸。
        """
        try:
            async with asyncio.timeout(self._total_timeout):
                return await operation()
        except TimeoutError as exc:
            raise ConnectorFetchError("timeout", "抓取总时长超限") from exc
        except ConnectorFetchError:
            raise
        except httpx.TimeoutException as exc:
            raise ConnectorFetchError("timeout", "抓取超时") from exc
        except httpx.HTTPError as exc:
            # 连接失败/证书校验失败/协议错误统一为有界失败；不泄露底层细节。
            raise ConnectorFetchError("network_error", "网络或 TLS 连接失败") from exc

    async def fetch(
        self,
        raw_url: str,
        *,
        etag: str | None = None,
        last_modified: str | None = None,
    ) -> FetchResult:
        return await self._guarded(
            lambda: self._fetch_page_impl(raw_url, etag=etag, last_modified=last_modified)
        )

    async def fetch_raw(
        self,
        raw_url: str,
        *,
        allowed_content_types: frozenset[str] = SITEMAP_RAW_CONTENT_TYPES,
        max_bytes: int | None = None,
        max_decompressed_bytes: int | None = None,
        accept: str = SITEMAP_ACCEPT,
    ) -> RawFetchResult:
        """抓取原始响应字节（批次二十三 sitemap 用）。

        与 ``fetch`` 共享同一条请求循环（DNS 全解析校验、IP 固定、逐跳重定向、
        总超时、流式大小上限），仅 Content-Type 白名单与字节上限不同。

        批次三十二：sitemap 路径支持 gzip。URL 以 ``.gz`` 结尾，或 Content-Type
        为 gzip/octet-stream 且响应体以 gzip magic 开头时，按 gzip 有界解压；
        解压后字节受 ``CONNECTOR_SITEMAP_MAX_DECOMPRESSED_BYTES`` 约束
        （``max_decompressed_bytes`` 可显式覆盖）。wire（压缩后）字节仍受
        ``max_bytes`` 约束。非 gzip magic 的 octet-stream 仍以 ``content_type``
        错误拒绝；损坏/截断 gzip → ``sitemap_gzip_invalid``。
        """
        limit = self._max_bytes if max_bytes is None else max(1, int(max_bytes))
        result = await self._guarded(
            lambda: self._request_bytes_impl(
                raw_url,
                etag=None,
                last_modified=None,
                accept=accept,
                allowed_content_types=allowed_content_types,
                max_bytes=limit,
                content_type_error=(
                    "Content-Type 不在 sitemap 白名单（application/xml、text/xml、"
                    "text/plain；gzip 需 application/gzip、application/x-gzip 或 "
                    "application/octet-stream 且带 gzip magic）"
                ),
            )
        )
        if result.not_modified:
            # sitemap 发现从不发条件请求；304 说明目标行为异常，按有界失败处理。
            raise ConnectorFetchError("unexpected_304", "sitemap 请求在无条件 GET 下返回 304")

        media_type = _content_media_type(result.content_type)
        typed_gzip = media_type in SITEMAP_GZIP_CONTENT_TYPES
        if typed_gzip and not result.body.startswith(GZIP_MAGIC):
            # 声称 gzip/octet-stream 但没有 magic：按既有 content_type 错误拒绝，
            # 绝不放行任意二进制流（对 .gz URL 同样先做此判定，错误码稳定）。
            raise ConnectorFetchError(
                "content_type",
                "Content-Type 声称 gzip/octet-stream 但响应体缺少 gzip magic",
                status_code=200,
            )
        if _has_gzip_url_suffix(result.final_url) or typed_gzip:
            decompressed_limit = (
                max(1, int(max_decompressed_bytes))
                if max_decompressed_bytes is not None
                else _default_max_decompressed_bytes()
            )
            # 解压是 CPU 工作：放到工作线程，避免大 sitemap 阻塞事件循环。
            decompressed = await asyncio.to_thread(
                decompress_gzip_bounded, result.body, max_bytes=decompressed_limit
            )
            return replace(result, body=decompressed)
        return result

    async def fetch_bytes(
        self,
        raw_url: str,
        *,
        method: str = "GET",
        headers: dict[str, str] | None = None,
        content: bytes | None = None,
        max_bytes: int | None = None,
        allowed_content_types: frozenset[str] | None = None,
        require_https: bool | None = None,
    ) -> GuardedHttpResult:
        """通用加固请求（批次六十四 / H-02、H-03）：工作流 ``api_call`` 与
        Agent 网页抓取共用同一条安全链路。

        安全口径与 ``fetch``/``fetch_raw`` 完全一致：

        - scheme/端口白名单、userinfo 拒绝、localhost/元数据/私网字面量拒绝
          （``require_https`` 可按调用方收紧为仅 HTTPS）；
        - DNS 一次全量解析 + 逐地址校验 + 连接固定到已校验 IP（防 rebinding）；
        - **不跟随任何重定向**：3xx 直接 ``redirect_blocked``；
        - ``trust_env=False``（忽略 HTTP_PROXY 等环境）、TLS 校验开启；
        - 流式读取，超过 ``max_bytes`` 立即中止（不把整包读进内存）。

        与 ``fetch`` 不同：不强制 2xx（返回状态码给调用方），可选 Content-Type
        白名单；版本仅允许幂等/常规方法，绝不外发 CONNECT/TRACE。
        """
        normalized_method = (method or "GET").strip().upper()
        if normalized_method not in {"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD"}:
            raise ConnectorFetchError("invalid_method", f"不允许的请求方法: {normalized_method}")
        limit = self._max_bytes if max_bytes is None else max(1, int(max_bytes))
        return await self._guarded(
            lambda: self._fetch_bytes_impl(
                raw_url,
                method=normalized_method,
                headers=headers,
                content=content,
                max_bytes=limit,
                allowed_content_types=allowed_content_types,
                require_https=require_https,
            )
        )

    async def _fetch_bytes_impl(
        self,
        raw_url: str,
        *,
        method: str,
        headers: dict[str, str] | None,
        content: bytes | None,
        max_bytes: int,
        allowed_content_types: frozenset[str] | None,
        require_https: bool | None,
    ) -> GuardedHttpResult:
        """``fetch_bytes`` 的实现：单次解析 + 单次连接 + 流式上限，无重定向。"""
        target = self.parse(raw_url, require_https=require_https)

        timeout = httpx.Timeout(self._timeout)
        backend: _PinnedNetworkBackend | None = None
        if self._transport is None:
            backend = _PinnedNetworkBackend()
            transport: httpx.AsyncBaseTransport = _PinnedAsyncHTTPTransport(backend)
        else:
            transport = self._transport

        merged_headers = {"User-Agent": self._user_agent}
        if headers:
            merged_headers.update({str(k): str(v) for k, v in headers.items()})

        async with httpx.AsyncClient(
            timeout=timeout,
            follow_redirects=False,
            transport=transport,
            verify=True,
            trust_env=False,
        ) as client:
            pinned_ip = await self.validate_target(target)
            if backend is not None:
                backend.pin(target.host, target.port, pinned_ip)
            async with client.stream(
                method,
                target.normalized,
                headers=merged_headers,
                content=content,
            ) as response:
                if response.status_code in REDIRECT_STATUSES:
                    raise ConnectorFetchError(
                        "redirect_blocked",
                        "目标返回重定向，拒绝跟随",
                        status_code=response.status_code,
                    )

                content_type_header = response.headers.get("content-type")
                media_type = (content_type_header or "").split(";")[0].strip().lower()
                if allowed_content_types is not None and media_type not in allowed_content_types:
                    raise ConnectorFetchError(
                        "content_type",
                        "响应 Content-Type 不在白名单",
                        status_code=response.status_code,
                    )

                body = bytearray()
                async for chunk in response.aiter_bytes():
                    body.extend(chunk)
                    if len(body) > max_bytes:
                        raise ConnectorFetchError(
                            "too_large",
                            f"响应超过大小上限 {max_bytes} 字节",
                            status_code=response.status_code,
                        )

                return GuardedHttpResult(
                    final_url=target.normalized,
                    status_code=response.status_code,
                    content_type=content_type_header,
                    body=bytes(body),
                )

    async def _fetch_page_impl(
        self,
        raw_url: str,
        *,
        etag: str | None = None,
        last_modified: str | None = None,
    ) -> FetchResult:
        result = await self._request_bytes_impl(
            raw_url,
            etag=etag,
            last_modified=last_modified,
            accept=PAGE_ACCEPT,
            allowed_content_types=ALLOWED_CONTENT_TYPES,
            max_bytes=self._max_bytes,
            content_type_error=(
                "Content-Type 不在白名单（text/html、text/plain、application/xhtml+xml）"
            ),
        )
        if result.not_modified:
            return FetchResult(
                final_url=result.final_url,
                status_code=304,
                etag=result.etag,
                last_modified=result.last_modified,
                content_type=result.content_type,
                text=None,
                title=None,
                sha256=None,
                not_modified=True,
            )

        text, title = await asyncio.to_thread(
            extract_text, result.body, content_type=result.content_type or ""
        )
        if not text.strip():
            raise ConnectorFetchError("empty_content", "未抽取到有效正文")
        digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
        return FetchResult(
            final_url=result.final_url,
            status_code=200,
            etag=result.etag,
            last_modified=result.last_modified,
            content_type=result.content_type,
            text=text,
            title=title,
            sha256=digest,
            not_modified=False,
        )

    async def _request_bytes_impl(
        self,
        raw_url: str,
        *,
        etag: str | None,
        last_modified: str | None,
        accept: str,
        allowed_content_types: frozenset[str],
        max_bytes: int,
        content_type_error: str,
    ) -> RawFetchResult:
        """唯一的请求循环：所有 SSRF/重定向/超时/大小上限逻辑都在这里。"""
        target = self.parse(raw_url)
        headers = {
            "User-Agent": self._user_agent,
            "Accept": accept,
        }
        if etag:
            headers["If-None-Match"] = etag
        if last_modified:
            headers["If-Modified-Since"] = last_modified

        timeout = httpx.Timeout(self._timeout)
        backend: _PinnedNetworkBackend | None = None
        if self._transport is None:
            backend = _PinnedNetworkBackend()
            transport: httpx.AsyncBaseTransport = _PinnedAsyncHTTPTransport(backend)
        else:
            transport = self._transport
        async with httpx.AsyncClient(
            timeout=timeout,
            follow_redirects=False,
            transport=transport,
            verify=True,
            trust_env=False,
        ) as client:
            for _hop in range(self._max_redirects + 1):
                pinned_ip = await self.validate_target(target)
                if backend is not None:
                    backend.pin(target.host, target.port, pinned_ip)
                async with client.stream("GET", target.normalized, headers=headers) as response:
                    if response.status_code in REDIRECT_STATUSES:
                        location = response.headers.get("location", "")
                        if not location:
                            raise ConnectorFetchError(
                                "redirect_blocked",
                                "重定向缺少 Location",
                                status_code=response.status_code,
                            )
                        target = self.parse(urljoin(str(response.url), location))
                        continue

                    if response.status_code == 304:
                        return RawFetchResult(
                            final_url=target.normalized,
                            status_code=304,
                            etag=response.headers.get("etag") or etag,
                            last_modified=response.headers.get("last-modified") or last_modified,
                            content_type=response.headers.get("content-type"),
                            body=b"",
                            not_modified=True,
                        )

                    if response.status_code == 404:
                        raise ConnectorFetchError(
                            "http_404",
                            "目标返回 404",
                            status_code=404,
                            not_found=True,
                        )
                    if response.status_code != 200:
                        raise ConnectorFetchError(
                            "http_error",
                            f"目标返回 HTTP {response.status_code}",
                            status_code=response.status_code,
                        )

                    content_type_header = response.headers.get("content-type")
                    media_type = (content_type_header or "").split(";")[0].strip().lower()
                    if media_type not in allowed_content_types:
                        raise ConnectorFetchError(
                            "content_type",
                            content_type_error,
                            status_code=200,
                        )

                    body = bytearray()
                    async for chunk in response.aiter_bytes():
                        body.extend(chunk)
                        if len(body) > max_bytes:
                            raise ConnectorFetchError(
                                "too_large",
                                f"响应超过大小上限 {max_bytes} 字节",
                                status_code=200,
                            )

                return RawFetchResult(
                    final_url=target.normalized,
                    status_code=200,
                    etag=response.headers.get("etag"),
                    last_modified=response.headers.get("last-modified"),
                    content_type=content_type_header,
                    body=bytes(body),
                )

        raise ConnectorFetchError(
            "redirect_blocked",
            f"重定向超过 {self._max_redirects} 跳",
            status_code=302,
        )


def build_default_fetcher(*, max_bytes: int | None = None) -> ConnectorFetcher:
    """按当前配置构造生产抓取器（调用时读取配置，便于测试 monkeypatch）。"""
    from app.core.config import settings

    per_op = float(settings.CONNECTOR_TIMEOUT_SECONDS)
    return ConnectorFetcher(
        timeout_seconds=per_op,
        # 总时长必须不小于单操作超时，否则配置会把每次请求都过早掐断。
        total_timeout_seconds=max(per_op, float(settings.CONNECTOR_TOTAL_TIMEOUT_SECONDS)),
        max_bytes=int(settings.CONNECTOR_MAX_BYTES) if max_bytes is None else int(max_bytes),
        allow_localhost=bool(settings.CONNECTOR_ALLOW_LOCALHOST),
        max_redirects=int(settings.CONNECTOR_MAX_REDIRECTS),
    )


def build_default_sitemap_fetcher() -> ConnectorFetcher:
    """sitemap 专用抓取器：SSRF/超时/重定向实现与 ``fetch`` 完全相同。

    差异：响应体 wire 上限使用 ``CONNECTOR_SITEMAP_MAX_BYTES``（默认 10MB），
    避免大型 sitemap 被页面级 2MB 上限误拒；gzip 解压后的字节上限在
    ``fetch_raw`` 调用时读取 ``CONNECTOR_SITEMAP_MAX_DECOMPRESSED_BYTES``。
    """
    from app.core.config import settings

    return build_default_fetcher(max_bytes=int(settings.CONNECTOR_SITEMAP_MAX_BYTES))


__all__ = [
    "ALLOWED_CONTENT_TYPES",
    "ConnectorFetcher",
    "ConnectorFetchError",
    "FetchResult",
    "GZIP_MAGIC",
    "GuardedHttpResult",
    "ParsedConnectorUrl",
    "RawFetchResult",
    "RawFetcher",
    "SITEMAP_CONTENT_TYPES",
    "SITEMAP_GZIP_CONTENT_TYPES",
    "SITEMAP_RAW_CONTENT_TYPES",
    "build_default_fetcher",
    "build_default_sitemap_fetcher",
    "decompress_gzip_bounded",
    "extract_text",
    "parse_connector_url",
]

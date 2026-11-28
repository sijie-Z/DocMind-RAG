"""出站 URL 安全解析（SSO/OIDC 共用）。

只做**纯函数级**校验（scheme/主机字面量/私网字面量），不做 DNS 解析——
DNS 解析是异步且可被 mock 的，放在服务层（``sso_service._resolve_host_ips``）
以便测试注入；配置层只需要在启动时拦住明显非法的 URL。

安全口径：

- issuer / discovery 端点必须 HTTPS（仅 ``localhost``/``127.0.0.1`` 开发例外）；
- 禁止 URL userinfo（``https://user:pass@host``）；
- 禁止查询串与 fragment（issuer 与 OIDC 元数据端点都不应携带）；
- 字面量 IP 一律拒绝私网/环回/链路本地/保留/组播/未指定地址；
- 已知云元数据主机名一律拒绝（169.254.169.254 已被 IP 规则覆盖）。
"""

from __future__ import annotations

import ipaddress
from dataclasses import dataclass
from urllib.parse import SplitResult, urlsplit

DEV_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})

# 云厂商元数据/实例身份服务的常见主机名（字面量 IP 由 ipaddress 规则覆盖）。
_METADATA_HOSTS = frozenset(
    {
        "metadata",
        "metadata.google.internal",
        "metadata.goog",
        "instance-data",
        "instance-data.ec2.internal",
        "metadata.azure.internal",
    }
)

_FORBIDDEN_HOST_SUFFIXES = (".localhost",)

# NAT64 前缀：即使内嵌 IPv4 是公网地址也一律拒绝（避免绕过私网/元数据判定）。
_NAT64_NETWORKS = (
    ipaddress.ip_network("64:ff9b::/96"),
    ipaddress.ip_network("64:ff9b:1::/48"),
)
# IPv4-compatible / IPv4-translated IPv6（::7f00:1、::ffff:0:7f00:1 等）：
# ipaddress 不把它们识别为 ipv4_mapped，但部分栈会等价成对应 IPv4 地址。
_IPV4_COMPATIBLE_NETWORK = ipaddress.ip_network("::/96")
_IPV4_TRANSLATED_NETWORK = ipaddress.ip_network("::ffff:0:0/96")


class OutboundUrlError(ValueError):
    """URL 不满足出站安全约束（调用方映射为校验失败，绝不继续外呼）。"""


@dataclass(frozen=True)
class ParsedOutboundUrl:
    scheme: str
    host: str
    port: int
    path: str

    @property
    def origin(self) -> str:
        default_port = 443 if self.scheme == "https" else 80
        host = f"[{self.host}]" if ":" in self.host else self.host
        return f"{self.scheme}://{host}" + ("" if self.port == default_port else f":{self.port}")

    def normalized(self, *, keep_path: bool) -> str:
        """规范化字符串：host 小写、去默认端口、去尾斜杠。"""
        base = self.origin
        if keep_path and self.path and self.path != "/":
            base += self.path.rstrip("/")
        return base


def _host_is_literal_ip(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        return False


def is_disallowed_ip(address: str) -> bool:
    """字面量/解析结果 IP 是否落在禁止出站范围。"""
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return True
    if ip.version == 6:
        mapped = ip.ipv4_mapped
        if mapped is not None and is_disallowed_ip(str(mapped)):
            return True
        if any(ip in network for network in _NAT64_NETWORKS):
            return True
        if ip in _IPV4_COMPATIBLE_NETWORK or ip in _IPV4_TRANSLATED_NETWORK:
            return True
    return (
        not ip.is_global
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or getattr(ip, "is_site_local", False)
        or ip.is_unspecified
    )


def is_disallowed_hostname(host: str) -> bool:
    """主机名黑名单（localhost / 云元数据）。"""
    lowered = host.strip().lower().rstrip(".")
    if not lowered:
        return True
    if lowered in DEV_HOSTS or lowered in _METADATA_HOSTS:
        return True
    return any(lowered.endswith(suffix) for suffix in _FORBIDDEN_HOST_SUFFIXES)


def parse_outbound_url(
    raw: str,
    *,
    allow_localhost_http: bool = False,
    require_no_query: bool = True,
    require_no_fragment: bool = True,
) -> ParsedOutboundUrl:
    """解析并校验绝对 URL；非法输入抛 :class:`OutboundUrlError`。

    **默认严格**：必须 HTTPS，且拒绝 localhost/私网/元数据。只有显式传
    ``allow_localhost_http=True``（本地开发/测试开关）才允许 http://localhost。
    IdP issuer 与外呼端点任何情况下都不得使用该例外。
    """
    value = (raw or "").strip()
    if not value:
        raise OutboundUrlError("URL 不能为空")
    try:
        parts: SplitResult = urlsplit(value)
    except ValueError as exc:
        raise OutboundUrlError(f"URL 无法解析: {exc}") from exc

    scheme = (parts.scheme or "").lower()
    if scheme not in {"https", "http"}:
        raise OutboundUrlError("URL 必须使用 https")
    if parts.username or parts.password:
        raise OutboundUrlError("URL 不得包含 userinfo")
    if require_no_query and parts.query:
        raise OutboundUrlError("URL 不得包含查询串")
    if require_no_fragment and parts.fragment:
        raise OutboundUrlError("URL 不得包含 fragment")

    host = (parts.hostname or "").strip().lower().rstrip(".")
    if not host:
        raise OutboundUrlError("URL 缺少主机名")
    is_dev_host = host in DEV_HOSTS
    if is_dev_host and not allow_localhost_http:
        raise OutboundUrlError("URL 指向本机地址，默认拒绝")
    if not is_dev_host and is_disallowed_hostname(host):
        raise OutboundUrlError("URL 指向本机/元数据地址，拒绝出站")
    if _host_is_literal_ip(host) and is_disallowed_ip(host):
        if not (allow_localhost_http and is_dev_host):
            raise OutboundUrlError("URL 指向私网/保留地址，拒绝出站")
    if scheme == "http" and not (allow_localhost_http and is_dev_host):
        raise OutboundUrlError("URL 必须使用 https")

    try:
        port = parts.port or (443 if scheme == "https" else 80)
    except ValueError as exc:
        raise OutboundUrlError(f"URL 端口非法: {exc}") from exc

    path = parts.path or ""
    return ParsedOutboundUrl(scheme=scheme, host=host, port=port, path=path)


def normalize_issuer(raw: str, *, allow_localhost_http: bool = False) -> str:
    """规范化 issuer：保留路径、去尾斜杠。用于配置存储与 iss 比对。"""
    parsed = parse_outbound_url(raw, allow_localhost_http=allow_localhost_http)
    return parsed.normalized(keep_path=True)

"""出站 MCP 安全边界（批次五十五）——SSRF / TLS / stdio / 密钥脱敏。

设计口径（对应任务书 P0）：

1. **仅 http/https**；https 默认，http 需要 ``MCP_ALLOW_HTTP`` 开发开关。
2. **SSRF 默认拒绝** localhost / 回环 / 私网 / 链路本地 / 保留 / 组播 /
   云元数据（含 NAT64、IPv4-compatible/translated IPv6）；平台管理员可对
   **单个全局 server** 显式 ``allow_private_network=True``（默认否，组织不可
   设）。DNS 全解析后逐地址校验，并把连接**固定到已校验 IP**（httpcore 的
   pinned backend；HTTPS 的 SNI/证书校验仍用原 hostname），杜绝校验后二次
   解析的 DNS rebinding 窗口。重定向不跟随（httpx client follow_redirects
   False；SDK 只允许同 origin 的受限跳转）。
3. **TLS 默认 verify**；``verify_tls=False`` 仅当 ``MCP_ALLOW_INSECURE_TLS``
   开启且平台管理员操作时允许；不支持自定义 CA（API 显式拒绝该字段）。
4. **stdio 仅平台管理员 + 命令 allowlist**（默认空 = 全拒）；命令/参数不经过
   shell（SDK stdio_client 使用 exec 数组），并拒绝控制字符/超长参数。
5. **密钥**：headers/env 用既有 ``encrypt_secret``（Fernet）加密；API 只返回
   字段名 + 固定掩码；错误/日志经 ``sanitize_text`` 去掉 URL、Bearer、
   token/key/password 值与 Fernet 密文。``${VAR}`` 只解析 allowlist 内的
   非敏感部署变量，敏感变量名一律拒绝。
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
import re
import socket
from dataclasses import dataclass
from typing import Any, Awaitable, Callable
from urllib.parse import urlsplit

from app.core.config import settings

logger = logging.getLogger(__name__)

MAX_URL_LENGTH = 2048
MAX_NAME_LENGTH = 100
MAX_ARGS = 64
MAX_ARG_LENGTH = 2000
MAX_COMMAND_LENGTH = 255
MAX_MAPPING_ENTRIES = 32
MAX_MAPPING_VALUE_LENGTH = 4096
MAX_TOOL_DESCRIPTION_LENGTH = 500
MAX_TOOL_SCHEMA_BYTES = 16_384
MAX_ERROR_LENGTH = 500
MAX_SERVER_TOOLS = 500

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

NAT64_NETWORKS = (
    ipaddress.ip_network("64:ff9b::/96"),
    ipaddress.ip_network("64:ff9b:1::/48"),
)
IPV4_COMPATIBLE_NETWORK = ipaddress.ip_network("::/96")
IPV4_TRANSLATED_NETWORK = ipaddress.ip_network("::ffff:0:0/96")

Resolver = Callable[[str, int], Awaitable[list[str]]]

_SECRET_NAME_RE = re.compile(r"(TOKEN|SECRET|KEY|PASSWORD|PASSWD|CREDENTIAL|AUTH)", re.I)
_ENV_VAR_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")
_SHELL_META_RE = re.compile(r"[;&|`$<>\n\r\x00]")
_URL_RE = re.compile(r"\b(?:https?|ftp)://[^\s\"'<>]+", re.I)
_AUTH_SCHEME_RE = re.compile(r"\b(Bearer|Basic|Token)\s+[A-Za-z0-9._~+/=-]+", re.I)
_KV_SECRET_RE = re.compile(
    r"(?i)\b(token|secret|api[_-]?key|password|authorization)\b(\s*[=:]\s*)[^\s,;\"']+"
)
_FERNET_RE = re.compile(r"\bgAAAAA[A-Za-z0-9_-]{8,}")
_SAFE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,99}$")


class MCPSecurityError(Exception):
    """安全校验失败（``code`` 稳定、可安全外显；message 不含敏感值）。"""

    def __init__(self, code: str, message: str = "") -> None:
        self.code = code
        super().__init__(message or code)


class MCPValidationError(MCPSecurityError):
    """配置字段非法（API 映射 422）。"""


class MCPBlockedTargetError(MCPSecurityError):
    """SSRF/传输层目标被拒绝（API 映射 422，绝不发起连接）。"""


class MCPSecretError(MCPSecurityError):
    """密钥加解密失败（API 映射 503，不泄露细节）。"""


@dataclass(frozen=True)
class ParsedMCPServerUrl:
    scheme: str
    host: str
    port: int
    normalized: str


# ── IP / 主机名 ───────────────────────────────────────────────────────


def is_forbidden_ip(address: str, *, allow_private: bool = False) -> bool:
    """地址是否禁止出站；解析失败按禁止处理（fail closed）。

    ``allow_private=True``（平台管理员显式豁免）仍拒绝组播/保留/未指定/
    **链路本地**——后者覆盖 ``169.254.169.254`` 云元数据地址，豁免不得打开
    元数据面。回环/私网/site-local 在豁免下允许（本地开发 fake server）。
    """
    try:
        ip = ipaddress.ip_address(str(address).strip())
    except ValueError:
        return True
    if ip.version == 6:
        mapped = ip.ipv4_mapped
        if mapped is not None:
            return is_forbidden_ip(str(mapped), allow_private=allow_private)
        if any(ip in network for network in NAT64_NETWORKS):
            return True
        if ip in IPV4_COMPATIBLE_NETWORK or ip in IPV4_TRANSLATED_NETWORK:
            return True
    if (
        ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
        or ip.is_link_local
        or getattr(ip, "is_site_local", False)
    ):
        return True
    if allow_private:
        return False
    return not ip.is_global or ip.is_loopback


def _host_forbidden(host: str, *, allow_private: bool) -> bool:
    lowered = host.strip().lower().rstrip(".")
    if not lowered:
        return True
    if lowered in METADATA_HOSTS:
        return True
    if any(lowered.endswith(suffix) for suffix in FORBIDDEN_HOST_SUFFIXES):
        return not allow_private
    if lowered in DEV_HOSTS:
        return not allow_private
    return False


def parse_server_url(
    raw: str,
    *,
    allow_private: bool = False,
    allow_http: bool | None = None,
) -> ParsedMCPServerUrl:
    """解析并做纯语法/字面量校验（DNS 校验见 ``resolve_connect_target``）。"""
    value = (raw or "").strip()
    if not value:
        raise MCPValidationError("invalid_url", "URL 不能为空")
    if len(value) > MAX_URL_LENGTH:
        raise MCPValidationError("url_too_long", "URL 长度超过上限")
    if _CONTROL_RE.search(value) or "\\" in value:
        raise MCPValidationError("invalid_url", "URL 含非法控制字符或反斜杠")
    try:
        parts = urlsplit(value)
    except ValueError as exc:
        raise MCPValidationError("invalid_url", "URL 无法解析") from exc

    scheme = (parts.scheme or "").lower()
    if scheme not in {"http", "https"}:
        raise MCPValidationError("invalid_scheme", "仅支持 http/https")
    if parts.username or parts.password:
        raise MCPValidationError("invalid_url", "URL 不得包含 userinfo")

    http_allowed = (
        bool(getattr(settings, "MCP_ALLOW_HTTP", False)) if allow_http is None else allow_http
    )
    if scheme == "http" and not http_allowed:
        raise MCPValidationError(
            "insecure_scheme", "http 端点被拒绝（仅开发开关 MCP_ALLOW_HTTP=true 时允许）"
        )

    host = (parts.hostname or "").strip().lower().rstrip(".")
    if not host:
        raise MCPValidationError("invalid_url", "URL 缺少主机名")
    if _host_forbidden(host, allow_private=allow_private):
        raise MCPBlockedTargetError("blocked_url", "目标主机为本机/元数据地址，拒绝出站")

    try:
        explicit_port = parts.port
    except ValueError as exc:
        raise MCPValidationError("invalid_port", "URL 端口非法") from exc
    port = explicit_port or (443 if scheme == "https" else 80)
    if port <= 0 or port > 65535:
        raise MCPValidationError("invalid_port", "URL 端口非法")

    try:
        literal = ipaddress.ip_address(host)
    except ValueError:
        literal = None
    if literal is not None and is_forbidden_ip(str(literal), allow_private=allow_private):
        raise MCPBlockedTargetError("blocked_url", "目标地址为私网/保留地址，拒绝出站")

    path = parts.path or "/"
    display_host = f"[{host}]" if ":" in host else host
    normalized = f"{scheme}://{display_host}"
    if port != (443 if scheme == "https" else 80):
        normalized += f":{port}"
    normalized += path
    if parts.query:
        normalized += f"?{parts.query}"
    return ParsedMCPServerUrl(scheme=scheme, host=host, port=port, normalized=normalized)


async def _default_resolver(host: str, port: int) -> list[str]:
    try:
        infos = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except (socket.gaierror, OSError) as exc:
        raise MCPBlockedTargetError("dns_failed", "主机名解析失败") from exc
    addresses: list[str] = []
    for _family, _type, _proto, _canon, sockaddr in infos:
        address = str(sockaddr[0])
        if address not in addresses:
            addresses.append(address)
    return addresses


def _preferred_address(addresses: list[str]) -> str:
    for address in addresses:
        if ":" not in address:
            return address
    return addresses[0]


async def resolve_connect_target(
    raw_url: str,
    *,
    allow_private: bool = False,
    resolver: Resolver | None = None,
    allow_http: bool | None = None,
) -> tuple[ParsedMCPServerUrl, str]:
    """解析 URL → DNS 全解析 → 逐地址校验，返回 (target, 固定 IP)。

    校验通过后调用方必须把连接固定到返回的 IP（见 ``build_pinned_client``），
    不得再次解析主机名。任一解析地址被禁 → 整体拒绝（不连接）。
    """
    target = parse_server_url(raw_url, allow_private=allow_private, allow_http=allow_http)
    try:
        literal = ipaddress.ip_address(target.host)
    except ValueError:
        literal = None
    if literal is not None:
        if is_forbidden_ip(str(literal), allow_private=allow_private):
            raise MCPBlockedTargetError("blocked_url", "目标地址不在允许范围")
        return target, str(literal)

    addresses = await (resolver or _default_resolver)(target.host, target.port)
    if not addresses:
        raise MCPBlockedTargetError("dns_failed", "主机名解析结果为空")
    for address in addresses:
        if is_forbidden_ip(str(address), allow_private=allow_private):
            raise MCPBlockedTargetError("blocked_url", "目标域名解析到私网/保留地址，拒绝出站")
    return target, _preferred_address([str(address) for address in addresses])


# ── pinned HTTP client（httpx2：MCP SDK 2.x；httpx：1.x 兼容）──────────


def _build_httpx2_pinned_client(
    target: ParsedMCPServerUrl,
    pinned_ip: str,
    *,
    headers: dict[str, str] | None,
    timeout: float,
    verify_tls: bool,
) -> Any:
    import httpcore2
    import httpx2

    class _Backend(httpcore2.AnyIOBackend):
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
        ) -> httpcore2.AsyncNetworkStream:
            key = (str(host).lower().rstrip("."), int(port))
            pinned = self._pins.get(key)
            if pinned is None:  # fail closed：未校验 host 一律不连
                raise httpcore2.ConnectError("no pinned address for host")
            return await super().connect_tcp(
                pinned,
                port,
                timeout=timeout,
                local_address=local_address,
                socket_options=socket_options,
            )

    class _PinnedTransport(httpx2.AsyncHTTPTransport):
        def __init__(self, backend: _Backend) -> None:
            super().__init__(verify=verify_tls, trust_env=False)
            old_pool = self._pool
            self._pool = httpcore2.AsyncConnectionPool(
                ssl_context=old_pool._ssl_context,
                max_connections=old_pool._max_connections,
                max_keepalive_connections=old_pool._max_keepalive_connections,
                keepalive_expiry=old_pool._keepalive_expiry,
                http1=True,
                http2=False,
                network_backend=backend,
            )

    backend = _Backend()
    backend.pin(target.host, target.port, pinned_ip)
    return httpx2.AsyncClient(
        transport=_PinnedTransport(backend),
        headers=headers or None,
        timeout=httpx2.Timeout(timeout, connect=min(timeout, 10.0)),
        follow_redirects=False,
        trust_env=False,
    )


def _build_httpx_pinned_client(
    target: ParsedMCPServerUrl,
    pinned_ip: str,
    *,
    headers: dict[str, str] | None,
    timeout: float,
    verify_tls: bool,
) -> Any:
    import httpx

    from app.services.connector_fetch import (
        _PinnedAsyncHTTPTransport,
        _PinnedNetworkBackend,
    )

    backend = _PinnedNetworkBackend()
    backend.pin(target.host, target.port, pinned_ip)
    transport = _PinnedAsyncHTTPTransport(backend, verify=verify_tls)
    return httpx.AsyncClient(
        transport=transport,
        headers=headers or None,
        timeout=httpx.Timeout(timeout, connect=min(timeout, 10.0)),
        follow_redirects=False,
        trust_env=False,
    )


def sdk_httpx_available() -> bool:
    try:
        import httpcore2  # noqa: F401
        import httpx2  # noqa: F401
    except ImportError:
        return False
    return True


def build_pinned_client(
    target: ParsedMCPServerUrl,
    pinned_ip: str,
    *,
    headers: dict[str, str] | None = None,
    timeout: float = 30.0,
    verify_tls: bool = True,
) -> Any:
    """构造固定到已校验 IP 的 SDK 兼容 AsyncClient（httpx2 优先）。"""
    if sdk_httpx_available():
        return _build_httpx2_pinned_client(
            target,
            pinned_ip,
            headers=headers,
            timeout=timeout,
            verify_tls=verify_tls,
        )
    return _build_httpx_pinned_client(
        target,
        pinned_ip,
        headers=headers,
        timeout=timeout,
        verify_tls=verify_tls,
    )


# ── stdio / 环境变量 ─────────────────────────────────────────────────


def validate_stdio_config(
    *,
    command: str,
    args: list[str] | None,
    env: dict[str, str] | None,
    cwd: str | None,
    platform_admin: bool,
) -> None:
    """stdio 安全校验：平台管理员专属、命令 allowlist、无 shell 展开。"""
    if not platform_admin:
        raise MCPValidationError("stdio_forbidden", "stdio MCP server 仅平台管理员可配置")
    cmd = (command or "").strip()
    if not cmd:
        raise MCPValidationError("invalid_command", "stdio server 缺少 command")
    if len(cmd) > MAX_COMMAND_LENGTH:
        raise MCPValidationError("invalid_command", "command 长度超过上限")
    if _CONTROL_RE.search(cmd) or _SHELL_META_RE.search(cmd):
        raise MCPValidationError("invalid_command", "command 含非法字符（不支持 shell 展开）")

    allowlist = [
        str(item).strip().lower()
        for item in (getattr(settings, "MCP_STDIO_COMMAND_ALLOWLIST", None) or [])
        if str(item).strip()
    ]
    if not allowlist:
        raise MCPValidationError(
            "stdio_not_allowed", "stdio transport 未启用（MCP_STDIO_COMMAND_ALLOWLIST 为空）"
        )
    basename = cmd.replace("\\", "/").rsplit("/", 1)[-1].lower()
    if basename not in allowlist and cmd.lower() not in allowlist:
        raise MCPValidationError("command_not_allowed", "command 不在 stdio allowlist 内")

    arg_list = list(args or [])
    if len(arg_list) > MAX_ARGS:
        raise MCPValidationError("invalid_args", f"参数数量超过上限 {MAX_ARGS}")
    for arg in arg_list:
        text = str(arg)
        if len(text) > MAX_ARG_LENGTH:
            raise MCPValidationError("invalid_args", "单个参数长度超过上限")
        if "\x00" in text or "\n" in text or "\r" in text:
            raise MCPValidationError("invalid_args", "参数含非法控制字符")
        # 防御纵深：虽然 SDK 用 exec 数组、永不经过 shell，仍拒绝 shell 元字符，
        # 避免任何未来接线（或被误当成 shell 的调用方）引入命令拼接面。
        if _SHELL_META_RE.search(text):
            raise MCPValidationError("invalid_args", "参数含 shell 元字符（不支持 shell 展开）")

    for key in list((env or {}).keys()):
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", str(key)):
            raise MCPValidationError("invalid_env", "env 变量名非法")
        _validate_mapping_value(str(key), (env or {})[key], where="env")

    if cwd:
        if len(cwd) > 1024 or "\x00" in cwd:
            raise MCPValidationError("invalid_cwd", "cwd 非法")


def expand_deployment_vars(value: str, *, where: str = "value") -> str:
    """只解析 allowlist 内的非敏感部署变量；其它 ``${VAR}`` 一律拒绝。

    DB 配置中的敏感值必须走加密 headers/env 字段，绝不能借环境变量插入。
    """
    if not isinstance(value, str) or "${" not in value:
        return value
    allowed = {
        str(item).strip()
        for item in (getattr(settings, "MCP_ENV_EXPANSION_ALLOWLIST", None) or [])
        if str(item).strip()
    }

    def _sub(match: re.Match[str]) -> str:
        var = match.group(1)
        if _SECRET_NAME_RE.search(var) or var not in allowed:
            raise MCPValidationError(
                "env_expansion_forbidden", f"{where} 引用了未授权的环境变量 {var}"
            )
        return str(getattr(settings, var, "") or "")

    return _ENV_VAR_RE.sub(_sub, value)


def _validate_mapping_value(key: str, value: Any, *, where: str) -> None:
    if not isinstance(value, str):
        raise MCPValidationError("invalid_mapping", f"{where}.{key} 必须是字符串")
    if len(value) > MAX_MAPPING_VALUE_LENGTH:
        raise MCPValidationError("invalid_mapping", f"{where}.{key} 长度超过上限")
    if "\x00" in value:
        raise MCPValidationError("invalid_mapping", f"{where}.{key} 含非法控制字符")


def validate_headers(headers: dict[str, str] | None) -> dict[str, str]:
    data = dict(headers or {})
    if len(data) > MAX_MAPPING_ENTRIES:
        raise MCPValidationError("invalid_headers", "headers 条目数超过上限")
    for key, value in data.items():
        if not isinstance(key, str) or not re.fullmatch(r"[A-Za-z0-9-]{1,128}", key):
            raise MCPValidationError("invalid_headers", "header 名称非法")
        _validate_mapping_value(key, value, where="headers")
        if key.lower() == "host":
            raise MCPValidationError("invalid_headers", "不允许自定义 Host header")
    return {str(k): str(v) for k, v in data.items()}


def validate_env(env: dict[str, str] | None) -> dict[str, str]:
    data = dict(env or {})
    if len(data) > MAX_MAPPING_ENTRIES:
        raise MCPValidationError("invalid_env", "env 条目数超过上限")
    for key, value in data.items():
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", str(key)):
            raise MCPValidationError("invalid_env", "env 变量名非法")
        _validate_mapping_value(str(key), value, where="env")
    return {str(k): str(v) for k, v in data.items()}


def validate_server_name(name: str) -> str:
    value = (name or "").strip()
    if not value or len(value) > MAX_NAME_LENGTH or not _SAFE_NAME_RE.fullmatch(value):
        raise MCPValidationError(
            "invalid_name", "server 名必须为 1-100 位字母/数字/下划线/点/连字符，且以字母数字开头"
        )
    return value


# ── 密钥：加密 / 掩码 / 脱敏 ─────────────────────────────────────────


def encrypt_mapping(mapping: dict[str, str] | None) -> str | None:
    """JSON → Fernet 密文；空映射返回 None（不落空密文）。"""
    data = dict(mapping or {})
    if not data:
        return None
    from app.services.webhook_service import WebhookEncryptionError, encrypt_secret

    try:
        payload = json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        return encrypt_secret(payload)
    except WebhookEncryptionError:
        raise MCPSecretError(
            "mcp_key_missing", "MCP 密钥加密失败（WEBHOOK_ENCRYPTION_KEY 未配置或非法）"
        ) from None
    except Exception:
        raise MCPSecretError("mcp_key_missing", "MCP 密钥加密失败") from None


def decrypt_mapping(ciphertext: str | None) -> dict[str, str]:
    """密文 → dict；空/损坏 → 明确错误（绝不返回半成品/明文猜测）。"""
    if not ciphertext:
        return {}
    from app.services.webhook_service import WebhookEncryptionError, decrypt_secret

    try:
        raw = decrypt_secret(ciphertext)
        data = json.loads(raw)
    except WebhookEncryptionError:
        raise MCPSecretError(
            "mcp_key_mismatch", "MCP 密钥解密失败（加密密钥与存量密文不匹配）"
        ) from None
    except (TypeError, ValueError):
        raise MCPSecretError("mcp_secret_corrupt", "MCP 密钥密文损坏") from None
    if not isinstance(data, dict):
        raise MCPSecretError("mcp_secret_corrupt", "MCP 密钥密文结构非法")
    return {str(k): str(v) for k, v in data.items()}


def mask_mapping(mapping: dict[str, str] | None) -> dict[str, str]:
    """字段名 → 固定掩码；长度/内容都不泄露。"""
    return {str(key): "••••" for key in (mapping or {})}


def sanitize_text(value: Any, *, limit: int = MAX_ERROR_LENGTH) -> str:
    """错误/状态文本脱敏：去 URL、Bearer、敏感键值、Fernet 密文、换行。"""
    text = str(value if value is not None else "")
    text = _CONTROL_RE.sub(" ", text)
    text = _URL_RE.sub("[url]", text)
    text = _AUTH_SCHEME_RE.sub(lambda m: f"{m.group(1)} [redacted]", text)
    text = _KV_SECRET_RE.sub(lambda m: f"{m.group(1)}{m.group(2)}[redacted]", text)
    text = _FERNET_RE.sub("[encrypted]", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text[:limit]


def sanitize_tool_name(name: Any) -> str:
    text = str(name or "").strip()
    return text[:200]


def bound_tool_schema(schema: Any) -> dict[str, Any]:
    """远端 inputSchema/outputSchema 有界化：超限返回空 schema + 截断标记。

    远端 server 是外部输入，不得把任意大的 schema 注入模型上下文/注册表。
    """
    if not isinstance(schema, dict):
        return {}
    try:
        size = len(json.dumps(schema, ensure_ascii=False, default=str).encode("utf-8"))
    except (TypeError, ValueError):
        return {}
    if size > MAX_TOOL_SCHEMA_BYTES:
        return {"type": "object", "properties": {}, "x-truncated": True}
    return schema


def sanitize_tool_descriptor(descriptor: Any) -> dict[str, Any]:
    """工具发现结果的脱敏有界视图（测试连接响应）。"""
    schema = bound_tool_schema(getattr(descriptor, "input_schema", None))
    return {
        "name": sanitize_tool_name(getattr(descriptor, "name", "")),
        "description": sanitize_text(
            getattr(descriptor, "description", ""), limit=MAX_TOOL_DESCRIPTION_LENGTH
        ),
        "input_schema": schema,
        "read_only": bool(getattr(descriptor, "read_only", False)),
    }

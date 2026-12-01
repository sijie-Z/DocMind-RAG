"""S3 / MinIO 对象存储连接器（批次三十）。

设计边界：

- **endpoint 由用户/管理员提供**（不同于 GitHub/Notion 的固定主机），因此必须做
  SSRF 校验：只允许 http/https；拒绝 userinfo/query/fragment/路径；环回、链路本地
  与云元数据地址（``169.254.169.254``、``fd00:ec2::254``、``fe80::/10``）**始终**
  拒绝；私网/ULA 地址仅当 ``CONNECTOR_S3_ALLOW_PRIVATE_ENDPOINTS=true`` 时允许
  （默认 false，MinIO 内网部署需显式开启）；
- **DNS 全解析逐地址校验**：主机名解析出的每一个地址都必须通过校验；字面量 IP 直接
  校验。校验通过后用**已校验的 host:port + secure 标志**构造 Minio 客户端（不接受
  原始 URL 字符串），HTTP 层禁用重定向跟随（``PoolManager.urlopen(redirect=False)``）；
  DNS 校验后 Minio 仍会自行解析一次主机名，存在理论上的 rebinding 窗口，已在 README
  记录为残余风险；
- **凭据保密**：access key/secret key 只作为 Minio 构造参数与请求签名使用；错误码、
  日志、异常消息永远不含凭据、响应体或对象内容；
- **上限即失败**：文本对象数超过 ``CONNECTOR_S3_MAX_FILES``（默认 500）、单对象字节
  超过 ``CONNECTOR_S3_MAX_FILE_BYTES``（默认 2 MB）、空结果都抛
  ``ConnectorFetchError``，由服务层决定「发现失败不插入/不裁剪」，绝不静默截断；
- **不重试风暴**：底层 urllib3 关闭自动重试；限流只返回稳定错误码
  ``s3_rate_limited``（Retry-After 仅用于有界服务端日志）。

本模块只做网络/校验/解码，不触碰数据库。测试通过注入 ``client_factory`` /
``resolver`` 完全离线运行。
"""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import os
import socket
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Awaitable, Callable, Protocol

import certifi
import urllib3
from minio import Minio
from minio.error import S3Error

from app.services.connector_fetch import ConnectorFetchError, extract_text

logger = logging.getLogger(__name__)

# 可导入的文本对象扩展名（大小写不敏感；目录占位键以 / 结尾，直接跳过）。
S3_DOC_EXTENSIONS = (".md", ".markdown", ".txt", ".html", ".htm", ".rst", ".csv", ".json")

S3_ENDPOINT_MAX_LENGTH = 500
S3_BUCKET_MIN_LENGTH = 3
S3_BUCKET_MAX_LENGTH = 63
S3_PREFIX_MAX_LENGTH = 500
S3_REGION_MAX_LENGTH = 64
S3_CREDENTIAL_MAX_LENGTH = 500
S3_OBJECT_KEY_MAX_LENGTH = 1024
# 单次读取对象正文的块大小（流式读取，超限立即中止）。
S3_READ_CHUNK_BYTES = 64 * 1024

# 元数据主机名（字面量地址见下方网络集合）。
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
DEV_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})
FORBIDDEN_HOST_SUFFIXES = (".localhost",)

# 云元数据地址：无论私网开关如何都拒绝。
METADATA_NETWORKS = (
    ipaddress.ip_network("169.254.169.254/32"),
    ipaddress.ip_network("fd00:ec2::254/128"),
)
# NAT64 / IPv4-compatible / IPv4-translated：内嵌私网地址时可能绕过判定，始终拒绝。
NAT64_NETWORKS = (
    ipaddress.ip_network("64:ff9b::/96"),
    ipaddress.ip_network("64:ff9b:1::/48"),
)
IPV4_COMPATIBLE_NETWORK = ipaddress.ip_network("::/96")
IPV4_TRANSLATED_NETWORK = ipaddress.ip_network("::ffff:0:0/96")

_BUCKET_CHARS = frozenset("abcdefghijklmnopqrstuvwxyz0123456789.-")

Resolver = Callable[[str, int], Awaitable[list[str]]]


class S3ValidationError(ValueError):
    """用户输入的 endpoint/bucket/prefix/region/凭据校验失败（消息不回显输入值）。"""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        self.message = message
        super().__init__(message)


@dataclass(frozen=True)
class S3Endpoint:
    """已通过语法与地址校验的 endpoint。"""

    scheme: str
    host: str
    port: int
    normalized: str
    addresses: tuple[str, ...] = ()

    @property
    def secure(self) -> bool:
        return self.scheme == "https"

    @property
    def host_port(self) -> str:
        host = f"[{self.host}]" if ":" in self.host else self.host
        return f"{host}:{self.port}"


@dataclass(frozen=True)
class S3Object:
    """发现阶段单个可导入对象。"""

    key: str
    size: int
    etag: str | None
    last_modified: str | None = None


@dataclass(frozen=True)
class S3ObjectContent:
    """单个对象的文本内容（html 已抽取，其它按 UTF-8 解码）。"""

    text: str
    title: str | None
    byte_length: int


class S3ClientProtocol(Protocol):
    """服务层依赖的最小客户端协议（测试可注入任意实现）。"""

    async def list_objects(
        self,
        endpoint: str,
        bucket: str,
        prefix: str | None = None,
        *,
        access_key: str,
        secret_key: str,
        region: str | None = None,
    ) -> list[S3Object]: ...

    async def get_object(
        self,
        endpoint: str,
        bucket: str,
        key: str,
        *,
        access_key: str,
        secret_key: str,
        region: str | None = None,
    ) -> S3ObjectContent: ...


def _host_display(host: str) -> str:
    return f"[{host}]" if ":" in host else host


def _default_port(scheme: str) -> int:
    return 443 if scheme == "https" else 80


def _contains_control(value: str) -> bool:
    return any(ord(char) < 0x20 or ord(char) == 0x7F for char in value)


def parse_s3_endpoint(raw: str) -> S3Endpoint:
    """endpoint 纯语法校验（不解析 DNS）；返回字面量 endpoint。

    规则：仅 http/https；拒绝 userinfo、query、fragment 与非根路径；端口可为任意
    1–65535（S3 兼容存储常用 9000/9001）；主机名不得为 localhost/元数据主机。
    """
    if not isinstance(raw, str):
        raise S3ValidationError("s3_endpoint_invalid", "S3 endpoint 必须是字符串")
    value = raw.strip()
    if not value:
        raise S3ValidationError("s3_endpoint_invalid", "S3 endpoint 不能为空")
    if len(value) > S3_ENDPOINT_MAX_LENGTH:
        raise S3ValidationError(
            "s3_endpoint_invalid", f"S3 endpoint 不能超过 {S3_ENDPOINT_MAX_LENGTH} 个字符"
        )
    if _contains_control(value) or " " in value or "\\" in value:
        raise S3ValidationError("s3_endpoint_invalid", "S3 endpoint 含非法空白/控制字符")
    from urllib.parse import urlsplit

    try:
        parts = urlsplit(value)
    except ValueError as exc:
        raise S3ValidationError("s3_endpoint_invalid", "S3 endpoint 无法解析") from exc

    scheme = (parts.scheme or "").lower()
    if scheme not in {"http", "https"}:
        raise S3ValidationError("s3_endpoint_invalid", "S3 endpoint 仅支持 http/https")
    if parts.username or parts.password:
        raise S3ValidationError("s3_endpoint_invalid", "S3 endpoint 不得包含 userinfo")
    if parts.query or parts.fragment:
        raise S3ValidationError("s3_endpoint_invalid", "S3 endpoint 不得包含 query/fragment")
    if parts.path not in ("", "/"):
        raise S3ValidationError("s3_endpoint_invalid", "S3 endpoint 不得包含路径")

    host = (parts.hostname or "").strip().lower().rstrip(".")
    if not host:
        raise S3ValidationError("s3_endpoint_invalid", "S3 endpoint 缺少主机名")
    if host in DEV_HOSTS:
        raise S3ValidationError("s3_endpoint_blocked", "S3 endpoint 不得为环回地址")
    if host in METADATA_HOSTS:
        raise S3ValidationError("s3_endpoint_blocked", "S3 endpoint 不得为元数据地址")
    if any(host.endswith(suffix) for suffix in FORBIDDEN_HOST_SUFFIXES):
        raise S3ValidationError("s3_endpoint_blocked", "S3 endpoint 主机被禁止")
    try:
        explicit_port = parts.port
    except ValueError as exc:
        raise S3ValidationError("s3_endpoint_invalid", "S3 endpoint 端口非法") from exc
    port = explicit_port if explicit_port is not None else _default_port(scheme)
    if port <= 0 or port > 65535:
        raise S3ValidationError("s3_endpoint_invalid", "S3 endpoint 端口非法")

    normalized = f"{scheme}://{_host_display(host)}"
    if port != _default_port(scheme):
        normalized += f":{port}"
    return S3Endpoint(scheme=scheme, host=host, port=port, normalized=normalized)


def _check_address(address: str, *, allow_private: bool) -> None:
    """单个地址校验；解析失败按禁止处理（fail closed）。"""
    try:
        ip = ipaddress.ip_address(address)
    except ValueError as exc:
        raise S3ValidationError("s3_endpoint_invalid", "S3 endpoint 地址不合法") from exc

    if ip.version == 6:
        mapped = ip.ipv4_mapped
        if mapped is not None:
            _check_address(str(mapped), allow_private=allow_private)
            return
        if any(ip in network for network in NAT64_NETWORKS):
            raise S3ValidationError("s3_endpoint_blocked", "S3 endpoint 地址被禁止（NAT64）")
        if ip in IPV4_COMPATIBLE_NETWORK or ip in IPV4_TRANSLATED_NETWORK:
            raise S3ValidationError("s3_endpoint_blocked", "S3 endpoint 地址被禁止（IPv4 兼容）")

    if any(ip in network for network in METADATA_NETWORKS):
        raise S3ValidationError("s3_endpoint_blocked", "S3 endpoint 不得为云元数据地址")
    if (
        ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_unspecified
        or ip.is_reserved
        or getattr(ip, "is_site_local", False)
    ):
        raise S3ValidationError("s3_endpoint_blocked", "S3 endpoint 不得为环回/链路本地/保留地址")
    if ip.is_private:
        if not allow_private:
            raise S3ValidationError(
                "s3_endpoint_blocked",
                "S3 endpoint 为私网/ULA 地址；需显式开启 CONNECTOR_S3_ALLOW_PRIVATE_ENDPOINTS",
            )
        return
    if not ip.is_global:
        raise S3ValidationError("s3_endpoint_blocked", "S3 endpoint 地址不在允许范围")


async def _default_resolver(host: str, port: int) -> list[str]:
    try:
        infos = await asyncio.to_thread(socket.getaddrinfo, host, port, type=socket.SOCK_STREAM)
    except (socket.gaierror, OSError) as exc:
        raise S3ValidationError("s3_endpoint_dns_failed", "S3 endpoint 主机名解析失败") from exc
    addresses: list[str] = []
    for _family, _type, _proto, _canon, sockaddr in infos:
        address = str(sockaddr[0])
        if address not in addresses:
            addresses.append(address)
    return addresses


async def validate_s3_endpoint(
    raw: str,
    *,
    allow_private_endpoints: bool | None = None,
    resolver: Resolver | None = None,
) -> S3Endpoint:
    """语法 + DNS 全解析逐地址校验；返回可用于构造客户端的 endpoint。

    ``allow_private_endpoints`` 为 None 时读取当前配置（便于测试 monkeypatch）。
    私网开关只影响 RFC1918/ULA 等私网地址；环回、链路本地、元数据、保留地址与
    NAT64/IPv4 兼容地址始终拒绝。
    """
    if allow_private_endpoints is None:
        from app.core.config import settings

        allow_private_endpoints = bool(settings.CONNECTOR_S3_ALLOW_PRIVATE_ENDPOINTS)

    endpoint = parse_s3_endpoint(raw)
    try:
        literal_ip = ipaddress.ip_address(endpoint.host)
    except ValueError:
        literal_ip = None
    if literal_ip is not None:
        _check_address(str(literal_ip), allow_private=bool(allow_private_endpoints))
        return replace(endpoint, addresses=(str(literal_ip),))

    resolve = resolver or _default_resolver
    try:
        addresses = await resolve(endpoint.host, endpoint.port)
    except S3ValidationError:
        raise
    except Exception as exc:  # 注入的 resolver 也可能抛 OSError 等
        raise S3ValidationError("s3_endpoint_dns_failed", "S3 endpoint 主机名解析失败") from exc
    checked: list[str] = []
    for address in addresses or []:
        text = str(address)
        _check_address(text, allow_private=bool(allow_private_endpoints))
        if text not in checked:
            checked.append(text)
    if not checked:
        raise S3ValidationError("s3_endpoint_dns_failed", "S3 endpoint 主机名解析结果为空")
    return replace(endpoint, addresses=tuple(checked))


def normalize_s3_bucket(raw: object) -> str:
    """bucket 名线性校验（3–63 位小写 DNS 风格；不做 IDNA/大小写归一化）。"""
    if not isinstance(raw, str):
        raise S3ValidationError("s3_bucket_invalid", "S3 bucket 必须是字符串")
    value = raw.strip()
    if not value:
        raise S3ValidationError("s3_bucket_invalid", "S3 bucket 不能为空")
    if not (S3_BUCKET_MIN_LENGTH <= len(value) <= S3_BUCKET_MAX_LENGTH):
        raise S3ValidationError(
            "s3_bucket_invalid",
            f"S3 bucket 长度必须为 {S3_BUCKET_MIN_LENGTH}–{S3_BUCKET_MAX_LENGTH} 个字符",
        )
    for char in value:
        if char not in _BUCKET_CHARS:
            raise S3ValidationError("s3_bucket_invalid", "S3 bucket 仅允许小写字母、数字、- 与 .")
    if not value[0].isalnum() or not value[-1].isalnum():
        raise S3ValidationError("s3_bucket_invalid", "S3 bucket 必须以字母或数字开头/结尾")
    if ".." in value:
        raise S3ValidationError("s3_bucket_invalid", "S3 bucket 不能包含连续的点")
    parts = value.split(".")
    if len(parts) == 4 and all(part.isdigit() and int(part) <= 255 for part in parts):
        raise S3ValidationError("s3_bucket_invalid", "S3 bucket 不能是 IPv4 地址形式")
    return value


def normalize_s3_prefix(raw: object) -> str | None:
    """对象键前缀校验：空 → None；≤500；不得以 ``/`` 开头（不做其它归一化）。"""
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise S3ValidationError("s3_prefix_invalid", "S3 前缀必须是字符串")
    value = raw.strip()
    if not value:
        return None
    if len(value) > S3_PREFIX_MAX_LENGTH:
        raise S3ValidationError(
            "s3_prefix_invalid", f"S3 前缀不能超过 {S3_PREFIX_MAX_LENGTH} 个字符"
        )
    if _contains_control(value):
        raise S3ValidationError("s3_prefix_invalid", "S3 前缀不能包含控制字符")
    if value.startswith("/"):
        raise S3ValidationError("s3_prefix_invalid", "S3 前缀不能以 / 开头")
    return value


def normalize_s3_region(raw: object) -> str | None:
    """区域校验：空 → None；≤64；拒绝空白/控制字符（兼容自定义 region 名）。"""
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise S3ValidationError("s3_region_invalid", "S3 区域必须是字符串")
    value = raw.strip()
    if not value:
        return None
    if len(value) > S3_REGION_MAX_LENGTH:
        raise S3ValidationError(
            "s3_region_invalid", f"S3 区域不能超过 {S3_REGION_MAX_LENGTH} 个字符"
        )
    if _contains_control(value) or any(char.isspace() for char in value):
        raise S3ValidationError("s3_region_invalid", "S3 区域不能包含空白或控制字符")
    return value


def _validate_credential(raw: object, label: str) -> str:
    if not isinstance(raw, str):
        raise S3ValidationError("s3_credentials_invalid", f"S3 {label} 必须是字符串")
    value = raw.strip()
    if not value:
        raise S3ValidationError("s3_credentials_invalid", f"S3 {label} 不能为空")
    if len(value) > S3_CREDENTIAL_MAX_LENGTH:
        raise S3ValidationError(
            "s3_credentials_invalid",
            f"S3 {label} 不能超过 {S3_CREDENTIAL_MAX_LENGTH} 个字符",
        )
    if _contains_control(value):
        raise S3ValidationError("s3_credentials_invalid", f"S3 {label} 不能包含控制字符")
    return value


def validate_s3_access_key(raw: object) -> str:
    return _validate_credential(raw, "access key")


def validate_s3_secret_key(raw: object) -> str:
    return _validate_credential(raw, "secret key")


def is_s3_doc_key(key: object) -> bool:
    """对象键是否可导入：非空、非目录占位、扩展名白名单、长度/控制字符安全。"""
    if not isinstance(key, str) or not key:
        return False
    if len(key) > S3_OBJECT_KEY_MAX_LENGTH:
        return False
    if key.endswith("/") or _contains_control(key):
        return False
    lowered = key.lower()
    return any(lowered.endswith(ext) and len(lowered) > len(ext) for ext in S3_DOC_EXTENSIONS)


def normalize_s3_etag(raw: object) -> str | None:
    """ETag 归一化：去空白与成对双引号；缺失/空 → None（增量判定按「有变化」处理）。"""
    if not isinstance(raw, str):
        return None
    value = raw.strip()
    if len(value) >= 2 and value[0] == '"' and value[-1] == '"':
        value = value[1:-1].strip()
    return value[:255] or None


def s3_item_url(bucket: str, key: str) -> str:
    """s3 源 item 的展示/唯一键 URL（仅展示；不发起请求）。"""
    return f"s3://{bucket}/{key}"


class _NoRedirectPoolManager(urllib3.PoolManager):
    """禁止 HTTP 层跟随重定向（防 302→内网/元数据；minio 的 region 重试仍可用）。"""

    def urlopen(self, method, url, redirect=False, **kw):  # type: ignore[override]
        return super().urlopen(method, url, redirect=False, **kw)


def _status_of(exc: S3Error) -> int | None:
    response = getattr(exc, "response", None)
    status = getattr(response, "status", None)
    return status if isinstance(status, int) else None


def _map_s3_error(exc: S3Error) -> ConnectorFetchError:
    """S3Error → 稳定错误码；绝不携带响应体/凭据/对象内容。"""
    status = _status_of(exc)
    code = (getattr(exc, "code", None) or "").strip()
    if status in (401, 403) or code in {
        "AccessDenied",
        "InvalidAccessKeyId",
        "SignatureDoesNotMatch",
        "AccountProblem",
        "InvalidToken",
        "ExpiredToken",
    }:
        return ConnectorFetchError("s3_auth", "S3 认证失败或权限不足")
    if status == 429 or code in {
        "SlowDown",
        "RequestLimitExceeded",
        "Throttling",
        "TooManyRequests",
        "RequestThrottled",
    }:
        retry_after = ""
        response = getattr(exc, "response", None)
        headers = getattr(response, "headers", None)
        if headers is not None:
            try:
                retry_after = str(headers.get("retry-after") or "").strip()
            except Exception:  # 头对象异常不影响错误映射
                retry_after = ""
        if retry_after:
            # 仅用于有界服务端日志（本轮不重试，避免限流风暴）。
            logger.warning("[CONNECTOR] S3 限流，Retry-After=%s 秒", retry_after[:20])
        return ConnectorFetchError("s3_rate_limited", "S3 触发限流")
    if status == 404 or code in {"NoSuchBucket", "NoSuchKey", "ResourceNotFound"}:
        return ConnectorFetchError("s3_not_found", "S3 bucket/对象不存在或无权访问", not_found=True)
    if status is not None:
        return ConnectorFetchError("s3_error", f"S3 返回 HTTP {status}")
    return ConnectorFetchError("s3_error", "S3 请求失败")


def _decode_s3_content(key: str, raw: bytes) -> S3ObjectContent:
    """html 走既有 extract_text；其它按 UTF-8 严格解码；空内容有界失败。"""
    lowered = key.lower()
    if lowered.endswith((".html", ".htm")):
        text, title = extract_text(raw, content_type="text/html")
        if not text.strip():
            raise ConnectorFetchError("s3_empty_content", "对象没有可导入的正文")
        return S3ObjectContent(text=text, title=title or None, byte_length=len(raw))
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ConnectorFetchError("s3_decode", "对象不是 UTF-8 文本") from exc
    text = text.replace("\r\n", "\n").replace("\r", "\n").strip()
    if not text:
        raise ConnectorFetchError("s3_empty_content", "对象内容为空")
    return S3ObjectContent(text=text, title=None, byte_length=len(raw))


class S3ConnectorClient:
    """Minio SDK 的异步包装（client 工厂 / DNS resolver 均可注入）。"""

    def __init__(
        self,
        *,
        client_factory: Callable[..., object] | None = None,
        resolver: Resolver | None = None,
        max_files: int | None = None,
        max_file_bytes: int | None = None,
        allow_private_endpoints: bool | None = None,
        timeout_seconds: float = 15.0,
        total_timeout_seconds: float = 30.0,
    ) -> None:
        from app.core.config import settings

        self._factory = client_factory or self._build_minio
        self._resolver = resolver
        self._max_files = max(
            1,
            int(settings.CONNECTOR_S3_MAX_FILES if max_files is None else max_files),
        )
        self._max_file_bytes = max(
            1,
            int(settings.CONNECTOR_S3_MAX_FILE_BYTES if max_file_bytes is None else max_file_bytes),
        )
        self._allow_private = (
            bool(settings.CONNECTOR_S3_ALLOW_PRIVATE_ENDPOINTS)
            if allow_private_endpoints is None
            else bool(allow_private_endpoints)
        )
        self._timeout = max(1.0, float(timeout_seconds))
        self._total_timeout = max(self._timeout, float(total_timeout_seconds))

    @property
    def max_files(self) -> int:
        return self._max_files

    @property
    def max_file_bytes(self) -> int:
        return self._max_file_bytes

    def _build_minio(
        self,
        *,
        endpoint: S3Endpoint,
        access_key: str,
        secret_key: str,
        region: str | None,
    ) -> Minio:
        timeout = urllib3.Timeout(connect=self._timeout, read=self._timeout)
        http_client = _NoRedirectPoolManager(
            timeout=timeout,
            maxsize=4,
            cert_reqs="CERT_REQUIRED",
            ca_certs=os.environ.get("SSL_CERT_FILE") or certifi.where(),
            retries=urllib3.Retry(total=0, connect=0, read=0, redirect=0, status=0),
        )
        return Minio(
            endpoint.host_port,
            access_key=access_key,
            secret_key=secret_key,
            secure=endpoint.secure,
            region=region or None,
            http_client=http_client,
        )

    async def _validated_endpoint(self, raw: str) -> S3Endpoint:
        try:
            return await validate_s3_endpoint(
                raw,
                allow_private_endpoints=self._allow_private,
                resolver=self._resolver,
            )
        except S3ValidationError as exc:
            raise ConnectorFetchError("s3_endpoint_invalid", exc.message) from exc

    async def _guarded(self, operation: Callable[[], object]):
        try:
            return await asyncio.wait_for(asyncio.to_thread(operation), timeout=self._total_timeout)
        except ConnectorFetchError:
            raise
        except TimeoutError as exc:
            raise ConnectorFetchError("s3_network_error", "S3 请求总时长超限") from exc
        except S3Error as exc:
            raise _map_s3_error(exc) from exc
        except (urllib3.exceptions.HTTPError, OSError) as exc:
            raise ConnectorFetchError("s3_network_error", "S3 网络连接失败") from exc
        except Exception as exc:
            # 未预期异常同样有界失败；不泄露底层细节。
            logger.warning("[CONNECTOR] S3 请求异常: %s", type(exc).__name__)
            raise ConnectorFetchError("s3_error", "S3 请求失败") from exc

    async def list_objects(
        self,
        endpoint: str,
        bucket: str,
        prefix: str | None = None,
        *,
        access_key: str,
        secret_key: str,
        region: str | None = None,
    ) -> list[S3Object]:
        """ListObjectsV2 递归列举 + 扩展名过滤 + 稳定排序；上限/空结果即失败。"""
        parsed = await self._validated_endpoint(endpoint)
        try:
            clean_bucket = normalize_s3_bucket(bucket)
            clean_prefix = normalize_s3_prefix(prefix)
            clean_region = normalize_s3_region(region)
        except S3ValidationError as exc:
            raise ConnectorFetchError("s3_error", exc.message) from exc

        def _list() -> list[S3Object]:
            client = self._factory(
                endpoint=parsed,
                access_key=access_key,
                secret_key=secret_key,
                region=clean_region,
            )
            found: list[S3Object] = []
            for obj in client.list_objects(clean_bucket, prefix=clean_prefix, recursive=True):
                key = getattr(obj, "object_name", None)
                if not is_s3_doc_key(key):
                    continue
                assert isinstance(key, str)
                last_modified_raw = getattr(obj, "last_modified", None)
                if isinstance(last_modified_raw, datetime):
                    last_modified = last_modified_raw.isoformat()[:128]
                elif isinstance(last_modified_raw, str) and last_modified_raw:
                    last_modified = last_modified_raw[:128]
                else:
                    last_modified = None
                size = getattr(obj, "size", 0)
                found.append(
                    S3Object(
                        key=key,
                        size=max(0, int(size or 0)),
                        etag=normalize_s3_etag(getattr(obj, "etag", None)),
                        last_modified=last_modified,
                    )
                )
                if len(found) > self._max_files:
                    # 绝不静默截断：截断会让未列出的既有条目被误判为已删除。
                    raise ConnectorFetchError(
                        "s3_too_many_files",
                        f"S3 文本对象数超过上限 {self._max_files}",
                    )
            found.sort(key=lambda item: item.key)
            if not found:
                raise ConnectorFetchError("s3_empty", "bucket/prefix 下未发现可导入的文本对象")
            return found

        return await self._guarded(_list)

    async def get_object(
        self,
        endpoint: str,
        bucket: str,
        key: str,
        *,
        access_key: str,
        secret_key: str,
        region: str | None = None,
    ) -> S3ObjectContent:
        """读取单个对象：流式读取 + 字节上限 + html 抽取/UTF-8 解码。"""
        parsed = await self._validated_endpoint(endpoint)
        try:
            clean_bucket = normalize_s3_bucket(bucket)
            clean_region = normalize_s3_region(region)
        except S3ValidationError as exc:
            raise ConnectorFetchError("s3_error", exc.message) from exc
        if (
            not isinstance(key, str)
            or not key
            or len(key) > S3_OBJECT_KEY_MAX_LENGTH
            or _contains_control(key)
        ):
            raise ConnectorFetchError("s3_error", "S3 对象键不合法")

        def _get() -> bytes:
            client = self._factory(
                endpoint=parsed,
                access_key=access_key,
                secret_key=secret_key,
                region=clean_region,
            )
            response = client.get_object(clean_bucket, key)
            body = bytearray()
            try:
                while True:
                    chunk = response.read(S3_READ_CHUNK_BYTES)
                    if not chunk:
                        break
                    body.extend(chunk)
                    if len(body) > self._max_file_bytes:
                        raise ConnectorFetchError(
                            "s3_file_too_large",
                            f"对象超过大小上限 {self._max_file_bytes} 字节",
                        )
            finally:
                close = getattr(response, "close", None)
                release = getattr(response, "release_conn", None)
                if callable(close):
                    close()
                if callable(release):
                    release()
            return bytes(body)

        raw = await self._guarded(_get)
        return _decode_s3_content(key, raw)


def build_default_s3_client() -> S3ConnectorClient:
    """按当前配置构造生产客户端（调用时读取配置，便于测试 monkeypatch）。"""
    from app.core.config import settings

    return S3ConnectorClient(
        max_files=int(settings.CONNECTOR_S3_MAX_FILES),
        max_file_bytes=int(settings.CONNECTOR_S3_MAX_FILE_BYTES),
        allow_private_endpoints=bool(settings.CONNECTOR_S3_ALLOW_PRIVATE_ENDPOINTS),
        timeout_seconds=float(settings.CONNECTOR_TIMEOUT_SECONDS),
        total_timeout_seconds=float(settings.CONNECTOR_TOTAL_TIMEOUT_SECONDS),
    )


__all__ = [
    "S3_DOC_EXTENSIONS",
    "S3ConnectorClient",
    "S3Endpoint",
    "S3Object",
    "S3ObjectContent",
    "S3ValidationError",
    "build_default_s3_client",
    "is_s3_doc_key",
    "normalize_s3_bucket",
    "normalize_s3_etag",
    "normalize_s3_prefix",
    "normalize_s3_region",
    "parse_s3_endpoint",
    "s3_item_url",
    "validate_s3_access_key",
    "validate_s3_endpoint",
    "validate_s3_secret_key",
]

"""组织级出站 Webhook 服务（批次四十 / 四十四）。

两类终态失败会触发把有界事件 JSON 异步推送到组织配置的 webhook 端点：

- ``connector.sync_failed``：连接器同步终态 failed（批次四十）；
- ``document.processing_failed``：文档处理终态失败（批次四十四）。

本模块是安全敏感实现点：

- **SSRF**：仅 http/https、拒绝 userinfo；DNS 全解析后逐地址校验，私网/环回/
  链路本地/元数据/NAT64 一律拒绝（``OUTBOUND_WEBHOOK_ALLOW_PRIVATE=true`` 是
  显式本地开发例外）；连接**固定到已校验 IP**（复用 ``connector_fetch`` 的
  pinned backend，Host/SNI 不变），杜绝校验后二次解析的 DNS rebinding 窗口；
  不跟随重定向；TLS 校验开启；连接 5s / 总 10s；响应体最多读 1 KiB 后丢弃。
- **签名**：``X-DocMind-Signature: sha256=<hex>``，HMAC-SHA256(secret,
  f"{timestamp}." + body)，``X-DocMind-Timestamp`` 为 Unix 秒；secret 32 字节
  服务端生成，创建/轮换响应仅返回一次，落库只存 Fernet 密文
  （复用 ``WEBHOOK_ENCRYPTION_KEY``），任何日志/审计/GET 响应都不含 secret。
- **payload 有界且不含敏感内容**：连接器事件仅 event/occurred_at/
  organization_id/source{id,name,type}/error_code/run_id；文档事件仅
  event/occurred_at/organization_id/document{id,filename,file_type}/error_code/
  job_id；绝不包含 URL、文档内容、MinIO 路径、token 或错误原文。
- **可靠投递**：入队只写 DB（不联网）；worker poll 领取，2xx 成功，429/5xx/
  网络错误按 1m/5m 退避重试，3 次后 terminal；其它 4xx/3xx terminal；端点被
  禁用/删除后不再投递。领取用 ``FOR UPDATE SKIP LOCKED`` + ``attempts``
  fencing，超时重领后的旧 worker 写不回状态。
- **旁路语义**：连接器侧只在告警之后调用本模块；入队任何异常由调用方吞掉并
  记日志，绝不影响告警与同步结果。**独立通道语义**：连接器终态 failed 后即使
  站内告警无收件人/处于冷却去重，本通道仍照常入队投递；告警异常不阻断入队，
  入队异常也不影响告警/同步。
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import secrets
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Awaitable, Callable

import httpx
from sqlalchemy import delete, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.database import AsyncSessionLocal
from app.core.time_utils import utcnow
from app.models.document import Document
from app.models.knowledge_source import KnowledgeSource
from app.models.outbound_webhook import (
    OutboundWebhookDelivery,
    OutboundWebhookDeliveryStatus,
    OutboundWebhookEndpoint,
)
from app.services.connector_fetch import (
    _is_blocked_ip,
    _PinnedAsyncHTTPTransport,
    _PinnedNetworkBackend,
    _preferred_address,
)
from app.services.webhook_service import decrypt_secret, encrypt_secret

logger = logging.getLogger(__name__)

# ── 事件闭集 ──────────────────────────────────────────────────────────
EVENT_CONNECTOR_SYNC_FAILED = "connector.sync_failed"
EVENT_DOCUMENT_PROCESSING_FAILED = "document.processing_failed"
ALLOWED_EVENTS = frozenset({EVENT_CONNECTOR_SYNC_FAILED, EVENT_DOCUMENT_PROCESSING_FAILED})

# ── 边界 ──────────────────────────────────────────────────────────────
MAX_ENDPOINT_NAME_LENGTH = 100
MAX_URL_LENGTH = 2048
MAX_EVENT_TYPE_LENGTH = 64
MAX_ERROR_CODE_LENGTH = 64
MAX_SOURCE_NAME_LENGTH = 100
MAX_SOURCE_TYPE_LENGTH = 32
MAX_DOCUMENT_ID_LENGTH = 64
MAX_FILENAME_LENGTH = 255
MAX_FILE_TYPE_LENGTH = 32
MAX_PAYLOAD_BYTES = 4096
MAX_RESPONSE_BYTES = 1024
MAX_LAST_ERROR_LENGTH = 500

# ── 投递历史 / 手动重发（批次四十二）────────────────────────────────
DEFAULT_DELIVERY_LIST_LIMIT = 20
MAX_DELIVERY_LIST_LIMIT = 50
# 仅失败（自动重试中）与已终止（不再自动重试）允许手动补发；pending 尚未
# 投递、succeeded 已成功，重发会造成无意义重复。
REDELIVERABLE_DELIVERY_STATUSES = frozenset(
    {
        OutboundWebhookDeliveryStatus.FAILED,
        OutboundWebhookDeliveryStatus.TERMINAL,
    }
)

CONNECT_TIMEOUT_SECONDS = 5.0
TOTAL_TIMEOUT_SECONDS = 10.0
RETRY_BACKOFF_SECONDS = (60, 300, 1800)  # 1m / 5m / 30m（attempts=1/2/3）
CLAIM_LEASE_SECONDS = 60
POLL_BATCH_SIZE = 10
CLEANUP_BATCH_SIZE = 100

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

Resolver = Callable[[str, int], Awaitable[list[str]]]


# ── 异常 ──────────────────────────────────────────────────────────────
class OutboundWebhookError(Exception):
    """出站 webhook 领域错误（``code`` 为安全、稳定的错误码）。"""

    def __init__(self, code: str, message: str = "") -> None:
        self.code = code
        super().__init__(message or code)


class OutboundWebhookValidationError(OutboundWebhookError):
    """URL/名称/事件/载荷未通过校验（API 映射 422）。"""


class OutboundWebhookNotFoundError(OutboundWebhookError):
    """端点不存在或不属于该组织（API 映射 404，不泄露跨组织存在性）。"""


class OutboundWebhookConflictError(OutboundWebhookError):
    """投递状态不允许该操作（API 映射 409，如重发非失败投递）。"""


# ── URL 解析与 SSRF 校验 ─────────────────────────────────────────────
@dataclass(frozen=True)
class ParsedWebhookUrl:
    scheme: str
    host: str
    port: int
    normalized: str


def _default_port(scheme: str) -> int:
    return 443 if scheme == "https" else 80


def _host_allowed(host: str, *, allow_private: bool) -> bool:
    if allow_private:
        return True
    if host in DEV_HOSTS or host in METADATA_HOSTS:
        return False
    return not host.endswith(".localhost")


def _is_forbidden_ip(address: str, *, allow_private: bool) -> bool:
    """解析失败一律禁止（fail closed）；allow_private 仅本地开发例外。"""
    if allow_private:
        import ipaddress

        try:
            ipaddress.ip_address(address)
        except ValueError:
            return True
        return False
    return _is_blocked_ip(address)


def parse_webhook_url(raw: str, *, allow_private: bool = False) -> ParsedWebhookUrl:
    """解析并做纯语法/字面量校验（DNS 校验见 ``validate_webhook_target``）。"""
    from urllib.parse import urlsplit

    value = (raw or "").strip()
    if not value:
        raise OutboundWebhookValidationError("invalid_url", "URL 不能为空")
    if len(value) > MAX_URL_LENGTH:
        raise OutboundWebhookValidationError("url_too_long", "URL 长度超过上限")
    if any(ord(ch) < 0x20 for ch in value) or "\\" in value:
        raise OutboundWebhookValidationError("invalid_url", "URL 含非法控制字符或反斜杠")
    try:
        parts = urlsplit(value)
    except ValueError as exc:
        raise OutboundWebhookValidationError("invalid_url", "URL 无法解析") from exc

    scheme = (parts.scheme or "").lower()
    if scheme not in {"http", "https"}:
        raise OutboundWebhookValidationError("invalid_scheme", "仅支持 http/https")
    if parts.username or parts.password:
        raise OutboundWebhookValidationError("invalid_url", "URL 不得包含 userinfo")

    host = (parts.hostname or "").strip().lower().rstrip(".")
    if not host:
        raise OutboundWebhookValidationError("invalid_url", "URL 缺少主机名")
    if not _host_allowed(host, allow_private=allow_private):
        raise OutboundWebhookValidationError("blocked_url", "目标主机为本机/元数据地址，拒绝出站")

    try:
        explicit_port = parts.port
    except ValueError as exc:
        raise OutboundWebhookValidationError("invalid_url", "URL 端口非法") from exc
    port = explicit_port or _default_port(scheme)
    if port <= 0 or port > 65535:
        raise OutboundWebhookValidationError("invalid_url", "URL 端口非法")

    try:
        import ipaddress

        literal = ipaddress.ip_address(host)
    except ValueError:
        literal = None
    if literal is not None and _is_forbidden_ip(str(literal), allow_private=allow_private):
        raise OutboundWebhookValidationError("blocked_url", "目标地址为私网/保留地址，拒绝出站")

    path = parts.path or "/"
    display_host = f"[{host}]" if ":" in host else host
    normalized = f"{scheme}://{display_host}"
    if port != _default_port(scheme):
        normalized += f":{port}"
    normalized += path
    if parts.query:
        normalized += f"?{parts.query}"
    return ParsedWebhookUrl(scheme=scheme, host=host, port=port, normalized=normalized)


async def _default_resolver(host: str, port: int) -> list[str]:
    import socket

    try:
        infos = await asyncio.to_thread(socket.getaddrinfo, host, port, type=socket.SOCK_STREAM)
    except (socket.gaierror, OSError) as exc:
        raise OutboundWebhookValidationError("dns_failed", "主机名解析失败") from exc
    addresses: list[str] = []
    for _family, _type, _proto, _canon, sockaddr in infos:
        address = str(sockaddr[0])
        if address not in addresses:
            addresses.append(address)
    return addresses


async def validate_webhook_target(
    raw_url: str,
    *,
    resolver: Resolver | None = None,
    allow_private: bool | None = None,
) -> tuple[ParsedWebhookUrl, str]:
    """解析 URL → DNS 全解析 → 逐地址校验，返回 (target, 用于固定的 IP)。

    校验通过后调用方必须把连接固定到返回的 IP，不得再次解析主机名。
    """
    allow_private = (
        bool(settings.OUTBOUND_WEBHOOK_ALLOW_PRIVATE)
        if allow_private is None
        else bool(allow_private)
    )
    target = parse_webhook_url(raw_url, allow_private=allow_private)
    import ipaddress

    try:
        literal = ipaddress.ip_address(target.host)
    except ValueError:
        literal = None
    if literal is not None:
        if _is_forbidden_ip(str(literal), allow_private=allow_private):
            raise OutboundWebhookValidationError("blocked_url", "目标地址不在允许范围")
        return target, str(literal)

    addresses = await (resolver or _default_resolver)(target.host, target.port)
    if not addresses:
        raise OutboundWebhookValidationError("dns_failed", "主机名解析结果为空")
    for address in addresses:
        if _is_forbidden_ip(str(address), allow_private=allow_private):
            raise OutboundWebhookValidationError(
                "blocked_url", "目标域名解析到私网/保留地址，拒绝出站"
            )
    return target, _preferred_address([str(address) for address in addresses])


# ── payload / 签名 ───────────────────────────────────────────────────
def _iso_utc(moment: datetime) -> str:
    return moment.replace(microsecond=0).isoformat() + "Z"


def _bounded_text(value: Any, limit: int, *, fallback: str = "") -> str:
    text = str(value or "").strip()
    return text[:limit] if text else fallback


def build_connector_sync_failed_payload(
    *,
    organization_id: int,
    source_id: Any,
    source_name: Any,
    source_type: Any,
    error_code: Any,
    run_id: int | None,
    occurred_at: datetime | None = None,
) -> dict[str, Any]:
    """构造有界事件 JSON：绝不含 URL、文档正文、token 或错误原文。"""
    moment = occurred_at or utcnow()
    payload = {
        "event": EVENT_CONNECTOR_SYNC_FAILED,
        "occurred_at": _iso_utc(moment),
        "organization_id": int(organization_id),
        "source": {
            "id": _bounded_text(source_id, 64),
            "name": _bounded_text(source_name, MAX_SOURCE_NAME_LENGTH, fallback="unknown"),
            "type": _bounded_text(source_type, MAX_SOURCE_TYPE_LENGTH, fallback="unknown"),
        },
        "error_code": _bounded_text(error_code, MAX_ERROR_CODE_LENGTH, fallback="unknown"),
        "run_id": int(run_id) if run_id is not None else None,
    }
    if len(serialize_payload(payload)) > MAX_PAYLOAD_BYTES:
        raise OutboundWebhookValidationError("payload_too_large", "事件载荷超过大小上限")
    return payload


def build_document_processing_failed_payload(
    *,
    organization_id: int,
    document_id: Any,
    filename: Any,
    file_type: Any,
    error_code: Any,
    job_id: int | None,
    occurred_at: datetime | None = None,
) -> dict[str, Any]:
    """构造文档处理失败的有界事件 JSON。

    仅含稳定标识与元数据：绝不含文档正文、文件路径、MinIO 对象名、URL、
    token 或异常原文。``filename`` 按 255 截断（DB 列上限）。
    """
    moment = occurred_at or utcnow()
    payload = {
        "event": EVENT_DOCUMENT_PROCESSING_FAILED,
        "occurred_at": _iso_utc(moment),
        "organization_id": int(organization_id),
        "document": {
            "id": _bounded_text(document_id, MAX_DOCUMENT_ID_LENGTH),
            "filename": _bounded_text(
                filename, MAX_FILENAME_LENGTH, fallback="unknown"
            ),
            "file_type": _bounded_text(file_type, MAX_FILE_TYPE_LENGTH, fallback="unknown"),
        },
        "error_code": _bounded_text(error_code, MAX_ERROR_CODE_LENGTH, fallback="unknown"),
        "job_id": int(job_id) if job_id is not None else None,
    }
    if len(serialize_payload(payload)) > MAX_PAYLOAD_BYTES:
        raise OutboundWebhookValidationError("payload_too_large", "事件载荷超过大小上限")
    return payload


def serialize_payload(payload: dict[str, Any]) -> bytes:
    """紧凑 UTF-8 JSON（签名与发送使用同一字节串）。"""
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"), sort_keys=False).encode(
        "utf-8"
    )


def build_signature(secret: str, timestamp: str, body: bytes) -> str:
    """``sha256=<hex(HMAC-SHA256(secret, timestamp + "." + body))>``。"""
    mac = hmac.new(secret.encode("utf-8"), f"{timestamp}.".encode() + body, hashlib.sha256)
    return "sha256=" + mac.hexdigest()


def generate_outbound_secret() -> str:
    """32 字节随机 secret（URL-safe），仅在创建/轮换响应出现一次。"""
    return secrets.token_urlsafe(32)


# ── 发送结果 ─────────────────────────────────────────────────────────
@dataclass(frozen=True)
class SendOutcome:
    success: bool
    retryable: bool
    status_code: int | None
    latency_ms: int
    error: str | None = None


class OutboundWebhookSender:
    """安全发送器；``resolver`` / ``transport`` 可注入用于离线测试。"""

    def __init__(
        self,
        *,
        resolver: Resolver | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        connect_timeout: float = CONNECT_TIMEOUT_SECONDS,
        total_timeout: float = TOTAL_TIMEOUT_SECONDS,
        user_agent: str = "DocMind-OutboundWebhook/1.0",
    ) -> None:
        self._resolver = resolver
        self._transport = transport
        self._connect_timeout = max(0.1, float(connect_timeout))
        self._total_timeout = max(self._connect_timeout, float(total_timeout))
        self._user_agent = user_agent

    async def send(
        self,
        url: str,
        secret: str,
        payload: dict[str, Any],
        *,
        allow_private: bool | None = None,
        timestamp: str | None = None,
    ) -> SendOutcome:
        """发送一条事件；返回安全分类后的结果（绝不跟随重定向）。"""
        started = time.monotonic()

        def _elapsed() -> int:
            return int((time.monotonic() - started) * 1000)

        try:
            target, pinned_ip = await validate_webhook_target(
                url, resolver=self._resolver, allow_private=allow_private
            )
        except OutboundWebhookValidationError as exc:
            # blocked/invalid URL：重试没有意义。
            retryable = exc.code == "dns_failed"
            return SendOutcome(False, retryable, None, _elapsed(), exc.code)

        backend: _PinnedNetworkBackend | None = None
        transport: httpx.AsyncBaseTransport
        try:
            body = serialize_payload(payload)
            ts = timestamp or str(int(time.time()))
            headers = {
                "Content-Type": "application/json",
                "User-Agent": self._user_agent,
                "X-DocMind-Signature": build_signature(secret, ts, body),
                "X-DocMind-Timestamp": ts,
            }

            # 传输层构造也在 try 内：坏 SSL_CERT_FILE 等环境错误（FileNotFoundError
            # / OSError）必须转成安全 SendOutcome，绝不能冒出 send() 让 API 500 或
            # worker 中断；错误摘要不含路径/secret/body。
            if self._transport is None:
                backend = _PinnedNetworkBackend()
                transport = _PinnedAsyncHTTPTransport(backend)
            else:
                transport = self._transport

            timeout = httpx.Timeout(
                connect=self._connect_timeout,
                read=self._total_timeout,
                write=self._total_timeout,
                pool=self._connect_timeout,
            )
            async with asyncio.timeout(self._total_timeout):
                async with httpx.AsyncClient(
                    timeout=timeout,
                    follow_redirects=False,
                    transport=transport,
                    verify=True,
                    trust_env=False,
                ) as client:
                    if backend is not None:
                        # 连接固定到已校验 IP；URL/Host/SNI 仍是原主机名。
                        backend.pin(target.host, target.port, pinned_ip)
                    async with client.stream(
                        "POST", target.normalized, content=body, headers=headers
                    ) as response:
                        status = int(response.status_code)
                        # 响应体一律丢弃；只为触发服务端收尾而有界读 1 KiB。
                        received = 0
                        async for chunk in response.aiter_bytes():
                            received += len(chunk)
                            if received > MAX_RESPONSE_BYTES:
                                break
            latency = _elapsed()
            if 200 <= status < 300:
                return SendOutcome(True, False, status, latency, None)
            if status == 429 or status >= 500:
                return SendOutcome(False, True, status, latency, f"http_{status}")
            if 300 <= status < 400:
                return SendOutcome(False, False, status, latency, "redirect_not_followed")
            return SendOutcome(False, False, status, latency, f"http_{status}")
        except (TimeoutError, httpx.TimeoutException):
            return SendOutcome(False, True, None, _elapsed(), "timeout")
        except httpx.HTTPError:
            # 连接失败/证书校验失败/协议错误统一安全摘要；不泄露底层细节。
            return SendOutcome(False, True, None, _elapsed(), "network_error")
        except OSError:
            # 传输层/SSL context 构造失败（如坏 SSL_CERT_FILE）按网络错误处理；
            # 摘要固定，绝不回显异常文本（可能含本地路径）。
            return SendOutcome(False, True, None, _elapsed(), "network_error")
        except Exception:
            logger.exception("[OUTBOUND_WEBHOOK] 发送器内部异常（按可重试处理）")
            return SendOutcome(False, True, None, _elapsed(), "internal_error")


# ── 事件/名称校验 ─────────────────────────────────────────────────────
def normalize_events(events: list[str] | None) -> list[str]:
    """规范化订阅事件：非空、闭集、去重保序；默认仅 connector.sync_failed。"""
    if events is None:
        return [EVENT_CONNECTOR_SYNC_FAILED]
    if not isinstance(events, list) or not events:
        raise OutboundWebhookValidationError("invalid_events", "至少订阅一个事件")
    normalized: list[str] = []
    for raw in events:
        event = str(raw or "").strip()
        if event not in ALLOWED_EVENTS:
            raise OutboundWebhookValidationError("invalid_events", "包含不支持的事件类型")
        if event not in normalized:
            normalized.append(event)
    return normalized


def events_to_json(events: list[str]) -> str:
    return json.dumps(events, ensure_ascii=False, separators=(",", ":"))


def parse_events(raw: str | None) -> list[str]:
    try:
        data = json.loads(raw or "[]")
    except (TypeError, ValueError):
        return []
    if not isinstance(data, list):
        return []
    return [str(event) for event in data if str(event) in ALLOWED_EVENTS]


def _validate_name(name: str) -> str:
    stripped = (name or "").strip()
    if not stripped:
        raise OutboundWebhookValidationError("invalid_name", "名称不能为空")
    if len(stripped) > MAX_ENDPOINT_NAME_LENGTH:
        raise OutboundWebhookValidationError("invalid_name", "名称长度超过上限")
    if any(ord(ch) < 0x20 for ch in stripped):
        raise OutboundWebhookValidationError("invalid_name", "名称含控制字符")
    return stripped


# ── CRUD ─────────────────────────────────────────────────────────────
async def list_endpoints(db: AsyncSession, org_id: int) -> list[OutboundWebhookEndpoint]:
    rows = await db.execute(
        select(OutboundWebhookEndpoint)
        .where(OutboundWebhookEndpoint.org_id == org_id)
        .order_by(OutboundWebhookEndpoint.id.asc())
    )
    return list(rows.scalars().all())


async def get_endpoint(
    db: AsyncSession, org_id: int, endpoint_id: int
) -> OutboundWebhookEndpoint | None:
    return (
        await db.execute(
            select(OutboundWebhookEndpoint).where(
                OutboundWebhookEndpoint.id == endpoint_id,
                OutboundWebhookEndpoint.org_id == org_id,
            )
        )
    ).scalar_one_or_none()


async def get_endpoint_or_404(
    db: AsyncSession, org_id: int, endpoint_id: int
) -> OutboundWebhookEndpoint:
    endpoint = await get_endpoint(db, org_id, endpoint_id)
    if endpoint is None:
        # 跨组织按「不存在」处理，避免成为组织枚举 oracle。
        raise OutboundWebhookNotFoundError("not_found", "出站 Webhook 不存在")
    return endpoint


async def create_endpoint(
    db: AsyncSession,
    org_id: int,
    *,
    name: str,
    url: str,
    events: list[str] | None,
    enabled: bool,
    created_by: int | None,
    resolver: Resolver | None = None,
    allow_private: bool | None = None,
) -> tuple[OutboundWebhookEndpoint, str]:
    clean_name = _validate_name(name)
    normalized_events = normalize_events(events)
    # 创建时即做 DNS/私网校验：绝不把已知私网目标存进库。
    target, _pinned = await validate_webhook_target(
        url, resolver=resolver, allow_private=allow_private
    )
    secret = generate_outbound_secret()
    endpoint = OutboundWebhookEndpoint(
        org_id=org_id,
        name=clean_name,
        url=target.normalized,
        secret_encrypted=encrypt_secret(secret),
        events=events_to_json(normalized_events),
        enabled=bool(enabled),
        created_by=created_by,
    )
    db.add(endpoint)
    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise OutboundWebhookValidationError("name_conflict", "同组织内端点名称已存在") from exc
    await db.refresh(endpoint)
    return endpoint, secret


async def update_endpoint(
    db: AsyncSession,
    org_id: int,
    endpoint_id: int,
    *,
    name: str | None = None,
    url: str | None = None,
    events: list[str] | None = None,
    enabled: bool | None = None,
    resolver: Resolver | None = None,
    allow_private: bool | None = None,
) -> OutboundWebhookEndpoint:
    endpoint = await get_endpoint_or_404(db, org_id, endpoint_id)
    if name is not None:
        endpoint.name = _validate_name(name)
    if url is not None:
        target, _pinned = await validate_webhook_target(
            url, resolver=resolver, allow_private=allow_private
        )
        endpoint.url = target.normalized
    if events is not None:
        endpoint.events = events_to_json(normalize_events(events))
    if enabled is not None:
        endpoint.enabled = bool(enabled)
    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise OutboundWebhookValidationError("name_conflict", "同组织内端点名称已存在") from exc
    await db.refresh(endpoint)
    return endpoint


async def delete_endpoint(db: AsyncSession, org_id: int, endpoint_id: int) -> None:
    """删除端点及其投递（显式删投递行，SQLite/MySQL 行为一致）。"""
    endpoint = await get_endpoint_or_404(db, org_id, endpoint_id)
    await db.execute(
        delete(OutboundWebhookDelivery).where(OutboundWebhookDelivery.endpoint_id == endpoint.id)
    )
    await db.delete(endpoint)
    await db.commit()


async def rotate_endpoint_secret(
    db: AsyncSession, org_id: int, endpoint_id: int
) -> tuple[OutboundWebhookEndpoint, str]:
    endpoint = await get_endpoint_or_404(db, org_id, endpoint_id)
    secret = generate_outbound_secret()
    endpoint.secret_encrypted = encrypt_secret(secret)
    await db.commit()
    await db.refresh(endpoint)
    return endpoint, secret


async def latest_delivery_map(
    db: AsyncSession, endpoint_ids: list[int]
) -> dict[int, tuple[str, datetime | None]]:
    """每个端点最近一条投递的 (status, created_at)（一次查询，避免 N+1）。"""
    if not endpoint_ids:
        return {}
    rows = await db.execute(
        select(
            OutboundWebhookDelivery.endpoint_id,
            OutboundWebhookDelivery.status,
            OutboundWebhookDelivery.created_at,
        )
        .where(OutboundWebhookDelivery.endpoint_id.in_(endpoint_ids))
        .order_by(
            OutboundWebhookDelivery.endpoint_id.asc(),
            OutboundWebhookDelivery.id.desc(),
        )
    )
    latest: dict[int, tuple[str, datetime | None]] = {}
    for endpoint_id, status, created_at in rows.all():
        latest.setdefault(int(endpoint_id), (str(status), created_at))
    return latest


# ── 投递历史 / 手动重发（批次四十二）────────────────────────────────
def clamp_delivery_list_limit(limit: int | None) -> int:
    """列表条数 clamp 到 [1, 50]（默认 20）；非整数由 API 层拒绝。"""
    if limit is None:
        return DEFAULT_DELIVERY_LIST_LIMIT
    value = int(limit)
    return max(1, min(value, MAX_DELIVERY_LIST_LIMIT))


def safe_delivery_error(value: Any) -> str | None:
    """响应层二次收口：去控制字符并限长，绝不放任意 DB 原文。"""
    text = str(value or "").strip()
    if not text:
        return None
    cleaned = "".join(ch for ch in text if ord(ch) >= 0x20).strip()
    return cleaned[:MAX_LAST_ERROR_LENGTH] or None


def delivery_completed_at(delivery: OutboundWebhookDelivery) -> datetime | None:
    """终态投递的完成时间；非终态（pending/failed）没有完成时间。"""
    if delivery.status in (
        OutboundWebhookDeliveryStatus.SUCCEEDED,
        OutboundWebhookDeliveryStatus.TERMINAL,
    ):
        return delivery.updated_at
    return None


async def list_deliveries(
    db: AsyncSession,
    org_id: int,
    endpoint_id: int,
    *,
    limit: int | None = None,
    status: str | None = None,
) -> list[OutboundWebhookDelivery]:
    """端点最近投递（created_at desc，同秒按 id desc），组织隔离。

    只返回对外安全摘要所需的行；payload/secret/URL 不在响应模型里，绝不
    序列化。 ``status`` 为闭集过滤，未知值按 422 拒绝。
    """
    endpoint = await get_endpoint_or_404(db, org_id, endpoint_id)
    if status is not None and status not in OutboundWebhookDeliveryStatus.ALL:
        raise OutboundWebhookValidationError("invalid_status", "不支持的投递状态")
    statement = select(OutboundWebhookDelivery).where(
        OutboundWebhookDelivery.endpoint_id == endpoint.id,
        OutboundWebhookDelivery.org_id == org_id,
    )
    if status is not None:
        statement = statement.where(OutboundWebhookDelivery.status == status)
    rows = await db.execute(
        statement.order_by(
            OutboundWebhookDelivery.created_at.desc(),
            OutboundWebhookDelivery.id.desc(),
        ).limit(clamp_delivery_list_limit(limit))
    )
    return list(rows.scalars().all())


async def redeliver_delivery(
    db: AsyncSession,
    org_id: int,
    endpoint_id: int,
    delivery_id: int,
    *,
    now: datetime | None = None,
) -> OutboundWebhookDelivery:
    """把失败/终止投递的事件克隆成一条新的 pending 投递。

    原投递行是审计事实，保持**完全不变**（status/attempts/错误/时间戳都不
    写回）；新行 attempts=0、next_attempt_at=now，由 worker 按正常路径发送。
    只复制已存储的有界 payload 文本与 event_type，不重新构造事件。
    """
    endpoint = await get_endpoint_or_404(db, org_id, endpoint_id)
    delivery = (
        await db.execute(
            select(OutboundWebhookDelivery).where(
                OutboundWebhookDelivery.id == delivery_id,
                OutboundWebhookDelivery.endpoint_id == endpoint.id,
                OutboundWebhookDelivery.org_id == org_id,
            )
        )
    ).scalar_one_or_none()
    if delivery is None:
        raise OutboundWebhookNotFoundError("delivery_not_found", "投递记录不存在")
    if delivery.status not in REDELIVERABLE_DELIVERY_STATUSES:
        raise OutboundWebhookConflictError(
            "delivery_not_redeliverable", "仅失败或已终止的投递可以重新发送"
        )
    clone = OutboundWebhookDelivery(
        endpoint_id=delivery.endpoint_id,
        org_id=delivery.org_id,
        event_type=delivery.event_type,
        payload=delivery.payload,
        status=OutboundWebhookDeliveryStatus.PENDING,
        attempts=0,
        next_attempt_at=now or utcnow(),
        last_response_code=None,
        last_error=None,
    )
    db.add(clone)
    await db.commit()
    await db.refresh(clone)
    return clone


async def test_endpoint_delivery(
    db: AsyncSession,
    org_id: int,
    endpoint_id: int,
    *,
    sender: OutboundWebhookSender | None = None,
) -> SendOutcome:
    """同步测试发送：仍走完整 SSRF 校验与签名，但不写投递/不进入重试队列。"""
    endpoint = await get_endpoint_or_404(db, org_id, endpoint_id)
    secret = decrypt_secret(endpoint.secret_encrypted)
    payload = build_connector_sync_failed_payload(
        organization_id=org_id,
        source_id="test",
        source_name="DocMind test",
        source_type="test",
        error_code="test_send",
        run_id=None,
    )
    return await (sender or OutboundWebhookSender()).send(endpoint.url, secret, payload)


# ── 投递入队 ─────────────────────────────────────────────────────────
async def _enabled_endpoints_for_event(
    db: AsyncSession, org_id: int, event_type: str
) -> list[OutboundWebhookEndpoint]:
    rows = await db.execute(
        select(OutboundWebhookEndpoint).where(
            OutboundWebhookEndpoint.org_id == org_id,
            OutboundWebhookEndpoint.enabled.is_(True),
        )
    )
    return [row for row in rows.scalars().all() if event_type in parse_events(row.events)]


async def enqueue_event(
    db: AsyncSession,
    org_id: int,
    event_type: str,
    payload: dict[str, Any],
    *,
    now: datetime | None = None,
) -> int:
    """为所有启用且订阅该事件的端点各写一行 ``pending``；返回行数。

    ``OUTBOUND_WEBHOOKS_ENABLED=false`` 时直接 no-op：功能关闭期间业务失败事件
    不得积累 pending 行（poll 不运行，这些行永远不会被投递，重新开启后会变成
    陈旧事件洪水）。重新开启后只对**新的**失败事件入队。
    """
    if not bool(getattr(settings, "OUTBOUND_WEBHOOKS_ENABLED", False)):
        return 0
    if event_type not in ALLOWED_EVENTS:
        raise OutboundWebhookValidationError("invalid_events", "包含不支持的事件类型")
    body = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    if len(body.encode("utf-8")) > MAX_PAYLOAD_BYTES:
        raise OutboundWebhookValidationError("payload_too_large", "事件载荷超过大小上限")
    moment = now or utcnow()
    endpoints = await _enabled_endpoints_for_event(db, org_id, event_type)
    for endpoint in endpoints:
        db.add(
            OutboundWebhookDelivery(
                endpoint_id=endpoint.id,
                org_id=org_id,
                event_type=event_type,
                payload=body,
                status=OutboundWebhookDeliveryStatus.PENDING,
                attempts=0,
                next_attempt_at=moment,
            )
        )
    if endpoints:
        await db.commit()
    return len(endpoints)


async def enqueue_connector_sync_failure(
    source_id: str,
    *,
    run_id: int | None = None,
    error_code: str | None = None,
    now: datetime | None = None,
    session_factory: Any | None = None,
) -> int:
    """连接器同步失败 → 入队出站事件。**只写 DB，不发起任何网络请求。**

    功能关闭时直接返回 0（不查询、不写行），避免关闭期间积累永远不会被投递
    的陈旧事件。调用方必须把本函数放在告警之后的独立 try/except 中：任何异常
    只记日志，不得影响告警或同步结果。
    """
    if not bool(getattr(settings, "OUTBOUND_WEBHOOKS_ENABLED", False)):
        return 0
    factory = session_factory or AsyncSessionLocal
    moment = now or utcnow()
    async with factory() as db:
        source = (
            await db.execute(
                select(
                    KnowledgeSource.id,
                    KnowledgeSource.organization_id,
                    KnowledgeSource.name,
                    KnowledgeSource.source_type,
                ).where(KnowledgeSource.id == source_id)
            )
        ).first()
        if source is None:
            return 0
        payload = build_connector_sync_failed_payload(
            organization_id=int(source.organization_id),
            source_id=source.id,
            source_name=source.name,
            source_type=source.source_type,
            error_code=error_code,
            run_id=run_id,
            occurred_at=moment,
        )
        return await enqueue_event(
            db,
            int(source.organization_id),
            EVENT_CONNECTOR_SYNC_FAILED,
            payload,
            now=moment,
        )


async def enqueue_document_processing_failure(
    document_id: str,
    *,
    job_id: int | None = None,
    error_code: str | None = None,
    now: datetime | None = None,
    session_factory: Any | None = None,
) -> int:
    """文档处理终态失败 → 入队出站事件。**只写 DB，不发起任何网络请求。**

    调用方（``worker.doc_processor._mark_failed``）只在文档**首次真正进入
    FAILED 终态**时调用（以文档终态转换为界，而不是 job.finished_at），因此
    重复终态处理不会重复入队；preserve-INDEXED 失败恢复 INDEXED 不占用该
    转换，之后真正的 FAILED 仍会通知。
    功能关闭时直接返回 0（不查询、不写行、不打开 session），避免关闭期间
    积累永远不会被投递的陈旧事件。调用方必须把本函数放在独立 try/except 中：
    任何异常（含本函数的 DB 读取失败）只记日志，不得影响文档/任务状态或
    处理结果。
    """
    if not bool(getattr(settings, "OUTBOUND_WEBHOOKS_ENABLED", False)):
        return 0
    factory = session_factory or AsyncSessionLocal
    moment = now or utcnow()
    async with factory() as db:
        row = (
            await db.execute(
                select(
                    Document.id,
                    Document.organization_id,
                    Document.filename,
                    Document.file_type,
                ).where(Document.id == document_id)
            )
        ).first()
        if row is None:
            return 0
        file_type = row.file_type.value if hasattr(row.file_type, "value") else row.file_type
        payload = build_document_processing_failed_payload(
            organization_id=int(row.organization_id),
            document_id=row.id,
            filename=row.filename,
            file_type=file_type,
            error_code=error_code,
            job_id=job_id,
            occurred_at=moment,
        )
        return await enqueue_event(
            db,
            int(row.organization_id),
            EVENT_DOCUMENT_PROCESSING_FAILED,
            payload,
            now=moment,
        )


# ── worker：领取 / 发送 / 重试 / 清理 ────────────────────────────────
def _max_attempts() -> int:
    return max(1, int(settings.OUTBOUND_WEBHOOK_MAX_ATTEMPTS))


def build_claim_stmt(now: datetime, *, limit: int = POLL_BATCH_SIZE):
    """到点投递领取语句；MySQL 下携带 ``FOR UPDATE SKIP LOCKED``。"""
    return (
        select(OutboundWebhookDelivery)
        .where(
            OutboundWebhookDelivery.status.in_(
                [
                    OutboundWebhookDeliveryStatus.PENDING,
                    OutboundWebhookDeliveryStatus.FAILED,
                ]
            ),
            OutboundWebhookDelivery.next_attempt_at.is_not(None),
            OutboundWebhookDelivery.next_attempt_at <= now,
        )
        .order_by(OutboundWebhookDelivery.next_attempt_at.asc(), OutboundWebhookDelivery.id.asc())
        .limit(max(1, int(limit)))
        .with_for_update(skip_locked=True)
    )


def _retry_delay_seconds(attempt: int) -> int:
    """第 attempt 次失败后的退避：1m / 5m / 30m（配置上限可提高尝试次数）。"""
    index = min(max(1, int(attempt)) - 1, len(RETRY_BACKOFF_SECONDS) - 1)
    return RETRY_BACKOFF_SECONDS[index]


class OutboundWebhookService:
    """outbox poller（无状态；可变量全部在 DB）。"""

    async def _finish_delivery(
        self,
        session_factory: Any,
        delivery_id: int,
        claimed_attempt: int,
        outcome: SendOutcome,
        *,
        now: datetime | None = None,
    ) -> None:
        """按尝试代数 fencing 写回结果；旧 worker 的迟到写回落空。"""
        moment = now or utcnow()
        max_attempts = _max_attempts()
        error = (outcome.error or "")[:MAX_LAST_ERROR_LENGTH] or None
        if outcome.success:
            values: dict[str, Any] = {
                "status": OutboundWebhookDeliveryStatus.SUCCEEDED,
                "last_response_code": outcome.status_code,
                "last_error": None,
                "next_attempt_at": None,
                "updated_at": moment,
            }
        elif outcome.retryable and claimed_attempt < max_attempts:
            values = {
                "status": OutboundWebhookDeliveryStatus.FAILED,
                "last_response_code": outcome.status_code,
                "last_error": error[:MAX_LAST_ERROR_LENGTH],
                "next_attempt_at": moment
                + timedelta(seconds=_retry_delay_seconds(claimed_attempt)),
                "updated_at": moment,
            }
        else:
            values = {
                "status": OutboundWebhookDeliveryStatus.TERMINAL,
                "last_response_code": outcome.status_code,
                "last_error": error[:MAX_LAST_ERROR_LENGTH],
                "next_attempt_at": None,
                "updated_at": moment,
            }
        async with session_factory() as db:
            result = await db.execute(
                update(OutboundWebhookDelivery)
                .where(
                    OutboundWebhookDelivery.id == delivery_id,
                    OutboundWebhookDelivery.attempts == claimed_attempt,
                    OutboundWebhookDelivery.status.in_(
                        [
                            OutboundWebhookDeliveryStatus.PENDING,
                            OutboundWebhookDeliveryStatus.FAILED,
                        ]
                    ),
                )
                .values(**values)
                .execution_options(synchronize_session=False)
            )
            await db.commit()
            if result.rowcount == 0:
                logger.warning(
                    "[OUTBOUND_WEBHOOK] 投递写回被 fence 丢弃（delivery=%s attempt=%s）",
                    delivery_id,
                    claimed_attempt,
                )

    async def _deliver(
        self,
        delivery_id: int,
        claimed_attempt: int,
        *,
        session_factory: Any,
        sender: OutboundWebhookSender,
    ) -> None:
        url: str | None = None
        encrypted: str | None = None
        payload: dict[str, Any] | None = None
        terminal: SendOutcome | None = None
        async with session_factory() as db:
            delivery = await db.get(OutboundWebhookDelivery, delivery_id)
            if delivery is None:
                return
            if delivery.attempts != claimed_attempt or delivery.status not in (
                OutboundWebhookDeliveryStatus.PENDING,
                OutboundWebhookDeliveryStatus.FAILED,
            ):
                # 租约已易主（或行已终态）：本 worker 的结果必须丢弃。
                return
            endpoint = await db.get(OutboundWebhookEndpoint, delivery.endpoint_id)
            if endpoint is None:
                terminal = SendOutcome(False, False, None, 0, "endpoint_missing")
            elif not endpoint.enabled:
                terminal = SendOutcome(False, False, None, 0, "endpoint_disabled")
            elif delivery.event_dict() is None:
                terminal = SendOutcome(False, False, None, 0, "payload_invalid")
            else:
                url = endpoint.url
                encrypted = endpoint.secret_encrypted
                payload = delivery.event_dict()

        if terminal is not None:
            # 读事务已结束再写回（避免同连接池上读事务嵌套写会话）。
            await self._finish_delivery(session_factory, delivery_id, claimed_attempt, terminal)
            return
        assert url is not None and encrypted is not None and payload is not None

        try:
            secret = decrypt_secret(encrypted)
        except Exception:
            # 密钥缺失/密文损坏：不可恢复，终态并只记安全摘要。
            await self._finish_delivery(
                session_factory,
                delivery_id,
                claimed_attempt,
                SendOutcome(False, False, None, 0, "secret_unavailable"),
            )
            return

        outcome = await sender.send(url, secret, payload)
        await self._finish_delivery(session_factory, delivery_id, claimed_attempt, outcome)

    async def poll_once(
        self,
        *,
        session_factory: Any | None = None,
        sender: OutboundWebhookSender | None = None,
    ) -> int:
        """领取一批到点投递，先提交租约再发送；返回领取数。"""
        factory = session_factory or AsyncSessionLocal
        now = utcnow()
        claimed: list[tuple[int, int]] = []
        async with factory() as db:
            rows = (await db.execute(build_claim_stmt(now))).scalars().all()
            for row in rows:
                if int(row.attempts or 0) >= _max_attempts():
                    # 历史行/崩溃重领已耗尽预算：直接终态，绝不再发。
                    row.status = OutboundWebhookDeliveryStatus.TERMINAL
                    row.next_attempt_at = None
                    row.last_error = row.last_error or "max_attempts_exhausted"
                    continue
                row.attempts = int(row.attempts or 0) + 1
                # 租约：发送期间（最长 10s）其它 poller 不会重复领取。
                row.next_attempt_at = now + timedelta(seconds=CLAIM_LEASE_SECONDS)
                claimed.append((int(row.id), int(row.attempts)))
            if rows:
                await db.commit()

        active_sender = sender or OutboundWebhookSender()
        for delivery_id, attempt in claimed:
            await self._deliver(
                delivery_id,
                attempt,
                session_factory=factory,
                sender=active_sender,
            )
        await cleanup_terminal_deliveries(factory, now=now)
        return len(claimed)

    async def poll_loop(self, *, session_factory: Any | None = None) -> None:
        """后台循环：单轮失败隔离，取消时优雅退出。"""
        while True:
            try:
                await self.poll_once(session_factory=session_factory)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("[OUTBOUND_WEBHOOK] poll 失败（继续下一轮）")
            await asyncio.sleep(max(1, int(settings.OUTBOUND_WEBHOOK_POLL_SECONDS)))


async def cleanup_terminal_deliveries(
    session_factory: Any,
    *,
    now: datetime | None = None,
    retention_days: int | None = None,
    limit: int = CLEANUP_BATCH_SIZE,
) -> int:
    """有界清理过期终态投递（默认 30 天、每轮 ≤100 行）。

    MySQL 不允许 ``DELETE ... WHERE id IN (SELECT ... FROM 同表)``，因此先查
    id 列表再按显式 id 删除；每轮限量，避免长事务/大删除。
    """
    days = max(
        1,
        int(retention_days)
        if retention_days is not None
        else int(settings.OUTBOUND_WEBHOOK_RETENTION_DAYS),
    )
    cutoff = (now or utcnow()) - timedelta(days=days)
    try:
        async with session_factory() as db:
            ids = list(
                (
                    await db.execute(
                        select(OutboundWebhookDelivery.id)
                        .where(
                            OutboundWebhookDelivery.status.in_(
                                [
                                    OutboundWebhookDeliveryStatus.SUCCEEDED,
                                    OutboundWebhookDeliveryStatus.TERMINAL,
                                ]
                            ),
                            OutboundWebhookDelivery.created_at <= cutoff,
                        )
                        .order_by(OutboundWebhookDelivery.id.asc())
                        .limit(max(1, int(limit)))
                    )
                )
                .scalars()
                .all()
            )
            if not ids:
                return 0
            await db.execute(
                delete(OutboundWebhookDelivery).where(OutboundWebhookDelivery.id.in_(ids))
            )
            await db.commit()
            return len(ids)
    except Exception:
        logger.exception("[OUTBOUND_WEBHOOK] 终态投递清理失败（不影响投递）")
        return 0


outbound_webhook_sender = OutboundWebhookSender()
outbound_webhook_service = OutboundWebhookService()

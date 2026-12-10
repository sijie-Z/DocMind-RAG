"""IM 最终回复发送器（飞书/钉钉/Slack，批次五十七）。

设计取舍：

- **SSRF 边界**：飞书/Slack 的 API 基址来自服务端配置（非请求数据）；钉钉的
  ``sessionWebhook`` 与 Slack 的 ``response_url`` 来自事件 payload，因此发送前
  必须做域名白名单 + URL 安全校验（拒绝私网/环回/元数据；``IM_HTTP_ALLOW_PRIVATE``
  仅本地开发/测试例外），且不跟随重定向。
- **有界响应**：只读最多 64 KiB 响应体，绝不把 provider 返回正文写入日志/审计。
- **失败分类**：``SendOutcome.retryable`` 决定 outbox 是否重试；网络/超时/429/5xx
  可重试，其它 4xx 与协议错误终态。错误码是稳定闭集（``http_429`` /
  ``network_error`` / provider 错误码），不含正文/密钥。
- **幂等**：飞书消息 API 带 ``uuid``（delivery 幂等键）；Slack/DingTalk 官方无
  幂等键，靠 outbox 单发租约 + fencing 把重复窗口限制在“发送成功后崩溃”这一
  边界（见架构文档“已知边界”）。
"""

from __future__ import annotations

import asyncio
import json
import logging
import unicodedata
from dataclasses import dataclass
from typing import Any
from urllib.parse import unquote, urlsplit, urlunsplit

import httpx

from app.core.config import settings
from app.core.outbound_url import DEV_HOSTS, OutboundUrlError, parse_outbound_url
from app.models.im_gateway import IMProvider
from app.services.im_gateway.crypto import bounded_reply_text
from app.services.im_gateway.providers import ChannelSecrets

logger = logging.getLogger(__name__)

MAX_RESPONSE_BYTES = 65536
# 精确主机 allowlist（不做后缀通配）：provider 回调/API 只用官方主机；后缀
# 通配会扩大 SSRF 面（例如任何 <x>.dingtalk.com）。本地联调走显式
# IM_HTTP_ALLOW_PRIVATE + dev host 例外。
_FEISHU_ALLOWED_HOSTS = frozenset({"open.feishu.cn", "open.larksuite.com"})
_DINGTALK_ALLOWED_HOSTS = frozenset({"dingtalk.com", "oapi.dingtalk.com", "api.dingtalk.com"})
_SLACK_ALLOWED_HOSTS = frozenset({"slack.com", "hooks.slack.com"})
_ALLOWED_PROVIDER_HOSTS: dict[str, frozenset[str]] = {
    "feishu": _FEISHU_ALLOWED_HOSTS,
    "dingtalk": _DINGTALK_ALLOWED_HOSTS,
    "slack": _SLACK_ALLOWED_HOSTS,
}
# 每个 provider 只允许官方路径树；根路径用于配置基址。payload 回调路径越界
# （/admin、/robot/../x 等）一律拒绝，进一步缩小 SSRF 面。
_ALLOWED_PROVIDER_PATH_PREFIXES: dict[str, tuple[str, ...]] = {
    "feishu": ("/open-apis/",),
    "dingtalk": ("/robot/", "/v1.0/robot/"),
    "slack": ("/actions/", "/api/"),
}

_feishu_token_cache: dict[str, tuple[str, float]] = {}
_feishu_token_locks: dict[str, asyncio.Lock] = {}


@dataclass(frozen=True)
class SendOutcome:
    success: bool
    retryable: bool = False
    status_code: int | None = None
    error_code: str | None = None


def _retryable_http(status: int) -> bool:
    return status == 429 or status >= 500


def _host_allowed(host: str, *, allowed: frozenset[str]) -> bool:
    """精确主机匹配（大小写已在 parse_outbound_url 归一为小写）。"""
    return host in allowed


_MAX_PATH_DECODE_ROUNDS = 5
# 不被 NFKC 归一为 '/' 但语义上是斜杠的字符（fraction/division slash 等）。
_UNICODE_SLASH_LOOKALIKES = frozenset("⁄∕⧸⧹")


def _normalized_safe_path(path: str) -> str | None:
    """迭代 percent-decode + NFKC 归一，返回可安全重建的路径；非法返回 None。

    防绕过规则：
    - ``%2e``/``%2f``/``%5c`` 及双重编码（``%252e``）在解码时若改变点号或
      分隔符数量，直接拒绝；
    - NFKC 归一不得把全角/兼容字符（``．``/``／``/``＼``、点引导符等）变成
      ``.``/``/``/``\\``；fraction/division slash 等 lookalike 显式拒绝；
    - 解码/归一后仍含 ``%``、反斜杠、分号（path params）、控制字符，或出现
      带空白的 ``.``/``..`` 段、``.``/``..``/中间空段，一律拒绝。
    返回的是**解码并 NFKC 归一后**的安全路径，调用方据此重建 URL。
    """
    current = path
    for _ in range(_MAX_PATH_DECODE_ROUNDS):
        try:
            decoded = unquote(current, errors="strict")
        except UnicodeDecodeError:
            return None
        if decoded == current:
            break
        # 编码不得改变分隔符或引入点（覆盖 %2f/%5c/%2e 与 %252e 双层编码）。
        if decoded.count("/") != current.count("/") or "\\" in decoded:
            return None
        if decoded.count(".") != current.count("."):
            return None
        current = decoded
    else:
        return None  # 超过迭代上限仍不稳定（恶意多层编码）

    nfkc = unicodedata.normalize("NFKC", current)
    if any(nfkc.count(ch) != current.count(ch) for ch in (".", "/", "\\")):
        return None  # 全角点/斜杠、点引导符等兼容字符伪装
    if any(ch in current for ch in _UNICODE_SLASH_LOOKALIKES):
        return None
    current = nfkc

    if "%" in current or "\\" in current or ";" in current:
        return None
    if any(unicodedata.category(ch) == "Cc" for ch in current):
        return None
    segments = current.split("/")
    if any(segment in (".", "..") for segment in segments):
        return None
    if any(segment.strip() in (".", "..") for segment in segments):
        return None  # 带空白/Unicode 空白的点段（如 ".. "）
    if any(segment == "" for segment in segments[1:-1]):
        return None  # 中间空段（//）可能来自编码分隔符，拒绝
    return current


def _path_allowed(path: str, *, kind: str) -> bool:
    if path in ("", "/"):
        return True
    prefixes = _ALLOWED_PROVIDER_PATH_PREFIXES.get(kind, ())
    return any(path.startswith(prefix) for prefix in prefixes)


def _rebuild_url(parsed: Any, raw: str, path: str) -> str:
    """仅用已校验的 scheme/host/port/normalized path + 原始 query 重建 URL。"""
    query = urlsplit(raw).query
    host = f"[{parsed.host}]" if ":" in parsed.host else parsed.host
    default_port = 443 if parsed.scheme == "https" else 80
    netloc = host if parsed.port == default_port else f"{host}:{parsed.port}"
    return urlunsplit((parsed.scheme, netloc, path, query, ""))


def _validate_provider_url(raw: str, *, kind: str) -> str | None:
    """校验出站 provider URL（payload 回调或配置基址）；非法返回 None。

    规则（fail-closed）：
    - scheme 必须 https、默认端口 443、无 userinfo、无 fragment；
    - 主机必须命中该 provider 的**精确** allowlist；
    - 路径必须落在官方路径树内且无反斜杠/``..``/控制字符；
    - 仅当 ``IM_HTTP_ALLOW_PRIVATE=true`` 时允许 localhost/127.0.0.1/::1 的
      http 本地假 provider（测试/联调），其它私网/元数据地址一律拒绝；
    - 返回**重建后**的 URL（不直接回显用户输入），供 httpx 使用。
    """
    allowed_hosts = _ALLOWED_PROVIDER_HOSTS.get(kind)
    if not allowed_hosts:
        return None
    if not isinstance(raw, str) or any(ch in raw for ch in ("\r", "\n", "\x00")):
        return None
    allow_private = bool(getattr(settings, "IM_HTTP_ALLOW_PRIVATE", False))
    try:
        parsed = parse_outbound_url(
            raw,
            allow_localhost_http=allow_private,
            require_no_query=False,
            require_no_fragment=True,
        )
    except OutboundUrlError:
        return None
    normalized_path = _normalized_safe_path(parsed.path)
    if normalized_path is None:
        return None
    if allow_private and parsed.host in DEV_HOSTS:
        return _rebuild_url(parsed, raw, normalized_path)
    if parsed.scheme != "https" or parsed.port != 443:
        return None
    if not _host_allowed(parsed.host, allowed=allowed_hosts):
        return None
    if not _path_allowed(normalized_path, kind=kind):
        return None
    return _rebuild_url(parsed, raw, normalized_path)


async def _read_json(response: httpx.Response, *, max_bytes: int = MAX_RESPONSE_BYTES) -> Any:
    received = 0
    chunks: list[bytes] = []
    async for chunk in response.aiter_bytes():
        received += len(chunk)
        if received > max_bytes:
            break
        chunks.append(chunk)
    raw = b"".join(chunks)
    if not raw:
        return None
    try:
        return json.loads(raw)
    except ValueError:
        return None


class IMReplySender:
    """无状态发送器；``transport`` 可注入用于离线测试。"""

    def __init__(
        self,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        timeout: float | None = None,
        feishu_base: str | None = None,
        dingtalk_base: str | None = None,
        slack_base: str | None = None,
    ) -> None:
        self._transport = transport
        self._timeout = float(timeout if timeout is not None else settings.IM_HTTP_TIMEOUT_SECONDS)
        self._feishu_base = (feishu_base or settings.IM_FEISHU_OPEN_BASE).rstrip("/")
        self._dingtalk_base = (dingtalk_base or settings.IM_DINGTALK_API_BASE).rstrip("/")
        self._slack_base = (slack_base or settings.IM_SLACK_API_BASE).rstrip("/")

    def _client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            timeout=httpx.Timeout(
                connect=min(5.0, self._timeout),
                read=self._timeout,
                write=self._timeout,
                pool=min(5.0, self._timeout),
            ),
            follow_redirects=False,
            transport=self._transport,
            trust_env=False,
        )

    async def send(
        self,
        *,
        provider: str,
        secrets: ChannelSecrets,
        context: dict[str, Any],
        text: str,
        idempotency_key: str,
    ) -> SendOutcome:
        text = bounded_reply_text(text)
        if not text.strip():
            return SendOutcome(False, False, None, "empty_reply")
        # 配置基址也做 allowlist（纵深防御：配置错误/被篡改不得把请求导向任意主机）。
        if (
            provider == IMProvider.FEISHU
            and _validate_provider_url(self._feishu_base, kind="feishu") is None
        ):
            return SendOutcome(False, False, None, "feishu_base_blocked")
        if (
            provider == IMProvider.SLACK
            and _validate_provider_url(self._slack_base, kind="slack") is None
        ):
            return SendOutcome(False, False, None, "slack_base_blocked")
        try:
            if provider == IMProvider.FEISHU:
                return await self._send_feishu(secrets, context, text, idempotency_key)
            if provider == IMProvider.DINGTALK:
                return await self._send_dingtalk(context, text)
            if provider == IMProvider.SLACK:
                return await self._send_slack(secrets, context, text)
        except (httpx.TimeoutException, TimeoutError):
            return SendOutcome(False, True, None, "timeout")
        except httpx.HTTPError:
            return SendOutcome(False, True, None, "network_error")
        except (TypeError, ValueError):
            return SendOutcome(False, False, None, "invalid_request")
        except Exception:  # noqa: BLE001 — 发送器内部异常按可重试处理
            logger.exception("[IM_GATEWAY] 回复发送器内部异常（按可重试处理）")
            return SendOutcome(False, True, None, "internal_error")
        return SendOutcome(False, False, None, "unsupported_provider")

    # ── 飞书 ─────────────────────────────────────────────────────────

    async def _feishu_token(self, secrets: ChannelSecrets) -> str:
        cache_key = f"{self._feishu_base}:{secrets.app_id}"
        cached = _feishu_token_cache.get(cache_key)
        if cached and cached[1] > asyncio.get_running_loop().time():
            return cached[0]
        lock = _feishu_token_locks.setdefault(cache_key, asyncio.Lock())
        async with lock:
            cached = _feishu_token_cache.get(cache_key)
            if cached and cached[1] > asyncio.get_running_loop().time():
                return cached[0]
            async with self._client() as client:
                response = await client.post(
                    f"{self._feishu_base}/open-apis/auth/v3/tenant_access_token/internal",
                    json={"app_id": secrets.app_id, "app_secret": secrets.app_secret},
                )
                data = await _read_json(response)
            if response.status_code >= 400:
                raise _FeishuSendError(
                    f"http_{response.status_code}", _retryable_http(response.status_code)
                )
            if not isinstance(data, dict) or data.get("code") != 0:
                code = data.get("code") if isinstance(data, dict) else None
                raise _FeishuSendError(f"feishu_token_{code}", False)
            token = data.get("tenant_access_token")
            if not isinstance(token, str) or not token:
                raise _FeishuSendError("feishu_token_missing", False)
            expire = int(data.get("expire") or 7200)
            ttl = max(60, expire - 60)
            _feishu_token_cache[cache_key] = (token, asyncio.get_running_loop().time() + ttl)
            return token

    async def _send_feishu(
        self,
        secrets: ChannelSecrets,
        context: dict[str, Any],
        text: str,
        idempotency_key: str,
    ) -> SendOutcome:
        chat_id = str(context.get("chat_id") or "").strip()
        if not chat_id:
            return SendOutcome(False, False, None, "feishu_chat_missing")
        try:
            token = await self._feishu_token(secrets)
        except _FeishuSendError as exc:
            return SendOutcome(False, exc.retryable, None, exc.code)
        async with self._client() as client:
            response = await client.post(
                f"{self._feishu_base}/open-apis/im/v1/messages",
                params={"receive_id_type": str(context.get("receive_id_type") or "chat_id")},
                headers={"Authorization": f"Bearer {token}"},
                json={
                    "receive_id": chat_id,
                    "msg_type": "text",
                    "content": json.dumps({"text": text}, ensure_ascii=False),
                    "uuid": idempotency_key[:128],
                },
            )
            data = await _read_json(response)
        if response.status_code >= 400:
            return SendOutcome(
                False,
                _retryable_http(response.status_code),
                response.status_code,
                f"http_{response.status_code}",
            )
        if isinstance(data, dict) and data.get("code") == 0:
            return SendOutcome(True, False, response.status_code, None)
        code = data.get("code") if isinstance(data, dict) else None
        # 飞书频率限制错误码按可重试处理；其余业务错误终态。
        retryable = code in (99991400, 99991401)
        return SendOutcome(False, retryable, response.status_code, f"feishu_{code}")

    # ── 钉钉 ─────────────────────────────────────────────────────────

    async def _send_dingtalk(self, context: dict[str, Any], text: str) -> SendOutcome:
        webhook = str(context.get("session_webhook") or "").strip()
        if not webhook:
            return SendOutcome(False, False, None, "dingtalk_webhook_missing")
        validated = _validate_provider_url(webhook, kind="dingtalk")
        if validated is None:
            return SendOutcome(False, False, None, "dingtalk_webhook_blocked")
        async with self._client() as client:
            # codeql[py/full-ssrf] 出站 URL 已由 _validate_provider_url 做精确
            # 主机 allowlist + https/443 + 官方路径 allowlist 校验，并按校验后
            # 部件重建；用户输入不直接作为 URL 使用（自定义校验器即控制点）。
            response = await client.post(
                validated,
                json={"msgtype": "text", "text": {"content": text}},
            )
            data = await _read_json(response)
        if response.status_code >= 400:
            return SendOutcome(
                False,
                _retryable_http(response.status_code),
                response.status_code,
                f"http_{response.status_code}",
            )
        if isinstance(data, dict) and int(data.get("errcode", 0) or 0) == 0:
            return SendOutcome(True, False, response.status_code, None)
        errcode = data.get("errcode") if isinstance(data, dict) else None
        # 130101 = 钉钉发送频率超限（可重试）；其余业务错误终态。
        retryable = errcode in (130101,)
        return SendOutcome(False, retryable, response.status_code, f"dingtalk_{errcode}")

    # ── Slack ────────────────────────────────────────────────────────

    async def _send_slack(
        self,
        secrets: ChannelSecrets,
        context: dict[str, Any],
        text: str,
    ) -> SendOutcome:
        response_url = str(context.get("response_url") or "").strip()
        if response_url:
            validated = _validate_provider_url(response_url, kind="slack")
            if validated is None:
                return SendOutcome(False, False, None, "slack_response_url_blocked")
            async with self._client() as client:
                # codeql[py/full-ssrf] 出站 URL 已由 _validate_provider_url 做精确
                # 主机 allowlist + https/443 + /actions 路径 allowlist 校验，并按
                # 校验后部件重建；用户输入不直接作为 URL 使用。
                response = await client.post(
                    validated,
                    json={"response_type": "in_channel", "text": text},
                )
                data = await _read_json(response)
            if response.status_code >= 400:
                return SendOutcome(
                    False,
                    _retryable_http(response.status_code),
                    response.status_code,
                    f"http_{response.status_code}",
                )
            if data is None or (isinstance(data, dict) and data.get("ok") is not False):
                return SendOutcome(True, False, response.status_code, None)
            return SendOutcome(False, False, response.status_code, "slack_response_url_error")

        channel = str(context.get("channel") or "").strip()
        if not channel:
            return SendOutcome(False, False, None, "slack_channel_missing")
        if not secrets.app_secret:
            return SendOutcome(False, False, None, "slack_token_missing")
        body: dict[str, Any] = {"channel": channel, "text": text}
        thread_ts = str(context.get("thread_ts") or "").strip()
        if thread_ts:
            body["thread_ts"] = thread_ts
        async with self._client() as client:
            response = await client.post(
                f"{self._slack_base}/api/chat.postMessage",
                headers={"Authorization": f"Bearer {secrets.app_secret}"},
                json=body,
            )
            data = await _read_json(response)
        if response.status_code == 429:
            return SendOutcome(False, True, 429, "http_429")
        if response.status_code >= 500:
            return SendOutcome(False, True, response.status_code, f"http_{response.status_code}")
        if response.status_code >= 400:
            return SendOutcome(False, False, response.status_code, f"http_{response.status_code}")
        if isinstance(data, dict) and data.get("ok") is True:
            return SendOutcome(True, False, response.status_code, None)
        error = (
            str((data or {}).get("error") or "slack_error")
            if isinstance(data, dict)
            else "slack_error"
        )
        retryable = error in ("ratelimited", "internal_error", "fatal_error", "service_unavailable")
        return SendOutcome(False, retryable, response.status_code, f"slack_{error}"[:64])


class _FeishuSendError(Exception):
    def __init__(self, code: str, retryable: bool) -> None:
        self.code = code
        self.retryable = retryable
        super().__init__(code)


__all__ = ["IMReplySender", "SendOutcome"]

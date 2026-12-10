"""IM 网关加解密、签名验签、body 上限与限流（批次五十七）。

安全口径（与 webhook runtime 同源，但使用**独立**数据密钥）：

- 渠道密钥（app/signing/verification）与事件正文/回复正文只存 Fernet 密文；
  ``IM_ENCRYPTION_KEY`` 独立于 JWT/WEBHOOK/SSO key（config loader fail-closed）。
- 三个 provider 的签名一律 ``hmac.compare_digest`` 常量时间比较，时间戳偏差
  超过 ``IM_TIMESTAMP_TOLERANCE_SECONDS``（默认 ±300s）拒绝（防重放）。
- 所有验签/解密失败只抛 ``AuthenticationError``（401），调用方不得落业务行。
- body 上限先看 ``Content-Length``（超限不读 stream），chunked 请求受控累计读取。
- 限流按 channel + IP 前置（先于验签；坏签名同样消耗配额），Redis INCR 快路径，
  Redis 不可用时进程内计数降级（多 worker 下为近似值，与 webhook 同已知边界）。
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import logging
import os
import re
import struct
import time
import unicodedata
from collections.abc import Mapping
from typing import Any

from cryptography.fernet import Fernet, InvalidToken
from cryptography.hazmat.primitives import padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from app.core.config import settings
from app.core.log_safety import log_safe
from app.core.redis import redis_client
from app.exceptions import AuthenticationError, PayloadTooLargeError, RateLimitError

logger = logging.getLogger(__name__)

IDEMPOTENCY_TTL_SECONDS = 604800  # 7 天
IDEMPOTENCY_KEY_PREFIX = "im:idem:"
RATE_LIMIT_KEY_PREFIX = "im:rl:"
NONCE_KEY_PREFIX = "im:nonce:"
NONCE_TTL_SECONDS = 600

# 进程内限流兜底（Redis 不可用时；多 worker 下为近似值）。
_memory_rate: dict[str, tuple[int, int]] = {}

_SENSITIVE_KEY_RE = re.compile(
    r"(secret|token|password|passwd|api[_-]?key|authorization|cookie|credential|private[_-]?key)",
    re.IGNORECASE,
)


class IMEncryptionError(RuntimeError):
    """IM_ENCRYPTION_KEY 缺失/非法，或密文无法解密（显式失败，绝不吞）。"""


def _utcnow():
    from datetime import UTC, datetime

    return datetime.now(UTC).replace(tzinfo=None)


# ── Fernet（渠道密钥 / 事件正文 / 回复正文）─────────────────────────────


def _fernet() -> Fernet:
    key = (getattr(settings, "IM_ENCRYPTION_KEY", "") or "").strip()
    if not key:
        raise IMEncryptionError(
            "IM_ENCRYPTION_KEY 未配置（IM 渠道密钥/事件正文无法加解密；"
            "该密钥必须独立于 JWT/WEBHOOK/SSO 密钥）"
        )
    try:
        return Fernet(key.encode("utf-8"))
    except (TypeError, ValueError) as exc:
        raise IMEncryptionError(f"IM_ENCRYPTION_KEY 非法: {exc}") from exc


def validate_im_settings() -> None:
    """启动/入口校验（fail-closed）：启用 IM 时必须有合法 Fernet key。"""
    _fernet()


def encrypt_text(plain: str) -> str:
    return _fernet().encrypt(plain.encode("utf-8")).decode("ascii")


def decrypt_text(token: str) -> str:
    try:
        return _fernet().decrypt(token.encode("ascii")).decode("utf-8")
    except (InvalidToken, UnicodeDecodeError, ValueError) as exc:
        raise IMEncryptionError(
            "IM 密文解密失败（IM_ENCRYPTION_KEY 与密文不匹配或密文损坏）"
        ) from exc


def encrypt_json(payload: Any) -> str:
    return encrypt_text(json.dumps(payload, ensure_ascii=False, separators=(",", ":")))


def decrypt_json(token: str) -> Any:
    return json.loads(decrypt_text(token))


def secret_masked_hint(encrypted: str | None) -> bool:
    """只回答“是否已配置”，绝不返回密文/明文/前缀。"""
    return bool((encrypted or "").strip())


# ── 时间窗 / 常量时间比较 ───────────────────────────────────────────────


def parse_timestamp(value: str | None) -> int:
    try:
        timestamp = int(str(value))
    except (TypeError, ValueError) as exc:
        raise AuthenticationError("请求时间戳缺失或非法") from exc
    return timestamp


def check_timestamp(
    timestamp: int, *, tolerance: int | None = None, now: int | None = None
) -> None:
    window = int(settings.IM_TIMESTAMP_TOLERANCE_SECONDS) if tolerance is None else int(tolerance)
    current = int(time.time()) if now is None else int(now)
    if abs(current - timestamp) > max(0, window):
        raise AuthenticationError("请求时间戳超出允许窗口（疑似重放）")


def constant_time_equal(left: str, right: str) -> bool:
    """字符串常量时间比较（先编码，避免类型/长度异常泄露）。"""
    return hmac.compare_digest(str(left).encode("utf-8"), str(right).encode("utf-8"))


# ── 飞书（Lark）────────────────────────────────────────────────────────


def _aes_cbc_decrypt_pkcs7(key: bytes, ciphertext: bytes) -> bytes:
    """AES-CBC 解密并去 PKCS7 padding；key 必须 16/24/32 字节。"""
    if len(ciphertext) < 32 or len(ciphertext) % 16 != 0:
        raise AuthenticationError("加密事件格式非法（长度不足或非 16 字节对齐）")
    iv, body = ciphertext[:16], ciphertext[16:]
    decryptor = Cipher(algorithms.AES(key), modes.CBC(iv)).decryptor()
    padded = decryptor.update(body) + decryptor.finalize()
    unpadder = padding.PKCS7(128).unpadder()
    try:
        return unpadder.update(padded) + unpadder.finalize()
    except ValueError as exc:
        raise AuthenticationError("加密事件解密失败（padding 非法）") from exc


def feishu_decrypt(encrypt_key: str, encrypted: str) -> bytes:
    """飞书事件加密：base64(IV(16) + AES-256-CBC(PKCS7(json)))，key=SHA256(encrypt_key)。"""
    if not encrypt_key:
        raise AuthenticationError("飞书 Encrypt Key 未配置，无法解密事件")
    try:
        raw = base64.b64decode(encrypted, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise AuthenticationError("飞书加密事件不是合法 base64") from exc
    key = hashlib.sha256(encrypt_key.encode("utf-8")).digest()
    return _aes_cbc_decrypt_pkcs7(key, raw)


def feishu_signature(timestamp: str, nonce: str, encrypt_key: str, raw_body: bytes) -> str:
    """飞书签名：sha256(timestamp + nonce + encrypt_key + body) 的十六进制。"""
    return hashlib.sha256(
        timestamp.encode("utf-8") + nonce.encode("utf-8") + encrypt_key.encode("utf-8") + raw_body
    ).hexdigest()


def verify_feishu_signature(
    *,
    timestamp: str | None,
    nonce: str | None,
    signature: str | None,
    encrypt_key: str,
    raw_body: bytes,
) -> None:
    if not timestamp or not nonce or not signature:
        raise AuthenticationError("缺少飞书签名头（X-Lark-Request-*）")
    check_timestamp(parse_timestamp(timestamp))
    expected = feishu_signature(timestamp, nonce, encrypt_key, raw_body)
    if not constant_time_equal(expected, signature.strip().lower()):
        raise AuthenticationError("飞书签名校验失败")


# ── 钉钉（DingTalk）────────────────────────────────────────────────────


def _dingtalk_aes_key(app_secret: str) -> bytes:
    """钉钉回调解密 key：AppSecret 截断/补零到 32 字节（官方 SDK 口径）。"""
    raw = app_secret.encode("utf-8")
    return raw[:32].ljust(32, b"\x00")


def dingtalk_decrypt(app_secret: str, encrypted: str) -> bytes:
    """钉钉事件加密：base64(IV(16) + AES-CBC(PKCS7(json)))，key=AppSecret(32B)。"""
    if not app_secret:
        raise AuthenticationError("钉钉 AppSecret 未配置，无法解密事件")
    try:
        raw = base64.b64decode(encrypted, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise AuthenticationError("钉钉加密事件不是合法 base64") from exc
    return _aes_cbc_decrypt_pkcs7(_dingtalk_aes_key(app_secret), raw)


def dingtalk_signature(timestamp: str, secret: str) -> str:
    """钉钉签名：base64(HMAC-SHA256(key=secret, msg=f"{timestamp}\\n{secret}"))。"""
    digest = hmac.new(
        secret.encode("utf-8"), f"{timestamp}\n{secret}".encode(), hashlib.sha256
    ).digest()
    return base64.b64encode(digest).decode("ascii")


def verify_dingtalk_signature(
    *,
    timestamp: str | None,
    signature: str | None,
    secret: str,
    raw_body: bytes,
) -> None:
    del raw_body  # 钉钉签名只覆盖 timestamp+secret，不覆盖 body（官方协议如此）。
    if not timestamp or not signature:
        raise AuthenticationError("缺少钉钉签名头（timestamp/sign）")
    check_timestamp(parse_timestamp(timestamp))
    expected = dingtalk_signature(timestamp, secret)
    if not constant_time_equal(expected, signature.strip()):
        raise AuthenticationError("钉钉签名校验失败")


def _dingtalk_event_aes_key(encoding_aes_key: str) -> bytes:
    """官方事件订阅 AES key：base64decode(EncodingAESKey + padding)（32 字节）。"""
    raw = (encoding_aes_key or "").strip()
    if not raw:
        raise AuthenticationError("钉钉 EncodingAESKey 未配置")
    try:
        key = base64.b64decode(raw + "=" * (-len(raw) % 4), validate=True)
    except (binascii.Error, ValueError) as exc:
        raise AuthenticationError("钉钉 EncodingAESKey 不是合法 base64") from exc
    if len(key) != 32:
        raise AuthenticationError("钉钉 EncodingAESKey 解码后必须为 32 字节")
    return key


def dingtalk_event_decrypt(encoding_aes_key: str, encrypted: str) -> bytes:
    """官方事件订阅解密：AES-256-CBC，IV=key 前 16B，明文含 random/len/owner。

    明文结构：``random(16) + len(4, 大端) + msg + owner_key``；padding 按 32 字节
    块（钉钉协议），与飞书/通用 PKCS7(16) 不同。
    """
    key = _dingtalk_event_aes_key(encoding_aes_key)
    try:
        raw = base64.b64decode(encrypted, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise AuthenticationError("钉钉加密事件不是合法 base64") from exc
    if len(raw) < 32 or len(raw) % 16 != 0:
        raise AuthenticationError("钉钉加密事件长度非法")
    decryptor = Cipher(algorithms.AES(key), modes.CBC(key[:16])).decryptor()
    padded = decryptor.update(raw) + decryptor.finalize()
    pad = padded[-1]
    if pad < 1 or pad > 32 or pad > len(padded):
        raise AuthenticationError("钉钉加密事件 padding 非法")
    content = padded[:-pad]
    if len(content) < 20:
        raise AuthenticationError("钉钉加密事件长度不足")
    length = struct.unpack(">I", content[16:20])[0]
    if 20 + length > len(content):
        raise AuthenticationError("钉钉加密事件长度字段非法")
    return content[20 : 20 + length]


def dingtalk_event_encrypt(encoding_aes_key: str, message: str, owner_key: str = "") -> str:
    """官方事件订阅加密（响应 challenge 用）：random+len+msg+owner，32B 块 padding。"""
    key = _dingtalk_event_aes_key(encoding_aes_key)
    body = message.encode("utf-8")
    plain = os.urandom(16) + struct.pack(">I", len(body)) + body + (owner_key or "").encode("utf-8")
    pad = 32 - (len(plain) % 32)
    plain += bytes([pad]) * pad
    encryptor = Cipher(algorithms.AES(key), modes.CBC(key[:16])).encryptor()
    return base64.b64encode(encryptor.update(plain) + encryptor.finalize()).decode("ascii")


def dingtalk_event_signature(token: str, timestamp: str, nonce: str, encrypted: str) -> str:
    """官方事件订阅签名：sha1(sorted([token,timestamp,nonce,encrypt]).join(''))。"""
    # 钉钉官方事件订阅签名协议固定使用 SHA-1（token/timestamp/nonce/encrypt
    # 排序拼接），只做报文完整性校验，不是密码学安全用途；usedforsecurity=False
    # 同时满足 Bandit B324。
    return hashlib.sha1(  # codeql[py/weak-sensitive-data-hashing] 协议固定 SHA-1，仅报文完整性
        "".join(sorted([token, timestamp, nonce, encrypted])).encode("utf-8"),
        usedforsecurity=False,
    ).hexdigest()


def _normalize_epoch_seconds(value: str | None) -> int:
    """钉钉时间戳可能是秒或毫秒；统一到秒后做 ±300s 校验。"""
    timestamp = parse_timestamp(value)
    return timestamp // 1000 if timestamp > 10**12 else timestamp


def verify_dingtalk_event_signature(
    *,
    token: str,
    timestamp: str | None,
    nonce: str | None,
    signature: str | None,
    encrypted: str,
) -> None:
    if not token or not timestamp or not nonce or not signature:
        raise AuthenticationError("缺少钉钉事件订阅签名参数（token/timestamp/nonce/signature）")
    check_timestamp(_normalize_epoch_seconds(timestamp))
    expected = dingtalk_event_signature(token, timestamp, nonce, encrypted)
    if not constant_time_equal(expected, signature.strip().lower()):
        raise AuthenticationError("钉钉事件签名校验失败")


# ── Slack ──────────────────────────────────────────────────────────────


def slack_signature(signing_secret: str, timestamp: str, raw_body: bytes) -> str:
    """Slack 签名：``v0=`` + hex(HMAC-SHA256(signing_secret, ``v0:{ts}:{body}``))。"""
    base = f"v0:{timestamp}:".encode() + raw_body
    digest = hmac.new(signing_secret.encode("utf-8"), base, hashlib.sha256).hexdigest()
    return f"v0={digest}"


def verify_slack_signature(
    *,
    timestamp: str | None,
    signature: str | None,
    signing_secret: str,
    raw_body: bytes,
) -> None:
    if not timestamp or not signature:
        raise AuthenticationError("缺少 Slack 签名头（X-Slack-Request-*）")
    check_timestamp(parse_timestamp(timestamp))
    expected = slack_signature(signing_secret, timestamp, raw_body)
    if not constant_time_equal(expected, signature.strip()):
        raise AuthenticationError("Slack 签名校验失败")


# ── body 上限 ──────────────────────────────────────────────────────────


def _declared_content_length(request: Any) -> int | None:
    raw = request.headers.get("content-length")
    if raw is None:
        return None
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return None
    return value if value >= 0 else None


async def read_body_with_limit(request: Any, limit: int) -> bytes:
    """Content-Length 预检（超限不读 stream）+ chunked 累计读取。"""
    declared = _declared_content_length(request)
    if declared is not None and declared > limit:
        raise PayloadTooLargeError(detail={"max_body_bytes": limit, "received_bytes": declared})
    chunks: list[bytes] = []
    total = 0
    async for chunk in request.stream():
        total += len(chunk)
        if total > limit:
            raise PayloadTooLargeError(detail={"max_body_bytes": limit, "received_bytes": total})
        chunks.append(chunk)
    return b"".join(chunks)


# ── 幂等 / 重放 nonce（Redis 快路径；DB 唯一约束是最终仲裁）────────────


async def mark_idempotency_in_redis(channel_id: str, event_id: str) -> bool | None:
    key = f"{IDEMPOTENCY_KEY_PREFIX}{channel_id}:{event_id}"
    try:
        if not redis_client:
            raise RuntimeError("Redis 未初始化")
        created = await redis_client.set(key, "1", nx=True, ex=IDEMPOTENCY_TTL_SECONDS)
        return bool(created)
    except Exception as exc:  # noqa: BLE001 — 降级是显式策略
        logger.warning(
            "IM 幂等 Redis 不可用，降级为 DB 唯一约束（channel=%s）: %s",
            log_safe(channel_id),
            log_safe(exc),
        )
        return None


async def reject_replayed_nonce(scope: str, nonce: str | None) -> None:
    """签名 nonce 一次性校验；Redis 不可用时降级为仅时间窗 + event_id 幂等。

    Redis 明确返回“已见过”时抛 401（重放）；Redis 不可用时放行（DB event_id
    唯一约束仍会拒绝重复业务事件）。
    """
    if not nonce:
        return
    key = f"{NONCE_KEY_PREFIX}{scope}:{nonce}"
    try:
        if not redis_client:
            return
        created = await redis_client.set(key, "1", nx=True, ex=NONCE_TTL_SECONDS)
        if not created:
            raise AuthenticationError("请求 nonce 已使用（疑似重放）")
    except AuthenticationError:
        raise
    except Exception as exc:  # noqa: BLE001
        logger.warning("IM nonce Redis 不可用，跳过一次性校验: %s", log_safe(exc))


# ── 限流（channel + IP；先于验签）───────────────────────────────────────


async def enforce_rate_limit(channel_id: str, client_ip: str) -> None:
    limit = max(1, int(settings.IM_RATE_LIMIT_PER_MINUTE))
    now = int(time.time())
    window = now // 60
    key = f"{RATE_LIMIT_KEY_PREFIX}{channel_id}:{client_ip}:{window}"

    count: int | None = None
    try:
        if redis_client:
            count = int(await redis_client.incr(key))
            if count == 1:
                await redis_client.expire(key, 130)
    except Exception as exc:  # noqa: BLE001 — 降级是显式策略
        logger.warning("IM 限流 Redis 不可用，降级为进程内计数: %s", log_safe(exc))
        count = None

    if count is None:
        current = _memory_rate.get(key)
        if current is not None and current[0] == window:
            count = current[1] + 1
        else:
            count = 1
        _memory_rate[key] = (window, count)
        if len(_memory_rate) > 4096:
            _memory_rate.clear()

    if count > limit:
        retry_after = max(1, 60 - (now % 60))
        raise RateLimitError(detail={"max_per_minute": limit, "retry_after": retry_after})


# ── 脱敏（审批通知 / 审计 / 日志）───────────────────────────────────────


def _redact_value(value: Any, depth: int = 0) -> Any:
    if depth > 4:
        return "…"
    if isinstance(value, dict):
        redacted: dict[str, Any] = {}
        for key, item in value.items():
            key_text = str(key)
            if _SENSITIVE_KEY_RE.search(key_text):
                redacted[key_text] = "[REDACTED]"
            else:
                redacted[key_text] = _redact_value(item, depth + 1)
        return redacted
    if isinstance(value, list):
        return [_redact_value(item, depth + 1) for item in value[:10]]
    if isinstance(value, str):
        return value if len(value) <= 120 else value[:117] + "…"
    return value


def redact_args(args: Mapping[str, Any] | None, *, max_chars: int = 500) -> str:
    """工具参数脱敏摘要：敏感 key 值打码、长串截断、总长有界。"""
    try:
        text = json.dumps(_redact_value(dict(args or {})), ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        text = "{}"
    if len(text) > max_chars:
        text = text[: max_chars - 1] + "…"
    return text


def sanitize_error_text(exc: BaseException | str, *, max_len: int = 200) -> str:
    """错误摘要：只保留异常类名/稳定文案，去掉可能的正文/密钥。"""
    if isinstance(exc, BaseException):
        raw = f"{type(exc).__name__}"
    else:
        raw = str(exc)
    # 控制字符归一化，防止日志注入。
    raw = unicodedata.normalize("NFKC", raw)
    raw = re.sub(r"[\x00-\x1f\x7f]", " ", raw).strip()
    return raw[:max_len]


def bounded_reply_text(text: str, *, max_len: int = 12000) -> str:
    """回复正文上限（provider 消息长度限制 + 防超长落库）。"""
    text = text or ""
    return text if len(text) <= max_len else text[: max_len - 1] + "…"

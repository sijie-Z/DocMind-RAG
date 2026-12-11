"""TOTP（RFC 6238）纯函数实现（批次六十八）。

不引入第三方依赖：HMAC-SHA1 + 动态截断与 pyotp/Google Authenticator 兼容。
所有函数无 I/O，便于用固定时间戳做确定性测试。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
import struct
from urllib.parse import quote

DEFAULT_DIGITS = 6
DEFAULT_PERIOD = 30
DEFAULT_WINDOW = 1


def generate_secret(num_bytes: int = 20) -> str:
    """生成 Base32 TOTP secret（160-bit，Google Authenticator 兼容）。"""
    return base64.b32encode(secrets.token_bytes(num_bytes)).decode("ascii").rstrip("=")


def normalize_code(code: str | int | None) -> str:
    """归一化用户输入：去空白/连字符，仅保留数字。"""
    if code is None:
        return ""
    return "".join(ch for ch in str(code) if ch.isdigit())


def _decode_secret(secret: str) -> bytes:
    normalized = "".join(secret.split()).upper().rstrip("=")
    padding = "=" * ((8 - len(normalized) % 8) % 8)
    try:
        return base64.b32decode(normalized + padding, casefold=True)
    except Exception as exc:  # noqa: BLE001 - 非法 secret 一律 ValueError
        raise ValueError("invalid TOTP secret") from exc


def time_step(at_time: float | int, period: int = DEFAULT_PERIOD) -> int:
    """UNIX 时间戳 → TOTP 步进。"""
    return int(at_time) // int(period)


def code_at_step(secret: str, step: int, digits: int = DEFAULT_DIGITS) -> str:
    """指定步进的 TOTP 码（RFC 4226 动态截断）。"""
    key = _decode_secret(secret)
    digest = hmac.new(key, struct.pack(">Q", int(step)), hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    binary = struct.unpack(">I", digest[offset : offset + 4])[0] & 0x7FFFFFFF
    return f"{binary % (10 ** int(digits)):0{int(digits)}d}"


def code_at(
    secret: str, at_time: float | int, *, digits: int = DEFAULT_DIGITS, period: int = DEFAULT_PERIOD
) -> str:
    """指定时间点的 TOTP 码。"""
    return code_at_step(secret, time_step(at_time, period), digits)


def verify_code(
    secret: str,
    code: str | int | None,
    *,
    at_time: float | int,
    window: int = DEFAULT_WINDOW,
    digits: int = DEFAULT_DIGITS,
    period: int = DEFAULT_PERIOD,
) -> int | None:
    """验证 TOTP；命中返回**匹配的步进**（用于重放判定），否则 None。

    ``window=1`` 表示允许 ±1 个步进（共 3 个窗口）。比较使用
    ``hmac.compare_digest`` 消除时序侧信道。
    """
    candidate = normalize_code(code)
    if len(candidate) != int(digits):
        return None
    current = time_step(at_time, period)
    matched: int | None = None
    for delta in range(-int(window), int(window) + 1):
        step = current + delta
        if step < 0:
            continue
        expected = code_at_step(secret, step, digits)
        # 不提前 break：遍历完整窗口，避免用响应时间推断命中的 delta。
        if hmac.compare_digest(expected, candidate):
            matched = step
    return matched


def build_otpauth_uri(
    secret: str,
    account_name: str,
    *,
    issuer: str = "DocMind",
    digits: int = DEFAULT_DIGITS,
    period: int = DEFAULT_PERIOD,
) -> str:
    """生成 otpauth:// URI（供前端渲染二维码）。"""
    label = quote(f"{issuer}:{account_name}", safe="")
    params = [
        ("secret", secret),
        ("issuer", issuer),
        ("algorithm", "SHA1"),
        ("digits", str(int(digits))),
        ("period", str(int(period))),
    ]
    query = "&".join(f"{key}={quote(value, safe='')}" for key, value in params)
    return f"otpauth://totp/{label}?{query}"

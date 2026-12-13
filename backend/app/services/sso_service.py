"""企业 SSO（OIDC BFF MVP，批次十九）服务。

安全边界（本模块是唯一实现点，端点层只做映射）：

- **BFF 授权码 + PKCE(S256)**：SPA 永不接触 client secret 或授权码；后端用
  固定 ``PUBLIC_BASE_URL`` 拼 redirect_uri，绝不信任请求 Host 头。
- **state / nonce / verifier 一次性**：state 与 PKCE verifier 存 Redis（10 分钟），
  回调侧用 ``GETDEL`` 原子消费；浏览器还要持有 HttpOnly/SameSite=Lax cookie，
  两者必须同时匹配（登录 CSRF 防护）。
- **ID token 验签**：alg 白名单仅 RS256/ES256（显式拒绝 none/HS256），JWKS
  按 kid 选取，unknown kid 触发**限速**强制刷新（30 秒一次）；校验 iss / aud /
  azp / nonce / exp / sub。
- **出站 SSRF 防护**：所有 IdP URL 必须 HTTPS、无 userinfo/查询串/fragment；
  字面量与 DNS 解析结果都拒绝私网/环回/链路本地/保留/组播/云元数据地址；
  httpx 不跟随重定向（3xx 一律拒绝）；响应有字节上限与超时。
- **JIT 最小权限**：仅在 ``email_verified`` 且邮箱域名命中配置域名时开户；
  ``(config_id, sub)`` 已绑定则复用同一用户；邮箱冲突**不自动链接**（拒绝，
  交管理员处理）；新建用户随机密码、``role=user``、``is_superuser=False``、
  只加入配置组织；IdP 的 role/group/is_superuser claim 一律不产生平台权限。
- **角色映射（批次二十一，可选）**：配置了非空 ``group_role_mapping`` 时，按
  ID token 的角色 claim（数组或字符串）把用户映射为该组织的 ``org_admin`` 或
  ``user``；命中多个取最高，未命中显式降为 ``user``；映射为空时保持批次十九
  行为。任何情况下都不写 ``users.is_superuser``。
- **RP-initiated logout（批次二十一）**：本地 token 撤销完成后，按配置与
  discovery 生成安全的 IdP ``end_session_endpoint`` 跳转 URL；端点必须 HTTPS、
  非私网/元数据且无 userinfo/查询串/fragment，任何错误只返回 null，绝不影响
  本地登出。
- **secret 写-only**：Fernet 加密入库；本模块任何异常/日志/repr 都不含明文或
  密文；GET 接口只返回 ``client_secret_set`` 布尔。
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import secrets
import socket
import time
from dataclasses import dataclass
from typing import Any
from urllib.parse import unquote, urlencode, urlsplit

import httpx
import jwt
from cryptography.fernet import Fernet, InvalidToken
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.log_safety import log_safe
from app.core.outbound_url import (
    DEV_HOSTS,
    OutboundUrlError,
    is_disallowed_ip,
    normalize_issuer,
    parse_outbound_url,
)
from app.core.redis import RedisTools, redis_client
from app.exceptions import RateLimitError
from app.models.organization import user_organization
from app.models.rbac import ORG_ADMIN_ROLE_NAME, Role, user_organization_role_association
from app.models.sso import (
    SSO_ROLE_ORG_ADMIN,
    SSO_ROLE_USER,
    SSO_ROLE_VALUES,
    OrganizationSsoConfig,
    OrganizationSsoDomain,
    UserSsoIdentity,
)
from app.models.user import User
from app.services.auth_service import auth_service
from app.services.permission_service import permission_service

logger = logging.getLogger(__name__)

# ── 常量 ──────────────────────────────────────────────────────────────

STATE_KEY_PREFIX = "sso:state:"
CODE_KEY_PREFIX = "sso:code:"
RATE_KEY_PREFIX = "sso:rl:"
STATE_TTL_SECONDS = 600
CODE_TTL_SECONDS = 60
STATE_COOKIE_NAME = "docmind_sso_state"
# 一次性前端 code 的浏览器绑定 cookie：攻击者把回调 URL 转发给受害者时，
# 受害者浏览器没有这个 cookie，exchange 必然失败（防 login CSRF / 预劫持）。
EXCHANGE_COOKIE_NAME = "docmind_sso_exchange"
STATE_COOKIE_PATH = "/api/v1/auth/sso"
DISCOVERY_CACHE_TTL_SECONDS = 600
JWKS_CACHE_TTL_SECONDS = 600
JWKS_FORCE_REFRESH_MIN_SECONDS = 30
ALLOWED_ALGORITHMS = ("RS256", "ES256")
MAX_DISCOVERY_BYTES = 256 * 1024
MAX_TOKEN_BYTES = 64 * 1024
HTTP_TIMEOUT_SECONDS = 10.0
HTTP_CONNECT_TIMEOUT_SECONDS = 5.0
RATE_LIMIT_PER_MINUTE = 30
# 角色映射：写入口由 schema 限制；读入口对历史/损坏数据做同样的上限防御。
ROLE_MAPPING_MAX_ENTRIES = 100
ROLE_GROUP_MAX_LENGTH = 128
DEFAULT_ROLE_CLAIM = "groups"

# 测试注入点：httpx.MockTransport 替换真实网络；None = 真实网络。
HTTP_TRANSPORT: httpx.AsyncBaseTransport | None = None

_DISCOVERY_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}
_JWKS_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}
_JWKS_FORCED_AT: dict[str, float] = {}
_RATE_BUCKETS: dict[str, tuple[int, int]] = {}
_MAX_BUCKET_KEYS = 4096

_EMAIL_RE = re.compile(r"^[^@\s]+@([^@\s]+)$")
_DOMAIN_RE = re.compile(r"^(?=.{1,255}$)(?!-)[a-z0-9-]{1,63}(?<!-)(\.(?!-)[a-z0-9-]{1,63}(?<!-))+$")


# ── 异常（端点层映射为 HTTP；消息不含外部输入以外的敏感值）────────────


class SsoError(Exception):
    """SSO 领域错误基类；``code`` 是可安全下发前端的固定枚举。"""

    code = "sso_error"

    def __init__(self, code: str | None = None, *, detail: str | None = None) -> None:
        self.code = code or self.code
        self.detail = detail
        super().__init__(self.code)


class SsoNotFoundError(SsoError):
    """组织无配置或配置未启用（公开端点按 404 处理，不泄露组织是否存在）。"""

    code = "sso_not_configured"


class SsoConfigError(SsoError):
    """服务端配置/密钥不可用（fail-closed，映射 503，绝不降级放行）。"""

    code = "sso_misconfigured"


class SsoValidationError(SsoError):
    """调用方输入非法（issuer/return_to/域名等），映射 400。"""

    code = "sso_invalid_request"


class SsoUnavailableError(SsoError):
    """Redis/IdP 暂不可用（映射 503/502）。"""

    code = "sso_unavailable"


class SsoAuthError(SsoError):
    """认证断言失败（state/nonce/签名/aud/azp/exp/域名/邮箱冲突等）。"""

    code = "sso_auth_failed"


@dataclass(frozen=True)
class SsoState:
    org_id: int
    config_id: int
    nonce: str
    code_verifier: str
    return_to: str | None


@dataclass(frozen=True)
class RoleMappingOutcome:
    """一次角色映射的结果（只含组织角色，绝不含平台超管）。"""

    old_role: str
    new_role: str
    changed: bool


# ── 基础开关与加密 ───────────────────────────────────────────────────


def is_enabled() -> bool:
    """全局开关 + 密钥可用性；任一不满足即视为关闭（fail-closed）。"""
    return bool(getattr(settings, "SSO_ENABLED", False))


_fernet_cache: dict[str, Fernet] = {}


def _fernet() -> Fernet:
    key = (getattr(settings, "SSO_ENCRYPTION_KEY", "") or "").strip()
    if not key:
        raise SsoConfigError(detail="SSO_ENCRYPTION_KEY missing")
    cached = _fernet_cache.get(key)
    if cached is not None:
        return cached
    try:
        fernet = Fernet(key.encode("utf-8"))
    except Exception as exc:  # noqa: BLE001 - 非法 key 一律 fail-closed
        raise SsoConfigError(detail="invalid SSO_ENCRYPTION_KEY") from exc
    _fernet_cache[key] = fernet
    return fernet


def encrypt_secret(plaintext: str) -> str:
    """Fernet 加密 client secret；明文只在内存短暂存在。"""
    if not plaintext:
        raise SsoValidationError("client_secret_required")
    return _fernet().encrypt(plaintext.encode("utf-8")).decode("ascii")


def decrypt_secret(ciphertext: str) -> str:
    """解密 client secret；密文损坏/密钥不匹配一律 fail-closed。"""
    try:
        return _fernet().decrypt(ciphertext.encode("ascii")).decode("utf-8")
    except (InvalidToken, ValueError, UnicodeError) as exc:
        raise SsoConfigError(detail="client secret cannot be decrypted") from exc


# ── URL / 出站防护 ───────────────────────────────────────────────────


async def _resolve_host_ips(host: str, port: int = 443) -> list[str]:
    """DNS 解析（测试可 monkeypatch）；解析失败按不可达处理。"""
    try:
        infos = await asyncio.to_thread(socket.getaddrinfo, host, port, 0, socket.SOCK_STREAM)
    except (socket.gaierror, OSError) as exc:
        raise SsoValidationError("issuer_unresolvable", detail=str(exc)) from exc
    ips: list[str] = []
    for info in infos:
        address = info[4][0]
        if address not in ips:
            ips.append(address)
    if not ips:
        raise SsoValidationError("issuer_unresolvable")
    return ips


async def _assert_public_host(host: str, port: int = 443) -> None:
    """拒绝私网/环回/链路本地/保留/元数据地址（解析后逐个检查）。

    localhost 例外只在显式 ``SSO_ALLOW_LOCALHOST=true``（本地测试）时生效；
    生产默认任何私网/回环地址都拒绝。
    """
    if host in DEV_HOSTS and bool(getattr(settings, "SSO_ALLOW_LOCALHOST", False)):
        return
    for address in await _resolve_host_ips(host, port):
        if is_disallowed_ip(address):
            raise SsoValidationError("issuer_private_address", detail=address)


async def validate_issuer_for_config(issuer: str) -> str:
    """管理面保存 issuer 时的完整校验（HTTPS/无 userinfo/SSRF/allowlist）。"""
    allow_localhost = bool(getattr(settings, "SSO_ALLOW_LOCALHOST", False))
    try:
        normalized = normalize_issuer(issuer, allow_localhost_http=allow_localhost)
        parsed = parse_outbound_url(normalized, allow_localhost_http=allow_localhost)
    except OutboundUrlError as exc:
        raise SsoValidationError("issuer_invalid", detail=str(exc)) from exc

    allowed = allowed_issuers()
    if allowed and normalized not in allowed:
        raise SsoValidationError("issuer_not_allowed")
    await _assert_public_host(parsed.host, parsed.port)
    return normalized


def allowed_issuers() -> set[str]:
    """解析全局 issuer allowlist；非法条目 fail-closed。"""
    raw = (getattr(settings, "SSO_ALLOWED_ISSUERS", "") or "").strip()
    if not raw:
        return set()
    result: set[str] = set()
    for item in raw.split(","):
        item = item.strip()
        if not item:
            continue
        try:
            result.add(normalize_issuer(item))
        except OutboundUrlError as exc:
            raise SsoConfigError(detail="invalid SSO_ALLOWED_ISSUERS entry") from exc
    return result


async def validate_outbound_url(url: str) -> str:
    """运行期外呼前校验：HTTPS + 无 userinfo + 非私网/元数据。"""
    allow_localhost = bool(getattr(settings, "SSO_ALLOW_LOCALHOST", False))
    try:
        parsed = parse_outbound_url(url, allow_localhost_http=allow_localhost)
    except OutboundUrlError as exc:
        raise SsoValidationError("endpoint_invalid", detail=str(exc)) from exc
    await _assert_public_host(parsed.host, parsed.port)
    return url


# ── 出站 HTTP（无重定向、超时、大小上限）────────────────────────────


def _new_client() -> httpx.AsyncClient:
    return httpx.AsyncClient(
        timeout=httpx.Timeout(HTTP_TIMEOUT_SECONDS, connect=HTTP_CONNECT_TIMEOUT_SECONDS),
        follow_redirects=False,
        transport=HTTP_TRANSPORT,
    )


def _check_size(resp: httpx.Response, max_bytes: int) -> None:
    declared = resp.headers.get("content-length")
    if declared is not None:
        try:
            if int(declared) > max_bytes:
                raise SsoUnavailableError("response_too_large")
        except ValueError:
            pass
    if len(resp.content) > max_bytes:
        raise SsoUnavailableError("response_too_large")


async def _get_json(url: str, *, max_bytes: int) -> dict[str, Any]:
    await validate_outbound_url(url)
    try:
        async with _new_client() as client:
            resp = await client.get(url, headers={"Accept": "application/json"})
    except httpx.HTTPError as exc:
        raise SsoUnavailableError("idp_unreachable", detail=type(exc).__name__) from exc
    if 300 <= resp.status_code < 400:
        raise SsoUnavailableError("idp_redirect_rejected")
    if resp.status_code != 200:
        raise SsoUnavailableError("idp_http_error", detail=str(resp.status_code))
    _check_size(resp, max_bytes)
    try:
        data = resp.json()
    except ValueError as exc:
        raise SsoUnavailableError("idp_invalid_json") from exc
    if not isinstance(data, dict):
        raise SsoUnavailableError("idp_invalid_json")
    return data


async def _post_form_json(url: str, payload: dict[str, str], *, max_bytes: int) -> dict[str, Any]:
    await validate_outbound_url(url)
    try:
        async with _new_client() as client:
            resp = await client.post(
                url,
                data=payload,
                headers={"Accept": "application/json"},
            )
    except httpx.HTTPError as exc:
        raise SsoUnavailableError("idp_unreachable", detail=type(exc).__name__) from exc
    if 300 <= resp.status_code < 400:
        raise SsoUnavailableError("idp_redirect_rejected")
    if resp.status_code != 200:
        # 不把 IdP 响应体带进异常/日志：可能含 token 或内部错误细节。
        raise SsoAuthError("token_exchange_failed", detail=str(resp.status_code))
    _check_size(resp, max_bytes)
    try:
        data = resp.json()
    except ValueError as exc:
        raise SsoUnavailableError("idp_invalid_json") from exc
    if not isinstance(data, dict):
        raise SsoUnavailableError("idp_invalid_json")
    return data


# ── Discovery / JWKS ────────────────────────────────────────────────


def _norm_issuer(value: str) -> str:
    return (value or "").strip().rstrip("/")


async def discover(issuer: str) -> dict[str, Any]:
    """拉取并缓存 OIDC discovery；issuer 必须与配置完全一致。"""
    key = _norm_issuer(issuer)
    # allowlist 在运行期同样生效：配置保存后收紧 allowlist 也必须立刻阻断。
    allowed = allowed_issuers()
    if allowed and key not in allowed:
        raise SsoConfigError("issuer_not_allowed")
    cached = _DISCOVERY_CACHE.get(key)
    if cached and cached[0] > time.monotonic():
        return cached[1]

    url = f"{key}/.well-known/openid-configuration"
    data = await _get_json(url, max_bytes=MAX_DISCOVERY_BYTES)
    if _norm_issuer(str(data.get("issuer") or "")) != key:
        raise SsoConfigError("issuer_mismatch")

    endpoints: dict[str, str] = {}
    for field in ("authorization_endpoint", "token_endpoint", "jwks_uri"):
        value = data.get(field)
        if not isinstance(value, str) or not value.strip():
            raise SsoConfigError(f"discovery_missing_{field}")
        endpoints[field] = value.strip()
        await validate_outbound_url(value)

    methods = data.get("code_challenge_methods_supported")
    if isinstance(methods, list) and "S256" not in methods:
        raise SsoConfigError("pkce_s256_not_supported")

    _DISCOVERY_CACHE[key] = (time.monotonic() + DISCOVERY_CACHE_TTL_SECONDS, data)
    return data


def _find_jwk(jwks: dict[str, Any], kid: str) -> Any | None:
    for jwk in jwks.get("keys") or []:
        if not isinstance(jwk, dict) or jwk.get("kid") != kid:
            continue
        if jwk.get("kty") not in {"RSA", "EC"}:
            continue
        try:
            return jwt.PyJWK(jwk).key
        except jwt.PyJWTError:
            return None
    return None


async def _fetch_jwks(jwks_uri: str, *, force: bool) -> dict[str, Any]:
    now = time.monotonic()
    cached = _JWKS_CACHE.get(jwks_uri)
    if cached and not force and cached[0] > now:
        return cached[1]
    data = await _get_json(jwks_uri, max_bytes=MAX_DISCOVERY_BYTES)
    _JWKS_CACHE[jwks_uri] = (now + JWKS_CACHE_TTL_SECONDS, data)
    return data


async def _key_for_kid(jwks_uri: str, kid: str) -> Any:
    key = _find_jwk(await _fetch_jwks(jwks_uri, force=False), kid)
    if key is not None:
        return key
    # unknown kid：限速强制刷新一次（防攻击者用随机 kid 打爆 IdP）。
    now = time.monotonic()
    if now - _JWKS_FORCED_AT.get(jwks_uri, 0.0) < JWKS_FORCE_REFRESH_MIN_SECONDS:
        raise SsoAuthError("unknown_kid")
    _JWKS_FORCED_AT[jwks_uri] = now
    key = _find_jwk(await _fetch_jwks(jwks_uri, force=True), kid)
    if key is None:
        raise SsoAuthError("unknown_kid")
    return key


def _token_header(id_token: str) -> dict[str, Any]:
    try:
        header = jwt.get_unverified_header(id_token)
    except jwt.PyJWTError as exc:
        raise SsoAuthError("token_malformed") from exc
    alg = header.get("alg")
    if alg not in ALLOWED_ALGORITHMS:
        # 显式拒绝 none / HS256：绝不让 IdP 用共享密钥或空签名伪造 ID token。
        raise SsoAuthError("algorithm_not_allowed")
    kid = header.get("kid")
    if not isinstance(kid, str) or not kid:
        raise SsoAuthError("missing_kid")
    return header


async def verify_id_token(
    id_token: str,
    *,
    config: OrganizationSsoConfig,
    nonce: str,
    jwks_uri: str,
) -> dict[str, Any]:
    """校验 ID token 并返回 claims；任一断言失败均拒绝。"""
    header = _token_header(id_token)
    key = await _key_for_kid(jwks_uri, header["kid"])
    try:
        claims = jwt.decode(
            id_token,
            key=key,
            algorithms=list(ALLOWED_ALGORITHMS),
            audience=config.client_id,
            options={
                "require": ["exp", "iat", "sub"],
                "verify_signature": True,
                "verify_exp": True,
                "verify_aud": True,
            },
        )
    except jwt.ExpiredSignatureError as exc:
        raise SsoAuthError("token_expired") from exc
    except jwt.InvalidAudienceError as exc:
        raise SsoAuthError("audience_invalid") from exc
    except jwt.PyJWTError as exc:
        raise SsoAuthError("signature_invalid") from exc

    if _norm_issuer(str(claims.get("iss") or "")) != _norm_issuer(config.issuer):
        raise SsoAuthError("issuer_invalid")

    aud = claims.get("aud")
    audiences = aud if isinstance(aud, list) else [aud]
    audiences = [item for item in audiences if isinstance(item, str)]
    if config.client_id not in audiences:
        raise SsoAuthError("audience_invalid")
    azp = claims.get("azp")
    if azp is not None and azp != config.client_id:
        raise SsoAuthError("azp_invalid")
    if len(audiences) > 1 and not azp:
        # OIDC Core 3.1.3.7：多受众时 azp 必须存在且等于 client_id。
        raise SsoAuthError("azp_required")

    expected_nonce = nonce.encode("utf-8")
    actual_nonce = claims.get("nonce")
    if not isinstance(actual_nonce, str) or not secrets.compare_digest(
        actual_nonce.encode("utf-8"), expected_nonce
    ):
        raise SsoAuthError("nonce_invalid")

    subject = claims.get("sub")
    if not isinstance(subject, str) or not subject.strip():
        raise SsoAuthError("subject_invalid")
    return claims


# ── PKCE / state / 一次性前端 code ───────────────────────────────────


def make_pkce_pair() -> tuple[str, str]:
    """返回 ``(verifier, challenge)``；RFC 7636 S256。"""
    import base64
    import hashlib

    verifier = secrets.token_urlsafe(48)
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return verifier, challenge


def new_state_token() -> str:
    return secrets.token_urlsafe(32)


def new_nonce() -> str:
    return secrets.token_urlsafe(32)


async def store_state(state: SsoState, state_token: str) -> None:
    payload = json.dumps(
        {
            "org_id": state.org_id,
            "config_id": state.config_id,
            "nonce": state.nonce,
            "code_verifier": state.code_verifier,
            "return_to": state.return_to,
        },
        separators=(",", ":"),
    )
    try:
        await RedisTools.set_cache(
            f"{STATE_KEY_PREFIX}{state_token}", payload, expire=STATE_TTL_SECONDS
        )
    except Exception as exc:  # noqa: BLE001 - 一次性状态写不进去必须 fail-closed
        raise SsoUnavailableError("state_store_unavailable") from exc


async def consume_state(state_token: str) -> SsoState:
    """原子消费 state；不存在/已消费/格式非法一律拒绝。"""
    try:
        raw = await RedisTools.getdel(f"{STATE_KEY_PREFIX}{state_token}")
    except Exception as exc:  # noqa: BLE001
        raise SsoUnavailableError("state_store_unavailable") from exc
    if not raw:
        raise SsoAuthError("state_invalid")
    try:
        data = json.loads(raw)
        state = SsoState(
            org_id=int(data["org_id"]),
            config_id=int(data["config_id"]),
            nonce=str(data["nonce"]),
            code_verifier=str(data["code_verifier"]),
            return_to=data.get("return_to") if isinstance(data.get("return_to"), str) else None,
        )
    except (ValueError, KeyError, TypeError) as exc:
        raise SsoAuthError("state_invalid") from exc
    if not state.nonce or not state.code_verifier:
        raise SsoAuthError("state_invalid")
    return state


async def store_frontend_code(user_id: int, return_to: str | None) -> tuple[str, str]:
    """签发一次性前端 code + 浏览器绑定值（token 绝不进 URL）；60 秒 TTL。

    返回 ``(code, binding)``；binding 由回调响应写入 HttpOnly cookie，exchange
    时必须原样带回——只拿到 code 的第三方无法完成兑换。
    """
    code = secrets.token_urlsafe(32)
    binding = secrets.token_urlsafe(32)
    payload = json.dumps(
        {"user_id": user_id, "return_to": return_to, "binding": binding},
        separators=(",", ":"),
    )
    try:
        await RedisTools.set_cache(f"{CODE_KEY_PREFIX}{code}", payload, expire=CODE_TTL_SECONDS)
    except Exception as exc:  # noqa: BLE001
        raise SsoUnavailableError("code_store_unavailable") from exc
    return code, binding


async def consume_frontend_code(code: str) -> tuple[int, str | None, str]:
    """原子消费前端 code；返回 ``(user_id, return_to, binding)``。"""
    try:
        raw = await RedisTools.getdel(f"{CODE_KEY_PREFIX}{code}")
    except Exception as exc:  # noqa: BLE001
        raise SsoUnavailableError("code_store_unavailable") from exc
    if not raw:
        raise SsoAuthError("code_invalid")
    return _parse_frontend_code(raw)


async def peek_frontend_code(code: str) -> tuple[int, str | None, str]:
    """非破坏性读取前端 code（批次七十五 H-01）。

    MFA 用户的 exchange 分两步：第一次请求没有 TOTP/恢复码时只能返回
    ``MFA_REQUIRED`` 挑战，**不能**消费一次性 code——否则客户端拿到挑战后
    无法带验证码重试，等于把 MFA 用户锁死在 SSO 之外。真正消费发生在
    MFA 校验通过之后（仍走原子的 GETDEL）。
    """
    try:
        raw = await RedisTools.get_cache(f"{CODE_KEY_PREFIX}{code}")
    except Exception as exc:  # noqa: BLE001
        raise SsoUnavailableError("code_store_unavailable") from exc
    if not raw:
        raise SsoAuthError("code_invalid")
    return _parse_frontend_code(raw)


def _parse_frontend_code(raw: str) -> tuple[int, str | None, str]:
    try:
        data = json.loads(raw)
        user_id = int(data["user_id"])
        binding = str(data["binding"])
        return_to = data.get("return_to") if isinstance(data.get("return_to"), str) else None
    except (ValueError, KeyError, TypeError) as exc:
        raise SsoAuthError("code_invalid") from exc
    if not binding:
        raise SsoAuthError("code_invalid")
    return user_id, return_to, binding


# ── return_to 白名单 ─────────────────────────────────────────────────


def sanitize_return_to(raw: str | None) -> str | None:
    """只允许站内相对路径或 FRONTEND_URL 同源绝对 URL。

    相对路径按前端 ``sanitizeInternalRedirect`` 同口径校验：必须单个 ``/``
    开头、拒绝 ``//``/反斜杠/控制字符；最多 3 层 percent-decode 后逐层复检
    （防 ``/%2f%2fevil`` 这类解码后才成协议相对的写法）。
    """
    if raw is None or raw == "":
        return None
    if len(raw) > 2000:
        raise SsoValidationError("return_to_too_long")

    def _looks_internal(value: str) -> bool:
        if not value.startswith("/") or value.startswith("//"):
            return False
        if "\\" in value:
            return False
        return not any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value)

    candidates = [raw]
    decoded = raw
    for _ in range(3):
        decoded = unquote(decoded)
        candidates.append(decoded)
    for value in candidates:
        if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value) or "\\" in value:
            raise SsoValidationError("return_to_invalid")
        # 任一层解码后出现协议相对写法（//host）即拒绝：浏览器只看到原始
        # percent 编码串时仍会把它当同源路径，但下游任何一次解码都可能变外跳。
        if value.startswith("//"):
            raise SsoValidationError("return_to_not_allowed")

    if _looks_internal(raw):
        return raw

    try:
        parsed = urlsplit(raw)
        frontend = urlsplit((settings.FRONTEND_URL or "").strip())
    except ValueError as exc:
        raise SsoValidationError("return_to_invalid") from exc
    if (
        parsed.scheme in {"http", "https"}
        and frontend.scheme
        and parsed.scheme == frontend.scheme
        and parsed.netloc
        and parsed.netloc == frontend.netloc
    ):
        target = parsed.path or "/"
        if parsed.query:
            target += f"?{parsed.query}"
        if parsed.fragment:
            target += f"#{parsed.fragment}"
        return target
    raise SsoValidationError("return_to_not_allowed")


# ── 配置读取 / 管理 ──────────────────────────────────────────────────


async def get_config_by_org(
    db: AsyncSession, organization_id: int, *, require_enabled: bool = True
) -> OrganizationSsoConfig:
    result = await db.execute(
        select(OrganizationSsoConfig).where(
            OrganizationSsoConfig.organization_id == organization_id
        )
    )
    config = result.scalar_one_or_none()
    if config is None or (require_enabled and not config.enabled):
        raise SsoNotFoundError()
    return config


async def get_config_optional(
    db: AsyncSession, organization_id: int
) -> OrganizationSsoConfig | None:
    """管理面读取：未配置返回 None（前端渲染空表单），不抛 404。"""
    result = await db.execute(
        select(OrganizationSsoConfig).where(
            OrganizationSsoConfig.organization_id == organization_id
        )
    )
    return result.scalar_one_or_none()


async def get_config_by_id(db: AsyncSession, config_id: int) -> OrganizationSsoConfig:
    config = await db.get(OrganizationSsoConfig, config_id)
    if config is None or not config.enabled:
        raise SsoAuthError("sso_disabled")
    return config


async def upsert_config(
    db: AsyncSession,
    organization_id: int,
    *,
    issuer: str,
    client_id: str,
    client_secret: str | None,
    enabled: bool,
    role_claim: str | None = None,
    group_role_mapping: dict[str, str] | None = None,
    logout_enabled: bool | None = None,
) -> OrganizationSsoConfig:
    """创建/更新配置；``client_secret=None`` 表示保留现有密文。

    ``role_claim`` / ``group_role_mapping`` / ``logout_enabled`` 为 None 时表示
    **不修改**（兼容批次十九的调用方）；新配置分别落到 ``groups`` / NULL /
    False。空映射会清空为 NULL（= 不启用映射）。
    """
    normalized = await validate_issuer_for_config(issuer)
    client_id = (client_id or "").strip()
    if not client_id or len(client_id) > 255:
        raise SsoValidationError("client_id_invalid")

    config = (
        await db.execute(
            select(OrganizationSsoConfig).where(
                OrganizationSsoConfig.organization_id == organization_id
            )
        )
    ).scalar_one_or_none()

    if config is None:
        if not client_secret:
            raise SsoValidationError("client_secret_required")
        config = OrganizationSsoConfig(
            organization_id=organization_id,
            issuer=normalized,
            client_id=client_id,
            secret_ciphertext=encrypt_secret(client_secret),
            enabled=bool(enabled),
            role_claim=(role_claim or DEFAULT_ROLE_CLAIM),
            group_role_mapping=serialize_group_role_mapping(group_role_mapping),
            logout_enabled=bool(logout_enabled),
        )
        db.add(config)
    else:
        config.issuer = normalized
        config.client_id = client_id
        if client_secret:
            config.secret_ciphertext = encrypt_secret(client_secret)
        config.enabled = bool(enabled)
        if role_claim is not None:
            config.role_claim = role_claim or DEFAULT_ROLE_CLAIM
        if group_role_mapping is not None:
            config.group_role_mapping = serialize_group_role_mapping(group_role_mapping)
        if logout_enabled is not None:
            config.logout_enabled = bool(logout_enabled)
    try:
        await db.flush()
    except IntegrityError as exc:
        # 并发创建同一组织的配置：唯一约束冲突按 400 返回，不冒泡成 500。
        raise SsoValidationError("config_conflict") from exc
    return config


def normalize_domain(raw: str) -> str:
    """域名归一化：IDNA + 小写；拒绝空/非法/无点域名。"""
    value = (raw or "").strip().lower()
    if value.startswith("@"):
        value = value[1:]
    if not value or len(value) > 255:
        raise SsoValidationError("domain_invalid")
    try:
        value = value.encode("idna").decode("ascii").lower()
    except UnicodeError as exc:
        raise SsoValidationError("domain_invalid") from exc
    if not _DOMAIN_RE.match(value):
        raise SsoValidationError("domain_invalid")
    return value


async def add_domain(db: AsyncSession, config: OrganizationSsoConfig, raw: str) -> str:
    domain = normalize_domain(raw)
    existing = (
        await db.execute(
            select(OrganizationSsoDomain.id).where(OrganizationSsoDomain.domain == domain)
        )
    ).scalar_one_or_none()
    if existing is not None:
        raise SsoValidationError("domain_conflict")
    try:
        async with db.begin_nested():
            db.add(OrganizationSsoDomain(config_id=config.id, domain=domain))
            await db.flush()
    except IntegrityError as exc:
        raise SsoValidationError("domain_conflict") from exc
    return domain


async def remove_domain(db: AsyncSession, config: OrganizationSsoConfig, domain: str) -> None:
    normalized = normalize_domain(domain)
    row = (
        await db.execute(
            select(OrganizationSsoDomain).where(
                OrganizationSsoDomain.config_id == config.id,
                OrganizationSsoDomain.domain == normalized,
            )
        )
    ).scalar_one_or_none()
    if row is None:
        raise NotFoundDomainError()
    await db.delete(row)
    await db.flush()


class NotFoundDomainError(SsoError):
    code = "domain_not_found"


# ── 角色映射（批次二十一）──────────────────────────────────────────


def _has_control_chars(value: str) -> bool:
    return any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value)


def serialize_group_role_mapping(mapping: dict[str, str] | None) -> str | None:
    """把管理面映射序列化为 JSON；空映射落 NULL（= 不启用映射）。

    写入口已在 schema 校验；服务层再校验一次，避免内部调用绕过约束写入
    未知角色（例如 ``superuser``）。
    """
    if not mapping:
        return None
    cleaned: dict[str, str] = {}
    for raw_group, role in mapping.items():
        group = (raw_group or "").strip()
        if (
            not group
            or len(group) > ROLE_GROUP_MAX_LENGTH
            or _has_control_chars(group)
            or role not in SSO_ROLE_VALUES
            or len(cleaned) >= ROLE_MAPPING_MAX_ENTRIES
        ):
            raise SsoValidationError("role_mapping_invalid")
        cleaned[group] = role
    if not cleaned:
        return None
    return json.dumps(cleaned, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def parse_group_role_mapping(raw: str | None) -> dict[str, str]:
    """读取库里的映射；损坏 JSON/未知角色值一律按空处理（fail-closed）。

    空映射 = 保持批次十九行为（不自动改角色）。这里绝不把未知值解释成更高
    角色，也不抛出到登录路径。
    """
    if not raw:
        return {}
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    if not isinstance(data, dict) or len(data) > ROLE_MAPPING_MAX_ENTRIES:
        return {}
    mapping: dict[str, str] = {}
    for raw_group, role in data.items():
        if not isinstance(raw_group, str) or not isinstance(role, str):
            continue
        group = raw_group.strip()
        if not group or len(group) > ROLE_GROUP_MAX_LENGTH or _has_control_chars(group):
            continue
        if role not in SSO_ROLE_VALUES:
            continue
        mapping[group] = role
    return mapping


def claim_group_names(claims: dict[str, Any], role_claim: str | None) -> list[str]:
    """从 ID token 提取角色 claim；数组/字符串都接受，其余按空。"""
    name = (role_claim or DEFAULT_ROLE_CLAIM).strip() or DEFAULT_ROLE_CLAIM
    raw = claims.get(name)
    if isinstance(raw, str):
        items: list[Any] = [raw]
    elif isinstance(raw, list):
        items = raw
    else:
        return []
    groups: list[str] = []
    for item in items:
        if not isinstance(item, str):
            continue
        group = item.strip()
        if not group or len(group) > ROLE_GROUP_MAX_LENGTH or _has_control_chars(group):
            continue
        if group not in groups:
            groups.append(group)
    return groups


def resolve_mapped_role(config: OrganizationSsoConfig, claims: dict[str, Any]) -> str | None:
    """返回映射后的组织角色；``None`` = 未启用映射（保持既有行为）。

    命中多个 group 时取最高角色（org_admin > user）；映射非空但未命中时
    显式返回最低角色 ``user``（降权立即生效）。绝不返回平台超管。
    """
    mapping = parse_group_role_mapping(config.group_role_mapping)
    if not mapping:
        return None
    target = SSO_ROLE_USER
    for group in claim_group_names(claims, config.role_claim):
        mapped = mapping.get(group)
        if mapped == SSO_ROLE_ORG_ADMIN:
            target = SSO_ROLE_ORG_ADMIN
    return target


async def _current_org_role(db: AsyncSession, user_id: int, organization_id: int) -> str:
    """组织成员角色的权威判定：只看 OrgAdmin 关联行。"""
    stmt = (
        select(user_organization_role_association.c.user_id)
        .join(Role, Role.id == user_organization_role_association.c.role_id)
        .where(
            user_organization_role_association.c.user_id == user_id,
            user_organization_role_association.c.organization_id == organization_id,
            Role.name == ORG_ADMIN_ROLE_NAME,
        )
    )
    return SSO_ROLE_ORG_ADMIN if (await db.execute(stmt)).first() is not None else SSO_ROLE_USER


async def apply_role_mapping(
    db: AsyncSession,
    config: OrganizationSsoConfig,
    user: User,
    claims: dict[str, Any],
) -> RoleMappingOutcome | None:
    """登录时应用映射（仅配置组织）；失败不阻断登录，只记录并返回 None。

    角色变更只写 ``user_organization_role_association``；绝不动
    ``users.is_superuser`` / ``users.role``。调用方在登录提交成功后写审计。
    """
    target = resolve_mapped_role(config, claims)
    if target is None:
        return None
    old_role = SSO_ROLE_USER
    try:
        # savepoint：角色/成员表写入失败时回滚这一小段，登录事务继续。
        async with db.begin_nested():
            old_role = await _current_org_role(db, user.id, config.organization_id)
            if old_role != target:
                await permission_service.set_org_admin(
                    db,
                    user.id,
                    config.organization_id,
                    enabled=(target == SSO_ROLE_ORG_ADMIN),
                )
            await db.flush()
    except Exception as exc:  # noqa: BLE001 - 登录可用性优先，失败只记录
        logger.exception(
            "sso_role_mapping_failed user_id=%s org_id=%s config_id=%s error=%s",
            user.id,
            config.organization_id,
            config.id,
            type(exc).__name__,
        )
        return None
    changed = old_role != target
    if changed:
        logger.info(
            "sso_role_mapping_changed user_id=%s org_id=%s old=%s new=%s",
            user.id,
            config.organization_id,
            old_role,
            target,
        )
    return RoleMappingOutcome(old_role=old_role, new_role=target, changed=changed)


# ── JIT 开户 ─────────────────────────────────────────────────────────


def _email_parts(claims: dict[str, Any]) -> tuple[str, str]:
    """返回 ``(归一化邮箱, 域名)``；未验证/格式非法/超长一律拒绝。"""
    verified = claims.get("email_verified")
    if not (
        verified is True
        or (isinstance(verified, str) and verified.strip().lower() in {"true", "1"})
    ):
        raise SsoAuthError("email_unverified")
    email = claims.get("email")
    if not isinstance(email, str):
        raise SsoAuthError("email_missing")
    email = email.strip().lower()
    if len(email) > 100 or not _EMAIL_RE.match(email):
        raise SsoAuthError("email_invalid")
    domain = email.rsplit("@", 1)[1]
    try:
        domain = normalize_domain(domain)
    except SsoValidationError as exc:
        raise SsoAuthError("email_domain_invalid") from exc
    return email, domain


async def _domain_allowed(db: AsyncSession, config: OrganizationSsoConfig, domain: str) -> bool:
    result = await db.execute(
        select(OrganizationSsoDomain.id).where(
            OrganizationSsoDomain.config_id == config.id,
            OrganizationSsoDomain.domain == domain,
        )
    )
    return result.scalar_one_or_none() is not None


async def _load_identity_user(
    db: AsyncSession, config: OrganizationSsoConfig, subject: str
) -> tuple[UserSsoIdentity | None, User | None]:
    """按 (config, issuer, subject) 命中绑定；issuer 不匹配即视为无绑定。

    issuer 是身份边界：管理员原地轮换 issuer/client_id 后，新 IdP 即使声称
    旧 sub 也不能命中旧用户。
    """
    identity = (
        await db.execute(
            select(UserSsoIdentity).where(
                UserSsoIdentity.config_id == config.id,
                UserSsoIdentity.issuer == _norm_issuer(config.issuer),
                UserSsoIdentity.subject == subject,
            )
        )
    ).scalar_one_or_none()
    if identity is None:
        return None, None
    user = await db.get(User, identity.user_id)
    return identity, user


async def _is_org_member(db: AsyncSession, user_id: int, organization_id: int) -> bool:
    """成员表是组织成员关系的权威来源（离职/移出即失效，不等待 token 过期）。"""
    row = (
        await db.execute(
            select(user_organization.c.user_id).where(
                user_organization.c.user_id == user_id,
                user_organization.c.organization_id == organization_id,
            )
        )
    ).first()
    return row is not None


async def is_org_member(db: AsyncSession, user_id: int, organization_id: int) -> bool:
    """公开成员判定（登出端点复用；不暴露内部细节）。"""
    return await _is_org_member(db, user_id, organization_id)


async def resolve_logout_org_id(
    db: AsyncSession, user: User, requested_org_id: int | None
) -> int | None:
    """确定 RP-initiated logout 使用的组织：绑定**本次会话的组织**。

    安全边界（批次二十一 M14）：请求体/查询里的 org 不得把用户送到另一个
    组织的 IdP。可选 org 只在与会话 token 的组织（缺省回退用户主组织）一致时
    生效；不一致一律返回 None（本地登出照常完成）。仅有成员关系不足以放行：
    多组织成员用 org1 会话请求 org2 的 end_session 仍是跨租户跳转。
    """
    session_org = getattr(user, "token_organization_id", None)
    if session_org is None:
        session_org = getattr(user, "organization_id", None)
    try:
        session_org_id = int(session_org) if session_org is not None else None
    except (TypeError, ValueError):
        session_org_id = None
    if session_org_id is None or session_org_id <= 0:
        return None
    if requested_org_id is None:
        return session_org_id
    try:
        requested = int(requested_org_id)
    except (TypeError, ValueError):
        return None
    if requested != session_org_id:
        return None
    return session_org_id


async def _unique_username(db: AsyncSession, email: str) -> str:
    base = re.sub(r"[^a-z0-9._-]", "", email.split("@", 1)[0].lower())[:30] or "sso"
    candidate = base
    for _ in range(6):
        if (await auth_service.get_user_by_username(db, candidate)) is None:
            return candidate
        candidate = f"{base[:40]}-{secrets.token_hex(3)}"
    return f"sso-{secrets.token_hex(8)}"


async def jit_resolve_user(
    db: AsyncSession, config: OrganizationSsoConfig, claims: dict[str, Any]
) -> User:
    """按 OIDC claims 找到/创建本地用户（最小权限；不自动链接邮箱冲突）。

    identity 命中也必须重新校验 ``email_verified``、邮箱域名 allowlist 与
    组织成员关系：域名撤销 / 成员移出后立即停权，而不是靠 identity 永久放行。
    """
    subject = str(claims["sub"])
    # 先做邮箱/域名校验（identity 复用的老用户同样适用）。
    email, domain = _email_parts(claims)
    if not await _domain_allowed(db, config, domain):
        raise SsoAuthError("email_domain_not_allowed")

    identity, user = await _load_identity_user(db, config, subject)
    if identity is not None:
        if user is None or not user.is_active:
            raise SsoAuthError("account_disabled")
        if not await _is_org_member(db, user.id, config.organization_id):
            raise SsoAuthError("membership_revoked")
        return user

    existing_email = (
        await db.execute(select(User.id).where(func.lower(User.email) == email))
    ).scalar_one_or_none()
    if existing_email is not None:
        # 邮箱冲突不自动链接：否则 IdP 侧改邮箱即可接管既有密码账号。
        raise SsoAuthError("email_conflict")

    username = await _unique_username(db, email)
    raw_password = secrets.token_urlsafe(48)
    full_name = claims.get("name")
    if not isinstance(full_name, str) or not full_name.strip():
        full_name = None
    else:
        full_name = full_name.strip()[:100]

    try:
        async with db.begin_nested():
            user = await auth_service.create_user(
                db,
                username=username,
                email=email,
                password=raw_password,
                full_name=full_name,
                organization_id=config.organization_id,
                role="user",
            )
            # 显式清零：即使未来 create_user 默认值被改，SSO 开户也绝不能带管理员位。
            user.is_superuser = False
            membership = (
                await db.execute(
                    select(user_organization.c.user_id).where(
                        user_organization.c.user_id == user.id,
                        user_organization.c.organization_id == config.organization_id,
                    )
                )
            ).first()
            if membership is None:
                await db.execute(
                    user_organization.insert().values(
                        user_id=user.id, organization_id=config.organization_id
                    )
                )
            db.add(
                UserSsoIdentity(
                    config_id=config.id,
                    issuer=_norm_issuer(config.issuer),
                    user_id=user.id,
                    subject=subject,
                )
            )
            await db.flush()
    except IntegrityError as exc:
        # 并发首登：另一请求先创建了 identity；复用它，但绝不猜测其它用户。
        identity, user = await _load_identity_user(db, config, subject)
        if identity is not None and user is not None and user.is_active:
            return user
        raise SsoAuthError("provision_failed") from exc

    logger.info(
        "sso_jit_user_created user_id=%s org_id=%s config_id=%s",
        user.id,
        config.organization_id,
        config.id,
    )
    return user


# ── 授权码换 token ───────────────────────────────────────────────────


async def exchange_authorization_code(
    *,
    config: OrganizationSsoConfig,
    discovery: dict[str, Any],
    code: str,
    redirect_uri: str,
    code_verifier: str,
) -> dict[str, Any]:
    client_secret = decrypt_secret(config.secret_ciphertext)
    return await _post_form_json(
        discovery["token_endpoint"],
        {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": redirect_uri,
            "client_id": config.client_id,
            "client_secret": client_secret,
            "code_verifier": code_verifier,
        },
        max_bytes=MAX_TOKEN_BYTES,
    )


# ── URL 拼装 ─────────────────────────────────────────────────────────


def redirect_uri() -> str:
    base = (getattr(settings, "PUBLIC_BASE_URL", "") or "").strip().rstrip("/")
    if not base:
        raise SsoConfigError(detail="PUBLIC_BASE_URL missing")
    return f"{base}/api/v1/auth/sso/callback"


def frontend_url(path: str) -> str:
    base = (getattr(settings, "FRONTEND_URL", "") or "").strip().rstrip("/")
    if not base:
        raise SsoConfigError(detail="FRONTEND_URL missing")
    return f"{base}{path}"


def frontend_callback_url(
    *, code: str | None = None, error: str | None = None, return_to: str | None = None
) -> str:
    """回调完成后跳转的前端地址：只携带一次性 code 或固定错误码。"""
    params: dict[str, str] = {}
    if code:
        params["code"] = code
    if error:
        params["error"] = error
    if return_to:
        params["return_to"] = return_to
    url = frontend_url("/auth/sso/callback")
    return f"{url}?{urlencode(params)}" if params else url


def build_authorization_url(
    discovery: dict[str, Any],
    *,
    client_id: str,
    state: str,
    nonce: str,
    code_challenge: str,
) -> str:
    params = {
        "response_type": "code",
        "client_id": client_id,
        "redirect_uri": redirect_uri(),
        "scope": "openid email profile",
        "state": state,
        "nonce": nonce,
        "code_challenge": code_challenge,
        "code_challenge_method": "S256",
    }
    endpoint = discovery["authorization_endpoint"]
    separator = "&" if urlsplit(endpoint).query else "?"
    return f"{endpoint}{separator}{urlencode(params)}"


def cookie_secure() -> bool:
    return (getattr(settings, "PUBLIC_BASE_URL", "") or "").strip().lower().startswith("https://")


# ── RP-initiated logout（批次二十一）────────────────────────────────


def frontend_origin() -> str | None:
    """``FRONTEND_URL`` 的源（去尾斜杠）；缺失/非法返回 None（不阻断登出）。"""
    raw = (getattr(settings, "FRONTEND_URL", "") or "").strip()
    if not raw:
        return None
    try:
        parsed = urlsplit(raw)
    except ValueError:
        return None
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return None
    if parsed.username or parsed.password:
        return None
    return f"{parsed.scheme}://{parsed.netloc}"


async def build_end_session_url(config: OrganizationSsoConfig) -> str | None:
    """生成 IdP end_session URL；未启用/无端点/端点不安全一律 None。

    端点来自 discovery（IdP 可控输入），因此必须重新过出站安全校验：
    HTTPS、无 userinfo/查询串/fragment、DNS 解析后非私网/元数据。本函数不
    抛出 SsoError，调用方据此保证「本地登出永远成功」。
    """
    if not config.enabled or not config.logout_enabled:
        return None
    try:
        discovery = await discover(config.issuer)
    except SsoError as exc:
        log_failure(exc.code, org_id=config.organization_id, config_id=config.id)
        return None
    endpoint = discovery.get("end_session_endpoint")
    if not isinstance(endpoint, str) or not endpoint.strip():
        return None
    endpoint = endpoint.strip()
    try:
        await validate_outbound_url(endpoint)
    except SsoError as exc:
        log_failure(exc.code, org_id=config.organization_id, config_id=config.id)
        return None

    params: dict[str, str] = {"client_id": config.client_id}
    origin = frontend_origin()
    if origin:
        params["post_logout_redirect_uri"] = origin
    separator = "&" if urlsplit(endpoint).query else "?"
    return f"{endpoint}{separator}{urlencode(params)}"


# ── 限流（Redis 固定窗口；不可用时优雅降级为进程内计数）──────────────


def _memory_consume(key: str) -> int:
    now = int(time.time())
    window_start = now - (now % 60)
    current = _RATE_BUCKETS.get(key)
    count = 1 if current is None or current[0] != window_start else current[1] + 1
    _RATE_BUCKETS[key] = (window_start, count)
    if len(_RATE_BUCKETS) > _MAX_BUCKET_KEYS:
        for bucket_key, (start, _count) in list(_RATE_BUCKETS.items()):
            if start != window_start:
                _RATE_BUCKETS.pop(bucket_key, None)
        while len(_RATE_BUCKETS) > _MAX_BUCKET_KEYS:
            _RATE_BUCKETS.pop(next(iter(_RATE_BUCKETS)))
    return count


async def enforce_rate_limit(scope: str, client_ip: str) -> None:
    """固定窗口限流；Redis 故障降级到进程内（登录可用性优先，仍有限流）。"""
    now = int(time.time())
    window = now // 60
    key = f"{RATE_KEY_PREFIX}{scope}:{client_ip}:{window}"
    count: int
    try:
        if not redis_client:
            raise RuntimeError("redis unavailable")
        count = int(await redis_client.incr(key))
        if count == 1:
            await redis_client.expire(key, 130)
    except Exception:  # noqa: BLE001 - 降级到进程内计数
        count = _memory_consume(key)
    if count > RATE_LIMIT_PER_MINUTE:
        raise RateLimitError(
            detail={"max_per_minute": RATE_LIMIT_PER_MINUTE, "retry_after": 60 - (now % 60)}
        )


def reset_caches() -> None:
    """测试辅助：清空进程内缓存（discovery/JWKS/限流桶/强制刷新节流）。"""
    _DISCOVERY_CACHE.clear()
    _JWKS_CACHE.clear()
    _JWKS_FORCED_AT.clear()
    _RATE_BUCKETS.clear()
    _fernet_cache.clear()


def log_failure(code: str, *, org_id: int | None = None, config_id: int | None = None) -> None:
    """统一失败日志：只记录固定 code 与 id，绝不记录 claims/secret/邮箱。"""
    logger.warning(
        "sso_failure code=%s org_id=%s config_id=%s",
        log_safe(code),
        org_id,
        config_id,
    )

"""TOTP MFA 服务（批次六十八）。

职责边界：
- secret 加密/解密（Fernet；密钥独立配置或从 SECRET_KEY 域分离派生）；
- enroll / activate（验证 6 位码后启用 + 生成 10 个一次性恢复码）；
- 登录验证：±1 步窗口 + 重放拒绝（``last_used_step``）；
- 恢复码验证：SHA-256 哈希比对，使用即移除；
- 关闭 / 重新生成恢复码。

安全纪律：secret、恢复码明文与密文都**不写日志**；审计由端点负责且只带
行为与计数，不带任何凭据。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import logging
import secrets
import time
from dataclasses import dataclass
from datetime import datetime

from cryptography.fernet import Fernet, InvalidToken
from sqlalchemy import or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.time_utils import utcnow
from app.core.totp import build_otpauth_uri, generate_secret, verify_code
from app.exceptions import ConflictError, ServiceUnavailableError, ValidationError
from app.models.mfa import UserMfa
from app.models.user import User

logger = logging.getLogger(__name__)

_fernet_cache: dict[str, Fernet] = {}


def feature_enabled() -> bool:
    return bool(getattr(settings, "MFA_ENABLED", True))


def _fernet() -> Fernet:
    configured = (getattr(settings, "MFA_ENCRYPTION_KEY", "") or "").strip()
    if configured:
        key = configured
    else:
        # 域分离派生：即使 SECRET_KEY 泄露到别处，也不能直接当 MFA 数据密钥用。
        digest = hashlib.sha256(
            f"docmind:mfa:{getattr(settings, 'SECRET_KEY', '')}".encode()
        ).digest()
        key = base64.urlsafe_b64encode(digest).decode("ascii")
    cached = _fernet_cache.get(key)
    if cached is not None:
        return cached
    try:
        fernet = Fernet(key.encode("utf-8"))
    except Exception as exc:  # noqa: BLE001 - 非法 key 一律 fail-closed
        raise ServiceUnavailableError(
            "MFA 加密配置不可用",
            error_code="MFA_CONFIGURATION_ERROR",
        ) from exc
    _fernet_cache[key] = fernet
    return fernet


def encrypt_secret(plaintext: str) -> str:
    if not plaintext:
        raise ValidationError("TOTP secret 不能为空")
    return _fernet().encrypt(plaintext.encode("utf-8")).decode("ascii")


def decrypt_secret(ciphertext: str) -> str:
    try:
        return _fernet().decrypt(ciphertext.encode("ascii")).decode("utf-8")
    except (InvalidToken, ValueError, UnicodeError) as exc:
        # 密钥轮换/密文损坏：fail-closed，绝不把坏密文当明文使用。
        raise ServiceUnavailableError(
            "MFA 密钥不可用",
            error_code="MFA_SECRET_UNREADABLE",
        ) from exc


def _normalize_recovery_code(code: str) -> str:
    return "".join(ch for ch in (code or "").lower() if ch.isalnum())


def _hash_recovery_code(code: str) -> str:
    return hashlib.sha256(_normalize_recovery_code(code).encode("utf-8")).hexdigest()


def _new_recovery_codes() -> list[str]:
    count = max(1, int(getattr(settings, "MFA_RECOVERY_CODE_COUNT", 10)))
    codes: list[str] = []
    for _ in range(count):
        raw = secrets.token_hex(5).upper()
        codes.append(f"{raw[:5]}-{raw[5:]}")
    return codes


@dataclass(frozen=True)
class MfaStatus:
    enabled: bool
    enrolled: bool
    recovery_codes_remaining: int
    enabled_at: datetime | None


class MfaService:
    @staticmethod
    def feature_enabled() -> bool:
        """全局开关（供端点统一判定；关闭时所有 MFA 端点 404）。"""
        return feature_enabled()

    async def get_row(self, db: AsyncSession, user_id: int) -> UserMfa | None:
        result = await db.execute(select(UserMfa).where(UserMfa.user_id == int(user_id)))
        row = result.scalar_one_or_none()
        # 防御：测试替身/异常驱动可能返回非 ORM 对象；只有真实 UserMfa 行才算
        # 已绑定，避免把「查不出来」误判成「已启用 MFA」而拦截登录。
        return row if isinstance(row, UserMfa) else None

    async def get_enabled_row(self, db: AsyncSession, user_id: int) -> UserMfa | None:
        row = await self.get_row(db, user_id)
        if row is None or row.enabled_at is None:
            return None
        return row

    async def status(self, db: AsyncSession, user_id: int) -> MfaStatus:
        row = await self.get_row(db, user_id)
        hashes = (
            row.recovery_hashes if row is not None and isinstance(row.recovery_hashes, list) else []
        )
        return MfaStatus(
            enabled=bool(row is not None and row.enabled_at is not None),
            enrolled=row is not None,
            recovery_codes_remaining=len(hashes),
            enabled_at=row.enabled_at if row is not None else None,
        )

    async def enroll(self, db: AsyncSession, user: User) -> tuple[str, str]:
        """生成 secret 并保存待验证配置；返回 (secret, otpauth_uri)。

        已启用时拒绝（必须先关闭）；已存在未启用 row 时轮换 secret。
        """
        row = await self.get_row(db, user.id)
        if row is not None and row.enabled_at is not None:
            raise ConflictError("两步验证已启用；如需重新绑定请先关闭")
        secret = generate_secret()
        ciphertext = encrypt_secret(secret)
        if row is None:
            row = UserMfa(user_id=user.id, secret_encrypted=ciphertext)
            db.add(row)
        else:
            row.secret_encrypted = ciphertext
            row.recovery_hashes = None
            row.last_used_step = None
            row.enabled_at = None
            row.updated_at = utcnow()
        await db.flush()
        uri = build_otpauth_uri(
            secret,
            user.username,
            issuer=str(getattr(settings, "MFA_ISSUER_NAME", "DocMind")),
            digits=int(getattr(settings, "MFA_TOTP_DIGITS", 6)),
            period=int(getattr(settings, "MFA_TOTP_PERIOD_SECONDS", 30)),
        )
        logger.info("mfa_enroll_started user_id=%s", user.id)
        return secret, uri

    async def activate(self, db: AsyncSession, user: User, code: str) -> list[str]:
        """验证 6 位码并启用；返回一次性恢复码明文（仅此一次）。"""
        row = await self.get_row(db, user.id)
        if row is None:
            raise ValidationError("请先开始两步验证绑定")
        if row.enabled_at is not None:
            raise ConflictError("两步验证已启用")
        secret = decrypt_secret(row.secret_encrypted)
        matched = verify_code(
            secret,
            code,
            at_time=time.time(),
            window=int(getattr(settings, "MFA_TOTP_WINDOW_STEPS", 1)),
            digits=int(getattr(settings, "MFA_TOTP_DIGITS", 6)),
            period=int(getattr(settings, "MFA_TOTP_PERIOD_SECONDS", 30)),
        )
        if matched is None:
            raise ValidationError("验证码无效，请确认时间并重试")
        recovery_codes = _new_recovery_codes()
        row.recovery_hashes = [_hash_recovery_code(item) for item in recovery_codes]
        row.recovery_version = int(row.recovery_version or 0) + 1
        row.enabled_at = utcnow()
        row.last_used_step = matched
        row.updated_at = utcnow()
        await db.flush()
        logger.info("mfa_enabled user_id=%s recovery_codes=%s", user.id, len(recovery_codes))
        return recovery_codes

    async def verify_login_code(
        self, db: AsyncSession, user_id: int, code: str, *, mark_used: bool = True
    ) -> bool:
        """验证登录 TOTP；拒绝重放（步进 <= last_used_step）。"""
        row = await self.get_enabled_row(db, user_id)
        if row is None:
            return False
        secret = decrypt_secret(row.secret_encrypted)
        matched = verify_code(
            secret,
            code,
            at_time=time.time(),
            window=int(getattr(settings, "MFA_TOTP_WINDOW_STEPS", 1)),
            digits=int(getattr(settings, "MFA_TOTP_DIGITS", 6)),
            period=int(getattr(settings, "MFA_TOTP_PERIOD_SECONDS", 30)),
        )
        if matched is None:
            return False
        if row.last_used_step is not None and matched <= int(row.last_used_step):
            logger.warning("mfa_replay_rejected user_id=%s", user_id)
            return False
        if mark_used:
            # 原子重放门：并发请求里只有第一个能把 last_used_step 从旧值推进到
            # matched；其余 rowcount=0 → 拒绝（避免「读-改-写」竞态下同码多用）。
            result = await db.execute(
                update(UserMfa)
                .where(
                    UserMfa.user_id == int(user_id),
                    or_(
                        UserMfa.last_used_step.is_(None),
                        UserMfa.last_used_step < int(matched),
                    ),
                )
                .values(last_used_step=int(matched), updated_at=utcnow())
            )
            if result.rowcount != 1:
                await db.rollback()
                logger.warning("mfa_replay_rejected user_id=%s (race)", user_id)
                return False
            row.last_used_step = matched
            await db.flush()
        return True

    async def load_recovery_row(self, db: AsyncSession, user_id: int) -> UserMfa | None:
        """读取恢复码行（不含行锁；原子性由 ``recovery_version`` CAS 保证）。"""
        result = await db.execute(
            select(UserMfa)
            .where(UserMfa.user_id == int(user_id))
            .execution_options(populate_existing=True)
        )
        row = result.scalar_one_or_none()
        if not isinstance(row, UserMfa) or row.enabled_at is None:
            return None
        return row

    async def cas_consume_recovery_code(
        self, db: AsyncSession, row: UserMfa, candidate_hash: str
    ) -> bool:
        """以 ``recovery_version`` 为条件的原子消费（跨 SQLite/MySQL 一致）。"""
        hashes = row.recovery_hashes if isinstance(row.recovery_hashes, list) else []
        matched_index = None
        for index, stored in enumerate(hashes):
            if isinstance(stored, str) and hmac.compare_digest(stored, candidate_hash):
                matched_index = index
                break
        if matched_index is None:
            return False
        remaining = list(hashes)
        remaining.pop(matched_index)
        version = int(row.recovery_version or 0)
        update_result = await db.execute(
            update(UserMfa)
            .where(
                UserMfa.user_id == int(row.user_id),
                UserMfa.recovery_version == version,
            )
            .values(
                recovery_hashes=remaining,
                recovery_version=version + 1,
                updated_at=utcnow(),
            )
        )
        if update_result.rowcount == 1:
            logger.info(
                "mfa_recovery_code_used user_id=%s remaining=%s",
                row.user_id,
                len(remaining),
            )
            return True
        return False

    async def consume_recovery_code(self, db: AsyncSession, user_id: int, code: str) -> bool:
        """原子消费一个恢复码（一次性）；并发双击同码最多一次成功。

        使用 ``recovery_version`` 整数 compare-and-set：不依赖 JSON 列等值
        （MySQL 下 ``json_col = '[...]'`` 恒 false），冲突后按最新版本重试。
        """
        candidate = _hash_recovery_code(code)
        for _ in range(3):
            row = await self.load_recovery_row(db, user_id)
            if row is None:
                return False
            if await self.cas_consume_recovery_code(db, row, candidate):
                return True
            # 另一个事务先改了数组/版本：丢弃本会话快照后重试。
            db.expire(row)
        logger.warning("mfa_recovery_code_contention user_id=%s", user_id)
        return False

    async def disable(self, db: AsyncSession, user_id: int) -> None:
        row = await self.get_row(db, user_id)
        if row is None:
            raise ValidationError("未启用两步验证")
        await db.delete(row)
        await db.flush()
        logger.info("mfa_disabled user_id=%s", user_id)

    async def regenerate_recovery_codes(self, db: AsyncSession, user_id: int) -> list[str]:
        row = await self.get_enabled_row(db, user_id)
        if row is None:
            raise ValidationError("未启用两步验证")
        codes = _new_recovery_codes()
        row.recovery_hashes = [_hash_recovery_code(item) for item in codes]
        row.recovery_version = int(row.recovery_version or 0) + 1
        row.updated_at = utcnow()
        await db.flush()
        logger.info("mfa_recovery_codes_regenerated user_id=%s", user_id)
        return codes


mfa_service = MfaService()

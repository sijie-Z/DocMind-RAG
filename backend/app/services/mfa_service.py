"""TOTP MFA 服务（批次六十八）。

职责边界：
- secret 加密/解密（Fernet；密钥独立配置或从 SECRET_KEY 域分离派生）；
- enroll / activate（验证 6 位码后启用 + 生成 10 个一次性恢复码）；
- 登录验证：±1 步窗口 + 重放拒绝（``last_used_step``）；
- 恢复码验证：逐码加盐 bcrypt 哈希比对（128-bit 一次性码），使用即移除；
- 关闭 / 重新生成恢复码。

安全纪律：secret、恢复码明文与密文都**不写日志**；审计由端点负责且只带
行为与计数，不带任何凭据。
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import logging
import secrets
import time
from dataclasses import dataclass
from datetime import datetime

import bcrypt
from cryptography.fernet import Fernet, InvalidToken
from sqlalchemy import or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.time_utils import utcnow
from app.core.totp import build_otpauth_uri, generate_secret, verify_code
from app.exceptions import ConflictError, ServiceUnavailableError, ValidationError
from app.models.mfa import UserMfa
from app.models.organization import user_organization
from app.models.organization_settings import OrganizationSettings
from app.models.rbac import user_organization_role_association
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
    """旧版无盐 SHA-256（仅用于校验升级前已生成的恢复码，勿用于新码）。"""
    return hashlib.sha256(_normalize_recovery_code(code).encode("utf-8")).hexdigest()


# 新恢复码格式：``bcrypt$<bcrypt hash>``。前缀用于与升级前的无盐 SHA-256
# 十六进制区分；旧码在一次性消费后自然淘汰（批次七十五 M-05）。
_RECOVERY_HASH_PREFIX = "bcrypt$"


def _bcrypt_recovery_rounds() -> int:
    return max(4, int(getattr(settings, "MFA_RECOVERY_HASH_ROUNDS", 10)))


def _hash_recovery_code_salted(code: str) -> str:
    normalized = _normalize_recovery_code(code)
    salt = bcrypt.gensalt(rounds=_bcrypt_recovery_rounds())
    digest = bcrypt.hashpw(normalized.encode("utf-8"), salt).decode("ascii")
    return f"{_RECOVERY_HASH_PREFIX}{digest}"


def _recovery_hash_matches(stored: object, code: str) -> bool:
    """逐码比对：新格式 bcrypt（加盐），旧格式保持无盐 SHA-256 兼容。"""
    if not isinstance(stored, str):
        return False
    normalized = _normalize_recovery_code(code)
    if not normalized:
        return False
    if stored.startswith(_RECOVERY_HASH_PREFIX):
        try:
            return bcrypt.checkpw(
                normalized.encode("utf-8"),
                stored[len(_RECOVERY_HASH_PREFIX) :].encode("ascii"),
            )
        except (ValueError, TypeError):
            return False
    return hmac.compare_digest(stored, _hash_recovery_code(normalized))


def _matching_recovery_index(hashes: list, code: str) -> int | None:
    for index, stored in enumerate(hashes):
        if _recovery_hash_matches(stored, code):
            return index
    return None


async def _hash_recovery_codes(codes: list[str]) -> list[str]:
    """bcrypt 是有意放慢的 CPU 运算：整批放到线程池，避免阻塞事件循环。"""
    return await asyncio.to_thread(lambda: [_hash_recovery_code_salted(item) for item in codes])


def _new_recovery_codes() -> list[str]:
    count = max(1, int(getattr(settings, "MFA_RECOVERY_CODE_COUNT", 10)))
    codes: list[str] = []
    for _ in range(count):
        # 128-bit 熵（32 hex chars），按 8 位分组便于抄写；归一化只保留字母数字。
        raw = secrets.token_hex(16).upper()
        codes.append("-".join(raw[i : i + 8] for i in range(0, 32, 8)))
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

    async def org_requires_mfa(self, db: AsyncSession, organization_id: int | None) -> bool:
        """组织是否强制成员启用 MFA（批次七十八；只有显式 True 才生效）。

        读取失败按「不强制」fail-open：身份策略库抖动不得把整个组织锁在门外；
        但显式 True 的强制路径仍由登录/请求门禁严格执行。
        """
        if organization_id is None:
            return False
        try:
            stmt = select(OrganizationSettings.require_mfa).where(
                OrganizationSettings.organization_id == int(organization_id)
            )
            value = (await db.execute(stmt)).scalar_one_or_none()
        except Exception:  # noqa: BLE001 — fail-open 是显式策略
            logger.warning("organization_require_mfa_read_failed org_id=%s", organization_id)
            return False
        return value is True

    async def organization_ids_for_user(self, db: AsyncSession, user: User) -> set[int]:
        """用户关联的全部组织：主组织 + 成员关系 + 组织角色关联（批次七十八 F5）。

        多组织用户不能只看 primary：任一成员组织强制 MFA 都必须约束该用户。
        读取失败只保留主组织（fail-open），不阻断登录。
        """
        org_ids: set[int] = set()
        primary = getattr(user, "organization_id", None)
        if type(primary) is int:
            org_ids.add(primary)
        user_id = getattr(user, "id", None)
        if user_id is None:
            return org_ids
        try:
            member_rows = await db.execute(
                select(user_organization.c.organization_id).where(
                    user_organization.c.user_id == int(user_id)
                )
            )
            org_ids.update(
                int(org_id) for org_id in member_rows.scalars().all() if type(org_id) is int
            )
            role_rows = await db.execute(
                select(user_organization_role_association.c.organization_id).where(
                    user_organization_role_association.c.user_id == int(user_id)
                )
            )
            org_ids.update(
                int(org_id) for org_id in role_rows.scalars().all() if type(org_id) is int
            )
        except Exception:  # noqa: BLE001 — fail-open：保留主组织判定
            logger.warning("mfa_user_organizations_read_failed user_id=%s", user_id)
        return org_ids

    async def any_organization_requires_mfa(self, db: AsyncSession, user: User) -> bool:
        """任一关联组织强制 MFA 即为 True（批次七十八 F5）。"""
        org_ids = await self.organization_ids_for_user(db, user)
        if not org_ids:
            return False
        try:
            stmt = (
                select(OrganizationSettings.organization_id)
                .where(
                    OrganizationSettings.organization_id.in_(sorted(org_ids)),
                    OrganizationSettings.require_mfa.is_(True),
                )
                .limit(1)
            )
            # R1：`.first() is not None` 在 MagicMock 驱动下会返回 truthy 哨兵，
            # 让不使用真实 DB 的既有 WS/chat 测试被误判为「组织强制 MFA」并
            # 关闭 4001。改用 `.scalar()` + 严格类型闸门：只有真实数据库返回
            # 的 int 组织 id（bool 是 int 子类，必须排除）才算命中。
            value = (await db.execute(stmt)).scalar()
            return type(value) is int
        except Exception:  # noqa: BLE001 — fail-open 是显式策略
            logger.warning("organization_require_mfa_read_failed orgs=%s", len(org_ids))
            return False

    async def is_enrollment_required(self, db: AsyncSession, user: User) -> bool:
        """该用户当前是否处于「组织强制 MFA 但尚未绑定」状态。

        已启用 MFA（enabled_at 非空）→ 不需要 enroll；全局功能关闭 → 不强制；
        多组织：任一成员/角色组织强制即视为需要（F5）。
        """
        if not feature_enabled():
            return False
        if await self.get_enabled_row(db, user.id) is not None:
            return False
        return await self.any_organization_requires_mfa(db, user)

    async def admin_reset(self, db: AsyncSession, user_id: int) -> bool:
        """管理员重置用户 MFA：删除 secret/恢复码，下次登录重新 enroll。

        返回是否确有 MFA 行被删除。仅清除 MFA；登录会话撤销由调用端点负责
        （避免旧会话在设备丢失场景下继续可用）。
        """
        row = await self.get_row(db, user_id)
        if row is None:
            return False
        await db.delete(row)
        await db.flush()
        logger.info("mfa_admin_reset user_id=%s", user_id)
        return True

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
        row.recovery_hashes = await _hash_recovery_codes(recovery_codes)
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
        self, db: AsyncSession, row: UserMfa, candidate_code: str
    ) -> bool:
        """以 ``recovery_version`` 为条件的原子消费（跨 SQLite/MySQL 一致）。"""
        hashes = row.recovery_hashes if isinstance(row.recovery_hashes, list) else []
        # bcrypt 逐码校验在线程池执行（最多 10 次比较，避免阻塞事件循环）。
        matched_index = await asyncio.to_thread(_matching_recovery_index, hashes, candidate_code)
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
        candidate = code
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
        row.recovery_hashes = await _hash_recovery_codes(codes)
        row.recovery_version = int(row.recovery_version or 0) + 1
        row.updated_at = utcnow()
        await db.flush()
        logger.info("mfa_recovery_codes_regenerated user_id=%s", user_id)
        return codes


mfa_service = MfaService()

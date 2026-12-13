"""自助密码重置服务（批次六十八）。

- 令牌 = ``secrets.token_urlsafe(32)``（高熵），库里只存 SHA-256；
- TTL 30 分钟（``PASSWORD_RESET_TTL_MINUTES``）；
- 一次性：兑换使用条件 UPDATE（``used_at IS NULL``）原子消费；
- 新申请会作废该用户之前未使用的令牌；
- 重置成功后撤销该用户全部登录会话（refresh token 绑定 session 立即失效）。
"""

from __future__ import annotations

import hashlib
import logging
import secrets
from datetime import timedelta

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.time_utils import utcnow
from app.models.password_reset import PasswordResetToken
from app.models.user import User
from app.models.user_audit import UserLoginSession

logger = logging.getLogger(__name__)


def hash_token(raw_token: str) -> str:
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


class PasswordResetService:
    def ttl_minutes(self) -> int:
        return max(1, int(getattr(settings, "PASSWORD_RESET_TTL_MINUTES", 30)))

    async def create_token(self, db: AsyncSession, user: User) -> str:
        """作废旧令牌并创建新令牌（不 commit）；返回明文令牌。"""
        now = utcnow()
        await db.execute(
            update(PasswordResetToken)
            .where(
                PasswordResetToken.user_id == user.id,
                PasswordResetToken.used_at.is_(None),
            )
            .values(used_at=now)
        )
        raw_token = secrets.token_urlsafe(32)
        db.add(
            PasswordResetToken(
                user_id=user.id,
                token_hash=hash_token(raw_token),
                expires_at=now + timedelta(minutes=self.ttl_minutes()),
            )
        )
        await db.flush()
        logger.info("password_reset_token_created user_id=%s", user.id)
        return raw_token

    async def consume_token(self, db: AsyncSession, raw_token: str) -> User | None:
        """校验并原子消费令牌；成功返回用户，失败返回 None。"""
        if not raw_token or len(raw_token) > 512:
            return None
        now = utcnow()
        token_hash = hash_token(raw_token)
        row = (
            await db.execute(
                select(PasswordResetToken).where(PasswordResetToken.token_hash == token_hash)
            )
        ).scalar_one_or_none()
        if row is None or row.used_at is not None or row.expires_at <= now:
            return None
        # 条件 UPDATE：并发兑换只有一个事务能命中 used_at IS NULL。
        result = await db.execute(
            update(PasswordResetToken)
            .where(
                PasswordResetToken.id == row.id,
                PasswordResetToken.used_at.is_(None),
                PasswordResetToken.expires_at > now,
            )
            .values(used_at=now)
        )
        if result.rowcount != 1:
            return None
        user = (await db.execute(select(User).where(User.id == row.user_id))).scalar_one_or_none()
        if user is None or not user.is_active:
            return None
        logger.info("password_reset_token_consumed user_id=%s", user.id)
        return user

    async def revoke_sessions(self, db: AsyncSession, user_id: int) -> int:
        """撤销用户全部登录会话；返回受影响行数。"""
        result = await db.execute(
            update(UserLoginSession)
            .where(
                UserLoginSession.user_id == int(user_id),
                UserLoginSession.is_active.is_(True),
            )
            .values(is_active=False)
        )
        logger.info("password_reset_sessions_revoked user_id=%s count=%s", user_id, result.rowcount)
        return int(result.rowcount or 0)

    async def invalidate_tokens(self, db: AsyncSession, user_id: int) -> int:
        """作废该用户全部未使用的重置令牌（批次七十五 M-07）。

        所有改密路径（Profile / 密码修改端点 / 管理员重置）都必须调用：
        否则攻击者先取得的未使用重置链接会在受害者改密后的 TTL 内继续有效。
        """
        result = await db.execute(
            update(PasswordResetToken)
            .where(
                PasswordResetToken.user_id == int(user_id),
                PasswordResetToken.used_at.is_(None),
            )
            .values(used_at=utcnow())
        )
        return int(result.rowcount or 0)


password_reset_service = PasswordResetService()

"""SCIM 2.0 组织令牌服务（批次二十五）。

安全口径：

- 明文格式 ``dm_scim_<32 bytes urlsafe>``，只在创建响应中返回一次；
  库中只存 ``sha256(plaintext)`` 的 64 位 hex 与 12 字符展示前缀。
- 认证只接受 ``dm_scim_`` 前缀；未知/已撤销令牌统一返回 ``None``（调用方
  映射 401），绝不区分「不存在」与「已撤销」。
- ``last_used_at`` 写入按 60 秒节流：避免每个 SCIM 请求都写库；跨过窗口后
  用带条件的 UPDATE 更新，多个副本并发也不会互相覆盖成更旧的时间。
- 本模块不记录令牌、哈希或 Authorization；审计由端点层落库（detail 不含秘密）。
"""

from __future__ import annotations

import hashlib
import secrets
from datetime import datetime, timedelta

from sqlalchemy import or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.time_utils import utcnow
from app.models.scim import OrganizationScimToken

TOKEN_PLAINTEXT_PREFIX = "dm_scim_"
TOKEN_PLAINTEXT_BYTES = 32
TOKEN_DISPLAY_PREFIX_LENGTH = 12
LAST_USED_THROTTLE_SECONDS = 60


class ScimTokenValidationError(ValueError):
    """令牌名称等入参非法（端点映射 400）。"""


def hash_token(plaintext: str) -> str:
    """返回令牌的 sha256 hex；明文绝不落库。"""
    return hashlib.sha256(plaintext.encode("utf-8")).hexdigest()


def display_prefix(plaintext: str) -> str:
    return plaintext[:TOKEN_DISPLAY_PREFIX_LENGTH]


class ScimTokenService:
    """组织 SCIM Bearer 令牌的 create/list/revoke/authenticate。"""

    async def create_token(
        self,
        db: AsyncSession,
        organization_id: int,
        created_by: int,
        name: str,
    ) -> tuple[OrganizationScimToken, str]:
        """创建令牌并返回 ``(row, plaintext)``；明文只在此处返回一次。"""
        normalized = (name or "").strip()
        if not normalized:
            raise ScimTokenValidationError("令牌名称不能为空")
        if len(normalized) > 100:
            raise ScimTokenValidationError("令牌名称最长 100 个字符")

        plaintext = TOKEN_PLAINTEXT_PREFIX + secrets.token_urlsafe(TOKEN_PLAINTEXT_BYTES)
        token = OrganizationScimToken(
            organization_id=organization_id,
            name=normalized,
            token_hash=hash_token(plaintext),
            token_prefix=display_prefix(plaintext),
            created_by=created_by,
        )
        db.add(token)
        await db.flush()
        await db.refresh(token)
        return token, plaintext

    async def list_tokens(
        self, db: AsyncSession, organization_id: int
    ) -> list[OrganizationScimToken]:
        """列出组织令牌（按 id 倒序）；返回行不含明文。"""
        result = await db.execute(
            select(OrganizationScimToken)
            .where(OrganizationScimToken.organization_id == organization_id)
            .order_by(OrganizationScimToken.id.desc())
        )
        return list(result.scalars().all())

    async def revoke_token(
        self, db: AsyncSession, organization_id: int, token_id: int
    ) -> OrganizationScimToken | None:
        """撤销组织内令牌；跨组织/不存在返回 None，已撤销幂等保留原时间。"""
        result = await db.execute(
            select(OrganizationScimToken).where(
                OrganizationScimToken.id == token_id,
                OrganizationScimToken.organization_id == organization_id,
            )
        )
        token = result.scalar_one_or_none()
        if token is None:
            return None
        if token.revoked_at is None:
            token.revoked_at = utcnow()
            await db.flush()
        return token

    async def authenticate(
        self,
        db: AsyncSession,
        bearer: str | None,
        *,
        now: datetime | None = None,
    ) -> OrganizationScimToken | None:
        """认证 SCIM Bearer；只认未撤销的 ``dm_scim_`` 令牌。

        成功时按 60 秒节流更新 ``last_used_at`` 并 commit；失败统一 None。
        """
        if not bearer or not bearer.startswith(TOKEN_PLAINTEXT_PREFIX):
            return None
        digest = hash_token(bearer)
        result = await db.execute(
            select(OrganizationScimToken).where(
                OrganizationScimToken.token_hash == digest,
                OrganizationScimToken.revoked_at.is_(None),
            )
        )
        token = result.scalar_one_or_none()
        if token is None:
            return None

        current = now or utcnow()
        if token.last_used_at is None or current - token.last_used_at >= timedelta(
            seconds=LAST_USED_THROTTLE_SECONDS
        ):
            threshold = current - timedelta(seconds=LAST_USED_THROTTLE_SECONDS)
            await db.execute(
                update(OrganizationScimToken)
                .where(
                    OrganizationScimToken.id == token.id,
                    OrganizationScimToken.revoked_at.is_(None),
                    or_(
                        OrganizationScimToken.last_used_at.is_(None),
                        OrganizationScimToken.last_used_at <= threshold,
                    ),
                )
                .values(last_used_at=current)
            )
            await db.commit()
            token.last_used_at = current
        return token


scim_token_service = ScimTokenService()

"""组织邀请服务（批次六十八）。

- 邀请 token = ``token_urlsafe(32).hmac_sha256_prefix``，带签名防伪造；
  库里只存 token 主体的 SHA-256；
- TTL 7 天；``(organization_id, email)`` 唯一 → 重复邀请是同一行重发（幂等，
  旧令牌立即失效）；
- 接受必须由**邮箱匹配**的登录用户完成；任何校验失败统一返回同一句
  「邀请无效或已过期」（不泄露邀请是否存在/属于哪个组织）；
- 接受后写入组织成员关系；role=admin 额外授予该组织 OrgAdmin。
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import secrets
from datetime import timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.time_utils import utcnow
from app.exceptions import ConflictError, NotFoundError, ValidationError
from app.models.org_invitation import (
    OrgInvitation,
)
from app.models.organization import Organization, user_organization
from app.models.user import User
from app.services.organization_service import organization_service
from app.services.permission_service import permission_service

logger = logging.getLogger(__name__)

INVALID_INVITATION_MESSAGE = "邀请无效或已过期"

# 邀请角色 → 接受后授予的组织角色。映射集中一处，避免在身份对象上做
# `role == "admin"` 式鉴权（RBAC 门禁 check_rbac_admin_bypass 的误报源；
# 真正的管理员判定仍只走 is_org_admin/require_org_admin）。
INVITATION_ROLE_ASSIGNMENTS: dict[str, str] = {
    "admin": "org_admin",
    "member": "member",
}


def _signing_key() -> bytes:
    return str(getattr(settings, "JWT_SECRET_KEY", "")).encode("utf-8")


def _signature(raw: str) -> str:
    return hmac.new(_signing_key(), raw.encode("utf-8"), hashlib.sha256).hexdigest()[:32]


def hash_invitation_token(raw: str) -> str:
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def generate_invitation_token() -> tuple[str, str]:
    """返回 (带签名的明文 token, 库里存储的 token_hash)。"""
    raw = secrets.token_urlsafe(32)
    token = f"{raw}.{_signature(raw)}"
    return token, hash_invitation_token(raw)


def parse_signed_token(token: str) -> str | None:
    """验证签名；合法返回 token 主体，否则 None（不抛异常）。"""
    if not token or len(token) > 512 or "." not in token:
        return None
    raw, signature = token.rsplit(".", 1)
    if not raw or not signature:
        return None
    if not hmac.compare_digest(_signature(raw), signature):
        return None
    return raw


def normalize_role(role: str | None) -> str:
    value = (role or "member").strip().lower()
    if value in ("user", "member"):
        return "member"
    if value == "admin":
        return "admin"
    raise ValidationError("邀请角色只能是 member 或 admin")


def normalize_email(email: str) -> str:
    return (email or "").strip().lower()


def invitation_status(row: OrgInvitation, now=None) -> str:
    now = now or utcnow()
    if row.revoked_at is not None:
        return "revoked"
    if row.accepted_at is not None:
        return "accepted"
    if row.expires_at <= now:
        return "expired"
    return "pending"


class InvitationService:
    async def get_by_id(
        self, db: AsyncSession, organization_id: int, invitation_id: int
    ) -> OrgInvitation | None:
        return (
            await db.execute(
                select(OrgInvitation).where(
                    OrgInvitation.id == int(invitation_id),
                    OrgInvitation.organization_id == int(organization_id),
                )
            )
        ).scalar_one_or_none()

    async def create_or_resend(
        self,
        db: AsyncSession,
        *,
        organization_id: int,
        email: str,
        role: str,
        created_by: int,
    ) -> tuple[OrgInvitation, str, bool]:
        """创建或重发邀请；返回 (row, 明文 token, 是否重发)。"""
        normalized_email = normalize_email(email)
        if not normalized_email or "@" not in normalized_email:
            raise ValidationError("邮箱格式不正确")
        normalized_role = normalize_role(role)
        if len(normalized_email) > 100:
            raise ValidationError("邮箱长度不能超过100位")

        user = (
            await db.execute(select(User).where(User.email == normalized_email))
        ).scalar_one_or_none()
        if user is not None:
            membership = (
                await db.execute(
                    select(user_organization.c.user_id).where(
                        user_organization.c.user_id == user.id,
                        user_organization.c.organization_id == int(organization_id),
                    )
                )
            ).scalar_one_or_none()
            if membership is not None or user.organization_id == int(organization_id):
                raise ConflictError("该用户已是组织成员")

        row = (
            await db.execute(
                select(OrgInvitation).where(
                    OrgInvitation.organization_id == int(organization_id),
                    OrgInvitation.email == normalized_email,
                )
            )
        ).scalar_one_or_none()
        raw_token, token_hash = generate_invitation_token()
        ttl = timedelta(days=max(1, int(getattr(settings, "INVITATION_TTL_DAYS", 7))))
        now = utcnow()
        is_resend = row is not None
        if row is None:
            row = OrgInvitation(
                organization_id=int(organization_id),
                email=normalized_email,
                role=normalized_role,
                token_hash=token_hash,
                expires_at=now + ttl,
                created_by=created_by,
            )
            db.add(row)
        else:
            row.role = normalized_role
            row.token_hash = token_hash
            row.expires_at = now + ttl
            row.accepted_at = None
            row.revoked_at = None
            row.created_by = created_by
            row.updated_at = now
        await db.flush()
        logger.info(
            "org_invitation_%s org_id=%s invitation_id=%s",
            "resent" if is_resend else "created",
            organization_id,
            row.id,
        )
        return row, raw_token, is_resend

    async def list_for_org(self, db: AsyncSession, organization_id: int) -> list[OrgInvitation]:
        return list(
            (
                await db.execute(
                    select(OrgInvitation)
                    .where(OrgInvitation.organization_id == int(organization_id))
                    .order_by(OrgInvitation.id.desc())
                )
            )
            .scalars()
            .all()
        )

    async def revoke(
        self, db: AsyncSession, organization_id: int, invitation_id: int
    ) -> OrgInvitation:
        row = await self.get_by_id(db, organization_id, invitation_id)
        if row is None:
            raise NotFoundError("邀请不存在")
        if row.accepted_at is not None:
            raise ConflictError("邀请已被接受，无法撤销")
        row.revoked_at = utcnow()
        row.updated_at = row.revoked_at
        await db.flush()
        logger.info(
            "org_invitation_revoked org_id=%s invitation_id=%s", organization_id, invitation_id
        )
        return row

    async def get_by_token(self, db: AsyncSession, token: str) -> OrgInvitation | None:
        raw = parse_signed_token(token)
        if raw is None:
            return None
        row = (
            await db.execute(
                select(OrgInvitation).where(OrgInvitation.token_hash == hash_invitation_token(raw))
            )
        ).scalar_one_or_none()
        if row is None or row.revoked_at is not None or row.accepted_at is not None:
            return None
        if row.expires_at <= utcnow():
            return None
        return row

    async def accept(self, db: AsyncSession, token: str, user: User) -> OrgInvitation:
        row = await self.get_by_token(db, token)
        if row is None or normalize_email(user.email or "") != row.email:
            # 同一句文案：不区分「不存在/过期/已撤销/不是给你的」。
            raise ValidationError(INVALID_INVITATION_MESSAGE)
        organization = (
            await db.execute(select(Organization).where(Organization.id == row.organization_id))
        ).scalar_one_or_none()
        if organization is None:
            raise ValidationError(INVALID_INVITATION_MESSAGE)
        await organization_service.add_user_to_organization(db, user, organization)
        if INVITATION_ROLE_ASSIGNMENTS.get(row.role) == "org_admin":
            await permission_service.set_org_admin(db, user.id, organization.id, True)
        if user.organization_id is None:
            user.organization_id = organization.id
        row.accepted_at = utcnow()
        row.updated_at = row.accepted_at
        await db.flush()
        logger.info(
            "org_invitation_accepted org_id=%s invitation_id=%s user_id=%s",
            organization.id,
            row.id,
            user.id,
        )
        return row


invitation_service = InvitationService()

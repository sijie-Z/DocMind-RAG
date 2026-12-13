"""SCIM 2.0 Users 供应语义（批次二十五）。

- 新建：``organization_id=令牌组织``、``role=user``、``scim_managed=1``、
  随机不可用密码哈希、邮箱小写、用户名由邮箱 local-part 派生并保证唯一；
  同时写 ``user_organization`` 成员关系与 ``user_scim_links``。
- 既有用户：仅当主组织等于令牌组织才可管理；邮箱属于其他组织一律 409
  ``uniqueness``（不泄露存在性），绝不跨租户接管。
- 禁用保护：组织 owner、平台超管、最后一名 active 组织管理员不可禁用。
- 角色：本批不改 ``users.role``（Groups 批次再做组→角色）。
"""

from __future__ import annotations

import asyncio
import secrets
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.time_utils import utcnow
from app.models.organization import Organization, user_organization
from app.models.rbac import ORG_ADMIN_ROLE_NAME, Role, user_organization_role_association
from app.models.scim import UserScimLink
from app.models.user import User


async def _cleanup_deprovisioned_identity(db: AsyncSession, user: User) -> None:
    """SCIM 停用 = 撤销公开会话分享 + 停用其触发器（批次七十五复审）。

    与管理员停用/删除同口径；不负责 commit，由调用方事务管理。
    """
    from app.services.session_service import revoke_session_shares
    from app.services.workflow_trigger_service import disable_triggers_for_creator

    await revoke_session_shares(db, user_id=user.id)
    await disable_triggers_for_creator(db, user.id, reason="scim_deprovisioned")


from app.scim.errors import ScimAPIError
from app.scim.patch_ops import PatchChanges, parse_active_value
from app.services.auth_service import auth_service

SCIM_USER_SCHEMA = "urn:ietf:params:scim:schemas:core:2.0:User"
SCIM_LIST_SCHEMA = "urn:ietf:params:scim:api:messages:2.0:ListResponse"
SCIM_PATCH_SCHEMA = "urn:ietf:params:scim:api:messages:2.0:PatchOp"

_USERNAME_ALLOWED = frozenset("abcdefghijklmnopqrstuvwxyz0123456789._-")


def invalid_value(detail: str = "SCIM 请求值非法") -> ScimAPIError:
    return ScimAPIError(400, detail, "invalidValue")


def uniqueness(detail: str = "userName 或 externalId 已存在") -> ScimAPIError:
    return ScimAPIError(409, detail, "uniqueness")


def _is_valid_email(email: str) -> bool:
    """线性邮箱形状校验（无正则，避免 CodeQL 多项式回溯）。

    规则：长度 <=100；无空白；恰好一个 ``@``；local/domain 非空；domain
    必须含 ``.``，且不得以 ``.`` 开头/结尾或含连续 ``..``。刻意不做 RFC
    5322 全家桶——IdP 的 userName 只需是可用邮箱形状。
    """
    if not email or len(email) > 100:
        return False
    if any(char.isspace() for char in email):
        return False
    if email.count("@") != 1:
        return False
    local, domain = email.split("@", 1)
    if not local or not domain:
        return False
    if "." not in domain:
        return False
    return not (domain.startswith(".") or domain.endswith(".") or ".." in domain)


def normalize_email(raw: Any) -> str:
    if not isinstance(raw, str) or not raw.strip():
        raise invalid_value("userName 必须是合法邮箱")
    email = raw.strip().lower()
    if not _is_valid_email(email):
        raise invalid_value("userName 必须是合法邮箱")
    return email


def split_full_name(full_name: str | None) -> tuple[str | None, str | None]:
    if not full_name:
        return None, None
    if " " in full_name:
        given, family = full_name.rsplit(" ", 1)
        return given or None, family or None
    return full_name, None


def combine_full_name(given: str | None, family: str | None) -> str | None:
    parts = [part for part in (given, family) if part]
    combined = " ".join(parts) or None
    if combined is not None and len(combined) > 100:
        raise invalid_value("name 组合长度不能超过 100 字符")
    return combined


def _parse_name(value: Any) -> tuple[str | None, str | None]:
    if value is None:
        return None, None
    if not isinstance(value, dict):
        raise invalid_value("name 必须是对象")
    parts: list[str | None] = []
    for key in ("givenName", "familyName"):
        raw = value.get(key)
        if raw is None:
            parts.append(None)
            continue
        if not isinstance(raw, str) or len(raw) > 100:
            raise invalid_value("name 子字段必须是不超过 100 字符的字符串")
        parts.append(raw.strip() or None)
    return parts[0], parts[1]


def _validate_emails(payload: dict[str, Any], email: str) -> None:
    if "emails" not in payload:
        return
    emails = payload["emails"]
    if not isinstance(emails, list) or not emails:
        raise invalid_value("emails 必须是非空数组")
    values: list[str] = []
    for item in emails:
        if not isinstance(item, dict) or not isinstance(item.get("value"), str):
            raise invalid_value("emails[].value 必须是字符串")
        values.append(item["value"].strip().lower())
    if email not in values:
        raise invalid_value("emails 必须包含 userName 对应的邮箱")


def _parse_active(payload: dict[str, Any], default: bool) -> bool:
    if "active" not in payload:
        return default
    return parse_active_value(payload["active"])


def _parse_external_id(payload: dict[str, Any]) -> tuple[bool, str | None]:
    if "externalId" not in payload:
        return False, None
    raw = payload["externalId"]
    if raw is None:
        return True, None
    if not isinstance(raw, str) or len(raw) > 255:
        raise invalid_value("externalId 必须是不超过 255 字符的字符串")
    stripped = raw.strip()
    return True, stripped or None


def _base_username(email: str) -> str:
    local = email.split("@", 1)[0].lower()
    chars: list[str] = []
    previous_dash = False
    for char in local:
        if char in _USERNAME_ALLOWED:
            chars.append(char)
            previous_dash = char == "-"
        elif not previous_dash:
            chars.append("-")
            previous_dash = True
    candidate = "".join(chars).strip(".-_")
    return candidate[:40] or "scim-user"


async def _unique_username(db: AsyncSession, email: str) -> str:
    base = _base_username(email)
    candidate = base
    suffix_index = 2
    while (
        await db.execute(select(User.id).where(User.username == candidate).limit(1))
    ).scalar_one_or_none() is not None:
        suffix = f"-{suffix_index}"
        candidate = f"{base[: 50 - len(suffix)]}{suffix}"
        suffix_index += 1
    return candidate


async def get_organization(db: AsyncSession, organization_id: int) -> Organization | None:
    return await db.get(Organization, organization_id)


async def get_user_in_org(db: AsyncSession, organization_id: int, user_id: int) -> User | None:
    result = await db.execute(
        select(User).where(
            User.id == user_id,
            User.organization_id == organization_id,
        )
    )
    return result.scalar_one_or_none()


async def get_link(db: AsyncSession, organization_id: int, user_id: int) -> UserScimLink | None:
    result = await db.execute(
        select(UserScimLink).where(
            UserScimLink.organization_id == organization_id,
            UserScimLink.user_id == user_id,
        )
    )
    return result.scalar_one_or_none()


async def get_links_for_users(
    db: AsyncSession, organization_id: int, user_ids: list[int]
) -> dict[int, UserScimLink]:
    if not user_ids:
        return {}
    result = await db.execute(
        select(UserScimLink).where(
            UserScimLink.organization_id == organization_id,
            UserScimLink.user_id.in_(user_ids),
        )
    )
    return {link.user_id: link for link in result.scalars().all()}


async def find_user_by_email(db: AsyncSession, email: str) -> User | None:
    result = await db.execute(select(User).where(func.lower(User.email) == email.lower()).limit(1))
    return result.scalar_one_or_none()


async def get_link_by_external_id(
    db: AsyncSession, organization_id: int, external_id: str
) -> UserScimLink | None:
    result = await db.execute(
        select(UserScimLink).where(
            UserScimLink.organization_id == organization_id,
            UserScimLink.external_id == external_id,
        )
    )
    return result.scalar_one_or_none()


async def _ensure_external_id_available(
    db: AsyncSession, organization_id: int, external_id: str | None, user_id: int | None
) -> None:
    if external_id is None:
        return
    existing = await get_link_by_external_id(db, organization_id, external_id)
    if existing is not None and existing.user_id != user_id:
        raise uniqueness("externalId 已被本组织其他用户使用")


async def _has_org_admin(db: AsyncSession, organization_id: int, user_id: int) -> bool:
    result = await db.execute(
        select(user_organization_role_association.c.user_id)
        .join(Role, Role.id == user_organization_role_association.c.role_id)
        .where(
            user_organization_role_association.c.user_id == user_id,
            user_organization_role_association.c.organization_id == organization_id,
            Role.name == ORG_ADMIN_ROLE_NAME,
        )
        .limit(1)
    )
    return result.first() is not None


async def ensure_can_deactivate(db: AsyncSession, organization: Organization, user: User) -> None:
    """禁用保护：owner / 平台超管 / 最后一名 active 组织管理员。"""
    if bool(getattr(user, "is_superuser", False)):
        raise ScimAPIError(409, "平台超级管理员不能被 SCIM 禁用", "mutability")
    if organization.owner_id == user.id:
        raise ScimAPIError(409, "组织所有者不能被 SCIM 禁用", "mutability")
    if not await _has_org_admin(db, organization.id, user.id):
        return
    others = await db.execute(
        select(func.count())
        .select_from(user_organization_role_association)
        .join(User, User.id == user_organization_role_association.c.user_id)
        .join(Role, Role.id == user_organization_role_association.c.role_id)
        .where(
            user_organization_role_association.c.organization_id == organization.id,
            Role.name == ORG_ADMIN_ROLE_NAME,
            User.is_active.is_(True),
            User.id != user.id,
        )
    )
    if (others.scalar() or 0) == 0:
        raise ScimAPIError(409, "最后一名组织管理员不能被 SCIM 禁用", "mutability")


async def create_user(
    db: AsyncSession, organization: Organization, payload: Any
) -> tuple[User, UserScimLink]:
    if not isinstance(payload, dict):
        raise ScimAPIError(400, "请求体必须是 JSON 对象", "invalidSyntax")
    email = normalize_email(payload.get("userName"))
    _validate_emails(payload, email)
    given, family = _parse_name(payload.get("name"))
    active = _parse_active(payload, default=True)
    _, external_id = _parse_external_id(payload)

    if await find_user_by_email(db, email) is not None:
        # 同组织重复与跨组织占用同一响应：不泄露邮箱归属。
        raise uniqueness()
    await _ensure_external_id_available(db, organization.id, external_id, None)

    username = await _unique_username(db, email)
    # 随机且不保留的密码：SCIM 账号只能通过 IdP 登录；本地密码不可知。
    hashed_password = await asyncio.to_thread(auth_service.hash_password, secrets.token_urlsafe(32))
    user = User(
        username=username,
        email=email,
        hashed_password=hashed_password,
        full_name=combine_full_name(given, family),
        organization_id=organization.id,
        role="user",
        is_active=active,
        scim_managed=True,
    )
    db.add(user)
    await db.flush()

    await db.execute(
        user_organization.insert().values(user_id=user.id, organization_id=organization.id)
    )
    link = UserScimLink(
        organization_id=organization.id,
        user_id=user.id,
        external_id=external_id,
    )
    db.add(link)
    await db.flush()
    await db.refresh(user)
    await db.refresh(link)
    return user, link


async def replace_user(
    db: AsyncSession,
    organization: Organization,
    user: User,
    payload: Any,
    link: UserScimLink | None,
) -> tuple[User, UserScimLink | None]:
    """PUT 全量替换（userName/name/emails/active/externalId）。"""
    if not isinstance(payload, dict):
        raise ScimAPIError(400, "请求体必须是 JSON 对象", "invalidSyntax")

    email = normalize_email(payload.get("userName"))
    _validate_emails(payload, email)
    existing = await find_user_by_email(db, email)
    if existing is not None and existing.id != user.id:
        raise uniqueness()

    if "name" in payload:
        given, family = _parse_name(payload.get("name"))
    else:
        given, family = None, None
    full_name = combine_full_name(given, family)

    external_set, external_id = _parse_external_id(payload)
    if not external_set:
        external_id = None
    await _ensure_external_id_available(db, organization.id, external_id, user.id)

    active = _parse_active(payload, default=True)
    was_active = bool(user.is_active)
    if active is False and user.is_active:
        await ensure_can_deactivate(db, organization, user)

    user.email = email
    user.full_name = full_name
    user.is_active = active
    user.scim_managed = True
    user.updated_at = utcnow()
    if was_active and active is False:
        await _cleanup_deprovisioned_identity(db, user)

    if link is None:
        link = UserScimLink(organization_id=organization.id, user_id=user.id)
        db.add(link)
    link.external_id = external_id
    await db.flush()
    await db.refresh(user)
    await db.refresh(link)
    return user, link


async def apply_patch(
    db: AsyncSession,
    organization: Organization,
    user: User,
    link: UserScimLink | None,
    changes: PatchChanges,
) -> tuple[User, UserScimLink | None]:
    if changes.given_set or changes.family_set:
        given, family = split_full_name(user.full_name)
        if changes.given_set:
            given = changes.given
        if changes.family_set:
            family = changes.family
        user.full_name = combine_full_name(given, family)

    if changes.external_id_set:
        await _ensure_external_id_available(db, organization.id, changes.external_id, user.id)
        if link is None:
            link = UserScimLink(organization_id=organization.id, user_id=user.id)
            db.add(link)
        link.external_id = changes.external_id

    if changes.active_set:
        was_active = bool(user.is_active)
        if changes.active is False and user.is_active:
            await ensure_can_deactivate(db, organization, user)
        user.is_active = changes.active
        if was_active and changes.active is False:
            await _cleanup_deprovisioned_identity(db, user)

    user.scim_managed = True
    user.updated_at = utcnow()
    await db.flush()
    if link is not None:
        await db.refresh(link)
    await db.refresh(user)
    return user, link


async def deactivate_user(db: AsyncSession, organization: Organization, user: User) -> bool:
    """软禁用；返回是否发生了状态变化（调用方据此决定审计）。"""
    if not user.is_active:
        user.scim_managed = True
        return False
    await ensure_can_deactivate(db, organization, user)
    user.is_active = False
    user.scim_managed = True
    user.updated_at = utcnow()
    await _cleanup_deprovisioned_identity(db, user)
    await db.flush()
    return True


def user_resource(user: User, link: UserScimLink | None, base_url: str) -> dict[str, Any]:
    given, family = split_full_name(user.full_name)
    meta: dict[str, Any] = {
        "resourceType": "User",
        "location": f"{base_url.rstrip('/')}/scim/v2/Users/{user.id}",
    }
    if user.created_at is not None:
        meta["created"] = user.created_at.isoformat()
    modified = user.updated_at or user.created_at
    if modified is not None:
        meta["lastModified"] = modified.isoformat()
    return {
        "schemas": [SCIM_USER_SCHEMA],
        "id": str(user.id),
        "userName": user.email,
        "name": {"givenName": given, "familyName": family},
        "emails": [{"value": user.email, "type": "work", "primary": True}],
        "active": bool(user.is_active),
        "externalId": link.external_id if link is not None else None,
        "meta": meta,
    }


async def list_users(
    db: AsyncSession,
    organization_id: int,
    start_index: int,
    count: int,
    scim_filter,
) -> tuple[list[tuple[User, UserScimLink | None]], int]:
    """返回 ``(当前页用户+链接, totalResults)``；所有条件都带组织边界。"""
    conditions = [User.organization_id == organization_id]
    if scim_filter is not None:
        if scim_filter.attribute == "userName":
            conditions.append(func.lower(User.email) == str(scim_filter.value).lower())
        elif scim_filter.attribute == "externalId":
            conditions.append(
                User.id.in_(
                    select(UserScimLink.user_id).where(
                        UserScimLink.organization_id == organization_id,
                        UserScimLink.external_id == scim_filter.value,
                    )
                )
            )
        elif scim_filter.attribute == "active":
            conditions.append(User.is_active.is_(bool(scim_filter.value)))

    total = (
        await db.execute(select(func.count()).select_from(User).where(*conditions))
    ).scalar() or 0
    result = await db.execute(
        select(User).where(*conditions).order_by(User.id).offset(start_index - 1).limit(count)
    )
    users = list(result.scalars().all())
    links = await get_links_for_users(db, organization_id, [user.id for user in users])
    return [(user, links.get(user.id)) for user in users], total

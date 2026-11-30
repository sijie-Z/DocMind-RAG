"""SCIM 2.0 Users 协议端点（批次二十五），挂载于应用根 ``/scim/v2``。

- 认证：``Authorization: Bearer dm_scim_...``；令牌即组织边界，所有资源查询
  都限定在令牌组织内。
- 响应：``application/scim+json``；错误走 SCIM Error body。
- ``SCIM_ENABLED=false``：包括请求体非法时也先由路由级依赖返回 404。
- 审计 actor = 令牌创建者；detail 只含布尔/计数，不含邮箱、外部 ID、令牌。
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from typing import Any

from fastapi import APIRouter, Depends, Request, Response
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.database import get_db
from app.scim import group_roles as scim_group_roles
from app.scim import groups as scim_groups
from app.scim import service as scim_users
from app.scim.errors import ScimAPIError, scim_json_response
from app.scim.filters import parse_filter, parse_group_filter
from app.scim.patch_ops import parse_patch
from app.services.audit_service import audit_service
from app.services.notification_service import create_notification
from app.services.scim_service import scim_token_service

logger = logging.getLogger(__name__)

TRANSITION_ACTION = {
    (True, False): "scim_user_deactivate",
    (False, True): "scim_user_reactivate",
}

_bearer = HTTPBearer(auto_error=False)


@dataclass(frozen=True)
class ScimIdentity:
    organization_id: int
    token_id: int
    actor_id: int


async def require_scim_enabled() -> None:
    """全局关闭时 SCIM 协议面一律 404（不暴露端点形状）。"""
    if not bool(getattr(settings, "SCIM_ENABLED", False)):
        raise ScimAPIError(404, "SCIM 未启用")


async def scim_identity(
    credentials: HTTPAuthorizationCredentials | None = Depends(_bearer),
    db: AsyncSession = Depends(get_db),
) -> ScimIdentity:
    """Bearer 令牌认证；只接受未撤销的 ``dm_scim_`` 令牌。"""
    raw = credentials.credentials if credentials is not None else None
    token = await scim_token_service.authenticate(db, raw)
    if token is None:
        # 缺失、前缀不对、未知、已撤销统一 401；不区分原因。
        raise ScimAPIError(401, "SCIM 令牌无效或已撤销")
    return ScimIdentity(
        organization_id=token.organization_id,
        token_id=token.id,
        actor_id=token.created_by,
    )


router = APIRouter(dependencies=[Depends(require_scim_enabled)])


async def _body(request: Request) -> Any:
    try:
        payload = await request.json()
    except (ValueError, UnicodeDecodeError) as exc:
        raise ScimAPIError(400, "请求体不是合法 JSON", "invalidSyntax") from exc
    if not isinstance(payload, dict):
        raise ScimAPIError(400, "请求体必须是 JSON 对象", "invalidSyntax")
    return payload


def _query_int(
    request: Request,
    name: str,
    default: int,
    *,
    minimum: int,
    maximum: int,
    clamp_min: bool = False,
) -> int:
    raw = request.query_params.get(name)
    if raw is None or raw == "":
        return default
    try:
        value = int(raw)
    except (TypeError, ValueError) as exc:
        raise ScimAPIError(400, f"{name} 必须是整数", "invalidValue") from exc
    if value < minimum:
        if not clamp_min:
            raise ScimAPIError(400, f"{name} 不能小于 {minimum}", "invalidValue")
        value = minimum
    return min(value, maximum)


def _user_id_or_404(raw: str) -> int:
    try:
        return int(raw)
    except (TypeError, ValueError) as exc:
        raise ScimAPIError(404, "User 不存在") from exc


def _group_id_or_404(raw: str) -> int:
    try:
        return int(raw)
    except (TypeError, ValueError) as exc:
        raise ScimAPIError(404, "Group 不存在") from exc


async def _organization_or_401(db: AsyncSession, identity: ScimIdentity):
    organization = await scim_users.get_organization(db, identity.organization_id)
    if organization is None:
        # 令牌外键指向的组织已被删除时令牌会级联删除；此处仅防御。
        raise ScimAPIError(401, "SCIM 令牌无效或已撤销")
    return organization


async def _audit(identity: ScimIdentity, action: str, user_id: int, detail: dict[str, Any]) -> None:
    try:
        await audit_service.log_activity(
            user_id=identity.actor_id,
            action=action,
            target_type="scim_user",
            target_id=str(user_id),
            detail=json.dumps(detail, ensure_ascii=False),
        )
    except Exception as exc:  # noqa: BLE001 - 审计失败不改变已提交的供应结果
        logger.warning("scim_audit_failed action=%s error=%s", action, type(exc).__name__)


def _transition_action(was_active: bool, user) -> str:
    return TRANSITION_ACTION.get((was_active, bool(user.is_active)), "scim_user_update")


async def _audit_group(
    identity: ScimIdentity, action: str, group_id: int, detail: dict[str, Any]
) -> None:
    """组审计 actor = 令牌创建者；detail 只含计数/布尔，绝不含组名/邮箱/令牌。"""
    try:
        await audit_service.log_activity(
            user_id=identity.actor_id,
            action=action,
            target_type="scim_group",
            target_id=str(group_id),
            detail=json.dumps(detail, ensure_ascii=False),
        )
    except Exception as exc:  # noqa: BLE001 - 审计失败不改变已提交的供应结果
        logger.warning("scim_audit_failed action=%s error=%s", action, type(exc).__name__)


def _sync_audit_detail(sync: scim_group_roles.RoleSyncResult) -> dict[str, int]:
    return {
        "affected": sync.affected,
        "changed": sync.changed,
        "skipped": sync.skipped,
        "skipped_owner": sync.skipped_owner,
        "skipped_last_admin": sync.skipped_last_admin,
        "skipped_superuser": sync.skipped_superuser,
    }


async def _audit_role_sync(
    identity: ScimIdentity, group_id: int, sync: scim_group_roles.RoleSyncResult
) -> None:
    # 映射未启用/无受影响用户时不产生噪声审计。
    if sync.mapping_enabled and sync.affected:
        await _audit_group(identity, "scim_group_role_sync", group_id, _sync_audit_detail(sync))


@router.get("/ServiceProviderConfig")
async def service_provider_config(
    request: Request,
    identity: ScimIdentity = Depends(scim_identity),  # noqa: ARG001 - 强制认证
):
    base = str(request.base_url).rstrip("/")
    return scim_json_response(
        {
            "schemas": ["urn:ietf:params:scim:schemas:core:2.0:ServiceProviderConfig"],
            "documentationUri": None,
            "patch": {"supported": True},
            "bulk": {"supported": False, "maxOperations": 0, "maxPayloadSize": 0},
            "filter": {"supported": True, "maxResults": 500},
            "changePassword": {"supported": False},
            "sort": {"supported": False},
            "etag": {"supported": False},
            "authenticationSchemes": [
                {
                    "type": "oauthbearertoken",
                    "name": "OAuth Bearer Token",
                    "description": "Organization SCIM token (dm_scim_...)",
                    "primary": True,
                }
            ],
            "meta": {
                "resourceType": "ServiceProviderConfig",
                "location": f"{base}/scim/v2/ServiceProviderConfig",
            },
        }
    )


@router.get("/Users")
async def list_users(
    request: Request,
    identity: ScimIdentity = Depends(scim_identity),
    db: AsyncSession = Depends(get_db),
):
    # RFC 7644：startIndex 是 1-based；0/负数按最左页处理（clamp 到 1）。
    start_index = _query_int(request, "startIndex", 1, minimum=1, maximum=2**31 - 1, clamp_min=True)
    count = _query_int(request, "count", 100, minimum=0, maximum=500)
    scim_filter = parse_filter(request.query_params.get("filter"))
    rows, total = await scim_users.list_users(
        db, identity.organization_id, start_index, count, scim_filter
    )
    base = str(request.base_url)
    resources = [scim_users.user_resource(user, link, base) for user, link in rows]
    return scim_json_response(
        {
            "schemas": [scim_users.SCIM_LIST_SCHEMA],
            "totalResults": total,
            "itemsPerPage": len(resources),
            "startIndex": start_index,
            "Resources": resources,
        }
    )


@router.post("/Users")
async def create_user(
    request: Request,
    identity: ScimIdentity = Depends(scim_identity),
    db: AsyncSession = Depends(get_db),
):
    organization = await _organization_or_401(db, identity)
    payload = await _body(request)
    try:
        user, link = await scim_users.create_user(db, organization, payload)
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise scim_users.uniqueness() from exc
    except ScimAPIError:
        await db.rollback()
        raise

    try:
        await create_notification(
            db,
            user_id=user.id,
            title="账号已开通",
            content="您的账号已由企业身份提供方（SCIM）开通。",
            type="system",
        )
    except Exception as exc:  # noqa: BLE001 - 通知失败不回滚已完成的供应
        logger.warning("scim_notify_failed user_id=%s error=%s", user.id, type(exc).__name__)

    await _audit(
        identity,
        "scim_user_create",
        user.id,
        {"active": bool(user.is_active), "external_id_set": link.external_id is not None},
    )
    return scim_json_response(
        scim_users.user_resource(user, link, str(request.base_url)), status_code=201
    )


@router.get("/Users/{user_id}")
async def get_user(
    user_id: str,
    request: Request,
    identity: ScimIdentity = Depends(scim_identity),
    db: AsyncSession = Depends(get_db),
):
    user = await scim_users.get_user_in_org(db, identity.organization_id, _user_id_or_404(user_id))
    if user is None:
        raise ScimAPIError(404, "User 不存在")
    link = await scim_users.get_link(db, identity.organization_id, user.id)
    return scim_json_response(scim_users.user_resource(user, link, str(request.base_url)))


@router.put("/Users/{user_id}")
async def put_user(
    user_id: str,
    request: Request,
    identity: ScimIdentity = Depends(scim_identity),
    db: AsyncSession = Depends(get_db),
):
    user = await scim_users.get_user_in_org(db, identity.organization_id, _user_id_or_404(user_id))
    if user is None:
        raise ScimAPIError(404, "User 不存在")
    link = await scim_users.get_link(db, identity.organization_id, user.id)
    payload = await _body(request)
    was_active = bool(user.is_active)
    was_email = user.email
    was_name = user.full_name
    try:
        user, link = await scim_users.replace_user(
            db, await _organization_or_401(db, identity), user, payload, link
        )
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise scim_users.uniqueness() from exc
    except ScimAPIError:
        await db.rollback()
        raise

    await _audit(
        identity,
        _transition_action(was_active, user),
        user.id,
        {
            "email_changed": user.email != was_email,
            "name_changed": user.full_name != was_name,
            "active": bool(user.is_active),
        },
    )
    return scim_json_response(scim_users.user_resource(user, link, str(request.base_url)))


@router.patch("/Users/{user_id}")
async def patch_user(
    user_id: str,
    request: Request,
    identity: ScimIdentity = Depends(scim_identity),
    db: AsyncSession = Depends(get_db),
):
    user = await scim_users.get_user_in_org(db, identity.organization_id, _user_id_or_404(user_id))
    if user is None:
        raise ScimAPIError(404, "User 不存在")
    link = await scim_users.get_link(db, identity.organization_id, user.id)
    changes = parse_patch(await _body(request))
    was_active = bool(user.is_active)
    only_active = (
        changes.active_set
        and not changes.given_set
        and not changes.family_set
        and not changes.external_id_set
    )
    try:
        user, link = await scim_users.apply_patch(
            db, await _organization_or_401(db, identity), user, link, changes
        )
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise scim_users.uniqueness() from exc
    except ScimAPIError:
        await db.rollback()
        raise

    action = _transition_action(was_active, user) if only_active else "scim_user_update"
    await _audit(
        identity,
        action,
        user.id,
        {
            "active": bool(user.is_active),
            "name_changed": changes.given_set or changes.family_set,
            "external_id_changed": changes.external_id_set,
        },
    )
    return scim_json_response(scim_users.user_resource(user, link, str(request.base_url)))


@router.delete("/Users/{user_id}", status_code=204)
async def delete_user(
    user_id: str,
    identity: ScimIdentity = Depends(scim_identity),
    db: AsyncSession = Depends(get_db),
):
    user = await scim_users.get_user_in_org(db, identity.organization_id, _user_id_or_404(user_id))
    if user is None:
        raise ScimAPIError(404, "User 不存在")
    organization = await _organization_or_401(db, identity)
    try:
        changed = await scim_users.deactivate_user(db, organization, user)
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise scim_users.uniqueness() from exc
    except ScimAPIError:
        await db.rollback()
        raise

    if changed:
        await _audit(
            identity,
            "scim_user_deactivate",
            user.id,
            {"active": False, "via": "delete"},
        )
    return Response(status_code=204, media_type="application/scim+json")


# ── SCIM 2.0 Groups（批次二十六）─────────────────────────────────────


@router.get("/Groups")
async def list_groups(
    request: Request,
    identity: ScimIdentity = Depends(scim_identity),
    db: AsyncSession = Depends(get_db),
):
    # RFC 7644：startIndex 是 1-based；0/负数按最左页处理（clamp 到 1）。
    start_index = _query_int(request, "startIndex", 1, minimum=1, maximum=2**31 - 1, clamp_min=True)
    # count=0 与 Users 口径一致：合法但返回空页（totalResults 仍为过滤后总数）。
    count = _query_int(request, "count", 100, minimum=0, maximum=500)
    scim_filter = parse_group_filter(request.query_params.get("filter"))
    rows, total = await scim_groups.list_groups(
        db, identity.organization_id, start_index, count, scim_filter
    )
    base = str(request.base_url)
    resources = [scim_groups.group_resource(group, members, base) for group, members in rows]
    return scim_json_response(
        {
            "schemas": [scim_groups.SCIM_LIST_SCHEMA],
            "totalResults": total,
            "itemsPerPage": len(resources),
            "startIndex": start_index,
            "Resources": resources,
        }
    )


@router.post("/Groups")
async def create_group(
    request: Request,
    identity: ScimIdentity = Depends(scim_identity),
    db: AsyncSession = Depends(get_db),
):
    organization = await _organization_or_401(db, identity)
    # 固定锁序：组织行最先（组/角色同步与组织成员转移路径共用此顺序）。
    await scim_group_roles.lock_organization_for_group_sync(db, organization.id)
    payload = await _body(request)
    try:
        group, member_ids = await scim_groups.create_group(db, organization, payload)
        group_id = group.id
        members = await scim_groups.get_member_users(db, group_id)
        resource = scim_groups.group_resource(group, members, str(request.base_url))
        mapping = await scim_group_roles.load_group_role_mapping(db, organization.id)
        sync = await scim_group_roles.sync_roles_for_users(db, organization, member_ids, mapping)
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise scim_groups.uniqueness() from exc
    except ScimAPIError:
        await db.rollback()
        raise

    await _audit_group(identity, "scim_group_create", group_id, {"member_count": len(member_ids)})
    await _audit_role_sync(identity, group_id, sync)
    return scim_json_response(resource, status_code=201)


@router.get("/Groups/{group_id}")
async def get_group(
    group_id: str,
    request: Request,
    identity: ScimIdentity = Depends(scim_identity),
    db: AsyncSession = Depends(get_db),
):
    group = await scim_groups.get_group_in_org(
        db, identity.organization_id, _group_id_or_404(group_id)
    )
    if group is None:
        raise ScimAPIError(404, "Group 不存在")
    members = await scim_groups.get_member_users(db, group.id)
    return scim_json_response(scim_groups.group_resource(group, members, str(request.base_url)))


@router.put("/Groups/{group_id}")
async def put_group(
    group_id: str,
    request: Request,
    identity: ScimIdentity = Depends(scim_identity),
    db: AsyncSession = Depends(get_db),
):
    await scim_group_roles.lock_organization_for_group_sync(db, identity.organization_id)
    group = await scim_groups.get_group_in_org(
        db, identity.organization_id, _group_id_or_404(group_id)
    )
    if group is None:
        raise ScimAPIError(404, "Group 不存在")
    organization = await _organization_or_401(db, identity)
    payload = await _body(request)
    before_display = group.display_name
    before_external = group.external_id
    try:
        group, old_member_ids, new_member_ids = await scim_groups.replace_group(
            db, organization, group, payload
        )
        group_id_value = group.id
        members = await scim_groups.get_member_users(db, group_id_value)
        resource = scim_groups.group_resource(group, members, str(request.base_url))
        display_changed = group.display_name != before_display
        external_changed = group.external_id != before_external
        affected = sorted(set(old_member_ids) | set(new_member_ids))
        mapping = await scim_group_roles.load_group_role_mapping(db, organization.id)
        sync = await scim_group_roles.sync_roles_for_users(db, organization, affected, mapping)
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise scim_groups.uniqueness() from exc
    except ScimAPIError:
        await db.rollback()
        raise

    await _audit_group(
        identity,
        "scim_group_update",
        group_id_value,
        {
            "member_count": len(new_member_ids),
            "display_name_changed": display_changed,
            "external_id_changed": external_changed,
        },
    )
    await _audit_role_sync(identity, group_id_value, sync)
    return scim_json_response(resource)


@router.patch("/Groups/{group_id}")
async def patch_group(
    group_id: str,
    request: Request,
    identity: ScimIdentity = Depends(scim_identity),
    db: AsyncSession = Depends(get_db),
):
    await scim_group_roles.lock_organization_for_group_sync(db, identity.organization_id)
    group = await scim_groups.get_group_in_org(
        db, identity.organization_id, _group_id_or_404(group_id)
    )
    if group is None:
        raise ScimAPIError(404, "Group 不存在")
    organization = await _organization_or_401(db, identity)
    changes = scim_groups.parse_group_patch(await _body(request))
    before_display = group.display_name
    before_external = group.external_id
    try:
        group, old_member_ids, new_member_ids = await scim_groups.apply_group_patch(
            db, organization, group, changes
        )
        group_id_value = group.id
        members = await scim_groups.get_member_users(db, group_id_value)
        resource = scim_groups.group_resource(group, members, str(request.base_url))
        display_changed = group.display_name != before_display
        external_changed = group.external_id != before_external
        affected = sorted(set(old_member_ids) | set(new_member_ids))
        mapping = await scim_group_roles.load_group_role_mapping(db, organization.id)
        sync = await scim_group_roles.sync_roles_for_users(db, organization, affected, mapping)
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise scim_groups.uniqueness() from exc
    except ScimAPIError:
        await db.rollback()
        raise

    await _audit_group(
        identity,
        "scim_group_update",
        group_id_value,
        {
            "member_count": len(new_member_ids),
            "display_name_changed": display_changed,
            "external_id_changed": external_changed,
        },
    )
    await _audit_role_sync(identity, group_id_value, sync)
    return scim_json_response(resource)


@router.delete("/Groups/{group_id}", status_code=204)
async def delete_group(
    group_id: str,
    identity: ScimIdentity = Depends(scim_identity),
    db: AsyncSession = Depends(get_db),
):
    await scim_group_roles.lock_organization_for_group_sync(db, identity.organization_id)
    group = await scim_groups.get_group_in_org(
        db, identity.organization_id, _group_id_or_404(group_id)
    )
    if group is None:
        raise ScimAPIError(404, "Group 不存在")
    organization = await _organization_or_401(db, identity)
    group_id_value = group.id
    try:
        member_ids = await scim_groups.delete_group(db, group)
        mapping = await scim_group_roles.load_group_role_mapping(db, organization.id)
        sync = await scim_group_roles.sync_roles_for_users(db, organization, member_ids, mapping)
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise scim_groups.uniqueness() from exc
    except ScimAPIError:
        await db.rollback()
        raise

    await _audit_group(
        identity, "scim_group_delete", group_id_value, {"member_count": len(member_ids)}
    )
    await _audit_role_sync(identity, group_id_value, sync)
    return Response(status_code=204, media_type="application/scim+json")

"""SCIM 2.0 Groups 供应语义（批次二十六）。

- 所有查询都以令牌组织为边界：跨组织 group id 一律 404；成员只允许令牌
  组织内的用户（``User.organization_id``），否则 400 ``invalidValue``，
  不泄露用户归属。
- 唯一性：``(organization_id, displayName)``（大小写不敏感）与
  ``(organization_id, externalId)``；冲突统一 409 ``uniqueness``，响应体
  不区分是哪一个属性冲突。
- PUT 全量替换 displayName/externalId/members；PATCH 支持 add/replace/remove
  的 displayName/externalId/members（含 Okta 风格「无 path + value 对象」）。
- 本模块**不写角色**：组→角色同步在 :mod:`app.scim.group_roles`，写入唯一
  权威是 ``permission_service.set_org_admin``。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.time_utils import utcnow
from app.models.organization import Organization
from app.models.scim import OrganizationScimGroup, OrganizationScimGroupMember
from app.models.user import User
from app.scim.errors import ScimAPIError

SCIM_GROUP_SCHEMA = "urn:ietf:params:scim:schemas:core:2.0:Group"
SCIM_LIST_SCHEMA = "urn:ietf:params:scim:api:messages:2.0:ListResponse"
SCIM_PATCH_SCHEMA = "urn:ietf:params:scim:api:messages:2.0:PatchOp"

_MEMBER_ADD = "add"
_MEMBER_REPLACE = "replace"
_MEMBER_REMOVE = "remove"
_SUPPORTED_GROUP_PATHS = {"displayname", "externalid", "members"}


def invalid_value(detail: str = "SCIM 请求值非法") -> ScimAPIError:
    return ScimAPIError(400, detail, "invalidValue")


def invalid_syntax(detail: str = "PATCH 请求体非法") -> ScimAPIError:
    return ScimAPIError(400, detail, "invalidSyntax")


def invalid_path(path: str) -> ScimAPIError:
    return ScimAPIError(400, f"不支持的 PATCH 路径: {path}", "invalidPath")


def uniqueness(detail: str = "displayName 或 externalId 已存在") -> ScimAPIError:
    # 调用方对 displayName 与 externalId 冲突使用同一 detail：不泄露冲突属性。
    return ScimAPIError(409, detail, "uniqueness")


def normalize_display_name(raw: Any) -> str:
    if not isinstance(raw, str):
        raise invalid_value("displayName 必须是非空字符串")
    display_name = raw.strip()
    if not display_name:
        raise invalid_value("displayName 必须是非空字符串")
    # 与 SSO group_role_mapping 的键上限（sso_service.ROLE_GROUP_MAX_LENGTH=128）
    # 对齐：更长的组名永远无法命中映射，必须在协议层拒绝。
    if len(display_name) > 128:
        raise invalid_value("displayName 不能超过 128 字符")
    return display_name


def parse_external_id(payload: dict[str, Any]) -> tuple[bool, str | None]:
    """返回 ``(是否显式提供, 归一化 externalId)``；空串按 None。"""
    if "externalId" not in payload:
        return False, None
    return True, _normalize_external_id_value(payload["externalId"])


def _normalize_external_id_value(value: Any) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or len(value) > 255:
        raise invalid_value("externalId 必须是不超过 255 字符的字符串")
    stripped = value.strip()
    return stripped or None


def parse_member_ids(raw: Any, *, none_is_empty: bool = True) -> list[int]:
    """解析 ``members``：``[{... "value": userId}, ...]``；去重保序。"""
    if raw is None:
        if none_is_empty:
            return []
        raise invalid_value("members 必须是数组")
    if not isinstance(raw, list):
        raise invalid_value("members 必须是数组")
    member_ids: list[int] = []
    seen: set[int] = set()
    for item in raw:
        if not isinstance(item, dict):
            raise invalid_value("members[] 必须是包含 value 的对象")
        value = item.get("value")
        if isinstance(value, bool) or not isinstance(value, (str, int)):
            raise invalid_value("members[].value 必须是用户 id")
        try:
            user_id = int(value)
        except (TypeError, ValueError) as exc:
            raise invalid_value("members[].value 必须是用户 id") from exc
        if user_id <= 0:
            raise invalid_value("members[].value 必须是用户 id")
        if user_id not in seen:
            seen.add(user_id)
            member_ids.append(user_id)
    return member_ids


async def validate_member_ids(
    db: AsyncSession, organization_id: int, member_ids: list[int]
) -> None:
    """成员必须是令牌组织内的用户；任何不存在/跨组织 id 同一响应。"""
    if not member_ids:
        return
    result = await db.execute(
        select(User.id).where(
            User.id.in_(member_ids),
            User.organization_id == organization_id,
        )
    )
    found = set(result.scalars().all())
    if found != set(member_ids):
        raise invalid_value("members[].value 必须是本组织内的用户")


async def ensure_unique(
    db: AsyncSession,
    organization_id: int,
    display_name: str,
    external_id: str | None,
    *,
    exclude_group_id: int | None = None,
) -> None:
    """组织内 displayName（大小写不敏感）/externalId 唯一。"""
    conditions = [OrganizationScimGroup.organization_id == organization_id]
    if exclude_group_id is not None:
        conditions.append(OrganizationScimGroup.id != exclude_group_id)

    display_stmt = select(OrganizationScimGroup.id).where(
        *conditions,
        func.lower(OrganizationScimGroup.display_name) == display_name.lower(),
    )
    if (await db.execute(display_stmt.limit(1))).first() is not None:
        raise uniqueness()

    if external_id is not None:
        external_stmt = select(OrganizationScimGroup.id).where(
            *conditions,
            OrganizationScimGroup.external_id == external_id,
        )
        if (await db.execute(external_stmt.limit(1))).first() is not None:
            raise uniqueness()


async def get_group_in_org(
    db: AsyncSession, organization_id: int, group_id: int
) -> OrganizationScimGroup | None:
    result = await db.execute(
        select(OrganizationScimGroup).where(
            OrganizationScimGroup.id == group_id,
            OrganizationScimGroup.organization_id == organization_id,
        )
    )
    return result.scalar_one_or_none()


async def get_member_ids(db: AsyncSession, group_id: int) -> list[int]:
    """组成员 ids；只返回当前仍属于组所在组织的用户（隐藏迁移遗留的陈旧行）。"""
    result = await db.execute(
        select(OrganizationScimGroupMember.user_id)
        .join(
            OrganizationScimGroup,
            OrganizationScimGroup.id == OrganizationScimGroupMember.group_id,
        )
        .join(User, User.id == OrganizationScimGroupMember.user_id)
        .where(
            OrganizationScimGroupMember.group_id == group_id,
            User.organization_id == OrganizationScimGroup.organization_id,
        )
        .order_by(OrganizationScimGroupMember.user_id)
    )
    return [int(user_id) for user_id in result.scalars().all()]


async def get_member_users(db: AsyncSession, group_id: int) -> list[User]:
    """组成员资源；用户主组织必须等于组所属组织（陈旧行不可见）。"""
    result = await db.execute(
        select(User)
        .join(
            OrganizationScimGroupMember,
            OrganizationScimGroupMember.user_id == User.id,
        )
        .join(
            OrganizationScimGroup,
            OrganizationScimGroup.id == OrganizationScimGroupMember.group_id,
        )
        .where(
            OrganizationScimGroupMember.group_id == group_id,
            User.organization_id == OrganizationScimGroup.organization_id,
        )
        .order_by(User.id)
    )
    return list(result.scalars().all())


async def remove_user_from_org_groups(db: AsyncSession, organization_id: int, user_id: int) -> int:
    """用户离开组织（移除或转移到其它组织）时清理其在本组织组内的成员行。

    只删本组织组的成员行，不删除用户或其它组织的组关系；调用方负责提交。
    返回删除行数（审计/测试可读）。
    """
    result = await db.execute(
        delete(OrganizationScimGroupMember).where(
            OrganizationScimGroupMember.user_id == user_id,
            OrganizationScimGroupMember.group_id.in_(
                select(OrganizationScimGroup.id).where(
                    OrganizationScimGroup.organization_id == organization_id
                )
            ),
        )
    )
    await db.flush()
    return int(getattr(result, "rowcount", 0) or 0)


async def _set_members(db: AsyncSession, group_id: int, member_ids: list[int]) -> None:
    await db.execute(
        delete(OrganizationScimGroupMember).where(OrganizationScimGroupMember.group_id == group_id)
    )
    if member_ids:
        db.add_all(
            [
                OrganizationScimGroupMember(group_id=group_id, user_id=user_id)
                for user_id in member_ids
            ]
        )
    await db.flush()


async def create_group(
    db: AsyncSession, organization: Organization, payload: Any
) -> tuple[OrganizationScimGroup, list[int]]:
    if not isinstance(payload, dict):
        raise ScimAPIError(400, "请求体必须是 JSON 对象", "invalidSyntax")
    display_name = normalize_display_name(payload.get("displayName"))
    _, external_id = parse_external_id(payload)
    member_ids = parse_member_ids(payload.get("members"))

    await ensure_unique(db, organization.id, display_name, external_id)
    await validate_member_ids(db, organization.id, member_ids)

    group = OrganizationScimGroup(
        organization_id=organization.id,
        display_name=display_name,
        external_id=external_id,
    )
    db.add(group)
    await db.flush()
    await _set_members(db, group.id, member_ids)
    await db.refresh(group)
    return group, member_ids


async def replace_group(
    db: AsyncSession,
    organization: Organization,
    group: OrganizationScimGroup,
    payload: Any,
) -> tuple[OrganizationScimGroup, list[int], list[int]]:
    """PUT 全量替换；返回 ``(group, 旧成员 ids, 新成员 ids)``。"""
    if not isinstance(payload, dict):
        raise ScimAPIError(400, "请求体必须是 JSON 对象", "invalidSyntax")
    display_name = normalize_display_name(payload.get("displayName"))
    external_set, external_id = parse_external_id(payload)
    if not external_set:
        external_id = None
    member_ids = parse_member_ids(payload.get("members"))

    await ensure_unique(
        db,
        organization.id,
        display_name,
        external_id,
        exclude_group_id=group.id,
    )
    await validate_member_ids(db, organization.id, member_ids)

    old_member_ids = await get_member_ids(db, group.id)
    group.display_name = display_name
    group.external_id = external_id
    group.updated_at = utcnow()
    await _set_members(db, group.id, member_ids)
    await db.refresh(group)
    return group, old_member_ids, member_ids


@dataclass
class GroupPatchChanges:
    """PATCH 解析结果；成员操作按出现顺序保留。"""

    display_name_set: bool = False
    display_name: str | None = None
    external_id_set: bool = False
    external_id: str | None = None
    member_ops: list[tuple[str, list[int]]] = field(default_factory=list)

    def touches(self) -> bool:
        return self.display_name_set or self.external_id_set or bool(self.member_ops)


def _validate_member_value(value: Any, *, required: bool) -> list[int]:
    if value is None and not required:
        return []
    return parse_member_ids(value, none_is_empty=not required)


def _parse_no_path_value(value: Any, op: str) -> GroupPatchChanges:
    if not isinstance(value, dict):
        raise invalid_path("无 path 的 PATCH 只支持包含 displayName/externalId/members 的对象")
    changes = GroupPatchChanges()
    for key, item in value.items():
        normalized = str(key).casefold()
        if normalized == "displayname":
            changes.display_name_set = True
            changes.display_name = normalize_display_name(item)
        elif normalized == "externalid":
            changes.external_id_set = True
            changes.external_id = _normalize_external_id_value(item)
        elif normalized == "members":
            changes.member_ops.append(
                (
                    _MEMBER_ADD if op == _MEMBER_ADD else _MEMBER_REPLACE,
                    _validate_member_value(item, required=True),
                )
            )
        # 与 Users 先例一致：无 path 的 value 对象可能夹带只读/未知键，忽略。
    if not changes.touches():
        raise invalid_path("无 path 的 PATCH 只支持包含 displayName/externalId/members 的对象")
    return changes


def parse_group_patch(body: Any) -> GroupPatchChanges:
    """解析 Group PATCH；多个操作按顺序覆盖/累积（成员操作保持顺序）。"""
    if not isinstance(body, dict):
        raise invalid_syntax()
    operations = body.get("Operations")
    if operations is None:
        operations = body.get("operations")
    if not isinstance(operations, list) or not operations:
        raise invalid_syntax("Operations 必须是非空数组")

    changes = GroupPatchChanges()
    for operation in operations:
        if not isinstance(operation, dict):
            raise invalid_syntax()
        op = operation.get("op")
        if not isinstance(op, str) or op.casefold() not in {"add", "replace", "remove"}:
            raise invalid_syntax("不支持的 PATCH op")
        op = op.casefold()
        path = operation.get("path")
        value = operation.get("value")

        if path is None or (isinstance(path, str) and not path.strip()):
            if op == "remove":
                raise invalid_path("remove 必须携带 path")
            parsed = _parse_no_path_value(value, op)
            if parsed.display_name_set:
                changes.display_name_set = True
                changes.display_name = parsed.display_name
            if parsed.external_id_set:
                changes.external_id_set = True
                changes.external_id = parsed.external_id
            changes.member_ops.extend(parsed.member_ops)
            continue

        if not isinstance(path, str):
            raise invalid_path(str(path))
        normalized = path.strip().casefold()
        if normalized not in _SUPPORTED_GROUP_PATHS:
            raise invalid_path(path)

        if normalized == "displayname":
            if op == "remove":
                raise invalid_value("displayName 是必填属性，不能 remove")
            changes.display_name_set = True
            changes.display_name = normalize_display_name(value)
        elif normalized == "externalid":
            if op == "remove":
                changes.external_id_set = True
                changes.external_id = None
            else:
                changes.external_id_set = True
                changes.external_id = _normalize_external_id_value(value)
        else:  # members
            if op in {_MEMBER_ADD, _MEMBER_REPLACE}:
                member_ids = _validate_member_value(value, required=True)
                changes.member_ops.append((op, member_ids))
            elif value is None:
                # RFC 7644 §3.5.2.2：multivalued 属性 remove 未带值时移除全部值。
                changes.member_ops.append((_MEMBER_REPLACE, []))
            else:
                member_ids = _validate_member_value(value, required=False)
                changes.member_ops.append((_MEMBER_REMOVE, member_ids))

    return changes


async def apply_group_patch(
    db: AsyncSession,
    organization: Organization,
    group: OrganizationScimGroup,
    changes: GroupPatchChanges,
) -> tuple[OrganizationScimGroup, list[int], list[int]]:
    """应用 PATCH；返回 ``(group, 旧成员 ids, 新成员 ids)``。"""
    old_member_ids = await get_member_ids(db, group.id)
    member_ids = list(old_member_ids)

    for op, op_member_ids in changes.member_ops:
        if op == _MEMBER_ADD:
            for user_id in op_member_ids:
                if user_id not in member_ids:
                    member_ids.append(user_id)
        elif op == _MEMBER_REPLACE:
            member_ids = list(op_member_ids)
        else:  # remove
            removed = set(op_member_ids)
            member_ids = [user_id for user_id in member_ids if user_id not in removed]

    await validate_member_ids(db, organization.id, member_ids)

    display_name = changes.display_name if changes.display_name_set else group.display_name
    external_id = changes.external_id if changes.external_id_set else group.external_id
    await ensure_unique(
        db,
        organization.id,
        display_name,
        external_id,
        exclude_group_id=group.id,
    )

    group.display_name = display_name
    group.external_id = external_id
    group.updated_at = utcnow()
    await _set_members(db, group.id, member_ids)
    await db.refresh(group)
    return group, old_member_ids, member_ids


async def delete_group(db: AsyncSession, group: OrganizationScimGroup) -> list[int]:
    """真实删除组与成员行（不删除用户）；返回被移除成员的 ids。"""
    member_ids = await get_member_ids(db, group.id)
    await db.execute(
        delete(OrganizationScimGroupMember).where(OrganizationScimGroupMember.group_id == group.id)
    )
    await db.delete(group)
    await db.flush()
    return member_ids


def group_resource(
    group: OrganizationScimGroup, members: list[User], base_url: str
) -> dict[str, Any]:
    meta: dict[str, Any] = {
        "resourceType": "Group",
        "location": f"{base_url.rstrip('/')}/scim/v2/Groups/{group.id}",
    }
    if group.created_at is not None:
        meta["created"] = group.created_at.isoformat()
    modified = group.updated_at or group.created_at
    if modified is not None:
        meta["lastModified"] = modified.isoformat()
    return {
        "schemas": [SCIM_GROUP_SCHEMA],
        "id": str(group.id),
        "displayName": group.display_name,
        "externalId": group.external_id,
        "members": [
            {
                "value": str(user.id),
                "display": user.full_name or user.username,
                "type": "User",
            }
            for user in sorted(members, key=lambda item: item.id)
        ],
        "meta": meta,
    }


async def list_groups(
    db: AsyncSession,
    organization_id: int,
    start_index: int,
    count: int,
    scim_filter,
) -> tuple[list[tuple[OrganizationScimGroup, list[User]]], int]:
    """返回 ``(当前页组+成员, totalResults)``；所有条件都带组织边界。"""
    conditions = [OrganizationScimGroup.organization_id == organization_id]
    if scim_filter is not None:
        if scim_filter.attribute == "displayName":
            conditions.append(
                func.lower(OrganizationScimGroup.display_name) == str(scim_filter.value).lower()
            )
        elif scim_filter.attribute == "externalId":
            conditions.append(OrganizationScimGroup.external_id == scim_filter.value)

    total = (
        await db.execute(select(func.count()).select_from(OrganizationScimGroup).where(*conditions))
    ).scalar() or 0
    result = await db.execute(
        select(OrganizationScimGroup)
        .where(*conditions)
        .order_by(OrganizationScimGroup.id)
        .offset(start_index - 1)
        .limit(count)
    )
    groups = list(result.scalars().all())
    if not groups:
        return [], total

    members_by_group: dict[int, list[User]] = {group.id: [] for group in groups}
    member_result = await db.execute(
        select(OrganizationScimGroupMember.group_id, User)
        .join(User, User.id == OrganizationScimGroupMember.user_id)
        .join(
            OrganizationScimGroup,
            OrganizationScimGroup.id == OrganizationScimGroupMember.group_id,
        )
        .where(
            OrganizationScimGroupMember.group_id.in_([group.id for group in groups]),
            User.organization_id == OrganizationScimGroup.organization_id,
        )
        .order_by(User.id)
    )
    for group_id, user in member_result.all():
        members_by_group[group_id].append(user)
    return [(group, members_by_group[group.id]) for group in groups], total

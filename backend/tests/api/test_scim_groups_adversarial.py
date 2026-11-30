"""批次二十六 M5：Groups 对抗性回归。

补充变异评审中要求但主套件未单独覆盖的边界：PATCH 跨组织成员不得部分写入、
PATCH externalId 冲突、displayName 必填/长度，以及 update/delete 审计只含
计数、不含组名/邮箱/令牌。
"""

from __future__ import annotations

import json

from sqlalchemy import select

from app.models.scim import OrganizationScimGroupMember

SCIM = "/scim/v2"
GROUPS = f"{SCIM}/Groups"


def _auth(api, org: int = 1) -> dict[str, str]:
    return {"Authorization": f"Bearer {api.tokens[org]['plaintext']}"}


async def _create(api, display_name: str, **extra) -> dict:
    payload = {"displayName": display_name}
    payload.update(extra)
    response = await api.client.post(GROUPS, json=payload, headers=_auth(api))
    assert response.status_code == 201, response.text
    return response.json()


async def _member_ids(api, group_id: int) -> list[int]:
    async with api.factory() as session:
        rows = await session.execute(
            select(OrganizationScimGroupMember.user_id)
            .where(OrganizationScimGroupMember.group_id == group_id)
            .order_by(OrganizationScimGroupMember.user_id)
        )
        return [int(value) for value in rows.scalars().all()]


async def test_create_requires_non_blank_bounded_display_name(scim_api):
    for payload in (
        {},
        {"displayName": ""},
        {"displayName": "   "},
        {"displayName": "x" * 129},
        {"displayName": "x" * 256},
        {"displayName": 123},
        {"displayName": None},
    ):
        response = await scim_api.client.post(GROUPS, json=payload, headers=_auth(scim_api))
        assert response.status_code == 400, (payload, response.text)
        assert response.json()["scimType"] == "invalidValue"


async def test_display_name_boundary_matches_sso_mapping_key(scim_api):
    """128 = sso_service 映射键上限，必须可用；129 永远无法映射，必须拒绝。"""
    boundary = "x" * 128
    created = await _create(scim_api, boundary)
    assert created["displayName"] == boundary

    too_long = await scim_api.client.post(
        GROUPS, json={"displayName": "x" * 129}, headers=_auth(scim_api)
    )
    assert too_long.status_code == 400
    assert too_long.json()["scimType"] == "invalidValue"

    patched = await scim_api.client.patch(
        f"{GROUPS}/{created['id']}",
        json={"Operations": [{"op": "replace", "path": "displayName", "value": "x" * 129}]},
        headers=_auth(scim_api),
    )
    assert patched.status_code == 400
    assert patched.json()["scimType"] == "invalidValue"


async def test_patch_cross_org_member_is_rejected_without_partial_write(scim_api):
    created = await _create(scim_api, "Tenant-Bound", members=[{"value": "11"}])
    group_id = int(created["id"])

    rejected = await scim_api.client.patch(
        f"{GROUPS}/{group_id}",
        json={"Operations": [{"op": "add", "path": "members", "value": [{"value": "40"}]}]},
        headers=_auth(scim_api),
    )
    assert rejected.status_code == 400, rejected.text
    assert rejected.json()["scimType"] == "invalidValue"
    assert await _member_ids(scim_api, group_id) == [11]

    # 同一 PATCH 里改名 + 跨组织加成员：整单拒绝，不得先改名。
    mixed = await scim_api.client.patch(
        f"{GROUPS}/{group_id}",
        json={
            "Operations": [
                {"op": "replace", "path": "displayName", "value": "Renamed"},
                {"op": "add", "path": "members", "value": [{"value": "40"}]},
            ]
        },
        headers=_auth(scim_api),
    )
    assert mixed.status_code == 400
    fetched = await scim_api.client.get(f"{GROUPS}/{group_id}", headers=_auth(scim_api))
    assert fetched.json()["displayName"] == "Tenant-Bound"
    assert await _member_ids(scim_api, group_id) == [11]


async def test_patch_external_id_conflict_is_409_and_keeps_value(scim_api):
    first = await _create(scim_api, "External-A", externalId="ext-a")
    second = await _create(scim_api, "External-B", externalId="ext-b")

    conflict = await scim_api.client.patch(
        f"{GROUPS}/{second['id']}",
        json={"Operations": [{"op": "replace", "path": "externalId", "value": "ext-a"}]},
        headers=_auth(scim_api),
    )
    assert conflict.status_code == 409
    assert conflict.json()["scimType"] == "uniqueness"
    assert int(first["id"]) != int(second["id"])

    fetched = await scim_api.client.get(f"{GROUPS}/{second['id']}", headers=_auth(scim_api))
    assert fetched.json()["externalId"] == "ext-b"


async def test_update_and_delete_audit_are_count_only(scim_api):
    created = await _create(
        scim_api, "Audit-Secret-Group", externalId="ext-audit-secret", members=[{"value": "11"}]
    )
    group_id = created["id"]

    updated = await scim_api.client.patch(
        f"{GROUPS}/{group_id}",
        json={
            "Operations": [
                {"op": "replace", "path": "displayName", "value": "Renamed-Secret-Group"},
                {"op": "replace", "path": "members", "value": [{"value": "12"}]},
            ]
        },
        headers=_auth(scim_api),
    )
    assert updated.status_code == 200, updated.text
    deleted = await scim_api.client.delete(f"{GROUPS}/{group_id}", headers=_auth(scim_api))
    assert deleted.status_code == 204

    actions = [call.kwargs["action"] for call in scim_api.audit.await_args_list]
    assert actions == ["scim_group_create", "scim_group_update", "scim_group_delete"]

    details = []
    for call in scim_api.audit.await_args_list:
        kwargs = call.kwargs
        assert kwargs["user_id"] == 10
        assert kwargs["target_type"] == "scim_group"
        assert kwargs["target_id"] == group_id
        detail = kwargs["detail"]
        assert "Audit-Secret-Group" not in detail
        assert "Renamed-Secret-Group" not in detail
        assert "ext-audit-secret" not in detail
        assert "member1@example.com" not in detail
        assert "dm_scim_" not in detail
        details.append(json.loads(detail))

    assert details[0]["member_count"] == 1
    assert details[1]["member_count"] == 1
    assert details[1]["display_name_changed"] is True
    assert details[1]["external_id_changed"] is False
    assert details[2]["member_count"] == 1


async def test_patch_remove_members_without_value_clears_all(scim_api):
    """RFC 7644：remove 整个 members 属性（无 value）= 清空全部成员。"""
    created = await _create(scim_api, "Remove-All", members=[{"value": "11"}, {"value": "12"}])
    group_id = int(created["id"])

    removed = await scim_api.client.patch(
        f"{GROUPS}/{group_id}",
        json={"Operations": [{"op": "remove", "path": "members"}]},
        headers=_auth(scim_api),
    )
    assert removed.status_code == 200, removed.text
    assert removed.json()["members"] == []
    assert await _member_ids(scim_api, group_id) == []

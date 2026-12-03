"""SCIM 2.0 Groups 协议面测试（批次二十六 M2）。

覆盖：认证/门控、CRUD、分页、displayName/externalId 过滤、重复 409、
跨组织成员 400 与跨组织 group id 404、PUT 全量、PATCH add/replace/remove
（含 Okta 无 path）、DELETE 204、content-type。
"""

from __future__ import annotations

import pytest
from sqlalchemy import select

from app.models.scim import OrganizationScimGroup, OrganizationScimGroupMember

SCIM = "/scim/v2"
GROUPS = f"{SCIM}/Groups"


def _auth(api, org: int = 1) -> dict[str, str]:
    return {"Authorization": f"Bearer {api.tokens[org]['plaintext']}"}


async def _create(api, display_name: str, org: int = 1, **extra) -> dict:
    payload = {
        "schemas": ["urn:ietf:params:scim:schemas:core:2.0:Group"],
        "displayName": display_name,
    }
    payload.update(extra)
    response = await api.client.post(GROUPS, json=payload, headers=_auth(api, org))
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


async def test_groups_auth_gate_and_content_type(scim_api, monkeypatch):
    response = await scim_api.client.get(GROUPS)
    assert response.status_code == 401
    assert response.headers["content-type"].startswith("application/scim+json")
    assert response.json()["status"] == "401"

    from app.core.config import settings

    monkeypatch.setattr(settings, "SCIM_ENABLED", False)
    response = await scim_api.client.get(GROUPS, headers=_auth(scim_api))
    assert response.status_code == 404
    assert response.headers["content-type"].startswith("application/scim+json")


async def test_create_and_read_group_resource(scim_api):
    created = await _create(
        scim_api,
        "Engineering",
        externalId="ext-eng",
        members=[{"value": "11"}, {"value": "12"}],
    )
    group_id = int(created["id"])
    assert created["schemas"] == ["urn:ietf:params:scim:schemas:core:2.0:Group"]
    assert created["displayName"] == "Engineering"
    assert created["externalId"] == "ext-eng"
    assert [member["value"] for member in created["members"]] == ["11", "12"]
    assert created["members"][0]["display"] == "member1"
    assert created["members"][0]["type"] == "User"
    assert created["meta"]["resourceType"] == "Group"
    assert created["meta"]["location"].endswith(f"/scim/v2/Groups/{group_id}")

    fetched = await scim_api.client.get(f"{GROUPS}/{group_id}", headers=_auth(scim_api))
    assert fetched.status_code == 200
    assert fetched.headers["content-type"].startswith("application/scim+json")
    assert fetched.json() == created

    assert await _member_ids(scim_api, group_id) == [11, 12]


async def test_list_pagination_and_start_index_clamping(scim_api):
    for index in range(1, 4):
        await _create(scim_api, f"Page-{index}", externalId=f"page-{index}")

    first = await scim_api.client.get(GROUPS, headers=_auth(scim_api))
    assert first.status_code == 200
    body = first.json()
    assert body["schemas"] == ["urn:ietf:params:scim:api:messages:2.0:ListResponse"]
    assert body["totalResults"] == 3
    assert body["itemsPerPage"] == 3

    page = await scim_api.client.get(
        GROUPS, params={"startIndex": 2, "count": 1}, headers=_auth(scim_api)
    )
    assert page.status_code == 200
    assert page.json()["startIndex"] == 2
    assert page.json()["itemsPerPage"] == 1
    assert page.json()["totalResults"] == 3

    zero = await scim_api.client.get(
        GROUPS, params={"startIndex": 0, "count": 2}, headers=_auth(scim_api)
    )
    assert zero.status_code == 200
    assert zero.json()["startIndex"] == 1
    assert zero.json()["Resources"] == body["Resources"][:2]

    negative = await scim_api.client.get(
        GROUPS, params={"startIndex": -5, "count": 2}, headers=_auth(scim_api)
    )
    assert negative.status_code == 200
    assert negative.json()["startIndex"] == 1

    oversized = await scim_api.client.get(
        GROUPS, params={"count": 100_000}, headers=_auth(scim_api)
    )
    assert oversized.status_code == 200
    assert oversized.json()["itemsPerPage"] <= 500


@pytest.mark.parametrize("params", [{"count": -1}, {"startIndex": "x"}])
async def test_invalid_pagination_is_400_invalid_value(scim_api, params):
    response = await scim_api.client.get(GROUPS, params=params, headers=_auth(scim_api))
    assert response.status_code == 400, response.text
    assert response.json()["scimType"] == "invalidValue"


async def test_count_zero_matches_users_empty_page_semantics(scim_api):
    await _create(scim_api, "Zero-1")
    await _create(scim_api, "Zero-2")

    groups_zero = await scim_api.client.get(GROUPS, params={"count": 0}, headers=_auth(scim_api))
    groups_all = await scim_api.client.get(GROUPS, headers=_auth(scim_api))
    users_zero = await scim_api.client.get(
        f"{SCIM}/Users", params={"count": 0}, headers=_auth(scim_api)
    )
    users_all = await scim_api.client.get(f"{SCIM}/Users", headers=_auth(scim_api))

    for response in (groups_zero, users_zero):
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["itemsPerPage"] == 0
        assert body["Resources"] == []
    # totalResults 仍是过滤后总数，与默认分页一致。
    assert groups_zero.json()["totalResults"] == groups_all.json()["totalResults"] == 2
    assert users_zero.json()["totalResults"] == users_all.json()["totalResults"] > 0


async def test_filters_display_name_case_insensitive_and_external_id(scim_api):
    await _create(scim_api, "Case-Group", externalId="ext-case")

    by_name = await scim_api.client.get(
        GROUPS,
        params={"filter": 'DISPLAYNAME eq "case-group"'},
        headers=_auth(scim_api),
    )
    assert by_name.status_code == 200
    assert by_name.json()["totalResults"] == 1
    assert by_name.json()["Resources"][0]["displayName"] == "Case-Group"

    by_external = await scim_api.client.get(
        GROUPS,
        params={"filter": 'externalId eq "ext-case"'},
        headers=_auth(scim_api),
    )
    assert by_external.status_code == 200
    assert by_external.json()["totalResults"] == 1


@pytest.mark.parametrize(
    "expression",
    [
        'userName eq "x"',
        "active eq true",
        'displayName sw "case"',
        'displayName eq "a" and externalId eq "b"',
        'displayName eq "unterminated',
        "displayName eq",
    ],
)
async def test_invalid_group_filters_are_400_invalid_filter(scim_api, expression):
    response = await scim_api.client.get(
        GROUPS, params={"filter": expression}, headers=_auth(scim_api)
    )
    assert response.status_code == 400, (expression, response.text)
    assert response.json()["scimType"] == "invalidFilter"


async def test_duplicates_are_409_uniqueness_and_tenant_scoped(scim_api):
    await _create(scim_api, "Engineering", externalId="ext-eng")

    duplicate_name = await scim_api.client.post(
        GROUPS, json={"displayName": "engineering"}, headers=_auth(scim_api)
    )
    duplicate_external = await scim_api.client.post(
        GROUPS,
        json={"displayName": "Other", "externalId": "ext-eng"},
        headers=_auth(scim_api),
    )
    assert duplicate_name.status_code == duplicate_external.status_code == 409
    assert duplicate_name.json()["scimType"] == duplicate_external.json()["scimType"]
    # 两种冲突响应体完全一致：不泄露是哪个属性/哪个组冲突。
    assert duplicate_name.json() == duplicate_external.json()
    assert "Engineering" not in duplicate_name.text
    assert "ext-eng" not in duplicate_external.text

    # 唯一性只在令牌组织内成立：org2 可创建同名同 externalId 的组。
    other_org = await _create(scim_api, "Engineering", org=2, externalId="ext-eng")
    assert other_org["displayName"] == "Engineering"


async def test_cross_org_member_is_rejected_without_leak(scim_api):
    # 40 属于 org2。
    response = await scim_api.client.post(
        GROUPS,
        json={"displayName": "Leak", "members": [{"value": "40"}]},
        headers=_auth(scim_api),
    )
    assert response.status_code == 400, response.text
    assert response.json()["scimType"] == "invalidValue"
    assert "40" not in response.json()["detail"]

    missing = await scim_api.client.post(
        GROUPS,
        json={"displayName": "Missing", "members": [{"value": "999999"}]},
        headers=_auth(scim_api),
    )
    assert missing.status_code == 400
    assert missing.json() == response.json()

    async with scim_api.factory() as session:
        rows = (await session.execute(select(OrganizationScimGroup))).scalars().all()
    assert rows == []


async def test_cross_org_group_id_is_404_for_all_methods(scim_api):
    foreign = await _create(scim_api, "Org2-Group", org=2, members=[{"value": "40"}])
    foreign_id = foreign["id"]

    assert (
        await scim_api.client.get(f"{GROUPS}/{foreign_id}", headers=_auth(scim_api))
    ).status_code == 404
    assert (
        await scim_api.client.put(
            f"{GROUPS}/{foreign_id}",
            json={"displayName": "hijack"},
            headers=_auth(scim_api),
        )
    ).status_code == 404
    assert (
        await scim_api.client.patch(
            f"{GROUPS}/{foreign_id}",
            json={"Operations": [{"op": "replace", "path": "displayName", "value": "x"}]},
            headers=_auth(scim_api),
        )
    ).status_code == 404
    assert (
        await scim_api.client.delete(f"{GROUPS}/{foreign_id}", headers=_auth(scim_api))
    ).status_code == 404
    assert (await scim_api.client.get(f"{GROUPS}/abc", headers=_auth(scim_api))).status_code == 404

    # 外组织组的成员关系未被影响。
    assert await _member_ids(scim_api, int(foreign_id)) == [40]


async def test_group_list_and_filters_are_tenant_scoped(scim_api):
    """列表与过滤器都必须带组织边界，不能泄露外组织组（变异 M9 回归）。"""
    foreign = await _create(
        scim_api,
        "Org2-Listed",
        org=2,
        externalId="ext-org2-listed",
        members=[{"value": "40"}],
    )
    own = await _create(scim_api, "Org1-Own", externalId="ext-org1-own")

    listing = await scim_api.client.get(GROUPS, headers=_auth(scim_api))
    assert listing.status_code == 200
    body = listing.json()
    assert body["totalResults"] == 1
    assert [item["id"] for item in body["Resources"]] == [own["id"]]
    assert foreign["id"] not in {item["id"] for item in body["Resources"]}
    assert "Org2-Listed" not in listing.text
    assert "ext-org2-listed" not in listing.text

    by_name = await scim_api.client.get(
        GROUPS,
        params={"filter": 'displayName eq "Org2-Listed"'},
        headers=_auth(scim_api),
    )
    assert by_name.status_code == 200
    assert by_name.json()["totalResults"] == 0
    assert by_name.json()["Resources"] == []

    by_external = await scim_api.client.get(
        GROUPS,
        params={"filter": 'externalId eq "ext-org2-listed"'},
        headers=_auth(scim_api),
    )
    assert by_external.status_code == 200
    assert by_external.json()["totalResults"] == 0
    assert by_external.json()["Resources"] == []


async def test_put_replaces_all_fields(scim_api):
    created = await _create(
        scim_api,
        "Before",
        externalId="ext-before",
        members=[{"value": "11"}, {"value": "12"}],
    )
    group_id = created["id"]

    replaced = await scim_api.client.put(
        f"{GROUPS}/{group_id}",
        json={"displayName": "After"},
        headers=_auth(scim_api),
    )
    assert replaced.status_code == 200, replaced.text
    assert replaced.json()["displayName"] == "After"
    assert replaced.json()["externalId"] is None
    assert replaced.json()["members"] == []
    assert await _member_ids(scim_api, int(group_id)) == []


async def test_patch_scalars_and_member_operations(scim_api):
    created = await _create(scim_api, "Patch-Me", externalId="ext-patch")
    group_id = created["id"]

    replaced = await scim_api.client.patch(
        f"{GROUPS}/{group_id}",
        json={
            "Operations": [
                {"op": "replace", "path": "displayName", "value": "Renamed"},
                {"op": "replace", "path": "externalId", "value": "ext-new"},
            ]
        },
        headers=_auth(scim_api),
    )
    assert replaced.status_code == 200, replaced.text
    assert replaced.json()["displayName"] == "Renamed"
    assert replaced.json()["externalId"] == "ext-new"

    added = await scim_api.client.patch(
        f"{GROUPS}/{group_id}",
        json={
            "Operations": [
                {"op": "add", "path": "members", "value": [{"value": "11"}, {"value": "12"}]}
            ]
        },
        headers=_auth(scim_api),
    )
    assert added.status_code == 200
    assert [member["value"] for member in added.json()["members"]] == ["11", "12"]

    # add 幂等：重复添加同一成员不产生重复行。
    added_again = await scim_api.client.patch(
        f"{GROUPS}/{group_id}",
        json={"Operations": [{"op": "add", "path": "members", "value": [{"value": "11"}]}]},
        headers=_auth(scim_api),
    )
    assert added_again.status_code == 200
    assert await _member_ids(scim_api, int(group_id)) == [11, 12]

    replaced_members = await scim_api.client.patch(
        f"{GROUPS}/{group_id}",
        json={"Operations": [{"op": "replace", "path": "members", "value": [{"value": "99"}]}]},
        headers=_auth(scim_api),
    )
    assert replaced_members.status_code == 200
    assert await _member_ids(scim_api, int(group_id)) == [99]

    removed = await scim_api.client.patch(
        f"{GROUPS}/{group_id}",
        json={"Operations": [{"op": "remove", "path": "members", "value": [{"value": "99"}]}]},
        headers=_auth(scim_api),
    )
    assert removed.status_code == 200
    assert removed.json()["members"] == []


async def test_patch_okta_style_no_path_value_object(scim_api):
    created = await _create(scim_api, "Okta-Group", members=[{"value": "11"}])
    group_id = created["id"]

    replaced = await scim_api.client.patch(
        f"{GROUPS}/{group_id}",
        json={
            "schemas": ["urn:ietf:params:scim:api:messages:2.0:PatchOp"],
            "Operations": [
                {
                    "op": "replace",
                    "value": {
                        "displayName": "Okta-Renamed",
                        "members": [{"value": "12"}, {"value": "10"}],
                    },
                }
            ],
        },
        headers=_auth(scim_api),
    )
    assert replaced.status_code == 200, replaced.text
    assert replaced.json()["displayName"] == "Okta-Renamed"
    assert await _member_ids(scim_api, int(group_id)) == [10, 12]

    added = await scim_api.client.patch(
        f"{GROUPS}/{group_id}",
        json={"Operations": [{"op": "add", "value": {"members": [{"value": "11"}]}}]},
        headers=_auth(scim_api),
    )
    assert added.status_code == 200
    assert await _member_ids(scim_api, int(group_id)) == [10, 11, 12]


async def test_patch_rejects_unknown_paths_and_bad_values(scim_api):
    created = await _create(scim_api, "Reject-Me")
    group_id = created["id"]

    unknown = await scim_api.client.patch(
        f"{GROUPS}/{group_id}",
        json={"Operations": [{"op": "replace", "path": "externalId.value", "value": "x"}]},
        headers=_auth(scim_api),
    )
    assert unknown.status_code == 400
    assert unknown.json()["scimType"] == "invalidPath"

    remove_display = await scim_api.client.patch(
        f"{GROUPS}/{group_id}",
        json={"Operations": [{"op": "remove", "path": "displayName"}]},
        headers=_auth(scim_api),
    )
    assert remove_display.status_code == 400
    assert remove_display.json()["scimType"] == "invalidValue"

    pathless_remove = await scim_api.client.patch(
        f"{GROUPS}/{group_id}",
        json={"Operations": [{"op": "remove", "value": {"members": []}}]},
        headers=_auth(scim_api),
    )
    assert pathless_remove.status_code == 400

    bad_op = await scim_api.client.patch(
        f"{GROUPS}/{group_id}",
        json={"Operations": [{"op": "move", "path": "displayName", "value": "x"}]},
        headers=_auth(scim_api),
    )
    assert bad_op.status_code == 400
    assert bad_op.json()["scimType"] == "invalidSyntax"

    bad_members = await scim_api.client.patch(
        f"{GROUPS}/{group_id}",
        json={"Operations": [{"op": "replace", "path": "members", "value": [{"value": True}]}]},
        headers=_auth(scim_api),
    )
    assert bad_members.status_code == 400
    assert bad_members.json()["scimType"] == "invalidValue"

    # 失败请求不产生部分写入。
    fetched = await scim_api.client.get(f"{GROUPS}/{group_id}", headers=_auth(scim_api))
    assert fetched.json()["displayName"] == "Reject-Me"
    assert fetched.json()["members"] == []


async def test_delete_group_is_real_delete_but_keeps_users(scim_api):
    created = await _create(scim_api, "Delete-Me", members=[{"value": "11"}])
    group_id = int(created["id"])

    deleted = await scim_api.client.delete(f"{GROUPS}/{group_id}", headers=_auth(scim_api))
    assert deleted.status_code == 204
    assert deleted.content == b""

    assert (
        await scim_api.client.get(f"{GROUPS}/{group_id}", headers=_auth(scim_api))
    ).status_code == 404
    async with scim_api.factory() as session:
        group = await session.get(OrganizationScimGroup, group_id)
        members = (
            (
                await session.execute(
                    select(OrganizationScimGroupMember).where(
                        OrganizationScimGroupMember.group_id == group_id
                    )
                )
            )
            .scalars()
            .all()
        )
    assert group is None
    assert members == []
    # 用户数据不删除。
    fetched = await scim_api.client.get(f"{SCIM}/Users/11", headers=_auth(scim_api))
    assert fetched.status_code == 200


async def test_put_and_patch_duplicate_names_are_409(scim_api):
    first = await _create(scim_api, "One")
    second = await _create(scim_api, "Two")

    put_dup = await scim_api.client.put(
        f"{GROUPS}/{second['id']}",
        json={"displayName": "one"},
        headers=_auth(scim_api),
    )
    assert put_dup.status_code == 409
    assert put_dup.json()["scimType"] == "uniqueness"

    patch_dup = await scim_api.client.patch(
        f"{GROUPS}/{second['id']}",
        json={"Operations": [{"op": "replace", "path": "displayName", "value": "ONE"}]},
        headers=_auth(scim_api),
    )
    assert patch_dup.status_code == 409
    assert patch_dup.json() == put_dup.json()

    fetched = await scim_api.client.get(f"{GROUPS}/{second['id']}", headers=_auth(scim_api))
    assert fetched.json()["displayName"] == "Two"
    assert (
        await scim_api.client.get(f"{GROUPS}/{first['id']}", headers=_auth(scim_api))
    ).status_code == 200

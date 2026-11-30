"""批次二十六 correctness：用户主组织变化后的 SCIM 组成员一致性。

覆盖组织成员移除/转移的清理路径，以及清理漏掉时读取侧（group/资源/列表）对
陈旧成员行的防御性隐藏。
"""

from __future__ import annotations

from types import SimpleNamespace

from sqlalchemy import select

from app.main import app
from app.models.organization import user_organization
from app.models.scim import OrganizationScimGroupMember
from app.models.user import User
from app.services.auth_service import auth_service

SCIM = "/scim/v2"
GROUPS = f"{SCIM}/Groups"


def _auth(api, org: int = 1) -> dict[str, str]:
    return {"Authorization": f"Bearer {api.tokens[org]['plaintext']}"}


async def _create(api, display_name: str, members: list[int]) -> dict:
    response = await api.client.post(
        GROUPS,
        json={
            "displayName": display_name,
            "members": [{"value": str(user_id)} for user_id in members],
        },
        headers=_auth(api),
    )
    assert response.status_code == 201, response.text
    return response.json()


async def _member_values(api, group_id: int) -> list[str]:
    response = await api.client.get(f"{GROUPS}/{group_id}", headers=_auth(api))
    assert response.status_code == 200, response.text
    return [member["value"] for member in response.json()["members"]]


async def _raw_member_rows(api, group_id: int) -> list[int]:
    async with api.factory() as session:
        rows = (
            (
                await session.execute(
                    select(OrganizationScimGroupMember.user_id).where(
                        OrganizationScimGroupMember.group_id == group_id
                    )
                )
            )
            .scalars()
            .all()
        )
        return [int(user_id) for user_id in rows]


async def _patch_members(api, group_id: int, op: str, user_ids: list[int]):
    return await api.client.patch(
        f"{GROUPS}/{group_id}",
        json={
            "Operations": [
                {
                    "op": op,
                    "path": "members",
                    "value": [{"value": str(user_id)} for user_id in user_ids],
                }
            ]
        },
        headers=_auth(api),
    )


def _set_superuser(api) -> None:
    api.state.user = SimpleNamespace(
        id=99,
        username="root",
        organization_id=1,
        is_superuser=True,
        is_active=True,
        role="user",
    )


async def test_transfer_out_of_org_purges_group_membership(scim_api):
    created = await _create(scim_api, "Transfer-Group", [11])
    group_id = int(created["id"])
    assert await _member_values(scim_api, group_id) == ["11"]

    # 平台超管把 11 从 org1 调到 org2。
    _set_superuser(scim_api)
    moved = await scim_api.client.post("/api/v1/organizations/2/members/11")
    assert moved.status_code == 200, moved.text

    async with scim_api.factory() as session:
        user = (await session.execute(select(User).where(User.id == 11))).scalar_one()
    assert user.organization_id == 2

    # 旧组织的组不再列出该用户，成员行已被清理。
    assert await _member_values(scim_api, group_id) == []
    assert await _raw_member_rows(scim_api, group_id) == []

    listing = await scim_api.client.get(GROUPS, headers=_auth(scim_api))
    resource = next(item for item in listing.json()["Resources"] if int(item["id"]) == group_id)
    assert resource["members"] == []

    # 清理后仍可正常加入有效 org1 成员；移除陈旧 id 幂等。
    added = await _patch_members(scim_api, group_id, "add", [12])
    assert added.status_code == 200, added.text
    assert await _member_values(scim_api, group_id) == ["12"]

    stale_remove = await _patch_members(scim_api, group_id, "remove", [11])
    assert stale_remove.status_code == 200, stale_remove.text
    assert await _member_values(scim_api, group_id) == ["12"]


async def test_remove_org_member_purges_group_membership(scim_api):
    created = await _create(scim_api, "Remove-Group", [11])
    group_id = int(created["id"])

    removed = await scim_api.client.delete("/api/v1/organizations/1/members/11")
    assert removed.status_code == 200, removed.text

    async with scim_api.factory() as session:
        user = (await session.execute(select(User).where(User.id == 11))).scalar_one()
    assert user.organization_id is None
    assert await _member_values(scim_api, group_id) == []
    assert await _raw_member_rows(scim_api, group_id) == []

    added = await _patch_members(scim_api, group_id, "add", [12])
    assert added.status_code == 200, added.text
    assert await _member_values(scim_api, group_id) == ["12"]


async def test_stale_member_rows_are_hidden_even_without_cleanup(scim_api):
    """模拟清理漏掉：直接把用户主组织改走，读取侧仍不得暴露陈旧成员。"""
    created = await _create(scim_api, "Stale-Group", [11])
    group_id = int(created["id"])

    async with scim_api.factory() as session:
        user = (await session.execute(select(User).where(User.id == 11))).scalar_one()
        user.organization_id = 2
        await session.commit()

    # 数据库里仍有陈旧行，但 group/列表都不展示。
    assert await _raw_member_rows(scim_api, group_id) == [11]
    assert await _member_values(scim_api, group_id) == []
    listing = await scim_api.client.get(GROUPS, headers=_auth(scim_api))
    resource = next(item for item in listing.json()["Resources"] if int(item["id"]) == group_id)
    assert resource["members"] == []

    # 移除陈旧成员幂等；随后加入有效 org1 成员不受陈旧行影响。
    first_remove = await _patch_members(scim_api, group_id, "remove", [11])
    assert first_remove.status_code == 200, first_remove.text
    assert await _member_values(scim_api, group_id) == []
    assert await _raw_member_rows(scim_api, group_id) == []

    second_remove = await _patch_members(scim_api, group_id, "remove", [11])
    assert second_remove.status_code == 200, second_remove.text

    added = await _patch_members(scim_api, group_id, "add", [12])
    assert added.status_code == 200, added.text
    assert await _member_values(scim_api, group_id) == ["12"]


async def test_user_admin_put_primary_org_change_purges_group_membership(scim_api):
    created = await _create(scim_api, "User-Put-Group", [11])
    group_id = int(created["id"])

    _set_superuser(scim_api)
    moved = await scim_api.client.put("/api/v1/users/11", json={"organization_ids": [2]})
    assert moved.status_code == 200, moved.text

    async with scim_api.factory() as session:
        user = (await session.execute(select(User).where(User.id == 11))).scalar_one()
    assert user.organization_id == 2
    # 不依赖隐藏：原始成员行必须已被删除。
    assert await _raw_member_rows(scim_api, group_id) == []
    assert await _member_values(scim_api, group_id) == []


async def test_personal_org_switch_purges_group_membership(scim_api):
    created = await _create(scim_api, "Switch-Group", [11])
    group_id = int(created["id"])

    # 11 是 org2 的成员（非超管，切换需真实成员关系）。
    async with scim_api.factory() as session:
        await session.execute(user_organization.insert().values(user_id=11, organization_id=2))
        await session.commit()

    async def _current_user_11():
        return SimpleNamespace(
            id=11,
            username="member1",
            organization_id=1,
            is_superuser=False,
            is_active=True,
            role="user",
        )

    # switch 端点直接依赖 auth_service.get_current_user，需单独覆盖。
    app.dependency_overrides[auth_service.get_current_user] = _current_user_11
    switched = await scim_api.client.post("/api/v1/users/me/organizations/2/switch")
    assert switched.status_code == 200, switched.text

    async with scim_api.factory() as session:
        user = (await session.execute(select(User).where(User.id == 11))).scalar_one()
    assert user.organization_id == 2
    assert await _raw_member_rows(scim_api, group_id) == []
    assert await _member_values(scim_api, group_id) == []

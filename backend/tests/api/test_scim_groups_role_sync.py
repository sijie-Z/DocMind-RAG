"""SCIM Groups → 组织角色同步测试（批次二十六 M3）。

覆盖：映射生效/最高角色/未命中降级、映射缺失或为空不改角色、owner/最后
active 管理员/平台超管保护、组删除与改名/成员变化后重算、审计（actor 与
detail 不含令牌/邮箱/组名）。
"""

from __future__ import annotations

import json

from sqlalchemy import select

from app.models.rbac import (
    ORG_ADMIN_ROLE_NAME,
    Role,
    user_organization_role_association,
)
from app.models.sso import OrganizationSsoConfig
from app.models.user import User

SCIM = "/scim/v2"
GROUPS = f"{SCIM}/Groups"


def _auth(api, org: int = 1) -> dict[str, str]:
    return {"Authorization": f"Bearer {api.tokens[org]['plaintext']}"}


async def _set_mapping(api, org_id: int, mapping: dict[str, str]) -> None:
    async with api.factory() as session:
        config = (
            await session.execute(
                select(OrganizationSsoConfig).where(OrganizationSsoConfig.organization_id == org_id)
            )
        ).scalar_one_or_none()
        if config is None:
            config = OrganizationSsoConfig(
                organization_id=org_id,
                issuer="https://idp.example.com",
                client_id=f"client-{org_id}",
                secret_ciphertext="ciphertext",
                enabled=True,
                role_claim="groups",
                group_role_mapping=json.dumps(mapping),
            )
            session.add(config)
        else:
            config.group_role_mapping = json.dumps(mapping)
        await session.commit()


async def _grant_admin(api, user_id: int, org_id: int) -> None:
    async with api.factory() as session:
        role = (
            await session.execute(select(Role).where(Role.name == ORG_ADMIN_ROLE_NAME))
        ).scalar_one()
        exists = (
            await session.execute(
                select(user_organization_role_association.c.user_id).where(
                    user_organization_role_association.c.user_id == user_id,
                    user_organization_role_association.c.organization_id == org_id,
                    user_organization_role_association.c.role_id == role.id,
                )
            )
        ).first()
        if exists is None:
            await session.execute(
                user_organization_role_association.insert().values(
                    user_id=user_id, organization_id=org_id, role_id=role.id
                )
            )
            await session.commit()


async def _is_admin(api, user_id: int, org_id: int) -> bool:
    async with api.factory() as session:
        stmt = (
            select(user_organization_role_association.c.user_id)
            .join(Role, Role.id == user_organization_role_association.c.role_id)
            .where(
                user_organization_role_association.c.user_id == user_id,
                user_organization_role_association.c.organization_id == org_id,
                Role.name == ORG_ADMIN_ROLE_NAME,
            )
        )
        return (await session.execute(stmt)).first() is not None


async def _get_user(api, user_id: int) -> User:
    async with api.factory() as session:
        return (await session.execute(select(User).where(User.id == user_id))).scalar_one()


async def _create_group(api, display_name: str, org: int = 1, members: list[int] | None = None):
    payload: dict = {"displayName": display_name}
    if members is not None:
        payload["members"] = [{"value": str(user_id)} for user_id in members]
    response = await api.client.post(GROUPS, json=payload, headers=_auth(api, org))
    assert response.status_code == 201, response.text
    return response.json()


async def _patch_members(api, group_id: str, op: str, members: list[int], org: int = 1):
    response = await api.client.patch(
        f"{GROUPS}/{group_id}",
        json={
            "Operations": [
                {
                    "op": op,
                    "path": "members",
                    "value": [{"value": str(user_id)} for user_id in members],
                }
            ]
        },
        headers=_auth(api, org),
    )
    assert response.status_code == 200, response.text
    return response.json()


async def test_mapping_syncs_highest_role_and_demotes_unmatched(scim_api):
    await _set_mapping(scim_api, 1, {"Admins": "org_admin", "Staff": "user"})

    admins = await _create_group(scim_api, "Admins", members=[11])
    staff = await _create_group(scim_api, "Staff", members=[11, 12])

    # 11 同时在 org_admin 与 user 组 → 取最高角色。
    assert await _is_admin(scim_api, 11, 1) is True
    assert (await _get_user(scim_api, 11)).role == "admin"
    # 12 只在 user 组 → 显式降为 user（10 仍是管理员，允许降权）。
    assert await _is_admin(scim_api, 12, 1) is False
    assert (await _get_user(scim_api, 12)).role == "user"
    # 平台超管位从不被写。
    assert (await _get_user(scim_api, 11)).is_superuser is False

    assert int(admins["id"]) < int(staff["id"])


async def test_unmapped_group_members_are_demoted_when_mapping_exists(scim_api):
    await _set_mapping(scim_api, 1, {"Admins": "org_admin"})
    # 12 初始是组织管理员；加入一个未映射组 → 目标 user。
    await _create_group(scim_api, "Unmapped", members=[12])
    assert await _is_admin(scim_api, 12, 1) is False
    assert (await _get_user(scim_api, 12)).role == "user"
    # 其他管理员不受影响。
    assert await _is_admin(scim_api, 10, 1) is True


async def test_mapping_absent_or_empty_only_syncs_membership(scim_api):
    # 无 SSO 配置：只同步成员关系，不改角色。
    created = await _create_group(scim_api, "Admins", members=[10, 12])
    assert await _is_admin(scim_api, 10, 1) is True
    assert await _is_admin(scim_api, 12, 1) is True

    # 显式空映射（{}）同样不改角色。
    await _set_mapping(scim_api, 1, {})
    await _patch_members(scim_api, created["id"], "add", [11])
    assert await _is_admin(scim_api, 10, 1) is True
    assert await _is_admin(scim_api, 11, 1) is False

    deleted = await scim_api.client.delete(f"{GROUPS}/{created['id']}", headers=_auth(scim_api))
    assert deleted.status_code == 204
    assert await _is_admin(scim_api, 10, 1) is True
    assert await _is_admin(scim_api, 12, 1) is True

    actions = [call.kwargs["action"] for call in scim_api.audit.await_args_list]
    assert "scim_group_role_sync" not in actions


async def test_owner_and_superuser_are_never_demoted(scim_api):
    await _set_mapping(scim_api, 1, {"Staff": "user"})
    # owner(1) 与平台超管(99) 先处于组织管理员状态，再由组同步触发降权。
    await _grant_admin(scim_api, 1, 1)
    await _grant_admin(scim_api, 99, 1)

    await _create_group(scim_api, "Staff", members=[1, 99, 11])

    assert await _is_admin(scim_api, 1, 1) is True
    assert await _is_admin(scim_api, 99, 1) is True
    assert (await _get_user(scim_api, 99)).is_superuser is True
    assert (await _get_user(scim_api, 11)).is_superuser is False

    sync_calls = [
        call
        for call in scim_api.audit.await_args_list
        if call.kwargs["action"] == "scim_group_role_sync"
    ]
    detail = json.loads(sync_calls[-1].kwargs["detail"])
    assert detail["affected"] == 3
    assert detail["skipped_owner"] == 1
    assert detail["skipped_superuser"] == 1
    assert detail["changed"] == 0


async def test_last_active_org_admin_is_not_demoted(scim_api):
    await _set_mapping(scim_api, 3, {"Staff": "user"})
    # org3 只有 30 一名 active 组织管理员（owner 是 31，无 OrgAdmin 关联）。
    await _create_group(scim_api, "Staff", org=3, members=[30])

    assert await _is_admin(scim_api, 30, 3) is True
    sync_calls = [
        call
        for call in scim_api.audit.await_args_list
        if call.kwargs["action"] == "scim_group_role_sync"
    ]
    detail = json.loads(sync_calls[-1].kwargs["detail"])
    assert detail["skipped_last_admin"] == 1
    assert detail["changed"] == 0


async def test_delete_group_recomputes_affected_members(scim_api):
    await _set_mapping(scim_api, 1, {"Admins": "org_admin"})
    created = await _create_group(scim_api, "Admins", members=[11])
    assert await _is_admin(scim_api, 11, 1) is True

    deleted = await scim_api.client.delete(f"{GROUPS}/{created['id']}", headers=_auth(scim_api))
    assert deleted.status_code == 204
    # 组删除后 11 的组集合为空 → 显式降为 user。
    assert await _is_admin(scim_api, 11, 1) is False
    assert (await _get_user(scim_api, 11)).role == "user"

    actions = [call.kwargs["action"] for call in scim_api.audit.await_args_list]
    assert actions == [
        "scim_group_create",
        "scim_group_role_sync",
        "scim_group_delete",
        "scim_group_role_sync",
    ]


async def test_rename_recomputes_roles_for_all_members(scim_api):
    await _set_mapping(scim_api, 1, {"Admins": "org_admin"})
    created = await _create_group(scim_api, "Admins", members=[11])
    assert await _is_admin(scim_api, 11, 1) is True

    renamed_away = await scim_api.client.patch(
        f"{GROUPS}/{created['id']}",
        json={"Operations": [{"op": "replace", "path": "displayName", "value": "Staff"}]},
        headers=_auth(scim_api),
    )
    assert renamed_away.status_code == 200, renamed_away.text
    assert await _is_admin(scim_api, 11, 1) is False

    renamed_back = await scim_api.client.patch(
        f"{GROUPS}/{created['id']}",
        json={"Operations": [{"op": "replace", "path": "displayName", "value": "Admins"}]},
        headers=_auth(scim_api),
    )
    assert renamed_back.status_code == 200
    assert await _is_admin(scim_api, 11, 1) is True


async def test_membership_patch_add_and_remove_recomputes_roles(scim_api):
    await _set_mapping(scim_api, 1, {"Admins": "org_admin"})
    created = await _create_group(scim_api, "Admins")

    await _patch_members(scim_api, created["id"], "add", [11])
    assert await _is_admin(scim_api, 11, 1) is True

    await _patch_members(scim_api, created["id"], "remove", [11])
    assert await _is_admin(scim_api, 11, 1) is False
    assert (await _get_user(scim_api, 11)).role == "user"


async def test_two_admin_same_request_demotion_leaves_exactly_one_admin(scim_api):
    """同一次组变更试图降权两名管理员：保护逻辑必须留下恰好一名。"""
    await _set_mapping(scim_api, 1, {"Staff": "user"})
    await _create_group(scim_api, "Staff", members=[10, 12])

    admins = [user_id for user_id in (10, 12) if await _is_admin(scim_api, user_id, 1)]
    assert len(admins) == 1

    sync_calls = [
        call
        for call in scim_api.audit.await_args_list
        if call.kwargs["action"] == "scim_group_role_sync"
    ]
    detail = json.loads(sync_calls[-1].kwargs["detail"])
    assert detail["affected"] == 2
    assert detail["changed"] == 1
    assert detail["skipped_last_admin"] == 1


async def test_role_sync_audit_is_actor_scoped_and_secret_free(scim_api):
    await _set_mapping(scim_api, 1, {"Admins": "org_admin"})
    created = await _create_group(scim_api, "Admins", members=[11])

    actions = [call.kwargs["action"] for call in scim_api.audit.await_args_list]
    assert actions == ["scim_group_create", "scim_group_role_sync"]

    for call in scim_api.audit.await_args_list:
        kwargs = call.kwargs
        assert kwargs["user_id"] == 10  # 令牌创建者
        assert kwargs["target_type"] == "scim_group"
        assert kwargs["target_id"] == str(created["id"])
        detail = kwargs["detail"]
        assert "Admins" not in detail  # 不写组名
        assert "member1@example.com" not in detail  # 不写邮箱
        assert "dm_scim_" not in detail
        assert "Bearer" not in detail
        json.loads(detail)

    sync_detail = json.loads(
        [
            call
            for call in scim_api.audit.await_args_list
            if call.kwargs["action"] == "scim_group_role_sync"
        ][0].kwargs["detail"]
    )
    assert sync_detail["affected"] == 1
    assert sync_detail["changed"] == 1

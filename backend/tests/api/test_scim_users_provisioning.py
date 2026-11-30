"""SCIM 2.0 Users 供应语义与安全边界测试（批次二十五 M4）。

覆盖：新建字段/成员关系/链接/审计、邮箱与 externalId 唯一、用户名派生、
PUT/PATCH/DELETE、禁用保护（owner/超管/最后管理员）、禁用后登录与刷新失败、
重新启用、跨组织 404/409 不泄露、审计不含秘密。
"""

from __future__ import annotations

import json
from unittest.mock import AsyncMock

from sqlalchemy import select

from app.models.organization import user_organization
from app.models.scim import UserScimLink
from app.models.user import User
from app.services.auth_service import auth_service

SCIM = "/scim/v2"
USERS = f"{SCIM}/Users"


def _auth(api, org: int = 1) -> dict[str, str]:
    return {"Authorization": f"Bearer {api.tokens[org]['plaintext']}"}


async def _create(api, user_name: str, org: int = 1, **extra) -> dict:
    payload = {"schemas": ["urn:ietf:params:scim:schemas:core:2.0:User"], "userName": user_name}
    payload.update(extra)
    response = await api.client.post(USERS, json=payload, headers=_auth(api, org))
    assert response.status_code == 201, response.text
    return response.json()


async def _db_user(api, user_id: int) -> User:
    async with api.factory() as session:
        return (await session.execute(select(User).where(User.id == user_id))).scalar_one()


async def test_create_provisions_user_membership_link_and_audit(scim_api):
    resource = await _create(
        scim_api,
        "New.User@Example.COM",
        emails=[{"value": "new.user@example.com", "type": "work"}],
        name={"givenName": "New", "familyName": "User"},
        externalId="ext-new",
    )
    user_id = int(resource["id"])
    assert resource["userName"] == "new.user@example.com"
    assert resource["name"] == {"givenName": "New", "familyName": "User"}
    assert resource["emails"][0]["value"] == "new.user@example.com"
    assert resource["externalId"] == "ext-new"
    assert resource["active"] is True
    assert resource["meta"]["location"].endswith(f"/scim/v2/Users/{user_id}")

    user = await _db_user(scim_api, user_id)
    assert user.email == "new.user@example.com"
    assert user.username == "new.user"
    assert user.organization_id == 1
    assert user.role == "user"
    assert user.scim_managed is True
    assert user.is_active is True
    assert user.hashed_password.startswith("$2")
    assert auth_service.verify_password("password", user.hashed_password) is False

    async with scim_api.factory() as session:
        membership = (
            await session.execute(
                select(user_organization.c.user_id).where(
                    user_organization.c.user_id == user_id,
                    user_organization.c.organization_id == 1,
                )
            )
        ).scalar_one_or_none()
        link = (
            await session.execute(select(UserScimLink).where(UserScimLink.user_id == user_id))
        ).scalar_one()
    assert membership == user_id
    assert link.organization_id == 1
    assert link.external_id == "ext-new"

    # 审计：actor = 令牌创建者（admin1 id=10），detail 不含邮箱/外部 ID/密码。
    assert scim_api.audit.await_count == 1
    kwargs = scim_api.audit.await_args.kwargs
    assert kwargs["user_id"] == 10
    assert kwargs["action"] == "scim_user_create"
    assert kwargs["target_type"] == "scim_user"
    assert kwargs["target_id"] == str(user_id)
    assert "new.user@example.com" not in kwargs["detail"]
    assert "ext-new" not in kwargs["detail"]
    assert user.hashed_password not in kwargs["detail"]
    json.loads(kwargs["detail"])


async def test_duplicate_email_is_409_uniqueness_without_cross_tenant_leak(scim_api):
    same_org = await scim_api.client.post(
        USERS, json={"userName": "member1@example.com"}, headers=_auth(scim_api)
    )
    cross_org = await scim_api.client.post(
        USERS, json={"userName": "bob2@example.com"}, headers=_auth(scim_api)
    )
    assert same_org.status_code == cross_org.status_code == 409
    assert same_org.json()["scimType"] == cross_org.json()["scimType"] == "uniqueness"
    # 两种冲突的响应体完全一致：不泄露邮箱归属哪个组织。
    assert same_org.json() == cross_org.json()
    assert "bob2" not in cross_org.text and "member1" not in same_org.text

    bob = await _db_user(scim_api, 40)
    assert bob.email == "bob2@example.com"
    assert bob.organization_id == 2


async def test_email_validation_is_linear_and_rejects_hostile_forms(scim_api):
    """邮箱校验不得依赖回溯正则；恶意/畸形 userName 一律 400 invalidValue。"""
    hostile = [
        "a" * 100 + "@" + "b." * 500,
        "a@" + "b" * 500 + ".c",
        "a@b..c",
        "a@.b",
        "a@b.",
        "a b@c",
        "a@@b.c",
        "a@b",
        "@example.com",
        "user@",
    ]
    for candidate in hostile:
        response = await scim_api.client.post(
            USERS,
            json={"userName": candidate},
            headers=_auth(scim_api),
        )
        assert response.status_code == 400, (candidate[:32], response.text)
        assert response.json()["scimType"] == "invalidValue"

    normal = await _create(scim_api, "Normal.User+tag@Sub.Example.COM")
    assert normal["userName"] == "normal.user+tag@sub.example.com"
    short = await _create(scim_api, "a@b.c")
    assert short["userName"] == "a@b.c"


async def test_external_id_unique_per_org_only(scim_api):
    await _create(scim_api, "dup-ext-1@example.com", externalId="ext-dup")
    second = await scim_api.client.post(
        USERS,
        json={"userName": "dup-ext-2@example.com", "externalId": "ext-dup"},
        headers=_auth(scim_api),
    )
    assert second.status_code == 409
    assert second.json()["scimType"] == "uniqueness"

    # 其它组织的 externalId 不占用本组织命名空间。
    third = await _create(scim_api, "cross-ext@example.com", externalId="ext-bob")
    assert third["externalId"] == "ext-bob"


async def test_username_is_derived_and_made_unique(scim_api):
    first = await _create(scim_api, "alice@a.com")
    second = await _create(scim_api, "alice@b.com")
    first_user = await _db_user(scim_api, int(first["id"]))
    second_user = await _db_user(scim_api, int(second["id"]))
    assert first_user.username == "alice"
    assert second_user.username == "alice-2"
    assert first_user.hashed_password != second_user.hashed_password


async def test_put_replaces_fields_and_patch_supports_name_and_external_id(scim_api):
    put = await scim_api.client.put(
        f"{USERS}/11",
        json={
            "schemas": ["urn:ietf:params:scim:schemas:core:2.0:User"],
            "userName": "MEMBER1@EXAMPLE.COM",
            "name": {"givenName": "Pat", "familyName": "Lee"},
            "emails": [{"value": "member1@example.com"}],
            "active": True,
            "externalId": "ext-m1",
        },
        headers=_auth(scim_api),
    )
    assert put.status_code == 200, put.text
    assert put.json()["userName"] == "member1@example.com"
    assert put.json()["name"] == {"givenName": "Pat", "familyName": "Lee"}
    assert put.json()["externalId"] == "ext-m1"
    user = await _db_user(scim_api, 11)
    assert user.full_name == "Pat Lee"
    assert user.scim_managed is True
    assert user.role == "user"

    patch_given = await scim_api.client.patch(
        f"{USERS}/11",
        json={
            "schemas": ["urn:ietf:params:scim:api:messages:2.0:PatchOp"],
            "Operations": [{"op": "replace", "path": "name.givenName", "value": "Patricia"}],
        },
        headers=_auth(scim_api),
    )
    assert patch_given.status_code == 200, patch_given.text
    assert patch_given.json()["name"] == {"givenName": "Patricia", "familyName": "Lee"}

    patch_ext = await scim_api.client.patch(
        f"{USERS}/11",
        json={"Operations": [{"op": "replace", "path": "externalId", "value": "ext-m1b"}]},
        headers=_auth(scim_api),
    )
    assert patch_ext.status_code == 200
    assert patch_ext.json()["externalId"] == "ext-m1b"

    remove_ext = await scim_api.client.patch(
        f"{USERS}/11",
        json={"Operations": [{"op": "remove", "path": "externalId"}]},
        headers=_auth(scim_api),
    )
    assert remove_ext.status_code == 200
    assert remove_ext.json()["externalId"] is None

    # GET 与 PUT/PATCH 往返一致。
    fetched = await scim_api.client.get(f"{USERS}/11", headers=_auth(scim_api))
    assert fetched.status_code == 200
    assert fetched.json()["name"]["givenName"] == "Patricia"
    assert fetched.json()["name"]["familyName"] == "Lee"
    assert fetched.json()["externalId"] is None

    actions = [call.kwargs["action"] for call in scim_api.audit.await_args_list]
    assert actions == ["scim_user_update"] * 4


async def test_active_accepts_idp_string_booleans_and_pathless_extra_keys(scim_api):
    """Entra ID 以字符串布尔发送 active；无 path 的 value 对象可能夹带只读键。"""
    created = await _create(scim_api, "entra@example.com", active="False")
    user_id = created["id"]
    assert created["active"] is False

    path_true = await scim_api.client.patch(
        f"{USERS}/{user_id}",
        json={"Operations": [{"op": "replace", "path": "active", "value": "TRUE"}]},
        headers=_auth(scim_api),
    )
    assert path_true.status_code == 200, path_true.text
    assert path_true.json()["active"] is True

    path_false_trimmed = await scim_api.client.patch(
        f"{USERS}/{user_id}",
        json={"Operations": [{"op": "replace", "path": "active", "value": "  false  "}]},
        headers=_auth(scim_api),
    )
    assert path_false_trimmed.status_code == 200
    assert path_false_trimmed.json()["active"] is False

    pathless_true = await scim_api.client.patch(
        f"{USERS}/{user_id}",
        json={"Operations": [{"op": "replace", "value": {"active": "True"}}]},
        headers=_auth(scim_api),
    )
    assert pathless_true.status_code == 200, pathless_true.text
    assert pathless_true.json()["active"] is True

    # 无 path 的 value 对象夹带 userName 等只读/未知键时，只应用 active。
    pathless_extra = await scim_api.client.patch(
        f"{USERS}/{user_id}",
        json={
            "Operations": [
                {
                    "op": "replace",
                    "value": {"userName": "entra@example.com", "active": "False"},
                }
            ]
        },
        headers=_auth(scim_api),
    )
    assert pathless_extra.status_code == 200, pathless_extra.text
    assert pathless_extra.json()["active"] is False

    put_false = await scim_api.client.put(
        f"{USERS}/{user_id}",
        json={"userName": "entra@example.com", "active": "False"},
        headers=_auth(scim_api),
    )
    assert put_false.status_code == 200, put_false.text
    assert put_false.json()["active"] is False

    put_true = await scim_api.client.put(
        f"{USERS}/{user_id}",
        json={"userName": "entra@example.com", "active": "TRUE"},
        headers=_auth(scim_api),
    )
    assert put_true.status_code == 200
    assert put_true.json()["active"] is True

    # 非 true/false 字符串仍是 400 invalidValue（POST/PATCH path/PATCH 无 path）。
    bad_post = await scim_api.client.post(
        USERS,
        json={"userName": "bad-bool@example.com", "active": "yes"},
        headers=_auth(scim_api),
    )
    assert bad_post.status_code == 400
    assert bad_post.json()["scimType"] == "invalidValue"

    bad_patch = await scim_api.client.patch(
        f"{USERS}/{user_id}",
        json={"Operations": [{"op": "replace", "path": "active", "value": "yes"}]},
        headers=_auth(scim_api),
    )
    assert bad_patch.status_code == 400
    assert bad_patch.json()["scimType"] == "invalidValue"

    bad_pathless = await scim_api.client.patch(
        f"{USERS}/{user_id}",
        json={"Operations": [{"op": "replace", "value": {"active": "yes"}}]},
        headers=_auth(scim_api),
    )
    assert bad_pathless.status_code == 400
    assert bad_pathless.json()["scimType"] == "invalidValue"

    # 显式未知 path 仍必须 400 invalidPath（宽容只限无 path 的 value 对象）。
    unknown_path = await scim_api.client.patch(
        f"{USERS}/{user_id}",
        json={"Operations": [{"op": "replace", "path": "displayName", "value": "x"}]},
        headers=_auth(scim_api),
    )
    assert unknown_path.status_code == 400
    assert unknown_path.json()["scimType"] == "invalidPath"


async def test_put_full_replacement_clears_absent_name_and_external_id(scim_api):
    created = await _create(
        scim_api,
        "replace-me@example.com",
        externalId="ext-replace",
        name={"givenName": "Old", "familyName": "Name"},
    )
    replaced = await scim_api.client.put(
        f"{USERS}/{created['id']}",
        json={"userName": "replace-me@example.com", "active": True},
        headers=_auth(scim_api),
    )
    assert replaced.status_code == 200, replaced.text
    assert replaced.json()["name"] == {"givenName": None, "familyName": None}
    assert replaced.json()["externalId"] is None


async def test_patch_okta_no_path_active_and_unknown_paths(scim_api):
    created = await _create(scim_api, "okta@example.com")
    user_id = created["id"]

    deactivated = await scim_api.client.patch(
        f"{USERS}/{user_id}",
        json={
            "schemas": ["urn:ietf:params:scim:api:messages:2.0:PatchOp"],
            "Operations": [{"op": "replace", "value": {"active": False}}],
        },
        headers=_auth(scim_api),
    )
    assert deactivated.status_code == 200, deactivated.text
    assert deactivated.json()["active"] is False

    reactivated = await scim_api.client.patch(
        f"{USERS}/{user_id}",
        json={"Operations": [{"op": "replace", "path": "active", "value": True}]},
        headers=_auth(scim_api),
    )
    assert reactivated.status_code == 200
    assert reactivated.json()["active"] is True

    unknown = await scim_api.client.patch(
        f"{USERS}/{user_id}",
        json={"Operations": [{"op": "replace", "path": "displayName", "value": "x"}]},
        headers=_auth(scim_api),
    )
    assert unknown.status_code == 400
    assert unknown.json()["scimType"] == "invalidPath"

    bad_value = await scim_api.client.patch(
        f"{USERS}/{user_id}",
        json={"Operations": [{"op": "replace", "path": "name.givenName", "value": 123}]},
        headers=_auth(scim_api),
    )
    assert bad_value.status_code == 400
    assert bad_value.json()["scimType"] == "invalidValue"

    bad_op = await scim_api.client.patch(
        f"{USERS}/{user_id}",
        json={"Operations": [{"op": "move", "path": "active", "value": False}]},
        headers=_auth(scim_api),
    )
    assert bad_op.status_code == 400
    assert bad_op.json()["scimType"] == "invalidSyntax"

    no_ops = await scim_api.client.patch(
        f"{USERS}/{user_id}", json={"Operations": []}, headers=_auth(scim_api)
    )
    assert no_ops.status_code == 400

    remove_active = await scim_api.client.patch(
        f"{USERS}/{user_id}",
        json={"Operations": [{"op": "remove", "path": "active"}]},
        headers=_auth(scim_api),
    )
    assert remove_active.status_code == 200
    assert remove_active.json()["active"] is False

    # 未知路径不得产生任何写入。
    user = await _db_user(scim_api, int(user_id))
    assert user.is_active is False


async def test_delete_is_soft_idempotent_and_blocks_login_and_refresh(scim_api, monkeypatch):
    created = await _create(scim_api, "login-me@example.com")
    user_id = int(created["id"])
    user = await _db_user(scim_api, user_id)
    username = user.username
    async with scim_api.factory() as session:
        db_user = (await session.execute(select(User).where(User.id == user_id))).scalar_one()
        db_user.hashed_password = auth_service.hash_password("Secret123!")
        await session.commit()

    login_ok = await scim_api.client.post(
        "/api/v1/auth/login/json",
        json={"username": username, "password": "Secret123!"},
    )
    assert login_ok.status_code == 200, login_ok.text

    removed = await scim_api.client.delete(f"{USERS}/{user_id}", headers=_auth(scim_api))
    assert removed.status_code == 204
    assert removed.content == b""
    assert (await _db_user(scim_api, user_id)).is_active is False
    # 用户数据不删除。
    assert (await _db_user(scim_api, user_id)).id == user_id

    login_blocked = await scim_api.client.post(
        "/api/v1/auth/login/json",
        json={"username": username, "password": "Secret123!"},
    )
    assert login_blocked.status_code == 401

    refresh_token = auth_service.create_refresh_token({"sub": username, "user_id": user_id})
    monkeypatch.setattr(auth_service, "is_token_blacklisted", AsyncMock(return_value=False))
    refresh_blocked = await scim_api.client.post(
        "/api/v1/auth/refresh", json={"refresh_token": refresh_token}
    )
    assert refresh_blocked.status_code == 401

    # 幂等：重复 DELETE 仍 204，且不重复记审计。
    audit_before = scim_api.audit.await_count
    again = await scim_api.client.delete(f"{USERS}/{user_id}", headers=_auth(scim_api))
    assert again.status_code == 204
    assert scim_api.audit.await_count == audit_before

    # 重新启用后登录恢复。
    reactivated = await scim_api.client.patch(
        f"{USERS}/{user_id}",
        json={"Operations": [{"op": "replace", "path": "active", "value": True}]},
        headers=_auth(scim_api),
    )
    assert reactivated.status_code == 200
    login_again = await scim_api.client.post(
        "/api/v1/auth/login/json",
        json={"username": username, "password": "Secret123!"},
    )
    assert login_again.status_code == 200, login_again.text


async def test_deactivation_guards_owner_superuser_and_last_org_admin(scim_api):
    owner = await scim_api.client.delete(f"{USERS}/1", headers=_auth(scim_api))
    assert owner.status_code == 409
    assert owner.json()["status"] == "409"

    superuser = await scim_api.client.delete(f"{USERS}/99", headers=_auth(scim_api))
    assert superuser.status_code == 409

    last_admin = await scim_api.client.delete(f"{USERS}/30", headers=_auth(scim_api, 3))
    assert last_admin.status_code == 409
    assert (await _db_user(scim_api, 30)).is_active is True

    # 非最后一名管理员可以禁用（org1 还有 admin1b）。
    allowed = await scim_api.client.delete(f"{USERS}/10", headers=_auth(scim_api))
    assert allowed.status_code == 204, allowed.text
    assert (await _db_user(scim_api, 10)).is_active is False

    # 组织 owner 通过 PATCH 也不能被禁用。
    patched_owner = await scim_api.client.patch(
        f"{USERS}/1",
        json={"Operations": [{"op": "replace", "path": "active", "value": False}]},
        headers=_auth(scim_api),
    )
    assert patched_owner.status_code == 409
    assert (await _db_user(scim_api, 1)).is_active is True


async def test_cross_org_mutations_are_404_and_put_cannot_take_over_email(scim_api):
    for method in ("put", "patch", "delete"):
        if method == "delete":
            response = await scim_api.client.delete(f"{USERS}/40", headers=_auth(scim_api))
        else:
            response = await getattr(scim_api.client, method)(
                f"{USERS}/40",
                json={"userName": "bob2@example.com", "active": True},
                headers=_auth(scim_api),
            )
        assert response.status_code == 404, (method, response.text)
        assert response.json()["status"] == "404"

    bob = await _db_user(scim_api, 40)
    assert bob.email == "bob2@example.com"
    assert bob.organization_id == 2
    assert bob.is_active is True

    takeover = await scim_api.client.put(
        f"{USERS}/11",
        json={"userName": "bob2@example.com", "active": True},
        headers=_auth(scim_api),
    )
    assert takeover.status_code == 409
    assert takeover.json()["scimType"] == "uniqueness"
    member = await _db_user(scim_api, 11)
    assert member.email == "member1@example.com"

    conflict_ext = await scim_api.client.patch(
        f"{USERS}/11",
        json={"Operations": [{"op": "replace", "path": "externalId", "value": "ext-dup-org1"}]},
        headers=_auth(scim_api),
    )
    # 先创建一个占用该 externalId 的本组织用户，再证明冲突。
    assert conflict_ext.status_code == 200
    await _create(scim_api, "ext-holder@example.com", externalId="ext-holder")
    holder_conflict = await scim_api.client.patch(
        f"{USERS}/11",
        json={"Operations": [{"op": "replace", "path": "externalId", "value": "ext-holder"}]},
        headers=_auth(scim_api),
    )
    assert holder_conflict.status_code == 409


async def test_audit_events_never_contain_secret_or_pii_values(scim_api):
    created = await _create(
        scim_api,
        "audit@example.com",
        externalId="ext-audit",
        name={"givenName": "Audit", "familyName": "User"},
    )
    await scim_api.client.delete(f"{USERS}/{created['id']}", headers=_auth(scim_api))

    actions = [call.kwargs["action"] for call in scim_api.audit.await_args_list]
    assert actions == ["scim_user_create", "scim_user_deactivate"]
    for call in scim_api.audit.await_args_list:
        detail = call.kwargs["detail"]
        assert "audit@example.com" not in detail
        assert "ext-audit" not in detail
        assert "dm_scim_" not in detail
        assert "Bearer" not in detail
        json.loads(detail)

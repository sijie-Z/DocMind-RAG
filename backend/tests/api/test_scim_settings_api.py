"""组织级 SCIM 设置 API + 映射优先级测试（批次三十七）。

覆盖：SCIM_ENABLED 门控 404（先于请求体校验）、组织管理员 +
UPDATE_ORGANIZATION、跨组织 404、普通成员 403、超管旁路；GET/PUT 往返与
``updated_at/updated_by``；空对象/None 语义；非法映射 422；审计只含组织/
操作者/键数量；映射优先级 SCIM 设置 > SSO 配置 > 无映射（不改角色）；以及
SCIM 映射下的最高角色/降权/owner/最后管理员/超管保护。
"""

from __future__ import annotations

import json

import pytest
from sqlalchemy import select

from app.models.rbac import (
    ORG_ADMIN_ROLE_NAME,
    Role,
    user_organization_role_association,
)
from app.models.scim import OrganizationScimSettings
from app.models.sso import OrganizationSsoConfig
from app.models.user import User

ORGS = "/api/v1/organizations"
SCIM = "/scim/v2"
GROUPS = f"{SCIM}/Groups"


def _settings_url(org: int = 1) -> str:
    return f"{ORGS}/{org}/scim/settings"


def _auth(api, org: int = 1) -> dict[str, str]:
    return {"Authorization": f"Bearer {api.tokens[org]['plaintext']}"}


async def _set_sso_mapping(api, org_id: int, mapping: dict[str, str]) -> None:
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


async def _put_mapping(api, mapping, org: int = 1):
    return await api.client.put(_settings_url(org), json={"group_role_mapping": mapping})


async def _get_settings(api, org: int = 1):
    return await api.client.get(_settings_url(org))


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


def _sync_detail(api) -> dict:
    calls = [
        call
        for call in api.audit.await_args_list
        if call.kwargs["action"] == "scim_group_role_sync"
    ]
    return json.loads(calls[-1].kwargs["detail"])


async def test_gate_disabled_404_before_body_validation(scim_api, monkeypatch):
    from app.core.config import settings

    monkeypatch.setattr(settings, "SCIM_ENABLED", False)
    assert (await scim_api.client.get(_settings_url(1))).status_code == 404
    # 非法 JSON 也必须先 404（门控不暴露端点形状）。
    response = await scim_api.client.put(
        _settings_url(1),
        content=b'{"group_role_mapping": ',
        headers={"content-type": "application/json"},
    )
    assert response.status_code == 404


async def test_route_level_gate_404_without_scim_middleware(scim_api, monkeypatch):
    """路由级门控必须独立生效：自建无 ScimGateMiddleware 的 app 仍 404。

    生产 app 的中间件会先拦 SCIM 路径，若只测生产 app 就永远测不到路由依赖。
    这里把 organization_settings 路由挂到一个不装 SCIM 中间件的最小 app 上：
    SCIM_ENABLED=False 时 GET/PUT 必须 404；启用后同一 app 返回 200，证明 404
    来自路由依赖而不是测试脚手架。
    """
    import httpx
    from fastapi import FastAPI

    from app.api.v1.endpoints import organization_settings
    from app.core.config import settings
    from app.core.database import get_db
    from app.core.security import get_current_user
    from app.main import app as real_app

    mini = FastAPI(exception_handlers=dict(real_app.exception_handlers))
    mini.include_router(
        organization_settings.organization_settings_router,
        prefix="/api/v1/organizations",
    )

    async def _override_db():
        async with scim_api.factory() as session:
            yield session

    mini.dependency_overrides[get_db] = _override_db
    mini.dependency_overrides[get_current_user] = lambda: scim_api.state.user

    transport = httpx.ASGITransport(app=mini, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        monkeypatch.setattr(settings, "SCIM_ENABLED", False)
        assert (await client.get(_settings_url(1))).status_code == 404
        assert (
            await client.put(_settings_url(1), json={"group_role_mapping": {}})
        ).status_code == 404

        monkeypatch.setattr(settings, "SCIM_ENABLED", True)
        assert (await client.get(_settings_url(1))).status_code == 200


async def test_member_403_cross_org_404_and_superuser_bypass(scim_api):
    scim_api.state.user = _user_like(11, 1)  # 普通成员
    assert (await scim_api.client.get(_settings_url(1))).status_code == 403
    assert (await _put_mapping(scim_api, {"Admins": "org_admin"})).status_code == 403

    scim_api.state.user = _user_like(20, 2)  # 另一组织管理员 → 跨组织 404
    assert (await scim_api.client.get(_settings_url(1))).status_code == 404
    assert (await _put_mapping(scim_api, {"Admins": "org_admin"})).status_code == 404

    scim_api.state.user = _user_like(99, None, superuser=True)
    assert (await scim_api.client.get(_settings_url(2))).status_code == 200
    updated = await _put_mapping(scim_api, {"Admins": "org_admin"}, org=2)
    assert updated.status_code == 200, updated.text
    assert updated.json()["updated_by"] == 99


def _user_like(uid: int, org: int | None, *, superuser: bool = False):
    from types import SimpleNamespace

    return SimpleNamespace(
        id=uid,
        username=f"user{uid}",
        organization_id=org,
        is_superuser=superuser,
        is_active=True,
        role="user",
    )


async def test_put_get_roundtrip_returns_mapping_and_metadata(scim_api):
    response = await _put_mapping(scim_api, {"Admins": "org_admin", "Staff": "user"})
    assert response.status_code == 200, response.text
    body = response.json()
    assert set(body) == {"organization_id", "group_role_mapping", "updated_at", "updated_by"}
    assert body["organization_id"] == 1
    assert body["group_role_mapping"] == {"Admins": "org_admin", "Staff": "user"}
    assert body["updated_by"] == 10
    assert body["updated_at"]

    fetched = await _get_settings(scim_api)
    assert fetched.status_code == 200
    assert fetched.json()["group_role_mapping"] == {"Admins": "org_admin", "Staff": "user"}
    assert fetched.json()["updated_by"] == 10

    async with scim_api.factory() as session:
        rows = (
            (
                await session.execute(
                    select(OrganizationScimSettings).where(
                        OrganizationScimSettings.organization_id == 1
                    )
                )
            )
            .scalars()
            .all()
        )
        assert len(rows) == 1


async def test_empty_object_and_null_disable_mapping(scim_api):
    assert (await _put_mapping(scim_api, {"Admins": "org_admin"})).status_code == 200

    empty = await _put_mapping(scim_api, {})
    assert empty.status_code == 200
    assert empty.json()["group_role_mapping"] is None
    assert (await _get_settings(scim_api)).json()["group_role_mapping"] is None

    cleared = await _put_mapping(scim_api, None)
    assert cleared.status_code == 200
    assert cleared.json()["group_role_mapping"] is None

    audit_calls = [
        call
        for call in scim_api.audit.await_args_list
        if call.kwargs["action"] == "scim_settings_update"
    ]
    assert len(audit_calls) == 3
    assert [json.loads(call.kwargs["detail"])["mapping_key_count"] for call in audit_calls] == [
        1,
        0,
        0,
    ]
    for call in audit_calls:
        assert call.kwargs["user_id"] == 10


@pytest.mark.parametrize(
    "payload",
    [
        {"group_role_mapping": {f"g{i}": "user" for i in range(101)}},
        {"group_role_mapping": {"A" * 129: "user"}},
        {"group_role_mapping": {"Admins": "superuser"}},
        {"group_role_mapping": {"bad\nkey": "user"}},
        {"group_role_mapping": ["not", "an", "object"]},
        {},
    ],
)
async def test_invalid_payloads_are_422_and_not_audited(scim_api, payload):
    response = await scim_api.client.put(_settings_url(1), json=payload)
    assert response.status_code == 422, response.text
    assert not [
        call
        for call in scim_api.audit.await_args_list
        if call.kwargs["action"] == "scim_settings_update"
    ]


async def test_audit_contains_only_org_operator_and_key_count(scim_api):
    assert (
        await _put_mapping(scim_api, {"Admins": "org_admin", "Staff": "user"})
    ).status_code == 200
    calls = [
        call
        for call in scim_api.audit.await_args_list
        if call.kwargs["action"] == "scim_settings_update"
    ]
    assert len(calls) == 1
    kwargs = calls[0].kwargs
    assert kwargs["target_type"] == "scim_settings"
    assert kwargs["target_id"] == "1"
    assert kwargs["user_id"] == 10
    detail = json.loads(kwargs["detail"])
    assert detail == {"organization_id": 1, "operator_id": 10, "mapping_key_count": 2}
    assert "Admins" not in kwargs["detail"] and "Staff" not in kwargs["detail"]


async def test_scim_mapping_takes_priority_over_sso_mapping(scim_api):
    await _set_sso_mapping(scim_api, 1, {"SsoAdmins": "org_admin"})
    assert (
        await _put_mapping(scim_api, {"ScimAdmins": "org_admin", "ScimUsers": "user"})
    ).status_code == 200

    # SSO 映射组在 SCIM 映射生效时不再命中：11 保持普通成员。
    await _create_group(scim_api, "SsoAdmins", members=[11])
    assert await _is_admin(scim_api, 11, 1) is False
    assert (await _get_user(scim_api, 11)).role == "user"

    # SCIM 映射组命中 → 提升为组织管理员。
    await _create_group(scim_api, "ScimAdmins", members=[11])
    assert await _is_admin(scim_api, 11, 1) is True
    assert (await _get_user(scim_api, 11)).role == "admin"


async def test_empty_scim_mapping_falls_back_to_sso_mapping(scim_api):
    await _set_sso_mapping(scim_api, 1, {"SsoAdmins": "org_admin"})
    assert (await _put_mapping(scim_api, {})).status_code == 200

    await _create_group(scim_api, "SsoAdmins", members=[11])
    assert await _is_admin(scim_api, 11, 1) is True


async def test_null_clears_scim_mapping_and_falls_back_to_sso(scim_api):
    await _set_sso_mapping(scim_api, 1, {"SsoAdmins": "org_admin"})
    assert (await _put_mapping(scim_api, {"ScimAdmins": "org_admin"})).status_code == 200
    assert (await _put_mapping(scim_api, None)).status_code == 200
    assert (await _get_settings(scim_api)).json()["group_role_mapping"] is None

    # 用未预置为管理员的 11：只有 SSO 回退真正生效才会被提升；若回退被删，
    # 无映射同步会直接跳过、11 仍是 user（本断言变红）。
    assert await _is_admin(scim_api, 11, 1) is False
    await _create_group(scim_api, "SsoAdmins", members=[11])
    assert await _is_admin(scim_api, 11, 1) is True


async def test_corrupt_scim_mapping_is_fail_closed_without_sso(scim_api):
    async with scim_api.factory() as session:
        session.add(
            OrganizationScimSettings(
                organization_id=1, group_role_mapping="{not-json", updated_by=10
            )
        )
        await session.commit()

    await _create_group(scim_api, "Admins", members=[11])
    # 损坏 JSON 不解释成任何角色，也不阻止组成员同步。
    assert await _is_admin(scim_api, 11, 1) is False
    assert (await _get_user(scim_api, 11)).role == "user"


async def test_scim_mapping_preserves_owner_superuser_and_last_admin(scim_api):
    assert (await _put_mapping(scim_api, {"Staff": "user"})).status_code == 200
    await _grant_admin(scim_api, 1, 1)  # owner
    await _grant_admin(scim_api, 99, 1)  # 平台超管

    await _create_group(scim_api, "Staff", members=[1, 99, 12])
    assert await _is_admin(scim_api, 1, 1) is True
    assert await _is_admin(scim_api, 99, 1) is True
    assert await _is_admin(scim_api, 12, 1) is False  # 另有 10 在任，允许降权
    detail = _sync_detail(scim_api)
    assert detail["skipped_owner"] == 1
    assert detail["skipped_superuser"] == 1
    assert detail["changed"] == 1

    # org3 只有 30 一名 active 管理员：最后管理员保护必须生效。
    scim_api.state.user = _user_like(30, 3)
    assert (await _put_mapping(scim_api, {"Staff": "user"}, org=3)).status_code == 200
    await _create_group(scim_api, "Staff", org=3, members=[30])
    assert await _is_admin(scim_api, 30, 3) is True
    assert _sync_detail(scim_api)["skipped_last_admin"] == 1

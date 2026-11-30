"""SCIM 2.0 Users 协议面测试（批次二十五 M3）。

覆盖：认证 401、SCIM_ENABLED 门控 404、ServiceProviderConfig、list 分页、
三种单表达式过滤器、非法过滤器 400 invalidFilter、跨组织不可见、content-type。
"""

from __future__ import annotations

import pytest
from sqlalchemy import func, select

from app.models.user import User

SCIM = "/scim/v2"
USERS = f"{SCIM}/Users"


def _auth(api, org: int = 1) -> dict[str, str]:
    return {"Authorization": f"Bearer {api.tokens[org]['plaintext']}"}


async def _create(api, user_name: str, **extra) -> dict:
    payload = {"schemas": ["urn:ietf:params:scim:schemas:core:2.0:User"], "userName": user_name}
    payload.update(extra)
    response = await api.client.post(USERS, json=payload, headers=_auth(api))
    assert response.status_code == 201, response.text
    return response.json()


async def test_unauthenticated_and_revoked_tokens_are_401_scim_errors(scim_api):
    response = await scim_api.client.get(USERS)
    assert response.status_code == 401
    assert response.headers["content-type"].startswith("application/scim+json")
    body = response.json()
    assert body["schemas"] == ["urn:ietf:params:scim:api:messages:2.0:Error"]
    assert body["status"] == "401"

    for header in (
        {"Authorization": "Bearer eyJhbGciOiJIUzI1NiJ9.x.y"},
        {"Authorization": "Bearer dm_scim_unknown"},
        {"Authorization": "Basic abc"},
    ):
        response = await scim_api.client.get(USERS, headers=header)
        assert response.status_code == 401, header
        assert response.headers["content-type"].startswith("application/scim+json")

    # 撤销令牌后立即 401（不等待缓存/过期）。
    token_id = scim_api.tokens[1]["id"]
    revoked = await scim_api.client.delete(
        f"/api/v1/organizations/1/scim/tokens/{token_id}",
        headers=_auth(scim_api),
    )
    assert revoked.status_code == 200, revoked.text
    response = await scim_api.client.get(USERS, headers=_auth(scim_api))
    assert response.status_code == 401


async def test_gate_disabled_404_for_scim_surface(scim_api, monkeypatch):
    from app.core.config import settings

    monkeypatch.setattr(settings, "SCIM_ENABLED", False)
    response = await scim_api.client.get(USERS, headers=_auth(scim_api))
    assert response.status_code == 404
    assert response.headers["content-type"].startswith("application/scim+json")
    assert response.json()["status"] == "404"

    # 请求体非法时门控仍先返回 404，不暴露端点参数形状。
    response = await scim_api.client.post(USERS, json={}, headers=_auth(scim_api))
    assert response.status_code == 404


async def test_service_provider_config_shape(scim_api):
    response = await scim_api.client.get(f"{SCIM}/ServiceProviderConfig", headers=_auth(scim_api))
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("application/scim+json")
    body = response.json()
    assert body["schemas"] == ["urn:ietf:params:scim:schemas:core:2.0:ServiceProviderConfig"]
    assert body["patch"] == {"supported": True}
    assert body["bulk"]["supported"] is False
    assert body["changePassword"]["supported"] is False
    assert body["filter"]["supported"] is True
    assert body["filter"]["maxResults"] == 500
    assert body["authenticationSchemes"][0]["type"] == "oauthbearertoken"


async def test_list_pagination_count_and_echoed_start_index(scim_api):
    await _create(scim_api, "page1@example.com", externalId="page-1")
    await _create(scim_api, "page2@example.com", externalId="page-2")
    await _create(scim_api, "page3@example.com", externalId="page-3")

    async with scim_api.factory() as session:
        expected_total = (
            await session.execute(
                select(func.count()).select_from(User).where(User.organization_id == 1)
            )
        ).scalar()

    response = await scim_api.client.get(
        USERS, params={"startIndex": 2, "count": 2}, headers=_auth(scim_api)
    )
    assert response.status_code == 200
    body = response.json()
    assert body["schemas"] == ["urn:ietf:params:scim:api:messages:2.0:ListResponse"]
    assert body["totalResults"] == expected_total
    assert body["startIndex"] == 2
    assert body["itemsPerPage"] == len(body["Resources"]) == 2
    assert [int(item["id"]) for item in body["Resources"]] == sorted(
        int(item["id"]) for item in body["Resources"]
    )

    # startIndex 越过总数：空页但 totalResults 仍是过滤后总数。
    response = await scim_api.client.get(
        USERS, params={"startIndex": 10_000, "count": 10}, headers=_auth(scim_api)
    )
    assert response.status_code == 200
    assert response.json()["Resources"] == []
    assert response.json()["totalResults"] == expected_total

    # count 上限 500：请求更大的 count 不报错，返回量不超过 500。
    response = await scim_api.client.get(USERS, params={"count": 100_000}, headers=_auth(scim_api))
    assert response.status_code == 200
    assert response.json()["itemsPerPage"] <= 500


async def test_filters_user_name_case_insensitive_external_id_and_active(scim_api):
    await _create(
        scim_api,
        "Case.User@Example.COM",
        externalId="ext-case",
        name={"givenName": "Case", "familyName": "User"},
    )
    inactive = await _create(scim_api, "inactive@example.com", active=False)

    by_name = await scim_api.client.get(
        USERS, params={"filter": 'USERNAME eq "case.user@example.COM"'}, headers=_auth(scim_api)
    )
    assert by_name.status_code == 200
    body = by_name.json()
    assert body["totalResults"] == 1
    assert body["Resources"][0]["userName"] == "case.user@example.com"

    by_external = await scim_api.client.get(
        USERS, params={"filter": 'externalId eq "ext-case"'}, headers=_auth(scim_api)
    )
    assert by_external.status_code == 200
    assert by_external.json()["totalResults"] == 1
    assert by_external.json()["Resources"][0]["userName"] == "case.user@example.com"

    by_active = await scim_api.client.get(
        USERS, params={"filter": "active eq false"}, headers=_auth(scim_api)
    )
    assert by_active.status_code == 200
    ids = {int(item["id"]) for item in by_active.json()["Resources"]}
    assert int(inactive["id"]) in ids

    all_active = await scim_api.client.get(
        USERS, params={"filter": "active eq TRUE"}, headers=_auth(scim_api)
    )
    assert all_active.status_code == 200
    assert all(item["active"] is True for item in all_active.json()["Resources"])


@pytest.mark.parametrize(
    "expression",
    [
        'userName sw "case"',
        'userName eq "a" and active eq true',
        'name.givenName eq "Case"',
        "active eq maybe",
        "active eq 1",
        'userName eq "unterminated',
        "userName eq",
        'userName eq "a" or userName eq "b"',
    ],
)
async def test_invalid_filters_are_400_invalid_filter(scim_api, expression):
    response = await scim_api.client.get(
        USERS, params={"filter": expression}, headers=_auth(scim_api)
    )
    assert response.status_code == 400, (expression, response.text)
    assert response.headers["content-type"].startswith("application/scim+json")
    body = response.json()
    assert body["scimType"] == "invalidFilter"
    assert body["status"] == "400"


@pytest.mark.parametrize(
    "params",
    [{"startIndex": "abc"}, {"count": -1}, {"count": "x"}],
)
async def test_invalid_pagination_is_400_invalid_value(scim_api, params):
    response = await scim_api.client.get(USERS, params=params, headers=_auth(scim_api))
    assert response.status_code == 400, response.text
    assert response.json()["scimType"] == "invalidValue"


async def test_start_index_zero_clamps_to_first_page(scim_api):
    """RFC 7644 1-based startIndex：0/负数按第一页处理，而不是 400。"""
    normal = await scim_api.client.get(
        USERS, params={"startIndex": 1, "count": 2}, headers=_auth(scim_api)
    )
    assert normal.status_code == 200
    first_page = normal.json()["Resources"]

    zero = await scim_api.client.get(
        USERS, params={"startIndex": 0, "count": 2}, headers=_auth(scim_api)
    )
    assert zero.status_code == 200, zero.text
    assert zero.json()["startIndex"] == 1
    assert zero.json()["Resources"] == first_page

    negative = await scim_api.client.get(
        USERS, params={"startIndex": -5, "count": 2}, headers=_auth(scim_api)
    )
    assert negative.status_code == 200
    assert negative.json()["startIndex"] == 1
    assert negative.json()["Resources"] == first_page


async def test_cross_org_user_is_invisible_for_get_and_filters(scim_api):
    # 40 属于 org2（bob2@example.com / ext-bob）。
    assert (await scim_api.client.get(f"{USERS}/40", headers=_auth(scim_api))).status_code == 404

    by_name = await scim_api.client.get(
        USERS, params={"filter": 'userName eq "bob2@example.com"'}, headers=_auth(scim_api)
    )
    assert by_name.status_code == 200
    assert by_name.json()["totalResults"] == 0
    assert by_name.json()["Resources"] == []

    by_external = await scim_api.client.get(
        USERS, params={"filter": 'externalId eq "ext-bob"'}, headers=_auth(scim_api)
    )
    assert by_external.status_code == 200
    assert by_external.json()["totalResults"] == 0

    # 令牌组织自己的资源可见。
    own = await scim_api.client.get(f"{USERS}/40", headers=_auth(scim_api, 2))
    assert own.status_code == 200
    assert own.json()["userName"] == "bob2@example.com"
    assert own.json()["externalId"] == "ext-bob"

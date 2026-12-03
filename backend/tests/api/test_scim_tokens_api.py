"""SCIM 组织令牌管理 API 测试（批次二十五）。

覆盖：SCIM_ENABLED 门控 404、组织管理员 + UPDATE_ORGANIZATION、跨组织 404、
普通成员 403、明文只回一次、列表/审计不含秘密、撤销立即生效且幂等。
"""

from __future__ import annotations

import hashlib
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

import app.models  # noqa: F401
from app.core.config import settings
from app.core.database import Base
from app.models.organization import Organization, user_organization
from app.models.rbac import (
    ORG_ADMIN_ROLE_NAME,
    Permission,
    PermissionType,
    Role,
    user_organization_role_association,
)
from app.models.scim import OrganizationScimToken
from app.models.user import User
from app.services.audit_service import audit_service

ORGS = "/api/v1/organizations"


def _user(uid: int, org: int | None, *, superuser: bool = False):
    return SimpleNamespace(
        id=uid,
        username=f"user{uid}",
        organization_id=org,
        is_superuser=superuser,
        is_active=True,
        role="user",
    )


@pytest.fixture
async def api():
    from app.core.database import get_db
    from app.core.security import get_current_user
    from app.main import app

    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as session:
        session.add_all(
            [
                User(id=1, username="owner1", email="owner1@example.com", hashed_password="h"),
                User(id=2, username="owner2", email="owner2@example.com", hashed_password="h"),
                User(id=10, username="admin1", email="admin1@example.com", hashed_password="h"),
                User(id=11, username="member1", email="member1@example.com", hashed_password="h"),
                User(id=20, username="admin2", email="admin2@example.com", hashed_password="h"),
            ]
        )
        await session.flush()
        session.add_all(
            [
                Organization(id=1, name="org-a", owner_id=1),
                Organization(id=2, name="org-b", owner_id=2),
            ]
        )
        await session.flush()
        await session.execute(
            user_organization.insert(),
            [
                {"user_id": 10, "organization_id": 1},
                {"user_id": 11, "organization_id": 1},
                {"user_id": 20, "organization_id": 2},
            ],
        )
        perm = Permission(name=PermissionType.UPDATE_ORGANIZATION.value, description="update org")
        session.add(perm)
        await session.flush()
        admin_role = Role(
            name=ORG_ADMIN_ROLE_NAME,
            description="组织管理员",
            is_system_role=False,
            permissions=[perm],
        )
        session.add(admin_role)
        await session.flush()
        await session.execute(
            user_organization_role_association.insert(),
            [
                {"user_id": 10, "organization_id": 1, "role_id": admin_role.id},
                {"user_id": 20, "organization_id": 2, "role_id": admin_role.id},
            ],
        )
        await session.commit()

    state = SimpleNamespace(user=_user(10, 1))

    async def _override_db():
        async with factory() as session:
            yield session

    def _override_user():
        return state.user

    app.dependency_overrides[get_db] = _override_db
    app.dependency_overrides[get_current_user] = _override_user
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        yield SimpleNamespace(client=client, state=state, factory=factory)
    app.dependency_overrides.clear()
    await engine.dispose()


@pytest.fixture(autouse=True)
def _scim_on(monkeypatch):
    monkeypatch.setattr(settings, "SCIM_ENABLED", True)
    mock = AsyncMock()
    monkeypatch.setattr(audit_service, "log_activity", mock)
    return mock


async def test_gate_disabled_returns_404_for_all_token_endpoints(api, monkeypatch):
    monkeypatch.setattr(settings, "SCIM_ENABLED", False)

    assert (await api.client.get(f"{ORGS}/1/scim/tokens")).status_code == 404
    assert (
        await api.client.post(f"{ORGS}/1/scim/tokens", json={"name": "okta"})
    ).status_code == 404
    assert (await api.client.delete(f"{ORGS}/1/scim/tokens/1")).status_code == 404
    # 即使请求体非法，门控也必须先于参数校验返回 404（不暴露端点形状）。
    assert (await api.client.post(f"{ORGS}/1/scim/tokens", json={})).status_code == 404


async def test_gate_disabled_404_before_body_validation_and_auth(api, monkeypatch):
    """门控必须压在 FastAPI 请求体校验与认证之前：非法 JSON 也不能先 422/401。"""
    from app.core.security import get_current_user
    from app.main import app

    monkeypatch.setattr(settings, "SCIM_ENABLED", False)
    saved_user_override = app.dependency_overrides.pop(get_current_user)
    try:
        for path in (
            f"{ORGS}/1/scim/tokens",
            f"{ORGS}/1/scim/tokens/9",
        ):
            response = await api.client.post(
                path,
                content=b'{"name": ',
                headers={"content-type": "application/json"},
            )
            assert response.status_code == 404, (path, response.text)

        # SCIM 协议面同样先 404（无 Authorization、非法 JSON）。
        scim = await api.client.post(
            "/scim/v2/Users",
            content=b'{"userName": ',
            headers={"content-type": "application/json"},
        )
        assert scim.status_code == 404
        assert scim.headers["content-type"].startswith("application/scim+json")
        assert scim.json()["status"] == "404"
    finally:
        app.dependency_overrides[get_current_user] = saved_user_override

    # 只拦 SCIM 路径，其它路径不受影响。
    live = await api.client.get("/livez")
    assert live.status_code == 200


async def test_non_admin_member_is_403_and_cross_org_is_404(api):
    api.state.user = _user(11, 1)  # 普通成员
    assert (await api.client.get(f"{ORGS}/1/scim/tokens")).status_code == 403
    assert (
        await api.client.post(f"{ORGS}/1/scim/tokens", json={"name": "okta"})
    ).status_code == 403

    api.state.user = _user(20, 2)  # 另一组织管理员
    assert (await api.client.get(f"{ORGS}/1/scim/tokens")).status_code == 404
    assert (
        await api.client.post(f"{ORGS}/1/scim/tokens", json={"name": "okta"})
    ).status_code == 404
    assert (await api.client.delete(f"{ORGS}/1/scim/tokens/1")).status_code == 404


async def test_create_list_revoke_never_leaks_secret(api, _scim_on):
    created = await api.client.post(f"{ORGS}/1/scim/tokens", json={"name": "okta"})
    assert created.status_code == 201, created.text
    body = created.json()
    plaintext = body["token"]
    assert plaintext.startswith("dm_scim_")
    assert body["token_prefix"] == plaintext[:12]
    assert body["name"] == "okta"
    assert body["created_by"] == 10
    assert body["revoked_at"] is None
    assert "token_hash" not in body
    assert hashlib.sha256(plaintext.encode()).hexdigest() not in created.text

    # 库里只有哈希与前缀。
    async with api.factory() as session:
        row = (
            await session.execute(
                select(OrganizationScimToken).where(OrganizationScimToken.organization_id == 1)
            )
        ).scalar_one()
        assert row.token_hash == hashlib.sha256(plaintext.encode()).hexdigest()
        assert row.token_prefix == plaintext[:12]
        for column in OrganizationScimToken.__table__.columns:
            assert plaintext not in str(getattr(row, column.name, ""))

    listed = await api.client.get(f"{ORGS}/1/scim/tokens")
    assert listed.status_code == 200, listed.text
    payload = listed.json()
    assert len(payload["items"]) == 1
    item = payload["items"][0]
    assert item["token_prefix"] == plaintext[:12]
    assert "token" not in item and "token_hash" not in item
    assert plaintext not in listed.text
    assert hashlib.sha256(plaintext.encode()).hexdigest() not in listed.text

    # 审计：创建动作存在，detail 不含明文/哈希，也不含 Authorization。
    assert _scim_on.await_count == 1
    kwargs = _scim_on.await_args.kwargs
    assert kwargs["action"] == "scim_token_create"
    assert kwargs["target_type"] == "scim_token"
    detail = kwargs["detail"]
    assert plaintext not in detail
    assert hashlib.sha256(plaintext.encode()).hexdigest() not in detail
    assert "Bearer" not in detail and "Authorization" not in detail

    revoked = await api.client.delete(f"{ORGS}/1/scim/tokens/{body['id']}")
    assert revoked.status_code == 200, revoked.text
    async with api.factory() as session:
        row = (
            await session.execute(
                select(OrganizationScimToken).where(OrganizationScimToken.id == body["id"])
            )
        ).scalar_one()
        assert row.revoked_at is not None
    assert _scim_on.await_args.kwargs["action"] == "scim_token_revoke"

    # 撤销幂等：再次 DELETE 仍是 200。
    again = await api.client.delete(f"{ORGS}/1/scim/tokens/{body['id']}")
    assert again.status_code == 200


async def test_superuser_can_manage_any_org(api):
    api.state.user = _user(99, None, superuser=True)
    created = await api.client.post(f"{ORGS}/2/scim/tokens", json={"name": "central"})
    assert created.status_code == 201, created.text
    listed = await api.client.get(f"{ORGS}/2/scim/tokens")
    assert listed.status_code == 200
    assert len(listed.json()["items"]) == 1


async def test_audit_detail_has_no_secret_even_for_revoke(api, _scim_on):
    created = await api.client.post(f"{ORGS}/1/scim/tokens", json={"name": "idp"})
    plaintext = created.json()["token"]
    await api.client.delete(f"{ORGS}/1/scim/tokens/{created.json()['id']}")
    assert _scim_on.await_count == 2
    detail = _scim_on.await_args.kwargs["detail"]
    assert plaintext not in detail
    json.loads(detail)  # detail 是可解析 JSON

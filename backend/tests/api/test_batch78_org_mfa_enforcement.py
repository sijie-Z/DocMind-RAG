"""批次七十八 A：组织级 MFA 强制（受限会话 / 绑定后放行 / 关闭不删 MFA）。"""

from __future__ import annotations

import time
from types import SimpleNamespace

import bcrypt
import httpx
import pytest
from cryptography.fernet import Fernet
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

import app.models  # noqa: F401
from app.core.config import settings
from app.core.database import Base, get_db
from app.core.totp import code_at
from app.main import app
from app.models.mfa import UserMfa
from app.models.organization import Organization, user_organization
from app.models.organization_settings import OrganizationSettings
from app.models.rbac import (
    ORG_ADMIN_ROLE_NAME,
    Role,
    user_organization_role_association,
)
from app.models.user import User
from app.services import identity_rate_limit
from app.services.audit_service import audit_service
from app.services.mfa_service import mfa_service

PASSWORD = "Password123"
AUTH = "/api/v1/auth"


class _FakeRedis:
    """最小异步 Redis 替身：令牌黑名单查询与身份限流。"""

    def __init__(self) -> None:
        self.values: dict[str, int] = {}

    async def exists(self, key: str) -> int:
        return 1 if key in self.values else 0

    async def get(self, key: str):
        return self.values.get(key)

    async def incr(self, key: str) -> int:
        self.values[key] = self.values.get(key, 0) + 1
        return self.values[key]

    async def expire(self, key: str, seconds: int) -> bool:
        return True

    async def delete(self, key: str) -> int:
        return 1 if self.values.pop(key, None) is not None else 0


def _hash() -> str:
    return bcrypt.hashpw(PASSWORD.encode(), bcrypt.gensalt(rounds=4)).decode()


@pytest.fixture
async def org_mfa_api(monkeypatch):
    monkeypatch.setattr(settings, "MFA_ENABLED", True)
    monkeypatch.setattr(settings, "MFA_ENCRYPTION_KEY", Fernet.generate_key().decode())
    identity_rate_limit.reset_caches()
    from app.core import redis as redis_module

    redis_module._holder._client = _FakeRedis()

    calls: list[dict] = []

    async def _capture_audit(**kwargs):
        calls.append(kwargs)

    monkeypatch.setattr(audit_service, "log_activity", _capture_audit)

    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    password_hash = _hash()
    async with factory() as session:
        session.add_all(
            [
                User(
                    id=10,
                    username="alice",
                    email="alice@example.com",
                    hashed_password=password_hash,
                    organization_id=1,
                ),
                User(
                    id=11,
                    username="admin1",
                    email="admin1@example.com",
                    hashed_password=password_hash,
                    organization_id=1,
                ),
                User(
                    id=20,
                    username="bob",
                    email="bob@example.com",
                    hashed_password=password_hash,
                    organization_id=2,
                ),
            ]
        )
        await session.flush()
        session.add_all(
            [
                Organization(id=1, name="Org A", owner_id=10),
                Organization(id=2, name="Org B", owner_id=20),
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
        role = Role(name=ORG_ADMIN_ROLE_NAME, description="org admin", is_system_role=False)
        session.add(role)
        await session.flush()
        await session.execute(
            user_organization_role_association.insert(),
            [{"user_id": 11, "organization_id": 1, "role_id": role.id}],
        )
        session.add(OrganizationSettings(organization_id=1))
        await session.commit()

    async def _override_db():
        async with factory() as session:
            yield session

    app.dependency_overrides[get_db] = _override_db
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        yield SimpleNamespace(
            client=client,
            factory=factory,
            audit=calls,
            engine=engine,
        )
    app.dependency_overrides.clear()
    redis_module._holder._client = None
    await engine.dispose()


async def _login(client, username: str, **extra):
    return await client.post(
        f"{AUTH}/login/json",
        json={"username": username, "password": PASSWORD, **extra},
    )


async def _set_org_require_mfa(factory, required: bool, org_id: int = 1) -> None:
    async with factory() as session:
        row = (
            await session.execute(
                select(OrganizationSettings).where(OrganizationSettings.organization_id == org_id)
            )
        ).scalar_one_or_none()
        if row is None:
            row = OrganizationSettings(organization_id=org_id)
            session.add(row)
        row.require_mfa = required
        await session.commit()


async def _enable_mfa(factory, user_id: int) -> str:
    async with factory() as session:
        user = await session.get(User, user_id)
        secret, _uri = await mfa_service.enroll(session, user)
        code = code_at(secret, time.time())
        await mfa_service.activate(session, user, code)
        await session.commit()
    return secret


async def test_org_require_mfa_restricts_business_api_until_enrolled(org_mfa_api):
    api = org_mfa_api
    await _set_org_require_mfa(api.factory, True)

    login = await _login(api.client, "alice")
    assert login.status_code == 200, login.text
    payload = login.json()["data"]
    assert payload["user_info"]["mfa_enrollment_required"] is True
    token = payload["access_token"]
    headers = {"Authorization": f"Bearer {token}"}

    # 受限会话：业务 API 403 MFA_ENROLLMENT_REQUIRED，MFA 绑定端点可用。
    business = await api.client.get("/api/v1/notifications/", headers=headers)
    assert business.status_code == 403, business.text
    assert business.json()["error_code"] == "MFA_ENROLLMENT_REQUIRED"
    status = await api.client.get(f"{AUTH}/mfa/status", headers=headers)
    assert status.status_code == 200, status.text

    enroll = await api.client.post(f"{AUTH}/mfa/enroll", headers=headers)
    assert enroll.status_code == 200, enroll.text
    secret = enroll.json()["data"]["secret"]
    verify = await api.client.post(
        f"{AUTH}/mfa/verify",
        headers=headers,
        json={"code": code_at(secret, time.time())},
    )
    assert verify.status_code == 200, verify.text

    # 完成绑定后同一个受限 token 立即解除限制（按 DB 实时状态）。
    business_after = await api.client.get("/api/v1/notifications/", headers=headers)
    assert business_after.status_code == 200, business_after.text
    me = await api.client.get(f"{AUTH}/me", headers=headers)
    assert me.status_code == 200
    assert me.json()["data"]["mfa_enrollment_required"] is False


async def test_disabling_require_mfa_keeps_user_mfa_and_challenge(org_mfa_api):
    api = org_mfa_api
    await _set_org_require_mfa(api.factory, True)
    await _enable_mfa(api.factory, 10)

    # 已启用 MFA 的成员仍是 TOTP challenge（不是 enroll 受限会话）。
    challenge = await _login(api.client, "alice")
    assert challenge.status_code == 401
    assert challenge.json()["error_code"] == "MFA_REQUIRED"

    # 关闭组织强制：不删除用户 MFA，也不改变已启用成员的 challenge 语义。
    await _set_org_require_mfa(api.factory, False)
    async with api.factory() as session:
        row = (
            await session.execute(select(UserMfa).where(UserMfa.user_id == 10))
        ).scalar_one_or_none()
        assert row is not None and row.enabled_at is not None

    again = await _login(api.client, "alice")
    assert again.status_code == 401
    assert again.json()["error_code"] == "MFA_REQUIRED"


async def test_disabling_require_mfa_lifts_already_issued_restricted_token(org_mfa_api):
    """F4：关闭组织强制后，已签发的受限 token 必须按实时策略解除。"""
    api = org_mfa_api
    await _set_org_require_mfa(api.factory, True)

    login = await _login(api.client, "alice")
    assert login.status_code == 200, login.text
    assert login.json()["data"]["user_info"]["mfa_enrollment_required"] is True
    headers = {"Authorization": f"Bearer {login.json()['data']['access_token']}"}

    blocked = await api.client.get("/api/v1/notifications/", headers=headers)
    assert blocked.status_code == 403
    assert blocked.json()["error_code"] == "MFA_ENROLLMENT_REQUIRED"

    await _set_org_require_mfa(api.factory, False)
    lifted = await api.client.get("/api/v1/notifications/", headers=headers)
    assert lifted.status_code == 200, lifted.text


async def test_member_of_any_mfa_org_is_restricted_regardless_of_primary_org(org_mfa_api):
    """F5：primary=A（不强制）但成员/管理员于 B（强制）→ 登录受限。"""
    api = org_mfa_api
    async with api.factory() as session:
        await session.execute(
            user_organization.insert(),
            [{"user_id": 10, "organization_id": 2}],
        )
        settings_row = (
            await session.execute(
                select(OrganizationSettings).where(OrganizationSettings.organization_id == 2)
            )
        ).scalar_one_or_none()
        if settings_row is None:
            settings_row = OrganizationSettings(organization_id=2)
            session.add(settings_row)
        settings_row.require_mfa = True
        await session.commit()

    login = await _login(api.client, "alice")
    assert login.status_code == 200, login.text
    assert login.json()["data"]["user_info"]["mfa_enrollment_required"] is True
    headers = {"Authorization": f"Bearer {login.json()['data']['access_token']}"}
    blocked = await api.client.get("/api/v1/notifications/", headers=headers)
    assert blocked.status_code == 403
    assert blocked.json()["error_code"] == "MFA_ENROLLMENT_REQUIRED"


async def test_org_admin_toggles_require_mfa_with_audit(org_mfa_api):
    api = org_mfa_api
    admin_login = await _login(api.client, "admin1")
    assert admin_login.status_code == 200, admin_login.text
    admin_headers = {"Authorization": f"Bearer {admin_login.json()['data']['access_token']}"}

    response = await api.client.put(
        "/api/v1/organizations/1/settings",
        headers=admin_headers,
        json={"require_mfa": True},
    )
    assert response.status_code == 200, response.text
    assert response.json()["settings"]["require_mfa"]["value"] is True
    assert response.json()["settings"]["require_mfa"]["source"] == "organization"

    updates = [call for call in api.audit if call.get("action") == "update_organization_settings"]
    assert updates and "require_mfa" in str(updates[-1].get("detail"))

    member_login = await _login(api.client, "alice")
    member_headers = {"Authorization": f"Bearer {member_login.json()['data']['access_token']}"}
    denied = await api.client.put(
        "/api/v1/organizations/1/settings",
        headers=member_headers,
        json={"require_mfa": False},
    )
    assert denied.status_code == 403

    # 跨组织管理员同样不能改：bob 不是 org1 管理员。
    bob_login = await _login(api.client, "bob")
    bob_headers = {"Authorization": f"Bearer {bob_login.json()['data']['access_token']}"}
    cross = await api.client.put(
        "/api/v1/organizations/1/settings",
        headers=bob_headers,
        json={"require_mfa": False},
    )
    assert cross.status_code == 403

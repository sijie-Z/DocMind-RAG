"""批次七十八 B：管理员 MFA 重置（权限边界 / 审计 / 会话撤销 / step-up）。"""

from __future__ import annotations

import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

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
from app.core.security import get_current_user
from app.core.totp import code_at
from app.main import app
from app.models.mfa import UserMfa
from app.models.organization import Organization, user_organization
from app.models.organization_settings import OrganizationSettings
from app.models.rbac import (
    ORG_ADMIN_ROLE_NAME,
    Permission,
    PermissionType,
    Role,
    user_organization_role_association,
)
from app.models.user import User
from app.models.user_audit import UserActivityLog, UserLoginSession
from app.services.audit_service import audit_service
from app.services.mfa_service import mfa_service

PASSWORD = "Password123"
RESET = "/api/v1/users/{user_id}/mfa/reset"


def _hash() -> str:
    return bcrypt.hashpw(PASSWORD.encode(), bcrypt.gensalt(rounds=4)).decode()


@pytest.fixture
async def admin_mfa_api(monkeypatch):
    monkeypatch.setattr(settings, "MFA_ENABLED", True)
    monkeypatch.setattr(settings, "MFA_ENCRYPTION_KEY", Fernet.generate_key().decode())
    # 审计旁路：login 端点的 audit_service 使用独立 MySQL 会话；本文件断言
    # 管理员重置审计（_log_user_activity 写入本 fixture 的 SQLite）。
    monkeypatch.setattr(audit_service, "log_activity", AsyncMock())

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
                    id=12,
                    username="admin2",
                    email="admin2@example.com",
                    hashed_password=password_hash,
                    organization_id=2,
                ),
                User(
                    id=20,
                    username="bob",
                    email="bob@example.com",
                    hashed_password=password_hash,
                    organization_id=2,
                ),
                User(
                    id=99,
                    username="root",
                    email="root@example.com",
                    hashed_password=password_hash,
                    organization_id=1,
                    is_superuser=True,
                ),
                User(
                    id=98,
                    username="root2",
                    email="root2@example.com",
                    hashed_password=password_hash,
                    organization_id=2,
                    is_superuser=True,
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
                {"user_id": 12, "organization_id": 2},
                {"user_id": 20, "organization_id": 2},
                {"user_id": 99, "organization_id": 1},
                {"user_id": 98, "organization_id": 2},
            ],
        )
        admin_role = Role(
            name=ORG_ADMIN_ROLE_NAME,
            description="组织管理员",
            is_system_role=False,
            permissions=[
                Permission(
                    name=PermissionType.MANAGE_USER_ROLES.value,
                    description="管理员密码/MFA 重置所需权限",
                )
            ],
        )
        session.add(admin_role)
        await session.flush()
        await session.execute(
            user_organization_role_association.insert(),
            [
                {"user_id": 11, "organization_id": 1, "role_id": admin_role.id},
                {"user_id": 12, "organization_id": 2, "role_id": admin_role.id},
            ],
        )
        session.add(OrganizationSettings(organization_id=1, require_mfa=True))
        session.add(
            UserLoginSession(
                user_id=10,
                token_hash="alice-active-session",
                device_name="Web",
                is_active=True,
            )
        )
        await session.commit()

    # 目标用户先绑定 MFA（丢失设备场景）。
    async with factory() as session:
        for user_id in (10, 20, 98, 99):
            user = await session.get(User, user_id)
            secret, _uri = await mfa_service.enroll(session, user)
            await mfa_service.activate(session, user, code_at(secret, time.time()))
        await session.commit()

    state = SimpleNamespace(current_user_id=11)

    async def _override_user():
        async with factory() as session:
            user = await session.get(User, state.current_user_id)
            assert user is not None
            return user

    async def _override_db():
        async with factory() as session:
            yield session

    app.dependency_overrides[get_current_user] = _override_user
    app.dependency_overrides[get_db] = _override_db
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        yield SimpleNamespace(client=client, factory=factory, state=state)
    app.dependency_overrides.clear()
    await engine.dispose()


async def _user_mfa(factory, user_id: int) -> UserMfa | None:
    async with factory() as session:
        return (
            await session.execute(select(UserMfa).where(UserMfa.user_id == user_id))
        ).scalar_one_or_none()


async def _activity(factory, action: str) -> list[UserActivityLog]:
    async with factory() as session:
        return list(
            (await session.execute(select(UserActivityLog).where(UserActivityLog.action == action)))
            .scalars()
            .all()
        )


async def test_org_admin_resets_member_mfa_audits_and_forces_reenroll(admin_mfa_api):
    api = admin_mfa_api
    assert await _user_mfa(api.factory, 10) is not None

    response = await api.client.post(RESET.format(user_id=10), json={})
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["had_mfa"] is True
    assert data["revoked_sessions"] >= 1
    assert data["mfa_enrollment_required"] is True
    assert await _user_mfa(api.factory, 10) is None

    async with api.factory() as session:
        sessions = list(
            (await session.execute(select(UserLoginSession).where(UserLoginSession.user_id == 10)))
            .scalars()
            .all()
        )
        assert sessions and all(row.is_active is False for row in sessions)

    logs = await _activity(api.factory, "mfa_admin_reset")
    assert logs and logs[-1].target_id == "10" and logs[-1].user_id == 11

    # 下次登录重新 enroll：组织仍强制 MFA → 受限会话（不是 MFA challenge）。
    login = await api.client.post(
        "/api/v1/auth/login/json",
        json={"username": "alice", "password": PASSWORD},
    )
    assert login.status_code == 200, login.text
    assert login.json()["data"]["user_info"]["mfa_enrollment_required"] is True


async def test_cross_org_admin_cannot_reset_member(admin_mfa_api):
    api = admin_mfa_api
    api.state.current_user_id = 12  # admin2 (org2)
    cross = await api.client.post(RESET.format(user_id=10), json={})
    assert cross.status_code == 403
    same_org = await api.client.post(RESET.format(user_id=20), json={})
    assert same_org.status_code == 200

    api.state.current_user_id = 11  # admin1 (org1)
    cross_back = await api.client.post(RESET.format(user_id=20), json={})
    assert cross_back.status_code == 403


async def test_only_superadmin_can_reset_superadmin(admin_mfa_api):
    api = admin_mfa_api
    api.state.current_user_id = 11
    denied = await api.client.post(RESET.format(user_id=99), json={})
    assert denied.status_code == 403

    api.state.current_user_id = 99  # platform superadmin
    allowed = await api.client.post(RESET.format(user_id=98), json={})
    assert allowed.status_code == 200, allowed.text
    assert allowed.json()["data"]["had_mfa"] is True


async def test_member_without_role_cannot_reset_mfa(admin_mfa_api):
    """F1：同组织普通成员（无 OrgAdmin/MANAGE_USER_ROLES）不得重置管理员 MFA。"""
    api = admin_mfa_api
    async with api.factory() as session:
        admin_user = await session.get(User, 11)
        secret, _uri = await mfa_service.enroll(session, admin_user)
        await mfa_service.activate(session, admin_user, code_at(secret, time.time()))
        await session.commit()

    api.state.current_user_id = 10  # alice：org1 普通成员，无组织角色
    denied = await api.client.post(RESET.format(user_id=11), json={})
    assert denied.status_code == 403, denied.text
    # 目标管理员 MFA 未被删除（越权请求在依赖层即被拒绝）。
    assert await _user_mfa(api.factory, 11) is not None
    # 管理员本人仍可操作（同一端点 200 由其他用例覆盖）。
    api.state.current_user_id = 11
    allowed = await api.client.post(RESET.format(user_id=10), json={})
    assert allowed.status_code == 200, allowed.text


async def test_step_up_required_and_wrong_password_rejected(admin_mfa_api, monkeypatch):
    api = admin_mfa_api
    monkeypatch.setattr(settings, "MFA_ADMIN_RESET_STEP_UP_REQUIRED", True)
    api.state.current_user_id = 11

    missing = await api.client.post(RESET.format(user_id=10), json={})
    assert missing.status_code == 400
    wrong = await api.client.post(RESET.format(user_id=10), json={"password": "not-the-password"})
    assert wrong.status_code == 400
    assert await _user_mfa(api.factory, 10) is not None

    ok = await api.client.post(RESET.format(user_id=10), json={"password": PASSWORD})
    assert ok.status_code == 200, ok.text
    assert await _user_mfa(api.factory, 10) is None

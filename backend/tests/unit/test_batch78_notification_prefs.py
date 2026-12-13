"""批次七十八 D：审批/预算邮件偏好（默认开 / 用户与组织关闭 / 审计 / in-app 保留）。"""

from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

import app.core.database as database_module
import app.models  # noqa: F401
from app.core.database import Base, get_db
from app.core.security import get_current_user
from app.main import app
from app.models.agent_task import AgentTask
from app.models.notification import Notification
from app.models.organization import Organization, user_organization
from app.models.organization_settings import OrganizationSettings
from app.models.rbac import (
    ORG_ADMIN_ROLE_NAME,
    Role,
    user_organization_role_association,
)
from app.models.user import User
from app.models.user_settings import UserSettings
from app.services import email_service
from app.services.audit_service import audit_service
from app.services.organization_settings_service import organization_settings_service


@pytest.fixture
async def prefs_env(monkeypatch):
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
                User(id=1, username="alice", email="alice@example.com", hashed_password="h"),
                User(id=2, username="admin", email="admin@example.com", hashed_password="h"),
            ]
        )
        await session.flush()
        session.add(Organization(id=1, name="Org A", owner_id=2))
        await session.flush()
        await session.execute(
            user_organization.insert(),
            [
                {"user_id": 1, "organization_id": 1},
                {"user_id": 2, "organization_id": 1},
            ],
        )
        role = Role(name=ORG_ADMIN_ROLE_NAME, description="组织管理员", is_system_role=False)
        session.add(role)
        await session.flush()
        await session.execute(
            user_organization_role_association.insert(),
            [{"user_id": 2, "organization_id": 1, "role_id": role.id}],
        )
        session.add(OrganizationSettings(organization_id=1))
        session.add(AgentTask(id="task-1", user_id=1, organization_id=1, query="please approve"))
        await session.commit()

    monkeypatch.setattr(database_module, "AsyncSessionLocal", factory)
    sent: list[dict] = []

    async def _send_email(db, **kwargs):
        sent.append(kwargs)
        return

    monkeypatch.setattr(email_service, "send_email", _send_email)
    try:
        yield SimpleNamespace(factory=factory, sent=sent, engine=engine)
    finally:
        await engine.dispose()


async def _in_app_count(factory, user_id: int) -> int:
    async with factory() as session:
        return int(
            (
                await session.execute(
                    select(func.count(Notification.id)).where(Notification.user_id == user_id)
                )
            ).scalar_one()
        )


async def test_approval_email_default_on_and_user_opt_out(prefs_env):
    env = prefs_env
    await email_service.notify_approval_waiting("task-1")
    assert len(env.sent) == 1
    assert env.sent[0]["template"] == "approval_waiting"
    assert env.sent[0]["recipient"] == "admin@example.com"

    async with env.factory() as session:
        session.add(UserSettings(user_id=2, email_notify_approval=False))
        await session.commit()

    await email_service.notify_approval_waiting("task-1")
    # 用户关闭后不再发审批邮件（偏好被忽略的变异会在这里变红）。
    assert len(env.sent) == 1


async def test_budget_email_user_and_org_opt_out_keep_in_app(prefs_env):
    env = prefs_env
    async with env.factory() as session:
        row = (
            await session.execute(
                select(OrganizationSettings).where(OrganizationSettings.organization_id == 1)
            )
        ).scalar_one()
        row.budget_alert_enabled = True
        row.budget_warning_thresholds = [80]
        row.budget_alert_recipients = [2]
        await session.commit()

        await organization_settings_service._notify_budget_alert(
            session,
            organization_id=1,
            period="2026-12",
            threshold=80,
            kind="cost",
            used=Decimal("9.5"),
            quota=Decimal("10"),
            percent=Decimal("95"),
            recipients_config=[2],
        )
        await session.commit()
    assert len(env.sent) == 1
    assert env.sent[0]["template"] == "budget_alert"
    assert await _in_app_count(env.factory, 2) >= 1

    # 用户关闭预算邮件：邮件停发，站内通知仍在。
    async with env.factory() as session:
        settings_row = (
            await session.execute(select(UserSettings).where(UserSettings.user_id == 2))
        ).scalar_one_or_none()
        if settings_row is None:
            settings_row = UserSettings(user_id=2)
            session.add(settings_row)
        settings_row.email_notify_budget = False
        await session.commit()
        await organization_settings_service._notify_budget_alert(
            session,
            organization_id=1,
            period="2026-12",
            threshold=80,
            kind="token",
            used=Decimal("9"),
            quota=Decimal("10"),
            percent=Decimal("90"),
            recipients_config=[2],
        )
        await session.commit()
    assert len(env.sent) == 1
    assert await _in_app_count(env.factory, 2) >= 1

    # 组织关闭预算邮件：同样只停邮件。
    async with env.factory() as session:
        settings_row = (
            await session.execute(select(UserSettings).where(UserSettings.user_id == 2))
        ).scalar_one()
        settings_row.email_notify_budget = True
        org_row = (
            await session.execute(
                select(OrganizationSettings).where(OrganizationSettings.organization_id == 1)
            )
        ).scalar_one()
        org_row.email_notify_budget = False
        await session.commit()
        await organization_settings_service._notify_budget_alert(
            session,
            organization_id=1,
            period="2026-12",
            threshold=80,
            kind="cost",
            used=Decimal("9"),
            quota=Decimal("10"),
            percent=Decimal("90"),
            recipients_config=[2],
        )
        await session.commit()
    assert len(env.sent) == 1
    assert await _in_app_count(env.factory, 2) >= 1


async def test_user_settings_api_persists_flags_and_audits(prefs_env, monkeypatch):
    env = prefs_env
    audit_calls: list[dict] = []

    async def _capture(**kwargs):
        audit_calls.append(kwargs)

    monkeypatch.setattr(audit_service, "log_activity", _capture)

    async def _override_user():
        return SimpleNamespace(
            id=1,
            username="alice",
            organization_id=1,
            is_superuser=False,
            is_active=True,
        )

    async def _override_db():
        async with env.factory() as session:
            yield session

    app.dependency_overrides[get_current_user] = _override_user
    app.dependency_overrides[get_db] = _override_db
    try:
        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.put(
                "/api/v1/user/settings",
                json={"email_notify_approval": False, "email_notify_budget": False},
            )
            assert response.status_code == 200, response.text
            data = response.json()["data"]
            assert data["email_notify_approval"] is False
            assert data["email_notify_budget"] is False

            fetched = await client.get("/api/v1/user/settings")
            assert fetched.status_code == 200
            assert fetched.json()["data"]["email_notify_approval"] is False
    finally:
        app.dependency_overrides.clear()

    updates = [
        call for call in audit_calls if call.get("action") == "update_notification_preferences"
    ]
    assert updates
    detail = str(updates[-1].get("detail"))
    assert "email_notify_approval" in detail and "email_notify_budget" in detail

    async with env.factory() as session:
        row = (
            await session.execute(select(UserSettings).where(UserSettings.user_id == 1))
        ).scalar_one()
        assert row.email_notify_approval is False
        assert row.email_notify_budget is False

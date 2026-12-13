"""批次七十五 H-06：会话分享必须受组织作用域约束。

- 成员切到其他组织 / 被移出组织后，旧组织会话的分享创建/状态/撤销一律 404；
- 已有分享在成员移除 / 切换主组织时立即撤销（token 三列清空）。

变异点：``_load_owned_session`` 改回只按 user_id 查询 → 跨组织用例红；
删除 ``revoke_session_shares`` 调用 → 撤销用例红。
"""

from __future__ import annotations

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.core.time_utils import utcnow
from app.models import Base
from app.models.chat import ChatSession, ChatSessionStatus
from app.models.organization import Organization, user_organization
from app.models.user import User
from app.services.audit_service import audit_service


@pytest.fixture(autouse=True)
def _silence_audit(monkeypatch):
    from unittest.mock import AsyncMock

    monkeypatch.setattr(audit_service, "log_activity", AsyncMock())


async def _setup():
    engine = create_async_engine(
        "sqlite+aiosqlite://",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as session:
        session.add_all(
            [
                Organization(id=1, name="Org A", owner_id=1),
                Organization(id=2, name="Org B", owner_id=2),
                User(
                    id=1,
                    username="owner",
                    email="owner@example.com",
                    hashed_password="x",
                    organization_id=1,
                    is_active=True,
                ),
                User(
                    id=2,
                    username="admin",
                    email="admin@example.com",
                    hashed_password="x",
                    organization_id=1,
                    is_active=True,
                ),
                ChatSession(
                    id="s1",
                    user_id=1,
                    organization_id=1,
                    title="org secret session",
                    status=ChatSessionStatus.ACTIVE,
                ),
                ChatSession(
                    id="s2",
                    user_id=1,
                    organization_id=None,
                    title="legacy no-org session",
                    status=ChatSessionStatus.ACTIVE,
                ),
            ]
        )
        await session.flush()
        await session.execute(
            user_organization.insert(),
            [
                {"user_id": 1, "organization_id": 1},
                {"user_id": 1, "organization_id": 2},
                {"user_id": 2, "organization_id": 1},
            ],
        )
        await session.commit()
    return engine, factory


async def _as_user(factory, user: User):
    from app.core.database import get_db
    from app.core.security import get_current_user
    from app.main import app

    async def _override_db():
        async with factory() as session:
            yield session

    app.dependency_overrides[get_db] = _override_db
    app.dependency_overrides[get_current_user] = lambda: user
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    return app, httpx.AsyncClient(transport=transport, base_url="http://test")


async def _call(factory, user: User, method: str, url: str, **kwargs):
    app, client = await _as_user(factory, user)
    try:
        async with client:
            return await client.request(method, url, **kwargs)
    finally:
        app.dependency_overrides.clear()


def _user(uid: int, org: int | None) -> User:
    return User(
        id=uid,
        username=f"user{uid}",
        email=f"user{uid}@example.com",
        hashed_password="x",
        organization_id=org,
        is_active=True,
    )


@pytest.mark.asyncio
async def test_share_management_enforces_current_org_scope():
    engine, factory = await _setup()
    try:
        # 当前组织 = org1：可创建/查询分享。
        response = await _call(
            factory, _user(1, 1), "POST", "/api/v1/chat/conversations/s1/share", json={}
        )
        assert response.status_code == 200, response.text
        token = response.json()["data"]["token"]
        assert token

        response = await _call(factory, _user(1, 1), "GET", "/api/v1/chat/conversations/s1/share")
        assert response.status_code == 200, response.text
        assert response.json()["data"]["shared"] is True

        # 切换到 org2 后：旧组织会话的分享管理一律 404（不泄露存在性）。
        for method, url, kwargs in (
            ("POST", "/api/v1/chat/conversations/s1/share", {"json": {}}),
            ("GET", "/api/v1/chat/conversations/s1/share", {}),
            ("DELETE", "/api/v1/chat/conversations/s1/share", {}),
        ):
            response = await _call(factory, _user(1, 2), method, url, **kwargs)
            assert response.status_code == 404, (method, response.text)

        # 离开组织（organization_id 清空、成员关系删除）同样 404。
        async with factory() as db:
            await db.execute(
                user_organization.delete().where(
                    user_organization.c.user_id == 1,
                    user_organization.c.organization_id == 1,
                )
            )
            await db.commit()
        response = await _call(
            factory, _user(1, None), "GET", "/api/v1/chat/conversations/s1/share"
        )
        assert response.status_code == 404, response.text

        # 历史 NULL 组织会话仍允许本人管理（保留迁移前语义）。
        response = await _call(
            factory, _user(1, None), "POST", "/api/v1/chat/conversations/s2/share", json={}
        )
        assert response.status_code == 200, response.text
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_member_removal_revokes_org_session_shares():
    engine, factory = await _setup()
    try:
        response = await _call(
            factory, _user(1, 1), "POST", "/api/v1/chat/conversations/s1/share", json={}
        )
        assert response.status_code == 200, response.text

        from app.api.v1.endpoints.organizations import remove_organization_member

        async with factory() as db:
            admin = (await db.execute(select(User).where(User.id == 2))).scalar_one()
            result = await remove_organization_member(
                org_id=1, user_id=1, current_user=admin, db=db
            )
        assert result["revoked_share_links"] == 1

        async with factory() as db:
            session = (
                await db.execute(select(ChatSession).where(ChatSession.id == "s1"))
            ).scalar_one()
            assert session.share_token_hash is None
            assert session.share_created_at is None
            assert session.share_expires_at is None
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_scim_deprovision_revokes_session_shares():
    """SCIM 停用（DELETE/PATCH active=false）与管理员停用同口径。"""
    engine, factory = await _setup()
    try:
        async with factory() as db:
            db.add(
                ChatSession(
                    id="s-scim",
                    user_id=2,
                    organization_id=1,
                    title="scim user session",
                    status=ChatSessionStatus.ACTIVE,
                    share_token_hash="share-digest",
                    share_created_at=utcnow(),
                )
            )
            await db.commit()

        from app.scim import service as scim_service

        async with factory() as db:
            org = await db.get(Organization, 1)
            user = await db.get(User, 2)
            changed = await scim_service.deactivate_user(db, org, user)
            await db.commit()
        assert changed is True

        async with factory() as db:
            session = (
                await db.execute(select(ChatSession).where(ChatSession.id == "s-scim"))
            ).scalar_one()
            assert session.share_token_hash is None
            assert session.share_created_at is None
            assert session.share_expires_at is None
    finally:
        await engine.dispose()

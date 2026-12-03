"""`tests/api/` 的目录级配置。

本目录下的测试自动获得 `api` marker，不必逐个文件加装饰器。
marker 定义见 `pyproject.toml` 的 `[tool.pytest.ini_options].markers`。

这里的用例都是 API 层测试：TestClient + `app.dependency_overrides`（外加对
`minio/kafka/ES` 等外部依赖的 mock），**不连接真实服务** —— 因此可以进
`ci-fast` 里无 services 的 PR 门禁（backend-tests job）。
"""

from pathlib import Path

import pytest

_API_DIR = Path(__file__).resolve().parent


@pytest.fixture
async def scim_api(monkeypatch):
    """批次二十五：SCIM 全链测试基座（SQLite + dependency_overrides）。

    种子：三组织、owner/超管/组织管理员/普通成员、OrgAdmin 角色与
    organization:update 权限、每组织一把 SCIM 令牌（明文仅测试内保存）。
    所有授权判定仍走真实 ``get_user_permissions``/``is_org_admin``。
    """
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    import httpx
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
    from sqlalchemy.pool import StaticPool

    import app.models  # noqa: F401
    from app.core.config import settings
    from app.core.database import Base, get_db
    from app.core.security import get_current_user
    from app.main import app
    from app.models.organization import Organization, user_organization
    from app.models.rbac import (
        ORG_ADMIN_ROLE_NAME,
        Permission,
        PermissionType,
        Role,
        user_organization_role_association,
    )
    from app.models.scim import UserScimLink
    from app.models.user import User
    from app.services.audit_service import audit_service
    from app.services.scim_service import scim_token_service

    monkeypatch.setattr(settings, "SCIM_ENABLED", True)
    audit_mock = AsyncMock()
    monkeypatch.setattr(audit_service, "log_activity", audit_mock)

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
                User(
                    id=1,
                    username="owner1",
                    email="owner1@example.com",
                    hashed_password="h",
                    organization_id=1,
                ),
                User(
                    id=2,
                    username="owner2",
                    email="owner2@example.com",
                    hashed_password="h",
                    organization_id=2,
                ),
                User(
                    id=10,
                    username="admin1",
                    email="admin1@example.com",
                    hashed_password="h",
                    organization_id=1,
                ),
                User(
                    id=11,
                    username="member1",
                    email="member1@example.com",
                    hashed_password="h",
                    organization_id=1,
                ),
                User(
                    id=12,
                    username="admin1b",
                    email="admin1b@example.com",
                    hashed_password="h",
                    organization_id=1,
                ),
                User(
                    id=20,
                    username="admin2",
                    email="admin2@example.com",
                    hashed_password="h",
                    organization_id=2,
                ),
                User(
                    id=30,
                    username="admin3",
                    email="admin3@example.com",
                    hashed_password="h",
                    organization_id=3,
                ),
                User(
                    id=31,
                    username="member3",
                    email="member3@example.com",
                    hashed_password="h",
                    organization_id=3,
                ),
                User(
                    id=40,
                    username="bob2",
                    email="bob2@example.com",
                    hashed_password="h",
                    organization_id=2,
                ),
                User(
                    id=99,
                    username="root",
                    email="root@example.com",
                    hashed_password="h",
                    is_superuser=True,
                    organization_id=1,
                ),
            ]
        )
        await session.flush()
        session.add_all(
            [
                Organization(id=1, name="org-a", owner_id=1),
                Organization(id=2, name="org-b", owner_id=2),
                Organization(id=3, name="org-c", owner_id=31),
            ]
        )
        await session.flush()
        await session.execute(
            user_organization.insert(),
            [
                {"user_id": 10, "organization_id": 1},
                {"user_id": 11, "organization_id": 1},
                {"user_id": 12, "organization_id": 1},
                {"user_id": 20, "organization_id": 2},
                {"user_id": 30, "organization_id": 3},
                {"user_id": 31, "organization_id": 3},
                {"user_id": 40, "organization_id": 2},
                {"user_id": 99, "organization_id": 1},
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
                {"user_id": 12, "organization_id": 1, "role_id": admin_role.id},
                {"user_id": 20, "organization_id": 2, "role_id": admin_role.id},
                {"user_id": 30, "organization_id": 3, "role_id": admin_role.id},
            ],
        )
        session.add(UserScimLink(organization_id=2, user_id=40, external_id="ext-bob"))
        await session.commit()

        tokens: dict[int, dict[str, object]] = {}
        for org_id, creator in ((1, 10), (2, 20), (3, 30)):
            token, plaintext = await scim_token_service.create_token(
                session, org_id, creator, f"idp-{org_id}"
            )
            tokens[org_id] = {"plaintext": plaintext, "id": token.id}
        await session.commit()

    state = SimpleNamespace(user=_scim_user(10, 1))

    async def _override_db():
        async with factory() as session:
            yield session

    def _override_user():
        return state.user

    app.dependency_overrides[get_db] = _override_db
    app.dependency_overrides[get_current_user] = _override_user
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        yield SimpleNamespace(
            client=client,
            state=state,
            factory=factory,
            engine=engine,
            tokens=tokens,
            audit=audit_mock,
        )
    app.dependency_overrides.clear()
    await engine.dispose()


@pytest.fixture
async def webhook_api(scim_api, monkeypatch):
    """批次四十：出站 Webhook API 基座（复用 scim_api 的组织/用户/权限种子）。

    额外种子：OUTBOUND_WEBHOOKS_ENABLED=true、合法 Fernet key、OrgAdmin 角色
    补上 VIEW_ORGANIZATION（scim_api 只种了 UPDATE_ORGANIZATION）。授权仍走
    真实 ``is_org_admin`` / ``get_user_permissions``。
    """
    from cryptography.fernet import Fernet
    from sqlalchemy import select

    from app.core.config import settings
    from app.models.rbac import (
        ORG_ADMIN_ROLE_NAME,
        Permission,
        PermissionType,
        Role,
        role_permission_association,
    )

    monkeypatch.setattr(settings, "OUTBOUND_WEBHOOKS_ENABLED", True)
    monkeypatch.setattr(settings, "OUTBOUND_WEBHOOK_ALLOW_PRIVATE", True)
    monkeypatch.setattr(settings, "WEBHOOK_ENCRYPTION_KEY", Fernet.generate_key().decode())

    async with scim_api.factory() as session:
        perm = (
            await session.execute(
                select(Permission).where(Permission.name == PermissionType.VIEW_ORGANIZATION.value)
            )
        ).scalar_one_or_none()
        if perm is None:
            perm = Permission(name=PermissionType.VIEW_ORGANIZATION.value, description="view org")
            session.add(perm)
            await session.flush()
        role = (
            await session.execute(select(Role).where(Role.name == ORG_ADMIN_ROLE_NAME))
        ).scalar_one()
        exists = (
            await session.execute(
                select(role_permission_association.c.role_id).where(
                    role_permission_association.c.role_id == role.id,
                    role_permission_association.c.permission_id == perm.id,
                )
            )
        ).first()
        if exists is None:
            await session.execute(
                role_permission_association.insert().values(role_id=role.id, permission_id=perm.id)
            )
        await session.commit()

    return scim_api


def _scim_user(uid: int, org: int | None, *, superuser: bool = False):
    from types import SimpleNamespace

    return SimpleNamespace(
        id=uid,
        username=f"user{uid}",
        organization_id=org,
        is_superuser=superuser,
        is_active=True,
        role="user",
    )


def pytest_collection_modifyitems(config, items):
    """给 `tests/api/` 下收集到的每个用例补上 `api` marker。

    注意：`pytest_collection_modifyitems` 是 **session 级** hook —— 无论它定义在哪个
    `conftest.py`，收到的都是整个 session 收集到的**完整 items 列表**。运行
    `pytest tests/` 时其它目录的用例同样会传进来，所以必须按路径过滤，
    不能无条件 `add_marker`，否则全仓用例都会被标成 api。

    与 `tests/integration/conftest.py` 的同名 hook 互不干扰：各自按自己的目录过滤，
    因此本目录的用例只带 `api` marker，不会被误打 `integration`。
    """
    for item in items:
        if not item.path.is_relative_to(_API_DIR):
            continue
        if item.get_closest_marker("api") is None:
            item.add_marker(pytest.mark.api)

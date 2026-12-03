"""SCIM 设置服务与映射优先级单测（批次三十七）。

覆盖：``load_group_role_mapping`` 的优先级（SCIM 设置 > SSO 配置 > 空）、
空对象/损坏 JSON 回退 SSO、文本化后空映射落 NULL；以及 schema 层与服务层
都拒绝闭集之外的未知角色（两层任一被放开都必须红）。
"""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError as PydanticValidationError
from sqlalchemy import select
from sqlalchemy.dialects import mysql
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

import app.models  # noqa: F401
from app.core.database import Base
from app.models.organization import Organization
from app.models.scim import OrganizationScimSettings
from app.models.sso import OrganizationSsoConfig
from app.models.user import User
from app.schemas.scim import ScimSettingsUpdate
from app.scim.group_roles import load_group_role_mapping
from app.services import scim_settings_service, sso_service


@pytest.fixture
async def db():
    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as session:
        session.add(User(id=1, username="u", email="u@example.com", hashed_password="h"))
        await session.flush()
        session.add(Organization(id=1, name="org", owner_id=1))
        await session.flush()
        session.add(
            OrganizationSsoConfig(
                organization_id=1,
                issuer="https://idp.example.com",
                client_id="client",
                secret_ciphertext="ciphertext",
                enabled=True,
                role_claim="groups",
                group_role_mapping='{"SsoAdmins":"org_admin"}',
            )
        )
        await session.commit()
        yield session
    await engine.dispose()


async def test_priority_scim_settings_over_sso_and_empty_falls_back(db):
    # 只有 SSO 映射 → 使用 SSO。
    assert await load_group_role_mapping(db, 1) == {"SsoAdmins": "org_admin"}

    # SCIM 映射非空 → 优先，SSO 映射被忽略。
    await scim_settings_service.upsert_settings(db, 1, {"ScimAdmins": "user"}, updated_by=1)
    await db.commit()
    assert await load_group_role_mapping(db, 1) == {"ScimAdmins": "user"}

    # 空对象 = 不启用 SCIM 映射 → 回退 SSO。
    row = await scim_settings_service.upsert_settings(db, 1, {}, updated_by=1)
    await db.commit()
    assert row.group_role_mapping is None, "空映射必须落 NULL"
    assert await load_group_role_mapping(db, 1) == {"SsoAdmins": "org_admin"}


async def test_corrupt_scim_mapping_falls_back_to_sso(db):
    await scim_settings_service.upsert_settings(db, 1, {"ScimAdmins": "org_admin"}, updated_by=1)
    row = await scim_settings_service.get_settings(db, 1)
    row.group_role_mapping = "{not-json"
    await db.commit()

    assert await load_group_role_mapping(db, 1) == {"SsoAdmins": "org_admin"}


async def test_no_mapping_anywhere_is_empty(db):
    config = (
        await db.execute(
            select(OrganizationSsoConfig).where(OrganizationSsoConfig.organization_id == 1)
        )
    ).scalar_one()
    config.group_role_mapping = None
    await db.commit()
    assert await load_group_role_mapping(db, 1) == {}


async def test_upsert_single_row_per_organization(db):
    await scim_settings_service.upsert_settings(db, 1, {"A": "user"}, updated_by=1)
    await scim_settings_service.upsert_settings(db, 1, {"B": "org_admin"}, updated_by=1)
    await db.commit()
    rows = (
        (
            await db.execute(
                select(OrganizationScimSettings).where(
                    OrganizationScimSettings.organization_id == 1
                )
            )
        )
        .scalars()
        .all()
    )
    assert len(rows) == 1
    assert rows[0].group_role_mapping == '{"B":"org_admin"}'


def test_schema_and_service_reject_unknown_role():
    with pytest.raises(PydanticValidationError):
        ScimSettingsUpdate(group_role_mapping={"Admins": "superuser"})
    with pytest.raises(sso_service.SsoValidationError):
        sso_service.serialize_group_role_mapping({"Admins": "superuser"})


def test_conflict_reread_uses_mysql_for_update_current_read():
    """MySQL RR 下并发首建冲突后的回读必须是 FOR UPDATE（current read）。"""
    plain = str(scim_settings_service.settings_select(7).compile(dialect=mysql.dialect()))
    locked = str(
        scim_settings_service.settings_select(7, for_update=True).compile(dialect=mysql.dialect())
    )
    assert "FOR UPDATE" not in plain.upper()
    assert "FOR UPDATE" in locked.upper()


async def test_integrity_error_rereads_committed_winner_and_updates(db, monkeypatch):
    """首次读看不到并发赢家（RR 旧快照）时，冲突后回读必须看到并更新该行。"""
    # 并发赢家先提交一行。
    await scim_settings_service.upsert_settings(db, 1, {"Winner": "user"}, updated_by=1)
    await db.commit()
    db.expunge_all()  # 清 identity map：下面走真实 INSERT → 主键冲突

    # 模拟 REPEATABLE READ 旧快照：首次普通读取返回 None（看不到赢家）。
    monkeypatch.setattr(scim_settings_service, "get_settings", AsyncMock(return_value=None))

    row = await scim_settings_service.upsert_settings(db, 1, {"Mine": "org_admin"}, updated_by=2)
    await db.commit()
    assert row.group_role_mapping == '{"Mine":"org_admin"}'

    # 冲突后走 current read 回读并更新：只有一行、不重复插入、不丢写。
    rows = (
        (
            await db.execute(
                select(OrganizationScimSettings).where(
                    OrganizationScimSettings.organization_id == 1
                )
            )
        )
        .scalars()
        .all()
    )
    assert len(rows) == 1
    assert rows[0].group_role_mapping == '{"Mine":"org_admin"}'
    assert rows[0].updated_by == 2

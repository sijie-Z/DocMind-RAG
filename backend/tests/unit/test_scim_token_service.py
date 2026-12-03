"""SCIM 令牌服务单元测试（批次二十五）。

覆盖：只存 sha256/前缀、明文只回一次、列表无秘密、撤销立即失效、
60 秒 last_used 节流、非 dm_scim_ 前缀/未知令牌统一失败。
"""

from __future__ import annotations

import hashlib
import logging
from datetime import timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

import app.models  # noqa: F401  # 注册全部表
from app.core.database import Base
from app.core.time_utils import utcnow
from app.models.organization import Organization
from app.models.scim import OrganizationScimToken
from app.models.user import User
from app.services import scim_service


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
        session.add_all(
            [
                User(
                    id=1,
                    username="owner",
                    email="owner@example.com",
                    hashed_password="h",
                    organization_id=1,
                ),
                Organization(id=1, name="org-a", owner_id=1),
            ]
        )
        await session.flush()
        yield session
    await engine.dispose()


async def test_create_token_stores_only_hash_and_prefix(db):
    service = scim_service.scim_token_service
    token, plaintext = await service.create_token(db, organization_id=1, created_by=1, name="okta")
    await db.commit()

    assert plaintext.startswith("dm_scim_")
    assert len(plaintext) > 40
    assert token.token_prefix == plaintext[:12]
    assert len(token.token_prefix) == 12
    assert token.token_hash == hashlib.sha256(plaintext.encode()).hexdigest()
    assert token.token_hash != plaintext
    assert token.revoked_at is None

    # 明文绝不出现在任何库列（逐列检查，避免将来新增列悄悄存明文）。
    row = (
        await db.execute(select(OrganizationScimToken).where(OrganizationScimToken.id == token.id))
    ).scalar_one()
    for column in OrganizationScimToken.__table__.columns:
        assert plaintext not in str(getattr(row, column.name, ""))


async def test_list_tokens_has_no_secret_and_orders_newest_first(db):
    service = scim_service.scim_token_service
    first, first_plain = await service.create_token(db, 1, 1, "first")
    second, second_plain = await service.create_token(db, 1, 1, "second")
    await db.commit()

    tokens = await service.list_tokens(db, 1)
    assert [token.id for token in tokens] == [second.id, first.id]
    for token in tokens:
        assert token.token_prefix
        assert token.token_hash not in (first_plain, second_plain)


async def test_revoke_is_org_scoped_and_immediately_blocks_authentication(db):
    service = scim_service.scim_token_service
    token, plaintext = await service.create_token(db, 1, 1, "idp")
    await db.commit()
    assert await service.authenticate(db, plaintext) is not None

    assert await service.revoke_token(db, 2, token.id) is None  # 跨组织不可见
    revoked = await service.revoke_token(db, 1, token.id)
    assert revoked is not None and revoked.revoked_at is not None
    await db.commit()

    assert await service.authenticate(db, plaintext) is None
    # 再次撤销幂等：保留原撤销时间。
    revoked_at = revoked.revoked_at
    again = await service.revoke_token(db, 1, token.id)
    assert again is not None and again.revoked_at == revoked_at


async def test_authenticate_rejects_non_scim_and_unknown_tokens(db):
    service = scim_service.scim_token_service
    await service.create_token(db, 1, 1, "idp")
    await db.commit()

    assert await service.authenticate(db, None) is None
    assert await service.authenticate(db, "") is None
    assert await service.authenticate(db, "dm_otherprefix") is None
    assert await service.authenticate(db, "eyJhbGciOiJIUzI1NiJ9.payload.sig") is None
    assert await service.authenticate(db, "dm_scim_not-a-real-token") is None


async def test_last_used_at_is_throttled_to_once_per_60_seconds(db):
    service = scim_service.scim_token_service
    token, plaintext = await service.create_token(db, 1, 1, "idp")
    await db.commit()

    t0 = utcnow()
    assert await service.authenticate(db, plaintext, now=t0) is not None
    await db.refresh(token)
    assert token.last_used_at == t0

    # 窗口内不写库（用显式 now 观察节流，而非依赖真实时钟）。
    assert await service.authenticate(db, plaintext, now=t0 + timedelta(seconds=30)) is not None
    await db.refresh(token)
    assert token.last_used_at == t0

    # 跨过 60 秒窗口后更新。
    t1 = t0 + timedelta(seconds=61)
    assert await service.authenticate(db, plaintext, now=t1) is not None
    await db.refresh(token)
    assert token.last_used_at == t1


async def test_create_token_rejects_blank_or_overlong_name(db):
    service = scim_service.scim_token_service
    with pytest.raises(scim_service.ScimTokenValidationError):
        await service.create_token(db, 1, 1, "   ")
    with pytest.raises(scim_service.ScimTokenValidationError):
        await service.create_token(db, 1, 1, "x" * 101)


async def test_plaintext_and_hash_are_never_logged(db, caplog):
    """令牌明文/哈希不得出现在应用日志（INFO 及以上）。

    aiosqlite 在 DEBUG 级别会打印 SQL 绑定参数（与任何列一样，包括密码哈希），
    那是驱动内部的 SQL 追踪，不属于应用日志口径；生产默认 INFO。这里钉住
    应用日志与审计面不输出秘密。
    """
    caplog.set_level(logging.INFO)
    service = scim_service.scim_token_service
    token, plaintext = await service.create_token(db, 1, 1, "idp")
    await db.commit()
    await service.authenticate(db, plaintext)

    assert plaintext not in caplog.text
    assert token.token_hash not in caplog.text

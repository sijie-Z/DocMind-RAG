"""批次六十八 / 真实 MySQL：恢复码消费与版本 CAS（RUN_INTEGRATION=1）。

评审 F2：旧实现用 JSON 列等值做 CAS，MySQL 下 `json_col = '[...]'` 恒 false，
恢复码消费永远失败。本用例在真实 MySQL 上跑迁移 080 后验证：

1. 单个恢复码可成功消费（不是 fail-closed）；
2. 两个已读同一版本的并发事务只有一个 CAS 成功；
3. ``user_mfa.recovery_version`` 列由迁移 080 建出。

自建临时库、复用仓库迁移链；结束删除临时库（CI 专用一次性库）。
"""

from __future__ import annotations

import asyncio
import os
import time
import uuid
from pathlib import Path

import pytest
from alembic.config import Config as AlembicConfig
from sqlalchemy import create_engine, make_url, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

import app.models  # noqa: F401
from alembic import command
from app.core.config import settings
from app.models.organization import Organization
from app.models.user import User
from app.services.mfa_service import _hash_recovery_code, mfa_service

pytestmark = pytest.mark.skipif(
    os.getenv("RUN_INTEGRATION") != "1",
    reason="需要真实 MySQL（RUN_INTEGRATION=1 且 DATABASE_URL 指向 MySQL）",
)

BACKEND_DIR = Path(__file__).resolve().parents[2]


def _sync_url(url):
    return url.set(drivername=url.drivername.replace("+aiomysql", "+pymysql"))


def test_mysql_recovery_code_consume_and_version_cas(monkeypatch):
    from cryptography.fernet import Fernet

    from app.core.totp import code_at

    url = make_url(os.getenv("DATABASE_URL") or settings.DATABASE_URL)
    assert url.get_backend_name() == "mysql", f"本测试只支持 MySQL，当前: {url.drivername}"
    assert "+aiomysql" in url.drivername, "需要异步 MySQL URL（+aiomysql）"

    db_name = f"docmind_b68_mfa_{uuid.uuid4().hex[:8]}"
    temp_url = url.set(database=db_name)
    admin = create_engine(
        _sync_url(url.set(database=None)).render_as_string(hide_password=False),
        isolation_level="AUTOCOMMIT",
    )
    engine = None
    try:
        with admin.connect() as conn:
            conn.execute(text(f"CREATE DATABASE {db_name} COLLATE utf8mb4_unicode_ci"))

        cfg = AlembicConfig(str(BACKEND_DIR / "alembic.ini"))
        cfg.set_main_option("script_location", str(BACKEND_DIR / "alembic"))
        with monkeypatch.context() as m:
            m.setattr(settings, "DATABASE_URL", temp_url.render_as_string(hide_password=False))
            command.upgrade(cfg, "head")

        # 迁移必须包含 recovery_version 列（F2 的 CAS 依据）。
        with admin.connect() as conn:
            has_column = conn.execute(
                text(
                    "SELECT COUNT(*) FROM information_schema.columns "
                    "WHERE table_schema = :schema AND table_name = 'user_mfa' "
                    "AND column_name = 'recovery_version'"
                ),
                {"schema": db_name},
            ).scalar()
        assert has_column == 1

        monkeypatch.setattr(settings, "MFA_ENABLED", True)
        monkeypatch.setattr(settings, "MFA_ENCRYPTION_KEY", Fernet.generate_key().decode())

        engine = create_async_engine(
            temp_url.render_as_string(hide_password=False), poolclass=NullPool
        )
        factory = async_sessionmaker(engine, expire_on_commit=False)

        async def _exercise() -> None:
            async with factory() as db:
                user = User(
                    username=f"mfa-mysql-{uuid.uuid4().hex[:8]}",
                    email=f"mfa-mysql-{uuid.uuid4().hex[:8]}@example.com",
                    hashed_password="x",
                )
                db.add(user)
                await db.flush()
                org = Organization(name=f"mfa-mysql-org-{uuid.uuid4().hex[:8]}", owner_id=user.id)
                db.add(org)
                await db.flush()
                user.organization_id = org.id
                secret, _uri = await mfa_service.enroll(db, user)
                codes = await mfa_service.activate(db, user, code_at(secret, time.time()))
                await db.commit()
                user_id = user.id

            # 1) 单次消费必须成功（MySQL JSON 等值缺陷回归点）。
            async with factory() as db:
                assert await mfa_service.consume_recovery_code(db, user_id, codes[0]) is True
                await db.commit()
            async with factory() as db:
                assert (await mfa_service.status(db, user_id)).recovery_codes_remaining == 9

            # 2) 两个事务先读同一版本，再并发 CAS：恰好一个成功。
            session_a = factory()
            session_b = factory()
            try:
                row_a = await mfa_service.load_recovery_row(session_a, user_id)
                row_b = await mfa_service.load_recovery_row(session_b, user_id)
                assert row_a is not None and row_b is not None
                assert row_a.recovery_version == row_b.recovery_version
                candidate = _hash_recovery_code(codes[1])
                barrier = asyncio.Barrier(2)

                async def cas(session, row) -> bool:
                    await barrier.wait()
                    result = await mfa_service.cas_consume_recovery_code(session, row, candidate)
                    await session.commit()
                    return result

                results = await asyncio.gather(cas(session_a, row_a), cas(session_b, row_b))
                assert sorted(results) == [False, True], results
            finally:
                await session_a.close()
                await session_b.close()

            async with factory() as db:
                assert (await mfa_service.status(db, user_id)).recovery_codes_remaining == 8

        asyncio.run(_exercise())
        asyncio.run(engine.dispose())
        engine = None

        # 3) MySQL downgrade/upgrade 往返：1553（FK 依赖索引）回归点。
        with monkeypatch.context() as m:
            m.setattr(settings, "DATABASE_URL", temp_url.render_as_string(hide_password=False))
            command.downgrade(cfg, "079_citation_integrity")
        with admin.connect() as conn:
            remaining = conn.execute(
                text(
                    "SELECT COUNT(*) FROM information_schema.tables "
                    "WHERE table_schema = :schema AND table_name IN "
                    "('user_mfa','password_reset_tokens','org_invitations','notification_outbox')"
                ),
                {"schema": db_name},
            ).scalar()
        assert remaining == 0

        with monkeypatch.context() as m:
            m.setattr(settings, "DATABASE_URL", temp_url.render_as_string(hide_password=False))
            command.upgrade(cfg, "head")
        with admin.connect() as conn:
            restored = conn.execute(
                text(
                    "SELECT COUNT(*) FROM information_schema.columns "
                    "WHERE table_schema = :schema AND table_name = 'user_mfa' "
                    "AND column_name = 'recovery_version'"
                ),
                {"schema": db_name},
            ).scalar()
        assert restored == 1
    finally:
        if engine is not None:
            asyncio.run(engine.dispose())
        with admin.connect() as conn:
            conn.execute(text(f"DROP DATABASE IF EXISTS {db_name}"))
        admin.dispose()

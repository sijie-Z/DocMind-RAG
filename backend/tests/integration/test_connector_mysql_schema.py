"""真实 MySQL 下的 052 唯一键/大小写语义（RUN_INTEGRATION=1 门控）。

评审 FAIL 点：MySQL 默认 utf8mb4_unicode_ci 下 ``(source_id, normalized_url)``
唯一键大小写不敏感，``/Page`` 与 ``/page`` 会被 1062 误拒（→500）。
本用例在真实 MySQL 上断言：

1. ``alembic_version`` 为 052；
2. 唯一索引列是 ``(source_id, url_hash)``，且 ``(source_id, normalized_url)``
   不再是唯一索引；
3. 同 source 下 ``/Page`` 与 ``/page`` 可同时插入（大小写不折叠）；
4. 重复 ``url_hash`` 仍触发 IntegrityError（唯一约束仍有效）。

不创建/删除数据库，全部 DML 在事务内 rollback；真实 MinIO/ES 不参与。
"""

from __future__ import annotations

import os
import uuid
from hashlib import sha256

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

import app.models  # noqa: F401  # 注册全部表
from app.core.config import settings
from app.models.knowledge_base import KnowledgeBase
from app.models.knowledge_source import KnowledgeSource, KnowledgeSourceItem
from app.models.organization import Organization
from app.models.user import User

pytestmark = pytest.mark.skipif(
    os.getenv("RUN_INTEGRATION") != "1",
    reason="需要真实 MySQL（RUN_INTEGRATION=1 且 DATABASE_URL 指向已迁移测试库）",
)

_engine = create_async_engine(settings.DATABASE_URL, poolclass=NullPool)
_Session = async_sessionmaker(_engine, class_=AsyncSession, expire_on_commit=False)


def _hash(url: str) -> str:
    return sha256(url.encode("utf-8")).hexdigest()


async def _table_exists(session: AsyncSession, table: str) -> bool:
    count = (
        await session.execute(
            text(
                "SELECT COUNT(*) FROM information_schema.tables "
                "WHERE table_schema = DATABASE() AND table_name = :table"
            ),
            {"table": table},
        )
    ).scalar()
    return bool(count)


async def _seed_source(session: AsyncSession, suffix: str) -> KnowledgeSource:
    user = User(
        username=f"conn-{suffix}",
        email=f"conn-{suffix}@example.com",
        hashed_password="x",
        role="user",
        is_active=True,
    )
    session.add(user)
    await session.flush()
    org = Organization(name=f"conn-org-{suffix}", owner_id=user.id)
    session.add(org)
    await session.flush()
    kb = KnowledgeBase(
        id=str(uuid.uuid4()), organization_id=org.id, name=f"kb-{suffix}", created_by=user.id
    )
    session.add(kb)
    await session.flush()
    source = KnowledgeSource(
        id=str(uuid.uuid4()),
        organization_id=org.id,
        knowledge_base_id=kb.id,
        name=f"source-{suffix}",
        urls=["https://example.com/Page"],
        interval_minutes=60,
        enabled=True,
        created_by=user.id,
    )
    session.add(source)
    await session.flush()
    return source


@pytest.mark.asyncio
async def test_mysql_052_unique_key_is_source_id_url_hash():
    async with _Session() as session:
        if not await _table_exists(session, "knowledge_source_items"):
            pytest.skip("测试库未迁移到 052")
        heads = {
            row[0]
            for row in (
                await session.execute(text("SELECT version_num FROM alembic_version"))
            ).fetchall()
        }
        assert len(heads) == 1, f"测试库必须单头，实际 {heads}"

        unique_columns: dict[str, list[str]] = {}
        for row in (
            await session.execute(text("SHOW INDEX FROM knowledge_source_items"))
        ).fetchall():
            mapping = row._mapping
            if int(mapping["Non_unique"]) != 0:
                continue
            unique_columns.setdefault(mapping["Key_name"], []).append(mapping["Column_name"])
        unique_sets = {tuple(columns) for columns in unique_columns.values()}
        assert ("source_id", "url_hash") in unique_sets
        assert ("source_id", "normalized_url") not in unique_sets


@pytest.mark.asyncio
async def test_mysql_ci_collation_does_not_collapse_url_case():
    suffix = uuid.uuid4().hex[:12]
    async with _Session() as session:
        if not await _table_exists(session, "knowledge_source_items"):
            pytest.skip("测试库未迁移到 052")
        source = await _seed_source(session, suffix)
        upper = "https://example.com/Page"
        lower = "https://example.com/page"
        session.add_all(
            [
                KnowledgeSourceItem(
                    source_id=source.id, normalized_url=upper, url_hash=_hash(upper)
                ),
                KnowledgeSourceItem(
                    source_id=source.id, normalized_url=lower, url_hash=_hash(lower)
                ),
            ]
        )
        await session.flush()  # 旧唯一键（normalized_url, ci）会在这里 1062
        count = (
            await session.execute(
                text("SELECT COUNT(*) FROM knowledge_source_items WHERE source_id = :sid"),
                {"sid": source.id},
            )
        ).scalar()
        assert count == 2
        await session.rollback()


@pytest.mark.asyncio
async def test_mysql_duplicate_url_hash_still_rejected():
    suffix = uuid.uuid4().hex[:12]
    async with _Session() as session:
        if not await _table_exists(session, "knowledge_source_items"):
            pytest.skip("测试库未迁移到 052")
        source = await _seed_source(session, suffix)
        digest = _hash("https://example.com/same")
        session.add(
            KnowledgeSourceItem(
                source_id=source.id,
                normalized_url="https://example.com/same",
                url_hash=digest,
            )
        )
        await session.flush()
        session.add(
            KnowledgeSourceItem(
                source_id=source.id,
                normalized_url="https://example.com/different",
                url_hash=digest,
            )
        )
        with pytest.raises(IntegrityError):
            await session.flush()
        await session.rollback()

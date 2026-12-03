"""真实 MySQL：连接器配额并发与 054 URL 列宽（RUN_INTEGRATION=1 门控）。

评审修复验证（批次二十二 R2）：

1. 组织行锁把「count + insert」串行化：limit=1 时 6 个并发创建只有 1 个成功，
   其余 422；没有行锁时多个请求会同时通过 count 检查（TOCTOU）。
2. 054 把 ``knowledge_source_items.normalized_url`` 从 VARCHAR(700) 扩宽到
   2048，与 ``CONNECTOR_MAX_URL_LENGTH`` 默认值统一：1000 字符 URL 可落库。

前置：测试库已 ``alembic upgrade head`` 到 054（否则 skip）。
数据清理：本文件创建的用户/组织/知识库为唯一后缀，用例结束删除（级联 source）；
列宽用例在事务内 flush 后 rollback，不留下数据。
"""

from __future__ import annotations

import asyncio
import os
import uuid
from hashlib import sha256

import pytest
from sqlalchemy import delete, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

import app.models  # noqa: F401  # 注册全部表
from app.core.config import settings
from app.exceptions import UnprocessableEntityError
from app.models.knowledge_base import KnowledgeBase
from app.models.knowledge_source import KnowledgeSource, KnowledgeSourceItem
from app.models.organization import Organization
from app.models.user import User
from app.services.connector_service import connector_service

pytestmark = pytest.mark.skipif(
    os.getenv("RUN_INTEGRATION") != "1",
    reason="需要真实 MySQL（RUN_INTEGRATION=1 且 DATABASE_URL 指向已迁移测试库）",
)

_engine = create_async_engine(settings.DATABASE_URL, poolclass=NullPool)
_Session = async_sessionmaker(_engine, expire_on_commit=False)


def _hash(url: str) -> str:
    return sha256(url.encode("utf-8")).hexdigest()


async def _table_exists(session, table: str) -> bool:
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


async def _seed_org_kb(session, suffix: str) -> tuple[int, str, int]:
    user = User(
        username=f"conn-q-{suffix}",
        email=f"conn-q-{suffix}@example.com",
        hashed_password="x",
        role="user",
        is_active=True,
    )
    session.add(user)
    await session.flush()
    org = Organization(name=f"conn-q-org-{suffix}", owner_id=user.id)
    session.add(org)
    await session.flush()
    kb = KnowledgeBase(
        id=str(uuid.uuid4()), organization_id=org.id, name=f"conn-q-kb-{suffix}", created_by=user.id
    )
    session.add(kb)
    await session.flush()
    return org.id, kb.id, user.id


@pytest.mark.asyncio
async def test_mysql_concurrent_create_respects_org_quota(monkeypatch):
    suffix = uuid.uuid4().hex[:12]
    async with _Session() as db:
        if not await _table_exists(db, "knowledge_sources"):
            pytest.skip("测试库未迁移到 054")
        org_id, kb_id, user_id = await _seed_org_kb(db, suffix)
        await db.commit()

    monkeypatch.setattr(settings, "CONNECTOR_MAX_SOURCES_PER_ORG", 1)
    attempts = 6
    barrier = asyncio.Barrier(attempts)
    original_validate = connector_service._validate_knowledge_base

    async def synced_validate(db, org_id_arg, kb_id_arg):
        # 让所有请求在进入配额检查前 rendezvous，放大竞态窗口；超时避免挂死。
        await asyncio.wait_for(barrier.wait(), timeout=30)
        return await original_validate(db, org_id_arg, kb_id_arg)

    monkeypatch.setattr(connector_service, "_validate_knowledge_base", synced_validate)

    async def attempt(index: int) -> str:
        async with _Session() as db:
            try:
                await connector_service.create_source(
                    db,
                    org_id,
                    name=f"q-{suffix}-{index}",
                    knowledge_base_id=kb_id,
                    urls=[f"https://example.com/{suffix}/{index}"],
                    interval_minutes=60,
                    enabled=True,
                    created_by=user_id,
                )
                return "created"
            except UnprocessableEntityError as exc:
                return f"422:{exc.status_code}"
            except Exception as exc:  # noqa: BLE001 - 让断言给出意外错误名
                return f"error:{type(exc).__name__}"

    try:
        results = await asyncio.gather(*(attempt(i) for i in range(attempts)))
        assert results.count("created") == 1, results
        assert results.count("422:422") == attempts - 1, results
        async with _Session() as db:
            count = (
                await db.execute(
                    text("SELECT COUNT(*) FROM knowledge_sources WHERE organization_id = :org"),
                    {"org": org_id},
                )
            ).scalar()
            assert count == 1
    finally:
        # 依赖顺序：sources → knowledge_bases → organizations → users。
        async with _Session() as db:
            await db.execute(
                delete(KnowledgeSource).where(KnowledgeSource.organization_id == org_id)
            )
            await db.execute(delete(KnowledgeBase).where(KnowledgeBase.organization_id == org_id))
            await db.execute(delete(Organization).where(Organization.id == org_id))
            await db.execute(delete(User).where(User.id == user_id))
            await db.commit()


@pytest.mark.asyncio
async def test_mysql_054_normalized_url_width_is_2048_and_accepts_1000_chars():
    suffix = uuid.uuid4().hex[:12]
    async with _Session() as db:
        if not await _table_exists(db, "knowledge_source_items"):
            pytest.skip("测试库未迁移到 054")
        width = (
            await db.execute(
                text(
                    "SELECT CHARACTER_MAXIMUM_LENGTH FROM information_schema.columns "
                    "WHERE table_schema = DATABASE() "
                    "AND table_name = 'knowledge_source_items' "
                    "AND column_name = 'normalized_url'"
                )
            )
        ).scalar()
        assert int(width) == 2048

        # 事务内插入 1000 字符 URL 后 rollback：700 列宽在 strict mode 会 Data too long。
        org_id, kb_id, user_id = await _seed_org_kb(db, suffix)
        source = KnowledgeSource(
            id=str(uuid.uuid4()),
            organization_id=org_id,
            knowledge_base_id=kb_id,
            name=f"width-{suffix}",
            urls=["https://example.com/"],
            interval_minutes=60,
            enabled=True,
            created_by=user_id,
        )
        db.add(source)
        await db.flush()
        long_url = "https://example.com/" + "a" * 980
        db.add(
            KnowledgeSourceItem(
                source_id=source.id,
                normalized_url=long_url,
                url_hash=_hash(long_url),
            )
        )
        await db.flush()
        stored = (
            await db.execute(
                text(
                    "SELECT CHAR_LENGTH(normalized_url) FROM knowledge_source_items "
                    "WHERE source_id = :sid"
                ),
                {"sid": source.id},
            )
        ).scalar()
        assert int(stored) == 1000
        await db.rollback()

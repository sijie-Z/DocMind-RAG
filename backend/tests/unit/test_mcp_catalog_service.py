"""批次三十一 M1：viewer-aware 只读目录查询（组织 + ACL + 分页 + 状态闭集）。

这些用例直接打服务层（真实 SQLite 表结构），证明：

- 组织隔离：其它组织的文档/知识库永不出现；
- viewer ACL：他人私有文档不可见，上传者本人与显式授权用户可见；
- 没有 superuser 参数，超管 viewer 同样受 ACL 约束（无旁路）；
- 分页/状态闭集/知识库过滤/跨组织 kb 空页；
- ``document_count`` 只统计同一 viewer 可见的文档。
"""

from __future__ import annotations

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

import app.models  # noqa: F401 — 注册全部表，供 create_all
from app.core.database import Base
from app.models.document import (
    Document,
    DocumentAcl,
    DocumentStatus,
    DocumentType,
    DocumentVisibility,
)
from app.models.knowledge_base import KnowledgeBase
from app.models.organization import Organization
from app.models.user import User
from app.services.mcp_catalog_service import MAX_PAGE, MCPCatalogService

ORG_ID = 42
OTHER_ORG_ID = 43
USER_ID = 7
OTHER_ORG_USER_ID = 8
PEER_USER_ID = 10
SUPERUSER_USER_ID = 12

KB_ALPHA = "kb-alpha"
KB_BETA = "kb-beta"
KB_EMPTY = "kb-empty"
KB_OTHER_ORG = "kb-other"

VISIBLE_ORG_DOC_IDS = {
    "doc-public",
    "doc-private-own",
    "doc-private-granted",
    "doc-extra-parsed",
    "doc-extra-failed",
}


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
                Organization(id=ORG_ID, name="Org Own", owner_id=USER_ID),
                Organization(id=OTHER_ORG_ID, name="Org Other", owner_id=OTHER_ORG_USER_ID),
                User(
                    id=USER_ID,
                    username="catalog-owner",
                    email="catalog-owner@example.com",
                    hashed_password="x",
                    is_active=True,
                    organization_id=ORG_ID,
                ),
                User(
                    id=OTHER_ORG_USER_ID,
                    username="catalog-other",
                    email="catalog-other@example.com",
                    hashed_password="x",
                    is_active=True,
                    organization_id=OTHER_ORG_ID,
                ),
                User(
                    id=PEER_USER_ID,
                    username="catalog-peer",
                    email="catalog-peer@example.com",
                    hashed_password="x",
                    is_active=True,
                    organization_id=ORG_ID,
                ),
                User(
                    id=SUPERUSER_USER_ID,
                    username="catalog-superuser",
                    email="catalog-superuser@example.com",
                    hashed_password="x",
                    is_active=True,
                    is_superuser=True,
                    organization_id=ORG_ID,
                ),
                KnowledgeBase(
                    id=KB_ALPHA,
                    organization_id=ORG_ID,
                    name="Alpha Contracts",
                    description="Contracts and addenda",
                    created_by=USER_ID,
                ),
                KnowledgeBase(
                    id=KB_BETA,
                    organization_id=ORG_ID,
                    name="Beta Policies",
                    created_by=USER_ID,
                ),
                KnowledgeBase(
                    id=KB_EMPTY,
                    organization_id=ORG_ID,
                    name="Empty KB",
                    created_by=USER_ID,
                ),
                KnowledgeBase(
                    id=KB_OTHER_ORG,
                    organization_id=OTHER_ORG_ID,
                    name="Other Org KB",
                    created_by=OTHER_ORG_USER_ID,
                ),
                Document(
                    id="doc-public",
                    filename="public.pdf",
                    file_path="42/public.pdf",
                    file_size=1024,
                    file_type=DocumentType.PDF,
                    mime_type="application/pdf",
                    title="Public Contract",
                    status=DocumentStatus.INDEXED,
                    organization_id=ORG_ID,
                    knowledge_base_id=KB_ALPHA,
                    uploaded_by=USER_ID,
                    visibility=DocumentVisibility.ORGANIZATION,
                ),
                Document(
                    id="doc-private-own",
                    filename="own.pdf",
                    file_path="42/own.pdf",
                    file_size=2048,
                    file_type=DocumentType.PDF,
                    status=DocumentStatus.INDEXED,
                    organization_id=ORG_ID,
                    knowledge_base_id=KB_ALPHA,
                    uploaded_by=USER_ID,
                    visibility=DocumentVisibility.PRIVATE,
                ),
                Document(
                    id="doc-private-peer",
                    filename="peer.pdf",
                    file_path="42/peer.pdf",
                    file_size=4096,
                    file_type=DocumentType.PDF,
                    status=DocumentStatus.INDEXED,
                    organization_id=ORG_ID,
                    knowledge_base_id=KB_BETA,
                    uploaded_by=PEER_USER_ID,
                    visibility=DocumentVisibility.PRIVATE,
                ),
                Document(
                    id="doc-private-granted",
                    filename="granted.txt",
                    file_path="42/granted.txt",
                    file_size=512,
                    file_type=DocumentType.TXT,
                    mime_type="text/plain",
                    status=DocumentStatus.INDEXED,
                    organization_id=ORG_ID,
                    knowledge_base_id=KB_BETA,
                    uploaded_by=PEER_USER_ID,
                    visibility=DocumentVisibility.PRIVATE,
                ),
                Document(
                    id="doc-extra-parsed",
                    filename="extra-parsed.txt",
                    file_path="42/extra-parsed.txt",
                    file_size=128,
                    file_type=DocumentType.TXT,
                    title="Parsed Extra",
                    status=DocumentStatus.PARSED,
                    organization_id=ORG_ID,
                    uploaded_by=USER_ID,
                    visibility=DocumentVisibility.ORGANIZATION,
                ),
                Document(
                    id="doc-extra-failed",
                    filename="extra-failed.txt",
                    file_path="42/extra-failed.txt",
                    file_size=64,
                    file_type=DocumentType.TXT,
                    status=DocumentStatus.FAILED,
                    organization_id=ORG_ID,
                    uploaded_by=USER_ID,
                    visibility=DocumentVisibility.ORGANIZATION,
                ),
                Document(
                    id="doc-other-org",
                    filename="other-org.pdf",
                    file_path="43/other-org.pdf",
                    file_size=1024,
                    file_type=DocumentType.PDF,
                    status=DocumentStatus.INDEXED,
                    organization_id=OTHER_ORG_ID,
                    knowledge_base_id=KB_OTHER_ORG,
                    uploaded_by=OTHER_ORG_USER_ID,
                    visibility=DocumentVisibility.ORGANIZATION,
                ),
                DocumentAcl(
                    id="acl-granted",
                    document_id="doc-private-granted",
                    subject_type="user",
                    subject_id=USER_ID,
                ),
            ]
        )
        await session.commit()
        yield session
    await engine.dispose()


@pytest.fixture
def service() -> MCPCatalogService:
    return MCPCatalogService()


async def _list_document_ids(db, service, viewer=USER_ID, **kwargs) -> tuple[set[str], int]:
    rows, total = await service.list_visible_documents(db, ORG_ID, viewer, page_size=100, **kwargs)
    return {row.id for row in rows}, total


async def test_list_visible_documents_excludes_private_peer_and_other_org(db, service):
    ids, total = await _list_document_ids(db, service)
    assert ids == VISIBLE_ORG_DOC_IDS
    assert total == len(VISIBLE_ORG_DOC_IDS)
    assert "doc-private-peer" not in ids
    assert "doc-other-org" not in ids


async def test_superuser_viewer_has_no_acl_bypass_in_catalog(db, service):
    # viewer 12 是平台超管，但服务层没有 superuser 参数：仍只能看到组织可见
    # 文档；他人私有（含 viewer 7 上传的私有文档）一律不可见。
    ids, _ = await _list_document_ids(db, service, viewer=SUPERUSER_USER_ID)
    assert ids == {"doc-public", "doc-extra-parsed", "doc-extra-failed"}
    assert "doc-private-own" not in ids
    assert "doc-private-granted" not in ids
    assert "doc-private-peer" not in ids
    assert "doc-other-org" not in ids


async def test_other_org_viewer_sees_only_own_org_documents(db, service):
    rows, total = await service.list_visible_documents(
        db, OTHER_ORG_ID, OTHER_ORG_USER_ID, page_size=100
    )
    assert {row.id for row in rows} == {"doc-other-org"}
    assert total == 1


async def test_pagination_is_stable_and_bounded(db, service):
    seen: list[str] = []
    for page in (1, 2, 3):
        rows, total = await service.list_visible_documents(
            db, ORG_ID, USER_ID, page=page, page_size=2
        )
        assert total == len(VISIBLE_ORG_DOC_IDS)
        assert len(rows) == (2, 2, 1)[page - 1]
        seen.extend(row.id for row in rows)
    assert len(seen) == len(set(seen)) == len(VISIBLE_ORG_DOC_IDS)
    assert set(seen) == VISIBLE_ORG_DOC_IDS

    for bad_size in (0, -1, 101):
        with pytest.raises(ValueError):
            await service.list_visible_documents(db, ORG_ID, USER_ID, page_size=bad_size)
    with pytest.raises(ValueError):
        await service.list_visible_documents(db, ORG_ID, USER_ID, page=0)
    with pytest.raises(ValueError):
        await service.list_visible_documents(db, ORG_ID, USER_ID, page=MAX_PAGE + 1)

    # 上界本身是合法的：返回空页而不是错误（total 仍为真实匹配数）。
    rows, total = await service.list_visible_documents(
        db, ORG_ID, USER_ID, page=MAX_PAGE, page_size=1
    )
    assert rows == []
    assert total == len(VISIBLE_ORG_DOC_IDS)


async def test_status_filter_is_closed_set(db, service):
    ids, total = await _list_document_ids(db, service, status=DocumentStatus.PARSED)
    assert ids == {"doc-extra-parsed"}
    assert total == 1

    ids, total = await _list_document_ids(db, service, status=DocumentStatus.INDEXED)
    assert ids == {"doc-public", "doc-private-own", "doc-private-granted"}
    assert total == 3

    with pytest.raises(ValueError):
        await service.list_visible_documents(db, ORG_ID, USER_ID, status="bogus")


async def test_knowledge_base_filter_and_cross_org_kb_is_empty(db, service):
    ids, total = await _list_document_ids(db, service, knowledge_base_id=KB_ALPHA)
    assert ids == {"doc-public", "doc-private-own"}
    assert total == 2

    # 他人私有文档在 Beta，且对当前 viewer 不可见 —— 过滤后只剩授权文档。
    ids, total = await _list_document_ids(db, service, knowledge_base_id=KB_BETA)
    assert ids == {"doc-private-granted"}
    assert total == 1

    ids, total = await _list_document_ids(db, service, knowledge_base_id=KB_EMPTY)
    assert ids == set()
    assert total == 0

    # 跨组织与不存在的 kb_id 同形：空页、无错误。
    cross_org, cross_total = await service.list_visible_documents(
        db, ORG_ID, USER_ID, knowledge_base_id=KB_OTHER_ORG
    )
    missing, missing_total = await service.list_visible_documents(
        db, ORG_ID, USER_ID, knowledge_base_id="kb-does-not-exist"
    )
    assert (cross_org, cross_total) == (missing, missing_total) == ([], 0)


async def test_knowledge_base_list_org_scope_search_and_visible_counts(db, service):
    rows, total, counts = await service.list_visible_knowledge_bases(
        db, ORG_ID, USER_ID, page_size=100
    )
    assert {row.id for row in rows} == {KB_ALPHA, KB_BETA, KB_EMPTY}
    assert total == 3
    assert KB_OTHER_ORG not in counts
    assert counts[KB_ALPHA] == 2  # public + 本人私有
    assert counts[KB_BETA] == 1  # 仅授权文档；他人私有不算
    assert counts[KB_EMPTY] == 0

    rows, total, counts = await service.list_visible_knowledge_bases(
        db, ORG_ID, USER_ID, search="Beta"
    )
    assert [row.id for row in rows] == [KB_BETA]
    assert total == 1
    assert counts[KB_BETA] == 1


async def test_knowledge_base_search_treats_like_wildcards_literally(db, service):
    """`%` / `_` 必须按字面量匹配，不能退化成 LIKE 通配符。"""
    db.add_all(
        [
            KnowledgeBase(
                id="kb-literal-percent",
                organization_id=ORG_ID,
                name="Tax 100% Rules",
                created_by=USER_ID,
            ),
            KnowledgeBase(
                id="kb-literal-underscore",
                organization_id=ORG_ID,
                name="snake_case KB",
                created_by=USER_ID,
            ),
            KnowledgeBase(
                id="kb-decoy-percent",
                organization_id=ORG_ID,
                name="Tax 100X Rules",
                created_by=USER_ID,
            ),
            KnowledgeBase(
                id="kb-decoy-underscore",
                organization_id=ORG_ID,
                name="snakeXcase KB",
                created_by=USER_ID,
            ),
        ]
    )
    await db.commit()

    rows, total, _ = await service.list_visible_knowledge_bases(db, ORG_ID, USER_ID, search="%")
    assert {row.id for row in rows} == {"kb-literal-percent"}
    assert total == 1

    rows, total, _ = await service.list_visible_knowledge_bases(db, ORG_ID, USER_ID, search="_")
    assert {row.id for row in rows} == {"kb-literal-underscore"}
    assert total == 1

    rows, total, _ = await service.list_visible_knowledge_bases(db, ORG_ID, USER_ID, search="100%")
    assert {row.id for row in rows} == {"kb-literal-percent"}
    assert total == 1

    rows, total, _ = await service.list_visible_knowledge_bases(
        db, ORG_ID, USER_ID, search="snake_case"
    )
    assert {row.id for row in rows} == {"kb-literal-underscore"}
    assert total == 1


async def test_knowledge_base_pagination_and_bounds(db, service):
    rows, total, _ = await service.list_visible_knowledge_bases(
        db, ORG_ID, USER_ID, page=1, page_size=2
    )
    assert len(rows) == 2
    assert total == 3
    rows2, total2, _ = await service.list_visible_knowledge_bases(
        db, ORG_ID, USER_ID, page=2, page_size=2
    )
    assert len(rows2) == 1
    assert total2 == 3
    assert {row.id for row in rows} | {row.id for row in rows2} == {KB_ALPHA, KB_BETA, KB_EMPTY}

    with pytest.raises(ValueError):
        await service.list_visible_knowledge_bases(db, ORG_ID, USER_ID, search="x" * 201)
    with pytest.raises(ValueError):
        await service.list_visible_knowledge_bases(db, ORG_ID, USER_ID, page_size=0)
    with pytest.raises(ValueError):
        await service.list_visible_knowledge_bases(db, 0, USER_ID)
    with pytest.raises(ValueError):
        await service.list_visible_knowledge_bases(db, ORG_ID, 0)

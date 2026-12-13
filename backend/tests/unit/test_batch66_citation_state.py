"""批次 66：历史/分享读路径 stale 检测（当前 chunk hash/版本对比）。"""

from __future__ import annotations

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import app.models  # noqa: F401 — 填充 Base.metadata
from app.core.database import Base
from app.models.document import Document, DocumentChunk, DocumentStatus, DocumentType
from app.rag.citation_integrity import (
    chunk_text_sha256,
    document_process_fingerprint,
    quote_sha256,
)
from app.services.citation_state_service import enrich_sources_with_current_state

DOC_ID = "doc-stale"
CHUNK_ID = "chunk-stale"
TEXT = "第九条 文档保存期限为十年。"
VERSION = 2
DOCUMENT_CONTENT_SHA256 = "d" * 64


@pytest.fixture
async def session(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'citation-state.db'}")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as db:
        db.add(
            Document(
                id=DOC_ID,
                filename="policy.md",
                file_path="policy.md",
                file_size=1,
                file_type=DocumentType.TXT,
                status=DocumentStatus.INDEXED,
                organization_id=1,
                uploaded_by=1,
                version_seq=VERSION,
                content_sha256=DOCUMENT_CONTENT_SHA256,
            )
        )
        db.add(
            DocumentChunk(
                id=CHUNK_ID,
                document_id=DOC_ID,
                document_version=VERSION,
                chunk_sha256=chunk_text_sha256(TEXT),
                chunk_index=0,
                chunk_text=TEXT,
                original_text=TEXT,
                chunk_length=len(TEXT),
            )
        )
        await db.commit()
        yield db
    await engine.dispose()


def _citation(**overrides):
    base = {
        "chunkId": CHUNK_ID,
        "chunkSha256": chunk_text_sha256(TEXT),
        "documentVersion": VERSION,
        "documentProcessFingerprint": document_process_fingerprint(
            VERSION, DOCUMENT_CONTENT_SHA256
        ),
        "quote": TEXT,
        "quoteSha256": quote_sha256(TEXT),
        "textProvenance": "parser_original",
        "verified": True,
    }
    base.update(overrides)
    return base


@pytest.mark.asyncio
async def test_current_chunk_match_is_not_stale(session):
    out = await enrich_sources_with_current_state(session, [_citation()])
    assert out[0]["stale"] is False
    assert out[0]["liveSourceStale"] is False
    assert out[0]["verified"] is True


@pytest.mark.asyncio
async def test_chunk_hash_and_version_changes_are_stale(session):
    hash_changed = await enrich_sources_with_current_state(
        session, [_citation(chunkSha256="e" * 64)]
    )
    assert hash_changed[0]["stale"] is True
    assert hash_changed[0]["liveSourceStale"] is True
    assert hash_changed[0]["verified"] is False, "stale 引用不得继续冒称 verified"
    assert "chunk_hash_changed" in hash_changed[0]["stale_reasons"]

    version_changed = await enrich_sources_with_current_state(
        session, [_citation(documentVersion=VERSION + 1)]
    )
    assert version_changed[0]["stale"] is True
    assert version_changed[0]["verified"] is False
    assert "document_version_changed" in version_changed[0]["stale_reasons"]

    fingerprint_changed = await enrich_sources_with_current_state(
        session, [_citation(documentProcessFingerprint="f" * 64)]
    )
    assert fingerprint_changed[0]["stale"] is True
    assert "document_process_fingerprint_changed" in fingerprint_changed[0]["stale_reasons"]
    assert fingerprint_changed[0]["verified"] is False


@pytest.mark.asyncio
async def test_missing_chunk_and_quote_drift_are_stale(session):
    missing = await enrich_sources_with_current_state(session, [_citation(chunkId="chunk-deleted")])
    assert missing[0]["stale"] is True
    assert missing[0]["liveSourceStale"] is True
    assert missing[0]["verified"] is False
    assert missing[0]["stale_reasons"] == ["chunk_missing"]

    # 当前文本被改写但 hash 尚未更新（历史/人工路径）：quote 定位失败即 drift。
    chunk = await session.get(DocumentChunk, CHUNK_ID)
    chunk.original_text = "完全不同的新正文"
    chunk.chunk_text = "完全不同的新正文"
    await session.commit()
    drifted = await enrich_sources_with_current_state(session, [_citation()])
    assert drifted[0]["stale"] is True
    assert "quote_drift" in drifted[0]["stale_reasons"]


@pytest.mark.asyncio
async def test_version_compare_uses_current_document_not_chunk_row(session):
    """文档 v2 + 保留的 v1 chunk 行：引用 v1 必须按当前文档 v2 判 stale。"""
    chunk = await session.get(DocumentChunk, CHUNK_ID)
    chunk.document_version = 1  # 模拟重建后仍保留的旧 chunk 行
    await session.commit()

    out = await enrich_sources_with_current_state(session, [_citation(documentVersion=1)])
    assert out[0]["stale"] is True
    assert "document_version_changed" in out[0]["stale_reasons"]


@pytest.mark.asyncio
async def test_more_than_batch_size_citations_are_not_false_stale(session):
    """>500 引用：分页读取全部 chunk 状态，绝不能把未查询的引用误标 stale。"""
    chunks = []
    sources = []
    for index in range(501):
        chunk_id = f"bulk-{index:04d}"
        text = f"第{index}条 测试正文。"
        chunk_hash = chunk_text_sha256(text)
        chunks.append(
            DocumentChunk(
                id=chunk_id,
                document_id=DOC_ID,
                document_version=VERSION,
                chunk_sha256=chunk_hash,
                chunk_index=index + 1,
                chunk_text=text,
                original_text=text,
                chunk_length=len(text),
            )
        )
        sources.append(
            _citation(
                chunkId=chunk_id,
                chunkSha256=chunk_hash,
                quote=text,
                quoteSha256=quote_sha256(text),
            )
        )
    session.add_all(chunks)
    await session.commit()

    out = await enrich_sources_with_current_state(session, sources)
    assert len(out) == 501
    assert all(item["stale"] is False for item in out), "超过单批 IN 上限的合法引用被误标 stale"


@pytest.mark.asyncio
async def test_old_record_without_identity_is_legacy_not_stale(session):
    out = await enrich_sources_with_current_state(
        session,
        [{"chunkId": CHUNK_ID, "textProvenance": "parser_original", "verified": True}],
    )
    assert out[0]["textProvenance"] == "legacy_unverified"
    assert out[0]["verified"] is False
    assert out[0]["stale"] is False

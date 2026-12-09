"""批次五十四：`ingest_document` 写入口（DB 幂等 / 空输入 / 合成块 provenance）。"""

from __future__ import annotations

import pytest
from sqlalchemy import func, select

from app.models.graph import GraphEntityMention
from app.rag.graph_retriever import GraphRetriever
from app.services.graph_rag_service import GraphRAGService
from tests.unit.graph_test_utils import (
    add_document,
    entity,
    make_graph_factory,
    relation,
)


@pytest.mark.asyncio
async def test_ingest_chunks_is_idempotent_rebuild():
    engine, factory = await make_graph_factory()
    try:
        text = "张伟负责蓝湖项目。"
        await add_document(factory, document_id="doc-1", chunks=[("c1", text)])
        extraction = {
            "entities": [
                entity("张伟", "PERSON", "c1", "张伟负责蓝湖项目"),
                entity("蓝湖项目", "CONCEPT", "c1", "负责蓝湖项目"),
            ],
            "relations": [relation("张伟", "蓝湖项目", "c1", "张伟负责蓝湖项目")],
            "method": "fixture",
        }
        service = GraphRAGService()
        # text-only 入口会重新抽取；用显式 extraction 测试写侧幂等。
        first = await service.rebuild_document_graph(
            document_id="doc-1",
            organization_id=1,
            chunks=[{"chunk_id": "c1", "text": text}],
            extraction=extraction,
            session_factory=factory,
        )
        second = await service.rebuild_document_graph(
            document_id="doc-1",
            organization_id=1,
            chunks=[{"chunk_id": "c1", "text": text}],
            extraction=extraction,
            session_factory=factory,
        )
        assert first == second
        assert first == {
            "status": "extracted",
            "entities": 2,
            "mentions": 2,
            "relations": 1,
            "method": "fixture",
        }
        assert await service.is_document_extracted("doc-1", 1, session_factory=factory) is True
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_ingest_empty_chunks_returns_empty_status():
    engine, factory = await make_graph_factory()
    try:
        service = GraphRAGService()
        result = await service.ingest_document(
            document_id="doc-empty",
            organization_id=1,
            chunks=[],
            llm_client=None,
            session_factory=factory,
        )
        assert result["status"] == "empty"
        assert result["entities"] == 0
        assert result["mentions"] == 0
        async with factory() as session:
            count = (await session.execute(select(func.count(GraphEntityMention.id)))).scalar_one()
        assert count == 0
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_text_only_synthetic_chunk_cannot_enter_retrieval(monkeypatch):
    """兼容 text 入口写入的 mention 指向合成 chunk_id；检索 JOIN 不到真实
    document_chunks 行时必须丢弃（严格 provenance）。"""
    from app.core.config import settings

    monkeypatch.setattr(settings, "GRAPH_RAG_ENABLED", True)
    engine, factory = await make_graph_factory()
    try:
        await add_document(factory, document_id="doc-real", chunks=[("c-real", "真实块内容。")])
        service = GraphRAGService()
        result = await service.ingest_document(
            document_id="doc-real",
            organization_id=1,
            text="张伟负责蓝湖项目。" * 10,
            llm_client=None,
            session_factory=factory,
        )
        assert result["mentions"] >= 1, "text 入口仍会写合成块 mention"
        arm = GraphRetriever(session_factory=factory)
        hits = await arm.retrieve("张伟负责的项目", 1)
        assert hits.hits == [], "合成 chunk_id 无真实 chunk 行，必须被 provenance 丢弃"
    finally:
        await engine.dispose()

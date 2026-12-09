"""批次五十四：chunk 批量抽取 / 证据校验 / 幂等重建 / 回退门控。"""

from __future__ import annotations

import re

import pytest
from sqlalchemy import func, select

from app.core.config import settings
from app.models.graph import GraphEntity, GraphEntityMention, GraphRelation
from app.services.graph_rag_service import GraphRAGService
from tests.unit.graph_test_utils import (
    FakeLLM,
    add_document,
    entity,
    make_graph_factory,
    relation,
)

CHUNKS = [(f"c{i}", f"张伟负责蓝湖项目，蓝湖项目在蓝湖市推进第{i}阶段。") for i in range(5)]


async def _counts(factory, org: int = 1) -> tuple[int, int, int]:
    async with factory() as session:
        entities = (
            await session.execute(
                select(func.count(GraphEntity.id)).where(GraphEntity.organization_id == org)
            )
        ).scalar_one()
        mentions = (
            await session.execute(
                select(func.count(GraphEntityMention.id)).where(
                    GraphEntityMention.organization_id == org
                )
            )
        ).scalar_one()
        relations = (
            await session.execute(
                select(func.count(GraphRelation.id)).where(GraphRelation.organization_id == org)
            )
        ).scalar_one()
    return int(entities), int(mentions), int(relations)


@pytest.mark.asyncio
async def test_extraction_batches_by_chunk_and_stores_evidence(monkeypatch):
    monkeypatch.setattr(settings, "GRAPH_RAG_EXTRACT_BATCH_SIZE", 2)
    engine, factory = await make_graph_factory()
    try:
        await add_document(factory, document_id="doc-batch", chunks=CHUNKS)

        def payload(kwargs):
            prompt = kwargs["messages"][0]["content"]
            chunk_ids = re.findall(r"^\[([^\]]+)\]", prompt, re.MULTILINE)
            return [
                {
                    "name": "张伟",
                    "type": "PERSON",
                    "chunk_id": chunk_id,
                    "quote": "张伟负责蓝湖项目",
                    "confidence": 0.9,
                }
                for chunk_id in chunk_ids
            ]

        llm = FakeLLM(payload)
        service = GraphRAGService()
        result = await service.rebuild_document_graph(
            document_id="doc-batch",
            organization_id=1,
            chunks=[{"chunk_id": cid, "text": text} for cid, text in CHUNKS],
            llm_client=llm,
            session_factory=factory,
        )

        assert result["method"] == "llm"
        assert result["entities"] == 1
        assert result["mentions"] == 5
        assert len(llm.calls) == 3, "5 个 chunk / 每批 2 = 3 次 LLM 调用"
        entities, mentions, _relations = await _counts(factory)
        assert (entities, mentions) == (1, 5)
        async with factory() as session:
            quotes = (await session.execute(select(GraphEntityMention.quote))).scalars().all()
        assert all("张伟" in quote for quote in quotes)
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_evidence_rejects_absent_names_and_derives_quote():
    engine, factory = await make_graph_factory()
    try:
        text = "张伟负责蓝湖项目，蓝湖项目位于蓝湖市。"
        await add_document(factory, document_id="doc-evidence", chunks=[("c1", text)])
        payload = [
            {
                "name": "张伟",
                "type": "PERSON",
                "chunk_id": "c1",
                "quote": "张伟负责蓝湖项目",
                "confidence": 0.9,
            },
            {
                "name": "王芳",
                "type": "PERSON",
                "chunk_id": "c1",
                # 引文本身真实可回读，但实体名不在 chunk：必须靠“名称回读”门禁丢弃。
                "quote": "张伟负责蓝湖项目",
                "confidence": 0.9,
            },
            {
                "name": "蓝湖项目",
                "type": "CONCEPT",
                "chunk_id": "c1",
                "quote": "伪造引文不在 chunk 中",
                "confidence": 0.9,
                "relations": [{"target": "火星基地", "type": "LOCATED_IN", "quote": "火星基地"}],
            },
        ]
        service = GraphRAGService()
        result = await service.rebuild_document_graph(
            document_id="doc-evidence",
            organization_id=1,
            chunks=[{"chunk_id": "c1", "text": text}],
            llm_client=FakeLLM(payload),
            session_factory=factory,
        )
        assert result["entities"] == 2
        async with factory() as session:
            rows = (
                await session.execute(
                    select(GraphEntity.canonical_name, GraphEntityMention.quote).join(
                        GraphEntityMention,
                        GraphEntityMention.entity_id == GraphEntity.id,
                    )
                )
            ).all()
        names = {row[0] for row in rows}
        assert names == {"张伟", "蓝湖项目"}
        for _name, quote in rows:
            assert quote in text, "证据 quote 必须能在 chunk 原文回读"
        _entities, _mentions, relations = await _counts(factory)
        assert relations == 0, "目标实体不在 chunk 中，关系必须丢弃"
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_rebuild_is_idempotent_and_dedupes_mentions():
    engine, factory = await make_graph_factory()
    try:
        text = "张伟负责蓝湖项目，蓝湖项目位于蓝湖市。"
        await add_document(factory, document_id="doc-idem", chunks=[("c1", text)])
        extraction = {
            "entities": [
                entity("张伟", "PERSON", "c1", "张伟负责蓝湖项目"),
                # 同实体/同 chunk 重复输出：必须合并为一条 mention。
                entity("张伟", "PERSON", "c1", "张伟负责"),
                entity("蓝湖项目", "CONCEPT", "c1", "蓝湖项目位于蓝湖市"),
            ],
            "relations": [relation("张伟", "蓝湖项目", "c1", "张伟负责蓝湖项目")],
            "method": "fixture",
        }
        service = GraphRAGService()
        kwargs = dict(
            document_id="doc-idem",
            organization_id=1,
            chunks=[{"chunk_id": "c1", "text": text}],
            extraction=extraction,
            session_factory=factory,
        )
        first = await service.rebuild_document_graph(**kwargs)
        second = await service.rebuild_document_graph(**kwargs)

        assert first["mentions"] == 2, "重复实体/同 chunk 只保留一条 mention"
        assert first["relations"] == 1
        assert (first["entities"], first["mentions"], first["relations"]) == (
            second["entities"],
            second["mentions"],
            second["relations"],
        )
        assert await _counts(factory) == (2, 2, 1), "重复重建不得叠加行数"
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_fallback_regex_writes_only_repeated_cooccurrence_edges():
    engine, factory = await make_graph_factory()
    try:
        text1 = "，星河科技公司批准张伟负责蓝湖项目。"
        text2 = "，星河科技公司推进蓝湖项目试点。"
        text3 = "，王芳与李娜参加评审。"
        await add_document(
            factory,
            document_id="doc-fallback",
            chunks=[("c1", text1), ("c2", text2), ("c3", text3)],
        )
        service = GraphRAGService()
        result = await service.rebuild_document_graph(
            document_id="doc-fallback",
            organization_id=1,
            chunks=[
                {"chunk_id": "c1", "text": text1},
                {"chunk_id": "c2", "text": text2},
                {"chunk_id": "c3", "text": text3},
            ],
            llm_client=None,
            session_factory=factory,
        )
        assert result["method"] == "fallback"
        async with factory() as session:
            relations = (await session.execute(select(GraphRelation))).scalars().all()
            entity_names = (
                (await session.execute(select(GraphEntity.canonical_name))).scalars().all()
            )
        assert "星河科技公司" in entity_names
        assert "蓝湖项目" in entity_names
        # 仅重复共现（>=2 chunk）的边被写入；单次共现的 王芳/李娜 不得成边。
        assert relations, "星河科技公司/蓝湖项目 在 2 个 chunk 共现，应写一条边"
        assert all(row.relation_type == "CO_OCCURS" for row in relations)
        assert all(row.weight >= 0.5 for row in relations)
        assert len(relations) == 1
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_extraction_sanitizes_aliases_types_and_quote_lengths():
    engine, factory = await make_graph_factory()
    try:
        text = "张伟负责蓝湖项目。" + "补充说明" * 600
        await add_document(factory, document_id="doc-sanitize", chunks=[("c1", text)])
        payload = [
            {
                "name": "张伟",
                "type": "ALIEN",
                "chunk_id": "c1",
                "quote": text,
                "confidence": 0.9,
                "aliases": ["张伟", 123, "星河科技", "星河科技", "别" * 300, "a"],
            }
        ]
        service = GraphRAGService()
        await service.rebuild_document_graph(
            document_id="doc-sanitize",
            organization_id=1,
            chunks=[{"chunk_id": "c1", "text": text}],
            llm_client=FakeLLM(payload),
            session_factory=factory,
        )
        async with factory() as session:
            entity = (
                await session.execute(
                    select(GraphEntity).where(GraphEntity.canonical_name == "张伟")
                )
            ).scalar_one()
            mention = (
                await session.execute(
                    select(GraphEntityMention).where(GraphEntityMention.entity_id == entity.id)
                )
            ).scalar_one()
        assert entity.entity_type == "UNKNOWN", "类型闭集外必须收敛为 UNKNOWN"
        assert entity.aliases == ["星河科技"], "别名必须去重/去本体/拒绝非字符串与超长项"
        assert entity.normalized_name == "张伟"
        assert len(mention.quote) == 2000
        assert mention.quote in text
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_relation_insert_is_concurrency_safe():
    """唯一约束冲突不得炸掉整次重建（并发写同一组织共享边）。"""
    engine, factory = await make_graph_factory()
    try:
        service = GraphRAGService()
        values = {
            "organization_id": 1,
            "source_entity_id": 1,
            "target_entity_id": 2,
            "relation_type": "RELATED_TO",
            "weight": 0.9,
            "evidence_mention_id": None,
        }
        async with factory() as session:
            first = await service._insert_relation_if_absent(session, **values)
            second = await service._insert_relation_if_absent(session, **values)
            await session.commit()
            count = (await session.execute(select(func.count(GraphRelation.id)))).scalar_one()
        assert first is True
        assert second is False
        assert count == 1
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_llm_timeout_falls_back_without_raising(monkeypatch):
    monkeypatch.setattr(settings, "GRAPH_RAG_EXTRACT_BATCH_SIZE", 1)
    monkeypatch.setattr(settings, "GRAPH_RAG_EXTRACT_TIMEOUT_SECONDS", 0.05)
    engine, factory = await make_graph_factory()
    try:
        text = "，星河科技公司推进蓝湖项目试点。"
        await add_document(factory, document_id="doc-timeout", chunks=[("c1", text)])
        service = GraphRAGService()
        result = await service.rebuild_document_graph(
            document_id="doc-timeout",
            organization_id=1,
            chunks=[{"chunk_id": "c1", "text": text}],
            llm_client=FakeLLM([{"name": "x"}], delay=1.0),
            timeout=0.05,
            session_factory=factory,
        )
        assert result["method"] == "fallback"
        assert result["entities"] >= 1
    finally:
        await engine.dispose()

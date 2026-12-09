"""批次五十四：GraphRAGService DB 真源/组织隔离/统计/清空。"""

from __future__ import annotations

import pytest
from sqlalchemy import func, select

from app.models.graph import GraphEntity, GraphRelation
from app.services.graph_rag_service import GraphRAGService
from tests.unit.graph_test_utils import add_document, entity, make_graph_factory, relation


async def _seed(factory, org: int = 1) -> None:
    text = "张伟负责蓝湖项目，蓝湖项目位于蓝湖市。"
    doc_id = f"doc-{org}"
    await add_document(
        factory, document_id=doc_id, organization_id=org, chunks=[(f"c-{org}", text)]
    )
    service = GraphRAGService()
    await service.rebuild_document_graph(
        document_id=doc_id,
        organization_id=org,
        chunks=[{"chunk_id": f"c-{org}", "text": text}],
        extraction={
            "entities": [
                entity("张伟", "PERSON", f"c-{org}", "张伟负责蓝湖项目"),
                entity("蓝湖项目", "CONCEPT", f"c-{org}", "负责蓝湖项目"),
                entity("蓝湖市", "LOCATION", f"c-{org}", "位于蓝湖市"),
            ],
            "relations": [
                relation("张伟", "蓝湖项目", f"c-{org}", "张伟负责蓝湖项目"),
                relation("蓝湖项目", "蓝湖市", f"c-{org}", "蓝湖项目位于蓝湖市"),
            ],
            "method": "fixture",
        },
        session_factory=factory,
    )


@pytest.mark.asyncio
async def test_analytics_counts_and_last_build_from_db():
    engine, factory = await make_graph_factory()
    try:
        await _seed(factory)
        service = GraphRAGService()
        analytics = await service.get_analytics(1, session_factory=factory)
        assert analytics["total_entities"] == 3
        assert analytics["total_mentions"] == 3
        assert analytics["total_relations"] == 2
        assert analytics["last_build_at"] is not None
        assert analytics["type_distribution"] == {
            "PERSON": 1,
            "CONCEPT": 1,
            "LOCATION": 1,
        }
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_graph_snapshot_nodes_and_edges_come_from_db():
    engine, factory = await make_graph_factory()
    try:
        await _seed(factory)
        service = GraphRAGService()
        snapshot = await service.get_graph_snapshot(1, session_factory=factory)
        node_ids = {node["id"] for node in snapshot["nodes"]}
        assert {"张伟", "蓝湖项目", "蓝湖市"} <= node_ids
        edges = {(edge["source"], edge["target"], edge["relation"]) for edge in snapshot["edges"]}
        assert ("张伟", "蓝湖项目", "RELATED_TO") in edges
        assert ("蓝湖项目", "蓝湖市", "RELATED_TO") in edges
        occurrences = {node["id"]: node["occurrences"] for node in snapshot["nodes"]}
        assert occurrences["蓝湖项目"] == 1
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_clear_only_removes_target_organization():
    engine, factory = await make_graph_factory()
    try:
        await _seed(factory, org=1)
        await _seed(factory, org=2)
        service = GraphRAGService()
        await service.clear(1, session_factory=factory)

        async with factory() as session:
            org1_entities = (
                await session.execute(
                    select(func.count(GraphEntity.id)).where(GraphEntity.organization_id == 1)
                )
            ).scalar_one()
            org2_entities = (
                await session.execute(
                    select(func.count(GraphEntity.id)).where(GraphEntity.organization_id == 2)
                )
            ).scalar_one()
            org1_relations = (
                await session.execute(
                    select(func.count(GraphRelation.id)).where(GraphRelation.organization_id == 1)
                )
            ).scalar_one()
        assert org1_entities == 0 and org1_relations == 0
        assert org2_entities == 3, "清空 org1 不得触碰 org2"
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_missing_organization_is_fail_closed():
    service = GraphRAGService()
    for call in (
        service.get_analytics(None),
        service.get_graph_snapshot(None),
        service.explain_retrieval_path("查询", None),
        service.ingest_document(document_id="d", organization_id=None, chunks=[]),
    ):
        with pytest.raises(ValueError):
            await call

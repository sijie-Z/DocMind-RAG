"""批次五十四：GraphRAG 检索臂（BFS / ACL / provenance / RRF / 降级）。"""

from __future__ import annotations

import asyncio

import pytest
from sqlalchemy import delete, func, select

from app.core.config import settings
from app.models.document import Document, DocumentChunk, DocumentStatus
from app.models.graph import GraphEntityMention
from app.rag.graph_retriever import GraphArmResult, GraphRetriever
from app.rag.retriever import HybridRetriever
from app.services.graph_rag_service import GraphRAGService
from tests.unit.graph_test_utils import (
    add_document,
    add_override,
    entity,
    make_graph_factory,
    relation,
)


async def _seed_two_hop_graph(factory) -> None:
    await add_document(
        factory,
        document_id="d1",
        chunks=[("c1", "张伟负责蓝湖项目立项。")],
    )
    await add_document(
        factory,
        document_id="d2",
        chunks=[("c2", "蓝湖项目在蓝湖市开展试点并获得环保审批。")],
    )
    service = GraphRAGService()
    await service.rebuild_document_graph(
        document_id="d1",
        organization_id=1,
        chunks=[{"chunk_id": "c1", "text": "张伟负责蓝湖项目立项。"}],
        extraction={
            "entities": [
                entity("张伟", "PERSON", "c1", "张伟负责蓝湖项目"),
                entity("蓝湖项目", "CONCEPT", "c1", "负责蓝湖项目"),
            ],
            "relations": [
                relation("张伟", "蓝湖项目", "c1", "张伟负责蓝湖项目"),
            ],
            "method": "fixture",
        },
        session_factory=factory,
    )
    await service.rebuild_document_graph(
        document_id="d2",
        organization_id=1,
        chunks=[
            {
                "chunk_id": "c2",
                "text": "蓝湖项目在蓝湖市开展试点并获得环保审批。",
            }
        ],
        extraction={
            "entities": [
                entity("蓝湖项目", "CONCEPT", "c2", "蓝湖项目在蓝湖市"),
                entity("蓝湖市", "LOCATION", "c2", "在蓝湖市开展试点"),
                entity("环保审批", "CONCEPT", "c2", "获得环保审批"),
            ],
            "relations": [
                relation("蓝湖项目", "蓝湖市", "c2", "蓝湖项目在蓝湖市"),
                relation("蓝湖项目", "环保审批", "c2", "获得环保审批"),
            ],
            "method": "fixture",
        },
        session_factory=factory,
    )


@pytest.mark.asyncio
async def test_graph_arm_returns_bridging_chunk_with_evidence_path(monkeypatch):
    monkeypatch.setattr(settings, "GRAPH_RAG_ENABLED", True)
    monkeypatch.setattr(settings, "GRAPH_RAG_MAX_HOPS", 2)
    engine, factory = await make_graph_factory()
    try:
        await _seed_two_hop_graph(factory)
        arm = GraphRetriever(session_factory=factory)
        result = await arm.retrieve("张伟负责的项目落在哪个城市？", 1)

        assert result.degraded is None
        assert result.hits, "图谱臂应命中跨文档桥接 chunk"
        by_chunk = {hit["_source"]["chunk_id"]: hit for hit in result.hits}
        assert "c2" in by_chunk
        hit = by_chunk["c2"]
        evidence = hit["graph_evidence"]
        assert any(item["hops"] == 2 for item in evidence)
        path_names = {name for item in evidence for name in item["path"]}
        assert {"张伟", "蓝湖项目", "蓝湖市"} <= path_names
        # 严格 provenance：每条候选必须带真实 chunk/document id。
        assert hit["_source"]["document_id"] == "d2"
        assert hit["_source"]["chunk_id"] == "c2"
        assert hit["_source"]["content"].strip()
        assert result.candidates == len(result.hits)
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_acl_document_scope_and_org_isolation_apply_before_fetch(monkeypatch):
    monkeypatch.setattr(settings, "GRAPH_RAG_ENABLED", True)
    engine, factory = await make_graph_factory()
    try:
        await _seed_two_hop_graph(factory)
        arm = GraphRetriever(session_factory=factory)

        blocked = await arm.retrieve("张伟负责的项目落在哪个城市？", 1, blocked_document_ids=["d2"])
        assert all(hit["_source"]["document_id"] != "d2" for hit in blocked.hits)

        scoped = await arm.retrieve("张伟负责的项目落在哪个城市？", 1, document_ids=["d1"])
        assert all(hit["_source"]["document_id"] == "d1" for hit in scoped.hits)

        other_org = await arm.retrieve("张伟负责的项目落在哪个城市？", 2)
        assert other_org.hits == []
        assert other_org.seeds == [], "跨组织查询不得链接到其它组织实体（debug 也不行）"
        from app.rag.graph_visibility import visible_entity_ids

        async with factory() as session:
            assert await visible_entity_ids(session, 2) == set(), "可见实体集合本身必须带组织边界"

        # 图结构本身同样按 viewer ACL 过滤（私有文档的实体/边不展示）。
        service = GraphRAGService()
        snapshot = await service.get_graph_snapshot(
            1,
            query="蓝湖市",
            max_nodes=50,
            blocked_document_ids=["d2"],
            session_factory=factory,
        )
        assert all(node["id"] != "蓝湖市" for node in snapshot["nodes"])
        assert snapshot["edges"] == []
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_missing_chunk_is_dropped_by_strict_provenance(monkeypatch):
    monkeypatch.setattr(settings, "GRAPH_RAG_ENABLED", True)
    engine, factory = await make_graph_factory()
    try:
        await _seed_two_hop_graph(factory)
        async with factory() as session:
            await session.execute(delete(DocumentChunk).where(DocumentChunk.id == "c2"))
            await session.commit()
        arm = GraphRetriever(session_factory=factory)
        result = await arm.retrieve("张伟负责的项目落在哪个城市？", 1)
        assert all(hit["_source"]["chunk_id"] != "c2" for hit in result.hits)
        assert all(hit["_source"]["document_id"] == "d1" for hit in result.hits)
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_max_hops_bounds_reach_and_cycle_is_safe(monkeypatch):
    monkeypatch.setattr(settings, "GRAPH_RAG_ENABLED", True)
    engine, factory = await make_graph_factory()
    try:
        await add_document(factory, document_id="a", chunks=[("ca", "甲方与乙方共同推进。")])
        await add_document(factory, document_id="b", chunks=[("cb", "乙方与丙方共同推进。")])
        await add_document(factory, document_id="c", chunks=[("cc", "丙方的详细说明。")])
        service = GraphRAGService()
        for doc_id, chunk_id, text, ents, rels in (
            (
                "a",
                "ca",
                "甲方与乙方共同推进。",
                [
                    entity("甲方", "PERSON", "ca", "甲方与乙方共同推进"),
                    entity("乙方", "PERSON", "ca", "甲方与乙方共同推进"),
                ],
                [relation("甲方", "乙方", "ca", "甲方与乙方共同推进")],
            ),
            (
                "b",
                "cb",
                "乙方与丙方共同推进。",
                [
                    entity("乙方", "PERSON", "cb", "乙方与丙方共同推进"),
                    entity("丙方", "PERSON", "cb", "乙方与丙方共同推进"),
                ],
                [relation("乙方", "丙方", "cb", "乙方与丙方共同推进")],
            ),
            (
                "c",
                "cc",
                "丙方的详细说明。",
                [entity("丙方", "PERSON", "cc", "丙方的详细说明")],
                [],
            ),
        ):
            await service.rebuild_document_graph(
                document_id=doc_id,
                organization_id=1,
                chunks=[{"chunk_id": chunk_id, "text": text}],
                extraction={"entities": ents, "relations": rels, "method": "fixture"},
                session_factory=factory,
            )

        arm = GraphRetriever(session_factory=factory)
        monkeypatch.setattr(settings, "GRAPH_RAG_MAX_HOPS", 1)
        shallow = await arm.retrieve("甲方的计划", 1)
        assert all(hit["_source"]["chunk_id"] != "cc" for hit in shallow.hits)

        monkeypatch.setattr(settings, "GRAPH_RAG_MAX_HOPS", 2)
        deep = await arm.retrieve("甲方的计划", 1)
        assert any(hit["_source"]["chunk_id"] == "cc" for hit in deep.hits)
        assert len(deep.hits) <= settings.GRAPH_RAG_MAX_CANDIDATES
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_private_relation_cannot_be_used_for_bfs_path(monkeypatch):
    """viewer 无权的文档不能通过关系边把 BFS 路径/图结构泄露出来。"""
    monkeypatch.setattr(settings, "GRAPH_RAG_ENABLED", True)
    engine, factory = await make_graph_factory()
    try:
        await add_document(factory, document_id="pub1", chunks=[("p1", "甲方与乙方共同出现。")])
        await add_document(factory, document_id="priv", chunks=[("pv", "甲方与乙方存在私下关系。")])
        await add_document(factory, document_id="pub2", chunks=[("p2", "乙方与丙方共同推进。")])
        service = GraphRAGService()
        service_specs = (
            (
                "pub1",
                "p1",
                "甲方与乙方共同出现。",
                [
                    entity("甲方", "PERSON", "p1", "甲方与乙方共同出现"),
                    entity("乙方", "PERSON", "p1", "甲方与乙方共同出现"),
                ],
                [],
            ),
            (
                "priv",
                "pv",
                "甲方与乙方存在私下关系。",
                [
                    entity("甲方", "PERSON", "pv", "甲方与乙方存在私下关系"),
                    entity("乙方", "PERSON", "pv", "甲方与乙方存在私下关系"),
                ],
                [relation("甲方", "乙方", "pv", "甲方与乙方存在私下关系")],
            ),
            (
                "pub2",
                "p2",
                "乙方与丙方共同推进。",
                [
                    entity("乙方", "PERSON", "p2", "乙方与丙方共同推进"),
                    entity("丙方", "PERSON", "p2", "乙方与丙方共同推进"),
                ],
                [relation("乙方", "丙方", "p2", "乙方与丙方共同推进")],
            ),
        )
        for doc_id, chunk_id, text, ents, rels in service_specs:
            await service.rebuild_document_graph(
                document_id=doc_id,
                organization_id=1,
                chunks=[{"chunk_id": chunk_id, "text": text}],
                extraction={"entities": ents, "relations": rels, "method": "fixture"},
                session_factory=factory,
            )

        arm = GraphRetriever(session_factory=factory)
        blocked = await arm.retrieve("甲方的计划", 1, blocked_document_ids=["priv"])
        assert blocked.hits == [], "私有关系边不得支撑 BFS 路径"

        all_visible = await arm.retrieve("甲方的计划", 1)
        assert any(hit["_source"]["chunk_id"] == "p2" for hit in all_visible.hits), (
            "文档可见时同一路径应恢复（证明差异来自 ACL 过滤）"
        )
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_disabled_chunk_and_manual_override_are_respected(monkeypatch):
    """F-1：图臂必须遵守 chunk override 的启停与人工检索文本。"""
    from app.rag.source_provenance import MANUAL_OVERRIDE, PARSER_ORIGINAL

    monkeypatch.setattr(settings, "GRAPH_RAG_ENABLED", True)
    engine, factory = await make_graph_factory()
    try:
        await _seed_two_hop_graph(factory)
        arm = GraphRetriever(session_factory=factory)
        query = "张伟负责的项目落在哪个城市？"

        baseline = await arm.retrieve(query, 1)
        baseline_c2 = next(hit for hit in baseline.hits if hit["_source"]["chunk_id"] == "c2")
        assert baseline_c2["_id"] == "d2_c2", (
            "图臂必须使用与 ES 相同的 {document_id}_{chunk_id} 身份"
        )

        await add_override(factory, chunk_id="c2", document_id="d2", is_enabled=False)
        disabled = await arm.retrieve(query, 1)
        assert all(hit["_source"]["chunk_id"] != "c2" for hit in disabled.hits), (
            "禁用 chunk 不得作为图候选"
        )
        explanation = await GraphRAGService().explain_retrieval_path(
            query, 1, session_factory=factory
        )
        assert all(item["chunk_id"] != "c2" for item in explanation["evidence"])

        manual_text = "人工修订：蓝湖项目改在蓝湖新区开展试点。"
        await add_override(
            factory,
            chunk_id="c2",
            document_id="d2",
            is_enabled=True,
            override_text=manual_text,
            apply_to_retrieval=True,
        )
        overridden = await arm.retrieve(query, 1)
        hit = next(hit for hit in overridden.hits if hit["_source"]["chunk_id"] == "c2")
        assert hit["_source"]["content"] == manual_text
        assert hit["_source"]["retrieval_text_provenance"] == MANUAL_OVERRIDE
        assert hit["_source"]["text_provenance"] == PARSER_ORIGINAL
        assert hit["_source"]["original_text"] == "蓝湖项目在蓝湖市开展试点并获得环保审批。"

        explanation = await GraphRAGService().explain_retrieval_path(
            query, 1, session_factory=factory
        )
        item = next(item for item in explanation["evidence"] if item["chunk_id"] == "c2")
        assert item["retrieval_text"] == manual_text
        assert item["retrieval_text_provenance"] == MANUAL_OVERRIDE
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_deleted_document_rows_do_not_enter_retrieval(monkeypatch):
    """文档删除后遗留的图行（mention/关系）不得再作为证据返回。"""
    monkeypatch.setattr(settings, "GRAPH_RAG_ENABLED", True)
    engine, factory = await make_graph_factory()
    try:
        await _seed_two_hop_graph(factory)
        async with factory() as session:
            await session.execute(delete(Document).where(Document.id == "d2"))
            await session.commit()
        arm = GraphRetriever(session_factory=factory)
        result = await arm.retrieve("张伟负责的项目落在哪个城市？", 1)
        assert all(hit["_source"]["document_id"] != "d2" for hit in result.hits)
        explanation = await GraphRAGService().explain_retrieval_path(
            "张伟负责的项目落在哪个城市？", 1, session_factory=factory
        )
        assert all(item["document_id"] != "d2" for item in explanation["evidence"])
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_non_indexed_document_is_excluded_even_when_inner_joins_match(monkeypatch):
    """非 INDEXED 文档的图行：DB 行仍在、JOIN 成功，仅靠 status 门禁排除。"""
    monkeypatch.setattr(settings, "GRAPH_RAG_ENABLED", True)
    engine, factory = await make_graph_factory()
    try:
        await _seed_two_hop_graph(factory)
        async with factory() as session:
            document = await session.get(Document, "d2")
            document.status = DocumentStatus.PENDING
            await session.commit()
            # 证明 stale 行能通过 inner join（不是被缺失行“顺便”排除）。
            joinable = (
                await session.execute(
                    select(func.count(GraphEntityMention.id))
                    .join(
                        DocumentChunk,
                        (DocumentChunk.id == GraphEntityMention.chunk_id)
                        & (DocumentChunk.document_id == GraphEntityMention.document_id),
                    )
                    .join(Document, Document.id == GraphEntityMention.document_id)
                    .where(GraphEntityMention.document_id == "d2")
                )
            ).scalar_one()
        assert joinable > 0, "前提：stale mention 仍能 JOIN 到 document/chunk"

        arm = GraphRetriever(session_factory=factory)
        result = await arm.retrieve("张伟负责的项目落在哪个城市？", 1)
        assert all(hit["_source"]["document_id"] != "d2" for hit in result.hits)
        explanation = await GraphRAGService().explain_retrieval_path(
            "张伟负责的项目落在哪个城市？", 1, session_factory=factory
        )
        assert all(item["document_id"] != "d2" for item in explanation["evidence"])
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_debug_seeds_are_viewer_acl_filtered(monkeypatch):
    """F-3：blocked 文档独有的实体不得出现在 seeds/debug（即使 hits 已为空）。"""
    monkeypatch.setattr(settings, "GRAPH_RAG_ENABLED", True)
    engine, factory = await make_graph_factory()
    try:
        await add_document(factory, document_id="pub", chunks=[("p1", "公开实体负责公开项目。")])
        await add_document(factory, document_id="priv", chunks=[("pv", "私密实体负责私密项目。")])
        service = GraphRAGService()
        for doc_id, chunk_id, text, names in (
            ("pub", "p1", "公开实体负责公开项目。", ("公开实体", "公开项目")),
            ("priv", "pv", "私密实体负责私密项目。", ("私密实体", "私密项目")),
        ):
            await service.rebuild_document_graph(
                document_id=doc_id,
                organization_id=1,
                chunks=[{"chunk_id": chunk_id, "text": text}],
                extraction={
                    "entities": [entity(name, "PERSON", chunk_id, f"{name}负责") for name in names],
                    "relations": [
                        relation(names[0], names[1], chunk_id, f"{names[0]}负责{names[1]}")
                    ],
                    "method": "fixture",
                },
                session_factory=factory,
            )

        arm = GraphRetriever(session_factory=factory)
        blocked = await arm.retrieve("私密实体", 1, blocked_document_ids=["priv"])
        assert blocked.hits == []
        assert blocked.seeds == [], "blocked 文档的实体不得通过 seeds/debug 泄露"

        visible = await arm.retrieve("私密实体", 1)
        assert [seed["name"] for seed in visible.seeds] == ["私密实体"]
        assert visible.hits, "对照：文档可见时同一查询应产生候选"
    finally:
        await engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("gate", ["disabled_chunk", "non_indexed_document"])
async def test_expand_gate_blocks_bridge_path(monkeypatch, gate):
    """`_expand` 的 chunk 启停 / INDEXED 门禁必须阻断 BFS 桥接边。

    与 private-relation 用例对称：只移除 `_expand` 单处门禁时，桥接边可把
    BFS 从可见的 B 带到 C，从而召回仅含 C 的可见 chunk —— 该用例必须 RED。
    """
    monkeypatch.setattr(settings, "GRAPH_RAG_ENABLED", True)
    engine, factory = await make_graph_factory()
    try:
        await add_document(factory, document_id="g1", chunks=[("g1c", "甲方与乙方共同出现。")])
        await add_document(factory, document_id="bridge", chunks=[("bc", "乙方与丙方存在桥接。")])
        await add_document(factory, document_id="g3", chunks=[("g3c", "丙方的详细说明。")])
        service = GraphRAGService()
        specs = (
            (
                "g1",
                "g1c",
                "甲方与乙方共同出现。",
                [
                    entity("甲方", "PERSON", "g1c", "甲方与乙方共同出现"),
                    entity("乙方", "PERSON", "g1c", "甲方与乙方共同出现"),
                ],
                [relation("甲方", "乙方", "g1c", "甲方与乙方共同出现")],
            ),
            (
                "bridge",
                "bc",
                "乙方与丙方存在桥接。",
                [
                    entity("乙方", "PERSON", "bc", "乙方与丙方存在桥接"),
                    entity("丙方", "PERSON", "bc", "乙方与丙方存在桥接"),
                ],
                [relation("乙方", "丙方", "bc", "乙方与丙方存在桥接")],
            ),
            (
                "g3",
                "g3c",
                "丙方的详细说明。",
                [entity("丙方", "PERSON", "g3c", "丙方的详细说明")],
                [],
            ),
        )
        for doc_id, chunk_id, text, ents, rels in specs:
            await service.rebuild_document_graph(
                document_id=doc_id,
                organization_id=1,
                chunks=[{"chunk_id": chunk_id, "text": text}],
                extraction={"entities": ents, "relations": rels, "method": "fixture"},
                session_factory=factory,
            )
        if gate == "disabled_chunk":
            await add_override(factory, chunk_id="bc", document_id="bridge", is_enabled=False)
        else:
            async with factory() as session:
                document = await session.get(Document, "bridge")
                document.status = DocumentStatus.PENDING
                await session.commit()

        arm = GraphRetriever(session_factory=factory)
        result = await arm.retrieve("甲方的计划", 1)
        assert all(hit["_source"]["chunk_id"] != "g3c" for hit in result.hits), (
            "被禁用/非 INDEXED 的证据边不得作为 BFS 桥接"
        )
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_graph_arm_failure_does_not_degrade_hybrid(monkeypatch):
    monkeypatch.setattr(settings, "GRAPH_RAG_ENABLED", True)

    class _BoomRetriever:
        async def retrieve(self, *args, **kwargs):
            raise RuntimeError("graph db down")

    retriever = HybridRetriever(graph_retriever=_BoomRetriever())

    async def fake_keyword(query, filters, candidate_size):
        return [
            {
                "_id": "kw-1",
                "_source": {
                    "content": "测试查询命中正文",
                    "filename": "kw.md",
                    "document_id": "d1",
                },
                "_score": 1.0,
            }
        ]

    async def fake_vector(query, filters, candidate_size, enable_hyde=True):
        return [], [], None

    monkeypatch.setattr(retriever, "_keyword_hits", fake_keyword)
    monkeypatch.setattr(retriever, "_vector_hits", fake_vector)

    documents, _vector, debug, degraded = await retriever.retrieve(
        "测试查询", 1, top_k=3, debug=True, search_mode="hybrid"
    )
    assert documents, "图谱臂失败不得拖垮 hybrid 结果"
    assert degraded == [], "可选臂失败不得进入 pipeline 的 degraded 故障态"
    assert debug["graph"]["degraded"].startswith("graph_arm_error")


@pytest.mark.asyncio
async def test_graph_timeout_degrades_to_empty_without_raising(monkeypatch):
    monkeypatch.setattr(settings, "GRAPH_RAG_ENABLED", True)
    monkeypatch.setattr(settings, "GRAPH_RAG_TIMEOUT_SECONDS", 0.05)
    arm = GraphRetriever()

    async def slow_impl(*args, **kwargs):
        await asyncio.sleep(1.0)
        return GraphArmResult()

    monkeypatch.setattr(arm, "_retrieve_impl", slow_impl)
    result = await arm.retrieve("任意查询", 1)
    assert result.hits == []
    assert result.degraded == "graph_arm_timeout"


@pytest.mark.asyncio
async def test_rrf_merges_real_graph_candidate_with_es_hit(monkeypatch):
    """F-2：真实 GraphRetriever 输出与同 chunk 的 ES 命中必须融合成一行。

    这里不手工构造图命中：先走生产 ``GraphRetriever.retrieve()``，再把其
    ``_id`` 与同物理 chunk 的 ES 形命中一起交给生产 ``_rrf_fuse`` /
    ``_post_process``。变异点：图臂回退裸 ``chunk.id`` → 两行/两文档 → RED。
    """
    monkeypatch.setattr(settings, "GRAPH_RAG_ENABLED", True)
    engine, factory = await make_graph_factory()
    try:
        await _seed_two_hop_graph(factory)
        arm = GraphRetriever(session_factory=factory)
        query = "张伟负责的项目落在哪个城市？"
        graph_result = await arm.retrieve(query, 1)
        graph_hit = next(hit for hit in graph_result.hits if hit["_source"]["chunk_id"] == "c2")
        assert graph_hit["_id"] == "d2_c2", (
            "真实图臂输出必须使用 ES 同款 {document_id}_{chunk_id} 身份"
        )

        # 同物理 chunk 的 ES 形命中（_id 与 doc_processor 索引身份一致）。
        es_hit = {
            "_id": "d2_c2",
            "_source": {
                "content": graph_hit["_source"]["content"],
                "chunk_id": "c2",
                "document_id": "d2",
                "filename": "d2.md",
            },
            "_score": 2.0,
        }
        fused = HybridRetriever._rrf_fuse([es_hit], [], list(graph_result.hits), graph_weight=0.1)
        c2_rows = [row for row in fused if row["_id"] == "d2_c2"]
        assert len(c2_rows) == 1, f"同一物理 chunk 不得出现两行: {[r['_id'] for r in fused]}"
        row = c2_rows[0]
        assert row["has_keyword"] is True and row["has_graph"] is True
        assert row["graph_evidence"], "ES 行必须合并图臂证据"

        documents = HybridRetriever()._post_process(query, fused, top_k=5, doc_cap=None)
        c2_documents = [doc for doc in documents if doc["chunk_id"] == "c2"]
        assert len(c2_documents) == 1, "同一物理 chunk 在最终结果中只能出现一次"
        document = c2_documents[0]
        assert document["has_graph"] is True
        assert document["graph_evidence"], "最终结果必须保留合并后的图证据"
        assert "graph" in document["retrieval_sources"]
    finally:
        await engine.dispose()


def test_rrf_fuses_graph_as_third_source_with_tags():
    keyword = [
        {"_id": "a", "_source": {"content": "A"}, "_score": 2.0},
    ]
    vector = [
        {"_id": "b", "_source": {"content": "B"}, "_score": 1.5},
    ]
    graph = [
        {
            "_id": "c",
            "_source": {"content": "C"},
            "_score": 0.9,
            "graph_score": 0.8,
            "graph_evidence": [{"entity": "C", "quote": "C 证据"}],
        }
    ]
    fused = HybridRetriever._rrf_fuse(keyword, vector, graph, graph_weight=0.1)
    by_id = {row["_id"]: row for row in fused}
    assert by_id["a"]["has_keyword"] is True
    assert by_id["b"]["has_vector"] is True
    assert by_id["c"]["has_graph"] is True
    assert by_id["c"]["graph_rank"] == 1
    assert by_id["c"]["graph_evidence"][0]["quote"] == "C 证据"
    assert by_id["c"]["_score"] > 0
    # 三路来源同一 RRF 量纲：graph 权重 0.1 时不应压过 keyword 榜首。
    assert fused[0]["_id"] == "a"

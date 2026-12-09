"""批次四十九 · ES 载荷裁剪、kNN 向量臂与 MMR 按需取向量。

非集成测试：只断言查询形状/分数归一化/回退与 MMR 补取契约，不依赖真实 ES。
"""

from __future__ import annotations

import pytest

import app.rag.retriever as retriever_module
from app.core.config import settings
from app.core.elasticsearch import ElasticsearchTools
from app.rag.query_processor import QueryComplexityClassifier
from app.rag.retriever import _HIT_SOURCE_FIELDS, HybridRetriever

pytestmark = pytest.mark.asyncio


class _Provider:
    def __init__(self, vector: list[float] | None = None) -> None:
        self.vector = vector or [0.1, 0.2, 0.3, 0.4]
        self.client = None

    async def embed_query(self, _text: str) -> list[float]:
        return self.vector


@pytest.fixture(autouse=True)
def _reset_knn_cooldown(monkeypatch):
    monkeypatch.setattr(retriever_module, "_knn_fallback_until", 0.0)
    monkeypatch.setattr(settings, "ES_VECTOR_KNN_ENABLED", True)


async def test_hit_source_fields_exclude_embedding():
    assert "embedding" not in _HIT_SOURCE_FIELDS
    for required in ("content", "document_id", "chunk_id", "section_title"):
        assert required in _HIT_SOURCE_FIELDS


async def test_keyword_arm_source_shape_has_no_embedding(monkeypatch):
    captured: list[dict] = []

    async def _search(query):
        captured.append(query)
        return {"hits": {"hits": []}}

    monkeypatch.setattr(ElasticsearchTools, "search_documents", _search)
    retriever = HybridRetriever()
    await retriever._keyword_hits("报销流程", [{"term": {"organization_id": "1"}}], 8)
    assert captured, "keyword 臂必须至少发出一个 ES 查询"
    for query in captured:
        assert query["_source"] == _HIT_SOURCE_FIELDS
        assert "embedding" not in query["_source"]


async def test_vector_arm_uses_knn_and_normalizes_scores(monkeypatch):
    captured: list[dict] = []

    async def _search(query):
        captured.append(query)
        return {
            "hits": {
                "hits": [
                    {"_id": "keep", "_score": 0.6, "_source": {"content": "a"}},
                    {"_id": "drop", "_score": 0.5, "_source": {"content": "b"}},
                ]
            }
        }

    monkeypatch.setattr(ElasticsearchTools, "search_documents", _search)
    retriever = HybridRetriever(embedding_provider=_Provider())
    hits, vector, degraded = await retriever._vector_hits("查询", [], 5, enable_hyde=False)

    assert degraded is None and vector
    assert len(captured) == 1
    query = captured[0]
    assert "knn" in query and "query" not in query, "纯 knn 形状不得混入 match_all 分"
    assert query["knn"]["k"] == 5
    assert query["knn"]["num_candidates"] >= 20
    assert query["_source"] == _HIT_SOURCE_FIELDS
    assert [hit["_id"] for hit in hits] == ["keep"], "kNN 分 ×2 归一化后按 1.15 阈值过滤"
    assert hits[0]["_score"] == pytest.approx(1.2)


async def test_vector_arm_falls_back_to_script_score_when_knn_rejected(monkeypatch):
    captured: list[dict] = []

    async def _search(query):
        captured.append(query)
        if "knn" in query:
            raise RuntimeError("field [embedding] is not indexed")
        return {"hits": {"hits": [{"_id": "script", "_score": 1.4, "_source": {"content": "a"}}]}}

    monkeypatch.setattr(ElasticsearchTools, "search_documents", _search)
    retriever = HybridRetriever(embedding_provider=_Provider())
    hits, _vector, degraded = await retriever._vector_hits("查询", [], 5, enable_hyde=False)

    assert degraded is None
    assert [hit["_id"] for hit in hits] == ["script"]
    assert len(captured) == 2
    assert "knn" in captured[0]
    assert "script_score" in captured[1]["query"]
    assert captured[1]["_source"] == _HIT_SOURCE_FIELDS
    assert retriever_module._knn_fallback_until > 0, "kNN 失败后必须进入冷却，避免每次先失败"


async def test_attach_embeddings_uses_single_mget_for_missing_vectors(monkeypatch):
    hit_a = {"_id": "a", "_source": {"content": "a"}}
    hit_b = {"_id": "b", "_source": {"content": "b", "embedding": [9.0]}}
    hit_c = {"_id": "c", "_source": {"content": "c"}}
    requested: list[list[str]] = []

    async def _mget(ids):
        requested.append(list(ids))
        return {"a": [1.0, 0.0], "c": [0.0, 1.0]}

    monkeypatch.setattr(ElasticsearchTools, "get_embeddings", _mget)
    await HybridRetriever._attach_embeddings([hit_a, hit_b, hit_c])

    assert requested == [["a", "c"]], "只对缺向量命中补取，且只发一次 mget"
    assert hit_a["_embedding"] == [1.0, 0.0]
    assert hit_b["_embedding"] == [9.0]
    assert hit_c["_embedding"] == [0.0, 1.0]


def _hit(chunk_id: str, text: str, score: float, doc_id: str) -> dict:
    return {
        "_id": chunk_id,
        "_score": score,
        "_source": {"content": text, "filename": f"{chunk_id}.pdf", "document_id": doc_id},
    }


async def test_mmr_gets_vectors_on_demand_without_source_embedding(monkeypatch):
    hits = [
        _hit("c1", "报销流程说明：员工先提交申请，再由主管审批。", 0.9, "docA"),
        _hit("c2", "报销流程说明：发票必须与实际消费一致。", 0.8, "docB"),
        _hit("c3", "报销流程说明：财务复核通过后安排付款。", 0.7, "docC"),
    ]

    async def fake_kw(query, filters, candidate_size):
        return [dict(h) for h in hits]

    async def fake_vec(query, filters, candidate_size, enable_hyde=True):
        return [], [1.0, 0.0, 0.0, 0.0], None

    requested: list[list[str]] = []

    async def _mget(ids):
        requested.append(list(ids))
        vectors = {
            "c1": [1.0, 0.0, 0.0, 0.0],
            "c2": [0.0, 1.0, 0.0, 0.0],
            "c3": [0.0, 0.0, 1.0, 0.0],
        }
        return {doc_id: vectors[doc_id] for doc_id in ids if doc_id in vectors}

    retriever = HybridRetriever()
    monkeypatch.setattr(retriever, "_keyword_hits", fake_kw)
    monkeypatch.setattr(retriever, "_vector_hits", fake_vec)
    monkeypatch.setattr(ElasticsearchTools, "get_embeddings", _mget)
    monkeypatch.setattr(
        QueryComplexityClassifier, "get_strategy", classmethod(lambda cls, _q: "hybrid")
    )
    monkeypatch.setattr(settings, "RAG_ENABLE_MMR", True)

    docs, _qv, debug, _deg = await retriever.retrieve("报销流程说明", 1, top_k=3, debug=True)

    assert {d["chunk_id"] for d in docs} == {"c1", "c2", "c3"}
    assert sorted(requested[0]) == ["c1", "c2", "c3"], "MMR 窗口必须一次性 mget 补向量"
    assert debug is not None and debug["mmr"]["with_embedding"] == 3
    assert debug["mmr"]["applied"] is True

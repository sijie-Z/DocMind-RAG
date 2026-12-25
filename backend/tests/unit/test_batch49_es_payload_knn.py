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


async def test_es_v2_mapping_has_in_place_fields_hnsw_and_configurable_shards(monkeypatch):
    from app.core import elasticsearch as es_mod

    monkeypatch.setattr(settings, "ELASTICSEARCH_SHARDS", 3)
    full = es_mod._knowledge_index_mapping()
    mappings = full["mappings"]
    props = mappings["properties"]
    assert mappings["_meta"]["schema_version"] == 2
    assert props["knowledge_base_id"] == {"type": "keyword"}
    assert props["acl_principals"] == {"type": "keyword"}
    assert props["embedding"]["index_options"]["type"] == "hnsw"
    assert full["settings"]["number_of_shards"] == 3


async def test_es_vector_knn_enabled_by_default():
    from app.core.config.ai import AISettings

    assert AISettings.model_fields["ES_VECTOR_KNN_ENABLED"].default is True


async def test_read_write_alias_resolution_and_atomic_swap(monkeypatch):
    from types import SimpleNamespace

    from app.core import elasticsearch as es_mod

    monkeypatch.setattr(settings, "ELASTICSEARCH_INDEX_NAME", "docmind_legacy")
    monkeypatch.setattr(settings, "ELASTICSEARCH_READ_ALIAS", "")
    monkeypatch.setattr(settings, "ELASTICSEARCH_WRITE_ALIAS", "")
    assert es_mod.resolve_read_index_name() == "docmind_legacy"
    assert es_mod.resolve_write_index_name() == "docmind_legacy"

    monkeypatch.setattr(settings, "ELASTICSEARCH_READ_ALIAS", "docmind_kb_read")
    monkeypatch.setattr(settings, "ELASTICSEARCH_WRITE_ALIAS", "docmind_kb_write")
    assert es_mod.resolve_read_index_name() == "docmind_kb_read"
    assert es_mod.resolve_write_index_name() == "docmind_kb_write"

    calls: list[tuple[str, dict]] = []

    class _FakeClient:
        async def search(self, **kw):
            calls.append(("search", kw))
            return {"hits": {"hits": []}}

        async def get(self, **kw):
            calls.append(("get", kw))
            return {"found": False}

        async def mget(self, **kw):
            calls.append(("mget", kw))
            return {"docs": []}

        async def index(self, **kw):
            calls.append(("index", kw))
            return {"result": "created"}

        async def update(self, **kw):
            calls.append(("update", kw))
            return {"result": "updated"}

        async def update_by_query(self, **kw):
            calls.append(("update_by_query", kw))
            return {"updated": 1}

        async def delete(self, **kw):
            calls.append(("delete", kw))
            return {"result": "deleted"}

    async def _fake_get_es():
        return _FakeClient()

    monkeypatch.setattr(es_mod, "get_elasticsearch", _fake_get_es)
    await ElasticsearchTools.search_documents({"query": {"match_all": {}}})
    await ElasticsearchTools.get_document("d1")
    await ElasticsearchTools.get_embeddings(["d1"])
    await ElasticsearchTools.index_document("d1", {"content": "x"})
    await ElasticsearchTools.update_document("d1", {"content": "y"})
    await ElasticsearchTools.update_documents_by_query({"match_all": {}}, {"source": ""})
    await ElasticsearchTools.update_documents_by_query(
        {"match_all": {}}, {"source": ""}, conflicts="abort"
    )
    await ElasticsearchTools.delete_document("d1")

    by_op = {op: kw["index"] for op, kw in calls}
    assert by_op["search"] == "docmind_kb_read"
    assert by_op["get"] == "docmind_kb_read"
    assert by_op["mget"] == "docmind_kb_read"
    assert by_op["index"] == "docmind_kb_write"
    assert by_op["update"] == "docmind_kb_write"
    assert by_op["update_by_query"] == "docmind_kb_write"
    assert by_op["delete"] == "docmind_kb_write"
    ubq_calls = [kw for op, kw in calls if op == "update_by_query"]
    assert ubq_calls[0]["conflicts"] == "proceed"
    assert ubq_calls[0]["refresh"] is True
    assert ubq_calls[1]["conflicts"] == "abort"
    assert ubq_calls[1]["refresh"] is True

    # Atomic alias swap & additive mapping checks
    monkeypatch.setattr(settings, "VECTOR_DIMENSION", 1024)
    monkeypatch.setattr(es_mod, "resolve_embedding_model", lambda: "same-model")

    swap_actions: list[list[dict]] = []
    deleted = False
    put_props: list[dict] = []

    class _FakeIndices:
        def __init__(self, *, alias_is_concrete: bool = False, incompatible: bool = False):
            self._alias_is_concrete = alias_is_concrete
            self._incompatible = incompatible
            self._added: dict = {}

        async def exists(self, index=None):
            if index == "docmind_kb_v2_new":
                return True
            if index == "docmind_kb_read":
                return self._alias_is_concrete
            return index == "docmind_legacy"

        async def exists_alias(self, name=None):
            return not self._alias_is_concrete and name == "docmind_kb_read"

        async def get_alias(self, name=None):
            return {"docmind_kb_v1_old": {"aliases": {name: {}}}}

        async def get_mapping(self, index=None):
            if index == "docmind_legacy":
                base_props: dict = {"embedding": {"dims": 1024}}
                if self._incompatible:
                    base_props["knowledge_base_id"] = {"type": "text"}
                base_props.update(self._added)
                return {index: {"mappings": {"properties": base_props}}}
            return {
                index: {
                    "mappings": {
                        "_meta": {"embedding_model": "same-model", "vector_dimension": 1024},
                        "properties": {
                            "embedding": {"dims": 1024},
                            "knowledge_base_id": {"type": "keyword"},
                            "acl_principals": {"type": "keyword"},
                        },
                    }
                }
            }

        async def update_aliases(self, actions=None):
            swap_actions.append(actions)
            return {"acknowledged": True}

        async def delete(self, index=None):
            nonlocal deleted
            deleted = True

        async def put_mapping(self, index=None, properties=None):
            put_props.append(properties)
            self._added.update(properties or {})
            return {"acknowledged": True}

    swap_client = SimpleNamespace(indices=_FakeIndices())
    res = await es_mod.atomic_swap_alias(
        swap_client, alias_name="docmind_kb_read", target_index="docmind_kb_v2_new"
    )
    assert deleted is False
    assert len(swap_actions) == 1
    assert swap_actions[0] == [
        {"remove": {"index": "docmind_kb_v1_old", "alias": "docmind_kb_read"}},
        {"add": {"index": "docmind_kb_v2_new", "alias": "docmind_kb_read"}},
    ]
    assert res["removed_indices"] == ["docmind_kb_v1_old"]
    assert res["target_index"] == "docmind_kb_v2_new"

    # Refuse swapping over a concrete index
    concrete_client = SimpleNamespace(indices=_FakeIndices(alias_is_concrete=True))
    with pytest.raises(es_mod.IndexConfigError):
        await es_mod.atomic_swap_alias(
            concrete_client, alias_name="docmind_kb_read", target_index="docmind_kb_v2_new"
        )
    assert deleted is False

    # Additive mapping adds missing fields & refuses incompatible type
    add_client = SimpleNamespace(indices=_FakeIndices())
    added = await es_mod.ensure_v2_additive_mapping(add_client, "docmind_legacy")
    assert added == ["acl_principals", "knowledge_base_id"]
    assert put_props == [
        {"knowledge_base_id": {"type": "keyword"}, "acl_principals": {"type": "keyword"}}
    ]

    bad_client = SimpleNamespace(indices=_FakeIndices(incompatible=True))
    with pytest.raises(es_mod.IndexConfigError):
        await es_mod.ensure_v2_additive_mapping(bad_client, "docmind_legacy")


async def test_es_v2_alias_migration_and_update_validator_guards(monkeypatch):
    """Kills I-M6, I-M7, I-M8, I3, I4, C1, and I-M14."""
    from types import SimpleNamespace

    from elastic_transport import ApiResponseMeta
    from elasticsearch import NotFoundError
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
    from sqlalchemy.pool import StaticPool

    import app.models  # noqa: F401
    from app.core import elasticsearch as es_mod
    from app.core.database import Base
    from app.models.document import (
        Document,
        DocumentAcl,
        DocumentStatus,
        DocumentType,
        DocumentVisibility,
    )
    from app.models.organization import Organization
    from app.models.user import User
    from app.services.document_status import require_update_by_query_response
    from scripts import migrate_es_v2_index as mig_mod

    monkeypatch.setattr(settings, "VECTOR_DIMENSION", 1024)
    monkeypatch.setattr(es_mod, "resolve_embedding_model", lambda: "same-model")

    # 1. require_update_by_query_response strict validation (C1)
    assert (
        require_update_by_query_response(
            {"updated": 3, "failures": [], "timed_out": False, "version_conflicts": 0},
            context="ok",
        )
        == 3
    )
    assert (
        require_update_by_query_response(
            {"updated": 1, "failures": [], "timed_out": False, "version_conflicts": 2},
            context="allowed",
            allow_conflicts=True,
        )
        == 1
    )
    for bad in (
        None,
        {},
        {"updated": 1, "failures": [{"cause": "x"}], "timed_out": False},
        {"updated": 1, "failures": [], "timed_out": True},
        {"updated": 1, "failures": [], "timed_out": False, "_shards": {"failed": 1}},
        {"updated": 1, "failures": [], "timed_out": False, "version_conflicts": 1},
    ):
        with pytest.raises(RuntimeError):
            require_update_by_query_response(bad, context="bad", allow_conflicts=False)

    # 2. atomic_swap_alias guards (I-M6, I4) + create_versioned_index (I-M8) + ensure_v2_additive_mapping (I-M7)
    class _GuardIndices:
        def __init__(
            self,
            *,
            target_exists=True,
            target_is_alias=False,
            has_v2=True,
            ack=True,
            is_alias=True,
            alias_not_found=False,
            second_bad=False,
            readback_missing=False,
            existing_target_name="docmind_v2_old",
        ):
            self.target_exists = target_exists
            self.target_is_alias = target_is_alias
            self.has_v2 = has_v2
            self.ack = ack
            self.is_alias = is_alias
            self.alias_not_found = alias_not_found
            self.second_bad = second_bad
            self.readback_missing = readback_missing
            self.existing_target_name = existing_target_name
            self.created: list[str] = []
            self.swap_actions: list[list[dict]] = []
            self.put_calls = 0

        async def exists(self, index=None):
            if index == "missing":
                return False
            if index == "existing_idx":
                return True
            if index == "new_v2":
                return self.target_exists
            return False

        async def exists_alias(self, name=None):
            if name == "alias_target":
                return True
            if name == "new_v2":
                return self.target_is_alias
            return self.is_alias and name in ("read_a", "write_a")

        async def get_alias(self, name=None):
            if self.alias_not_found:
                raise NotFoundError("not found", ApiResponseMeta(404, "1.1", {}, 0.0, None), {})
            return {self.existing_target_name: {"aliases": {name: {}}}}

        async def create(self, index=None, mappings=None, settings=None):
            self.created.append(index)

        async def get_mapping(self, index=None):
            props: dict = {"embedding": {"dims": 1024}}
            if self.has_v2 and not (self.readback_missing and self.put_calls > 0):
                props["knowledge_base_id"] = {"type": "keyword"}
                props["acl_principals"] = {"type": "keyword"}
            entries = {
                "idx_1": {
                    "mappings": {
                        "_meta": {"embedding_model": "same-model", "vector_dimension": 1024},
                        "properties": props,
                    }
                }
            }
            if self.second_bad:
                entries["idx_2"] = {
                    "mappings": {
                        "_meta": {"embedding_model": "same-model", "vector_dimension": 1024},
                        "properties": {
                            "embedding": {"dims": 1024},
                            "knowledge_base_id": {"type": "text"},
                        },
                    }
                }
            return entries

        async def put_mapping(self, index=None, properties=None):
            self.put_calls += 1
            return {"acknowledged": self.ack}

        async def update_aliases(self, actions=None):
            self.swap_actions.append(actions)
            return {"acknowledged": self.ack}

    # create_versioned_index guards
    ci = _GuardIndices()
    with pytest.raises(es_mod.IndexConfigError):
        await es_mod.create_versioned_index(SimpleNamespace(indices=ci), "   ")
    with pytest.raises(es_mod.IndexConfigError):
        await es_mod.create_versioned_index(SimpleNamespace(indices=ci), "existing_idx")
    assert ci.created == []
    ci_new = _GuardIndices(target_exists=False)
    assert (
        await es_mod.create_versioned_index(SimpleNamespace(indices=ci_new), "new_v2") == "new_v2"
    )
    assert ci_new.created == ["new_v2"]

    # atomic_swap_alias guards
    with pytest.raises(es_mod.IndexConfigError):
        await es_mod.atomic_swap_alias(
            SimpleNamespace(indices=_GuardIndices()), alias_name=" ", target_index="new_v2"
        )
    with pytest.raises(es_mod.IndexConfigError):
        await es_mod.atomic_swap_alias(
            SimpleNamespace(indices=_GuardIndices()), alias_name="same", target_index="same"
        )
    with pytest.raises(es_mod.IndexConfigError):
        await es_mod.atomic_swap_alias(
            SimpleNamespace(indices=_GuardIndices(target_exists=False)),
            alias_name="read_a",
            target_index="missing",
        )
    with pytest.raises(es_mod.IndexConfigError):
        await es_mod.atomic_swap_alias(
            SimpleNamespace(indices=_GuardIndices(target_is_alias=True)),
            alias_name="read_a",
            target_index="new_v2",
        )
    with pytest.raises(es_mod.IndexConfigError):
        await es_mod.atomic_swap_alias(
            SimpleNamespace(indices=_GuardIndices(has_v2=False)),
            alias_name="read_a",
            target_index="new_v2",
            require_v2_fields=True,
        )
    with pytest.raises(RuntimeError):
        await es_mod.atomic_swap_alias(
            SimpleNamespace(indices=_GuardIndices(ack=False)),
            alias_name="write_a",
            target_index="new_v2",
            is_write_index=True,
        )
    sw_ok = _GuardIndices(alias_not_found=True)
    res_w = await es_mod.atomic_swap_alias(
        SimpleNamespace(indices=sw_ok),
        alias_name="write_a",
        target_index="new_v2",
        is_write_index=True,
        require_v2_fields=True,
    )
    assert res_w["is_write_index"] is True
    assert sw_ok.swap_actions[0] == [
        {"add": {"index": "new_v2", "alias": "write_a", "is_write_index": True}}
    ]

    # Drifted target mapping (wrong dims) must be rejected by atomic_swap_alias
    class _DriftedIndices(_GuardIndices):
        async def get_mapping(self, index=None):
            return {
                "new_v2": {
                    "mappings": {
                        "_meta": {"embedding_model": "same-model", "vector_dimension": 512},
                        "properties": {
                            "embedding": {"dims": 512},
                            "knowledge_base_id": {"type": "keyword"},
                            "acl_principals": {"type": "keyword"},
                        },
                    }
                }
            }

    with pytest.raises(es_mod.IndexConfigError):
        await es_mod.atomic_swap_alias(
            SimpleNamespace(indices=_DriftedIndices()),
            alias_name="read_a",
            target_index="new_v2",
            require_v2_fields=True,
        )

    # Atomic dual-alias swap executes ONE update_aliases call and rejects split-brain upfront
    dual_ok = _GuardIndices(alias_not_found=True)
    dual_res = await es_mod.atomic_swap_aliases(
        SimpleNamespace(indices=dual_ok),
        alias_specs=[("read_a", None), ("write_a", True)],
        target_index="new_v2",
        require_v2_fields=True,
    )
    assert len(dual_ok.swap_actions) == 1
    assert dual_ok.swap_actions[0] == [
        {"add": {"index": "new_v2", "alias": "read_a"}},
        {"add": {"index": "new_v2", "alias": "write_a", "is_write_index": True}},
    ]
    assert len(dual_res["swaps"]) == 2

    dual_split = _GuardIndices(alias_not_found=True)
    with pytest.raises(es_mod.IndexConfigError):
        await es_mod.atomic_swap_aliases(
            SimpleNamespace(indices=dual_split),
            alias_specs=[("read_a", None), ("existing_idx", True)],
            target_index="new_v2",
            require_v2_fields=True,
        )
    assert dual_split.swap_actions == []

    # ensure_v2_additive_mapping guards
    with pytest.raises(es_mod.IndexConfigError):
        await es_mod.ensure_v2_additive_mapping(
            SimpleNamespace(indices=_GuardIndices(target_exists=False)), "missing"
        )
    with pytest.raises(es_mod.IndexConfigError):
        await es_mod.ensure_v2_additive_mapping(
            SimpleNamespace(
                indices=_GuardIndices(target_exists=True, has_v2=False, second_bad=True)
            ),
            "new_v2",
        )
    with pytest.raises(RuntimeError):
        await es_mod.ensure_v2_additive_mapping(
            SimpleNamespace(indices=_GuardIndices(target_exists=True, has_v2=False, ack=False)),
            "new_v2",
        )
    with pytest.raises(RuntimeError):
        await es_mod.ensure_v2_additive_mapping(
            SimpleNamespace(
                indices=_GuardIndices(target_exists=True, has_v2=False, readback_missing=True)
            ),
            "new_v2",
        )

    # 3. recreate_knowledge_index refuses aliases (I3) — both read-only and write-only
    monkeypatch.setattr(settings, "ELASTICSEARCH_READ_ALIAS", "read_a")
    monkeypatch.setattr(settings, "ELASTICSEARCH_WRITE_ALIAS", "")
    assert await es_mod.recreate_knowledge_index(confirm=True) is False
    monkeypatch.setattr(settings, "ELASTICSEARCH_READ_ALIAS", "")
    monkeypatch.setattr(settings, "ELASTICSEARCH_WRITE_ALIAS", "write_a")
    assert await es_mod.recreate_knowledge_index(confirm=True) is False
    monkeypatch.setattr(settings, "ELASTICSEARCH_WRITE_ALIAS", "")
    monkeypatch.setattr(settings, "ELASTICSEARCH_INDEX_NAME", "alias_target")
    monkeypatch.setattr(
        es_mod, "get_elasticsearch", lambda: _async_val(SimpleNamespace(indices=_GuardIndices()))
    )
    assert await es_mod.recreate_knowledge_index(confirm=True) is False

    # 4. migrate_es_v2_index backfill_v2_fields + blue-green CLI guards (C1, I4, IMPORTANT-2/3)
    engine = create_async_engine("sqlite+aiosqlite://", poolclass=StaticPool)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with maker() as s:
            s.add(Organization(id=1, name="mig-org", owner_id=7))
            s.add(
                User(
                    id=7,
                    username="mig-u",
                    email="mig@example.invalid",
                    hashed_password="x",
                    organization_id=1,
                )
            )
            s.add(
                Document(
                    id="doc-a",
                    filename="a.txt",
                    title="a",
                    file_path="1/a.txt",
                    file_size=1,
                    file_type=DocumentType.TXT,
                    status=DocumentStatus.INDEXED,
                    organization_id=1,
                    uploaded_by=7,
                    knowledge_base_id="kb-1",
                    visibility=DocumentVisibility.ORGANIZATION,
                )
            )
            s.add(
                Document(
                    id="doc-b",
                    filename="b.txt",
                    title="b",
                    file_path="1/b.txt",
                    file_size=1,
                    file_type=DocumentType.TXT,
                    status=DocumentStatus.INDEXED,
                    organization_id=1,
                    uploaded_by=7,
                    knowledge_base_id=None,
                    visibility=DocumentVisibility.PRIVATE,
                )
            )
            s.add(DocumentAcl(id="acl-1", document_id="doc-b", subject_type="user", subject_id=42))
            s.add(DocumentAcl(id="acl-2", document_id="doc-b", subject_type="group", subject_id=99))
            await s.commit()

        session_opens = 0

        def _counted_factory():
            nonlocal session_opens
            session_opens += 1
            return maker()

        updates: list[dict] = []
        refreshes: list[str] = []

        class _MigIndices:
            def __init__(self):
                self.created: list[str] = []
                self.swap_actions: list[list[dict]] = []

            async def refresh(self, index=None):
                refreshes.append(index)

            async def exists(self, index=None):
                return index == "new_v2"

            async def exists_alias(self, name=None):
                return False

            async def create(self, index=None, mappings=None, settings=None):
                self.created.append(index)

            async def get_mapping(self, index=None):
                return {
                    index: {
                        "mappings": {
                            "_meta": {"embedding_model": "same-model", "vector_dimension": 1024},
                            "properties": {
                                "embedding": {"dims": 1024},
                                "knowledge_base_id": {"type": "keyword"},
                                "acl_principals": {"type": "keyword"},
                            },
                        }
                    }
                }

            async def update_aliases(self, actions=None):
                self.swap_actions.append(actions)
                return {"acknowledged": True}

        class _MigClient:
            def __init__(self, conflict=0, doc_count=10):
                self.indices = _MigIndices()
                self._conflict = conflict
                self._doc_count = doc_count

            async def count(self, index=None):
                return {"count": self._doc_count}

            async def update_by_query(self, **kw):
                updates.append(kw)
                return {
                    "updated": 2,
                    "failures": [],
                    "timed_out": False,
                    "version_conflicts": self._conflict,
                }

        stats = await mig_mod.backfill_v2_fields(
            _MigClient(), "idx_v2", batch_size=1, session_factory=_counted_factory
        )
        assert stats == {"documents": 2, "chunks_updated": 4}
        assert refreshes == ["idx_v2"]
        # One fresh short-lived DB session per batch + trailing empty check (IMPORTANT-2)
        assert session_opens == 3
        assert all(u["conflicts"] == "abort" for u in updates)
        assert all(u["refresh"] is False for u in updates)
        by_doc = {}
        for u in updates:
            flt = u["query"]["bool"]["filter"]
            assert {"term": {"organization_id": "1"}} in flt
            doc_term = next(
                item["term"]["document_id"] for item in flt if "document_id" in item["term"]
            )
            by_doc[doc_term] = u["script"]["params"]
        assert by_doc["doc-a"] == {"kb_id": "kb-1", "acl_principals": ["org:1"]}
        assert by_doc["doc-b"] == {"kb_id": None, "acl_principals": ["user:42", "user:7"]}

        with pytest.raises(RuntimeError, match="version_conflicts"):
            await mig_mod.backfill_v2_fields(
                _MigClient(conflict=1), "idx_v2", batch_size=10, session_factory=maker
            )

        # CLI refuses swapping live read alias onto newly created empty index (non-existent target!)
        empty_cli = _MigClient()
        assert (
            await mig_mod.run_cli(
                [
                    "--mode",
                    "blue-green",
                    "--target-index",
                    "brand_new_v2",
                    "--swap-read",
                    "--read-alias",
                    "read_a",
                ],
                client=empty_cli,
            )
            == 1
        )
        assert empty_cli.indices.created == []
        assert empty_cli.indices.swap_actions == []

        # CLI refuses --skip-create read swap onto empty index (count == 0) without --allow-empty-swap
        zero_cli = _MigClient(doc_count=0)
        assert (
            await mig_mod.run_cli(
                [
                    "--mode",
                    "blue-green",
                    "--target-index",
                    "new_v2",
                    "--skip-create",
                    "--swap-read",
                    "--read-alias",
                    "read_a",
                ],
                client=zero_cli,
            )
            == 1
        )
        assert zero_cli.indices.swap_actions == []

        # CLI allows explicit --allow-empty-swap on empty index
        allow_cli = _MigClient(doc_count=0)
        assert (
            await mig_mod.run_cli(
                [
                    "--mode",
                    "blue-green",
                    "--target-index",
                    "new_v2",
                    "--skip-create",
                    "--allow-empty-swap",
                    "--swap-read",
                    "--read-alias",
                    "read_a",
                ],
                client=allow_cli,
            )
            == 0
        )
        assert len(allow_cli.indices.swap_actions) == 1

        # CLI swaps read + write aliases atomically in ONE update_aliases call
        dual_cli = _MigClient(doc_count=5)
        assert (
            await mig_mod.run_cli(
                [
                    "--mode",
                    "blue-green",
                    "--target-index",
                    "new_v2",
                    "--skip-create",
                    "--swap-read",
                    "--swap-write",
                    "--read-alias",
                    "read_a",
                    "--write-alias",
                    "write_a",
                ],
                client=dual_cli,
            )
            == 0
        )
        assert len(dual_cli.indices.swap_actions) == 1
        assert dual_cli.indices.swap_actions[0] == [
            {"add": {"index": "new_v2", "alias": "read_a"}},
            {"add": {"index": "new_v2", "alias": "write_a", "is_write_index": True}},
        ]

        # CLI refuses swap without explicit alias when env aliases are empty
        monkeypatch.setattr(settings, "ELASTICSEARCH_READ_ALIAS", "")
        assert (
            await mig_mod.run_cli(
                [
                    "--mode",
                    "blue-green",
                    "--target-index",
                    "new_v2",
                    "--skip-create",
                    "--swap-read",
                ],
                client=_MigClient(),
            )
            == 1
        )
        # CLI additive mode works cleanly on an existing v2 index
        assert (
            await mig_mod.run_cli(
                ["--mode", "additive", "--index", "new_v2"],
                client=_MigClient(),
            )
            == 0
        )
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_es_v2_helpers_unwrap_object_api_response(monkeypatch):
    """Real elastic_transport.ObjectApiResponse is not a dict/Mapping subclass; all ES v2 helpers must unwrap .body."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, MagicMock

    from elastic_transport import ApiResponseMeta, ObjectApiResponse

    from app.api.v1.endpoints import monitoring as monitoring_mod
    from app.core import elasticsearch as es_mod
    from app.services.document_status import require_update_by_query_response

    meta = ApiResponseMeta(200, "1.1", {}, 0.0, None)
    monkeypatch.setattr(settings, "VECTOR_DIMENSION", 1024)
    monkeypatch.setattr(es_mod, "resolve_embedding_model", lambda: "same-model")

    # 1. _extract_mapping_entries & _validate_index_mapping (concrete + alias-backed ObjectApiResponse)
    direct_resp = ObjectApiResponse(
        {
            "docmind_eval": {
                "mappings": {
                    "_meta": {"embedding_model": "same-model", "vector_dimension": 1024},
                    "properties": {"embedding": {"dims": 1024}},
                }
            }
        },
        meta,
    )
    assert not isinstance(direct_resp, dict)
    assert [k for k, _ in es_mod._extract_mapping_entries(direct_resp, "docmind_eval")] == [
        "docmind_eval"
    ]
    alias_resp = ObjectApiResponse(
        {
            "backing_v2": {
                "mappings": {
                    "_meta": {"embedding_model": "same-model", "vector_dimension": 1024},
                    "properties": {"embedding": {"dims": 1024}},
                }
            }
        },
        meta,
    )
    assert [k for k, _ in es_mod._extract_mapping_entries(alias_resp, "read_alias")] == [
        "backing_v2"
    ]

    class _ObjIndices:
        def __init__(self):
            self.added = False
            self.swap_actions: list[list[dict]] = []

        async def exists(self, index=None):
            return index in ("docmind_eval", "new_v2")

        async def exists_alias(self, name=None):
            return name == "read_a"

        async def get_alias(self, name=None):
            return ObjectApiResponse({"old_v1": {"aliases": {name: {}}}}, meta)

        async def get_mapping(self, index=None):
            if index == "read_a":
                return alias_resp
            props = {"embedding": {"dims": 1024}}
            if self.added or index == "new_v2":
                props["knowledge_base_id"] = {"type": "keyword"}
                props["acl_principals"] = {"type": "keyword"}
            return ObjectApiResponse(
                {
                    index: {
                        "mappings": {
                            "_meta": {"embedding_model": "same-model", "vector_dimension": 1024},
                            "properties": props,
                        }
                    }
                },
                meta,
            )

        async def put_mapping(self, index=None, properties=None):
            self.added = True
            return ObjectApiResponse({"acknowledged": True}, meta)

        async def update_aliases(self, actions=None):
            self.swap_actions.append(actions)
            return ObjectApiResponse({"acknowledged": True}, meta)

    obj_indices = _ObjIndices()
    obj_client = SimpleNamespace(indices=obj_indices)
    await es_mod._validate_index_mapping(obj_client, "read_a")

    # 2. ensure_v2_additive_mapping with ObjectApiResponse get_mapping + put_mapping
    added = await es_mod.ensure_v2_additive_mapping(obj_client, "docmind_eval")
    assert added == ["acl_principals", "knowledge_base_id"]

    # 3. atomic_swap_aliases with ObjectApiResponse get_mapping + get_alias + update_aliases
    swap_res = await es_mod.atomic_swap_aliases(
        obj_client,
        alias_specs=[("read_a", None)],
        target_index="new_v2",
        require_v2_fields=True,
    )
    assert swap_res["swaps"][0]["removed_indices"] == ["old_v1"]
    assert obj_indices.swap_actions == [
        [
            {"remove": {"index": "old_v1", "alias": "read_a"}},
            {"add": {"index": "new_v2", "alias": "read_a"}},
        ]
    ]

    # 4. require_update_by_query_response with ObjectApiResponse
    ubq_resp = ObjectApiResponse(
        {"updated": 4, "failures": [], "timed_out": False, "version_conflicts": 0}, meta
    )
    assert require_update_by_query_response(ubq_resp, context="obj-ubq") == 4

    # 5. monitoring.get_monitoring_dashboard unwraps ObjectApiResponse indices.stats
    fake_es = SimpleNamespace(
        cluster=SimpleNamespace(
            health=AsyncMock(return_value=ObjectApiResponse({"status": "green"}, meta))
        ),
        indices=SimpleNamespace(
            stats=AsyncMock(
                return_value=ObjectApiResponse(
                    {
                        "indices": {
                            "backing_v2": {"total": {"store": {"size_in_bytes": 2 * 1024 * 1024}}}
                        }
                    },
                    meta,
                )
            )
        ),
    )
    fake_scalar = MagicMock()
    fake_scalar.scalar.return_value = 3
    fake_db = AsyncMock()
    fake_db.execute = AsyncMock(return_value=fake_scalar)
    monkeypatch.setattr(settings, "ELASTICSEARCH_READ_ALIAS", "read_a")
    monkeypatch.setattr(monitoring_mod, "get_elasticsearch", AsyncMock(return_value=fake_es))
    monkeypatch.setattr(
        monitoring_mod.metrics_collector,
        "get_stats",
        AsyncMock(
            return_value={
                "active_connections": 0,
                "request_count": 0,
                "error_count": 0,
                "response_time": 0.0,
                "error_rate_percent": 0.0,
                "p95_response_time_ms": 0.0,
                "p99_response_time_ms": 0.0,
            }
        ),
    )
    monkeypatch.setattr(
        monitoring_mod.system_metrics_sampler, "get_history", AsyncMock(return_value=[])
    )
    dash = await monitoring_mod.get_monitoring_dashboard(db=fake_db)
    assert dash["current"]["application"]["elasticsearch_health"] == "green"
    assert dash["current"]["knowledge_base"]["index_size_mb"] == 2.0


async def _async_val(value):
    return value

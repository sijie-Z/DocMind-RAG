"""批次四十九 · viewer 维度精确缓存的安全矩阵与回退。

覆盖：
- viewer A 写入的结果不能被 viewer B 命中；
- 跨组织隔离；
- ACL 指纹 / acl_generation 变化后旧键不可命中；
- Redis 键不含明文组织/用户/文档/知识库 id 与查询；
- 缓存服务异常时检索照常返回（内存回退 + pipeline 不抛）；
- pipeline 层 viewer 缓存命中跳过检索、指纹变化后重新检索。
"""

from __future__ import annotations

import fnmatch
import uuid
from datetime import datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.rag.cache import RetrievalCache, _org_cache_token
from app.rag.pipeline import RAGPipeline


class _FakeRedis:
    def __init__(self) -> None:
        self.values: dict[str, str] = {}

    async def get(self, key: str):
        return self.values.get(key)

    async def setex(self, key: str, _ttl: int, value: str) -> None:
        self.values[key] = value

    async def incr(self, key: str) -> int:
        value = int(self.values.get(key, "0")) + 1
        self.values[key] = str(value)
        return value

    async def scan_iter(self, match: str = "*", count: int = 100):
        for key in list(self.values):
            if fnmatch.fnmatch(key, match):
                yield key

    async def delete(self, key: str) -> None:
        self.values.pop(key, None)


class _BrokenRedis:
    async def get(self, key: str):
        raise ConnectionError("redis down")

    async def setex(self, key: str, _ttl: int, value: str) -> None:
        raise ConnectionError("redis down")

    async def scan_iter(self, match: str = "*", count: int = 100):
        raise ConnectionError("redis down")
        yield  # pragma: no cover


DATA = [
    {
        "_id": "chunk-1",
        "_score": 1.0,
        "_source": {
            "content": "私有资料",
            "original_text": "私有资料",
            "text_provenance": "parser_original",
        },
    }
]


def _key(**overrides):
    base = {
        "query": "重复查询",
        "organization_id": 7,
        "top_k": 5,
        "viewer_user_id": 11,
        "viewer_acl_fingerprint": "fp-viewer-11",
        "acl_generation": 3,
        "document_ids": ["doc-a"],
        "metadata_filters": {"dept": ["legal"]},
        "knowledge_base_id": "kb-9",
    }
    base.update(overrides)
    return RetrievalCache()._key(**base)


class TestKeyIsolation:
    def test_same_request_is_deterministic_and_normalized(self):
        assert RetrievalCache()._key("Hello   World", 7, 5) == RetrievalCache()._key(
            "hello world", 7, 5
        )

    def test_every_scope_dimension_changes_the_key(self):
        baseline = _key()
        variants = [
            _key(query="另一个查询"),
            _key(organization_id=8),
            _key(top_k=10),
            _key(viewer_user_id=12, viewer_acl_fingerprint=None),
            _key(viewer_acl_fingerprint="fp-viewer-12"),
            _key(acl_generation=4),
            _key(document_ids=["doc-b"]),
            _key(metadata_filters={"dept": ["hr"]}),
            _key(metadata_filters={"dept": ["legal"], "level": ["secret"]}),
            _key(knowledge_base_id="kb-10"),
            _key(search_mode="vector"),
        ]
        assert len({baseline, *variants}) == len(variants) + 1, "任一检索维度都必须分域"

    def test_redis_key_contains_no_plaintext_ids_or_query(self):
        key = _key()
        assert key.startswith("rag:cache:v4:")
        for secret in ("重复查询", "org=7", ":11", "doc-a", "kb-9", "legal"):
            assert secret not in key, f"Redis 键不得包含明文 {secret!r}"
        assert _org_cache_token(7) in key, "组织令牌用于前缀清理，但本身是哈希"

    @pytest.mark.asyncio
    async def test_legacy_v3_keys_are_never_read(self, monkeypatch):
        fake = _FakeRedis()
        monkeypatch.setattr("app.rag.cache._get_redis", lambda: fake)
        fake.values["rag:cache:org=7|topk=5|prov=v3|prov_mode=compat|q=重复查询"] = "[]"
        assert (
            await RetrievalCache().get("重复查询", 7, 5, viewer_user_id=11, acl_generation=0)
            is None
        )


class TestCrossViewerAndOrg:
    @pytest.mark.asyncio
    async def test_viewer_a_result_never_hits_for_viewer_b(self, monkeypatch):
        fake = _FakeRedis()
        monkeypatch.setattr("app.rag.cache._get_redis", lambda: fake)
        cache = RetrievalCache()
        await cache.set(
            "同一问题",
            7,
            5,
            DATA,
            viewer_user_id=11,
            viewer_acl_fingerprint="fp-A",
            acl_generation=1,
        )
        assert (
            await cache.get(
                "同一问题",
                7,
                5,
                viewer_user_id=11,
                viewer_acl_fingerprint="fp-A",
                acl_generation=1,
            )
            == DATA
        )
        assert (
            await cache.get(
                "同一问题",
                7,
                5,
                viewer_user_id=12,
                viewer_acl_fingerprint="fp-B",
                acl_generation=1,
            )
            is None
        )

    @pytest.mark.asyncio
    async def test_cross_org_isolation(self, monkeypatch):
        fake = _FakeRedis()
        monkeypatch.setattr("app.rag.cache._get_redis", lambda: fake)
        cache = RetrievalCache()
        await cache.set(
            "q", 1, 5, DATA, viewer_user_id=11, viewer_acl_fingerprint="fp", acl_generation=0
        )
        assert (
            await cache.get(
                "q", 2, 5, viewer_user_id=11, viewer_acl_fingerprint="fp", acl_generation=0
            )
            is None
        )

    @pytest.mark.asyncio
    async def test_acl_generation_bump_invalidates_old_key(self, monkeypatch):
        fake = _FakeRedis()
        monkeypatch.setattr("app.rag.cache._get_redis", lambda: fake)
        cache = RetrievalCache()
        await cache.set(
            "q", 1, 5, DATA, viewer_user_id=11, viewer_acl_fingerprint="fp", acl_generation=0
        )
        assert (
            await cache.get(
                "q", 1, 5, viewer_user_id=11, viewer_acl_fingerprint="fp", acl_generation=1
            )
            is None
        )

    @pytest.mark.asyncio
    async def test_clear_all_for_org_bumps_generation_and_clears(self, monkeypatch):
        from app.rag import cache as cache_module

        fake = _FakeRedis()
        monkeypatch.setattr(cache_module, "_get_redis", lambda: fake)
        monkeypatch.setattr(cache_module, "_ACL_GENERATION_LOCAL", {})
        cache = RetrievalCache()
        await cache.set(
            "q", 1, 5, DATA, viewer_user_id=11, viewer_acl_fingerprint="fp", acl_generation=0
        )
        generation = await cache_module.clear_all_for_org(1)
        assert generation >= 1
        assert not any(key.startswith("rag:cache:v4:") for key in fake.values)
        assert fake.values.get("rag:acl_gen:1") == "1"
        assert (
            await cache.get(
                "q", 1, 5, viewer_user_id=11, viewer_acl_fingerprint="fp", acl_generation=0
            )
            is None
        )


class _BoomCache:
    async def get(self, *args, **kwargs):
        raise RuntimeError("cache backend exploded")

    async def set(self, *args, **kwargs):
        raise RuntimeError("cache backend exploded")


class TestCacheFailureFallback:
    @pytest.mark.asyncio
    async def test_redis_failure_falls_back_to_memory_without_raising(self, monkeypatch):
        monkeypatch.setattr("app.rag.cache._get_redis", lambda: _BrokenRedis())
        cache = RetrievalCache()
        await cache.set("故障回退查询", 1, 5, DATA)
        assert await cache.get("故障回退查询", 1, 5) == DATA

    @pytest.mark.asyncio
    async def test_pipeline_survives_cache_get_and_set_exceptions(self, monkeypatch):
        """缓存实现整体异常时，检索结果照常返回（读=miss、写=忽略）。"""
        retrieve = AsyncMock(
            return_value=(
                [
                    {
                        "chunk_id": "c1",
                        "content": "资料",
                        "original_text": "资料",
                        "text_provenance": "parser_original",
                        "filename": "a.pdf",
                        "score": 0.9,
                        "document_id": "d1",
                    }
                ],
                [],
                None,
                [],
            )
        )
        pipeline = _make_viewer_pipeline(retrieve)
        pipeline.cache = _BoomCache()

        with _patch_rerank():
            results, _ = await pipeline.search_knowledge_base("缓存爆炸查询", 1, top_k=5)

        assert [doc["chunk_id"] for doc in results] == ["c1"]
        assert retrieve.await_count == 1


class _FakeResult:
    def __init__(self, row):
        self._row = row

    def first(self):
        return self._row


class _FakeGrantsResult:
    def __init__(self, rows):
        self._rows = rows

    def all(self):
        return self._rows


class _FakeSession:
    def __init__(self, row, grants=None):
        self.row = row
        self.grants = list(grants or [])

    async def execute(self, stmt):
        # Two fingerprint queries: users (role/superuser) and document_acl grants.
        if "document_acl" in str(stmt).lower():
            return _FakeGrantsResult(self.grants)
        return _FakeResult(self.row)


class TestViewerFingerprintMemo:
    @pytest.mark.asyncio
    async def test_memo_is_viewer_and_generation_scoped(self, monkeypatch):
        from app.services.document_acl import viewer_acl_fingerprint

        fake = _FakeRedis()
        monkeypatch.setattr("app.rag.cache._get_redis", lambda: fake)
        monkeypatch.setattr("app.rag.cache.settings.RAG_CACHE_ACL_FP_TTL_SECONDS", 10)

        grants = [("doc-a", datetime(2026, 1, 1)), ("doc-b", datetime(2026, 1, 2))]
        session = _FakeSession(("admin", False), grants)
        fp_admin = await viewer_acl_fingerprint(session, 7, 11, 0)

        # 同一代次/同一 viewer：memo 命中（DB 行已变也不重算）。
        session.row = ("user", False)
        assert await viewer_acl_fingerprint(session, 7, 11, 0) == fp_admin

        # 代次 bump：旧 memo 键不可达，重新计算并反映新角色。
        fp_after_bump = await viewer_acl_fingerprint(session, 7, 11, 1)
        assert fp_after_bump != fp_admin

        # 跨 viewer：指纹不同且 memo 键不同。
        fp_other_viewer = await viewer_acl_fingerprint(session, 7, 12, 0)
        assert fp_other_viewer != fp_admin

        memo_keys = [key for key in fake.values if key.startswith("rag:acl_fp:")]
        assert len(memo_keys) == 3
        for key in memo_keys:
            for secret in ("org=7", ":11:", ":12:", "viewer:11", "viewer:12"):
                assert secret not in key, f"指纹 memo 键不得含明文身份：{key}"

    @pytest.mark.asyncio
    async def test_same_count_and_max_but_swapped_grant_ids_differ(self, monkeypatch):
        """M06-follow-up：count+max 无法区分「撤 A 同时授 B」；集合摘要必须能。

        同一个 created_at、同为 1 条授权，只换 document_id → 指纹必须不同。
        若回退到 grant_count + MAX(created_at) 口径，本用例 RED。
        """
        from app.services.document_acl import viewer_acl_fingerprint

        monkeypatch.setattr("app.rag.cache._get_redis", lambda: _FakeRedis())
        monkeypatch.setattr("app.rag.cache.settings.RAG_CACHE_ACL_FP_TTL_SECONDS", 0)
        stamp = datetime(2026, 1, 1, 0, 0, 0)

        fp_a = await viewer_acl_fingerprint(
            _FakeSession(("user", False), [("doc-A", stamp)]), 7, 11, 0
        )
        fp_b = await viewer_acl_fingerprint(
            _FakeSession(("user", False), [("doc-B", stamp)]), 7, 11, 0
        )
        assert fp_a != fp_b, "同数量/同时间戳的授权互换必须改变指纹"

        # 集合摘要还必须与顺序无关（数据库返回顺序不应影响指纹）。
        fp_ab = await viewer_acl_fingerprint(
            _FakeSession(("user", False), [("doc-A", stamp), ("doc-B", stamp)]), 7, 11, 0
        )
        fp_ba = await viewer_acl_fingerprint(
            _FakeSession(("user", False), [("doc-B", stamp), ("doc-A", stamp)]), 7, 11, 0
        )
        assert fp_ab == fp_ba

    @pytest.mark.asyncio
    async def test_memo_failure_falls_back_to_db(self, monkeypatch):
        from app.services.document_acl import viewer_acl_fingerprint

        monkeypatch.setattr("app.rag.cache._get_redis", lambda: _BrokenRedis())
        fp = await viewer_acl_fingerprint(_FakeSession(("user", False), []), 7, 11, 0)
        assert len(fp) == 40


def _patch_rerank():
    return patch(
        "app.rag.pipeline.rerank",
        new=AsyncMock(
            side_effect=lambda query, docs, client=None, **kwargs: (
                docs,
                {"status": "disabled", "path": "noop", "reason": "test_stub"},
            )
        ),
    )


def _make_viewer_pipeline(retrieve: AsyncMock) -> RAGPipeline:
    pipeline = RAGPipeline()
    pipeline.retriever = MagicMock()
    pipeline.retriever.get_embedding = AsyncMock(return_value=[])
    pipeline.retriever.retrieve = retrieve
    pipeline.cache = RetrievalCache()
    pipeline.semantic_cache = MagicMock()
    pipeline.semantic_cache.enabled = False
    return pipeline


class _DummySession:
    async def __aenter__(self):
        return object()

    async def __aexit__(self, *args):
        return False


def _wire_viewer_fingerprint(monkeypatch, holder: dict, generation: dict):
    async def _fingerprint(_session, _org, _viewer, _generation):
        return holder["value"]

    async def _generation(_org):
        return generation["value"]

    async def _blocked(_session, _org, _viewer):
        return []

    monkeypatch.setattr("app.services.document_acl.viewer_acl_fingerprint", _fingerprint)
    monkeypatch.setattr("app.services.document_acl.get_blocked_document_ids", _blocked)
    monkeypatch.setattr("app.rag.cache.acl_generation", _generation)
    monkeypatch.setattr("app.core.database.AsyncSessionLocal", lambda: _DummySession())
    monkeypatch.setattr("app.rag.cache.settings.RAG_CACHE_VIEWER_SCOPED_ENABLED", True)
    monkeypatch.setattr("app.rag.cache._get_redis", lambda: None)


class TestPipelineViewerCache:
    @pytest.mark.asyncio
    async def test_viewer_hit_skips_retrieval_and_fingerprint_change_retrieves(self, monkeypatch):
        fingerprint = {"value": "fp-A"}
        generation = {"value": 0}
        _wire_viewer_fingerprint(monkeypatch, fingerprint, generation)
        retrieve = AsyncMock(
            return_value=(
                [
                    {
                        "chunk_id": "c1",
                        "content": "资料",
                        "original_text": "资料",
                        "text_provenance": "parser_original",
                        "filename": "a.pdf",
                        "score": 0.9,
                        "document_id": "d1",
                    }
                ],
                [],
                None,
                [],
            )
        )
        pipeline = _make_viewer_pipeline(retrieve)

        with _patch_rerank():
            first, _ = await pipeline.search_knowledge_base(
                "viewer 缓存问题", 1, top_k=5, viewer_user_id=11
            )
            second, debug = await pipeline.search_knowledge_base(
                "viewer 缓存问题", 1, top_k=5, viewer_user_id=11, debug=True
            )
            assert retrieve.await_count == 1, "同 viewer 重复查询必须命中缓存"
            assert debug is not None and debug.get("cache_hit") is True

            # ACL 指纹变化（授权/角色/直接 DB 变更）→ 旧键失效，重新检索。
            fingerprint["value"] = "fp-B"
            await pipeline.search_knowledge_base("viewer 缓存问题", 1, top_k=5, viewer_user_id=11)

        assert first and retrieve.await_count == 2

    @pytest.mark.asyncio
    async def test_acl_generation_bump_invalidates_pipeline_cache(self, monkeypatch):
        fingerprint = {"value": "fp-A"}
        generation = {"value": 0}
        _wire_viewer_fingerprint(monkeypatch, fingerprint, generation)
        retrieve = AsyncMock(
            return_value=(
                [
                    {
                        "chunk_id": "c1",
                        "content": "资料",
                        "original_text": "资料",
                        "text_provenance": "parser_original",
                        "filename": "a.pdf",
                        "score": 0.9,
                        "document_id": "d1",
                    }
                ],
                [],
                None,
                [],
            )
        )
        pipeline = _make_viewer_pipeline(retrieve)

        with _patch_rerank():
            await pipeline.search_knowledge_base("代次查询", 1, top_k=5, viewer_user_id=11)
            generation["value"] = 1
            await pipeline.search_knowledge_base("代次查询", 1, top_k=5, viewer_user_id=11)

        assert retrieve.await_count == 2, "acl_generation 变化必须使旧缓存不可达"

    @pytest.mark.asyncio
    async def test_different_viewer_never_shares_pipeline_cache(self, monkeypatch):
        fingerprint = {"value": "fp-A"}
        generation = {"value": 0}
        _wire_viewer_fingerprint(monkeypatch, fingerprint, generation)
        retrieve = AsyncMock(
            return_value=(
                [
                    {
                        "chunk_id": "c1",
                        "content": "资料",
                        "original_text": "资料",
                        "text_provenance": "parser_original",
                        "filename": "a.pdf",
                        "score": 0.9,
                        "document_id": "d1",
                    }
                ],
                [],
                None,
                [],
            )
        )
        pipeline = _make_viewer_pipeline(retrieve)

        with _patch_rerank():
            await pipeline.search_knowledge_base("跨 viewer", 1, top_k=5, viewer_user_id=11)
            fingerprint["value"] = "fp-B"
            await pipeline.search_knowledge_base("跨 viewer", 1, top_k=5, viewer_user_id=12)

        assert retrieve.await_count == 2, "不同 viewer 的结果绝不可互相命中"

    @pytest.mark.asyncio
    async def test_fingerprint_failure_disables_viewer_cache(self, monkeypatch):
        """M06 变异守卫：指纹计算抛错必须 fail-closed（本次禁用缓存）。

        去掉 `viewer_cache_enabled = False` 后，viewer 缓存会继续读写：
        第一次写缓存、第二次命中，retrieve 只调用 1 次 → 本用例 RED。
        """

        async def _boom(*args, **kwargs):
            raise RuntimeError("ACL fingerprint backend down")

        async def _generation(_org):
            return 0

        async def _blocked(_session, _org, _viewer):
            return []

        monkeypatch.setattr("app.services.document_acl.viewer_acl_fingerprint", _boom)
        monkeypatch.setattr("app.services.document_acl.get_blocked_document_ids", _blocked)
        monkeypatch.setattr("app.rag.cache.acl_generation", _generation)
        monkeypatch.setattr("app.core.database.AsyncSessionLocal", lambda: _DummySession())
        monkeypatch.setattr("app.rag.cache._get_redis", lambda: None)
        monkeypatch.setattr("app.rag.cache.settings.RAG_CACHE_VIEWER_SCOPED_ENABLED", True)

        retrieve = AsyncMock(
            return_value=(
                [
                    {
                        "chunk_id": "c1",
                        "content": "资料",
                        "original_text": "资料",
                        "text_provenance": "parser_original",
                        "filename": "a.pdf",
                        "score": 0.9,
                        "document_id": "d1",
                    }
                ],
                [],
                None,
                [],
            )
        )
        pipeline = _make_viewer_pipeline(retrieve)
        query = f"指纹失败查询-{uuid.uuid4().hex}"

        with _patch_rerank():
            first, _ = await pipeline.search_knowledge_base(query, 1, top_k=5, viewer_user_id=11)
            second, _ = await pipeline.search_knowledge_base(query, 1, top_k=5, viewer_user_id=11)

        assert first and second
        assert retrieve.await_count == 2, (
            "指纹失败后必须禁用 viewer 缓存：第二次仍要真实检索（变异去掉 "
            "viewer_cache_enabled=False 时这里为 1）"
        )
        assert await pipeline.cache.get(query, 1, 5, viewer_user_id=11, acl_generation=0) is None, (
            "指纹失败时不得写入 viewer 缓存"
        )

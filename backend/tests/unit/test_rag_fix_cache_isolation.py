"""R4/R5 回归测试：缓存命名空间隔离与共享实例失效。

R4：检索缓存（answer="") 与问答缓存共用命名空间时，用户中断流式回答后留下的
answer="" 条目会被下一个相似问题命中，返回空助手消息。
R5：doc_processor/knowledge_service/knowledge.py 以 `RetrievalCache()` 新建实例调用
clear_for_org，清的是自己的空 _memory，而 pipeline 单例的内存缓存不受影响。
"""

import fnmatch
import json

import pytest

from app.rag.cache import RetrievalCache, SemanticCache


class _FakeRedis:
    """最小内存 Redis 替身（覆盖语义缓存与精确缓存的 Redis 分支）。"""

    def __init__(self):
        self.values: dict[str, str] = {}
        self.members: dict[str, dict[str, int]] = {}
        self.expires: dict[str, int] = {}

    def pipeline(self):
        return self

    def setex(self, key: str, _ttl: int, value: str) -> None:
        self.values[key] = value

    def zadd(self, key: str, mapping: dict[str, int]) -> None:
        self.members.setdefault(key, {}).update(mapping)

    def expire(self, key: str, ttl: int) -> None:
        self.expires[key] = ttl

    async def execute(self) -> list:
        return []

    async def get(self, key: str) -> str | None:
        return self.values.get(key)

    async def zrangebyscore(self, key: str, min_score: int, max_score: int) -> list[str]:
        return [
            member
            for member, score in self.members.get(key, {}).items()
            if min_score <= score <= max_score
        ]

    async def zrem(self, key: str, member: str) -> None:
        self.members.get(key, {}).pop(member, None)

    async def scan_iter(self, match: str = "*", count: int = 100):
        for key in list(self.values):
            if fnmatch.fnmatch(key, match):
                yield key

    async def delete(self, key: str) -> None:
        self.values.pop(key, None)
        self.members.pop(key, None)


class TestSemanticCacheNamespaceIsolation:
    @pytest.mark.asyncio
    async def test_retrieval_entry_with_empty_answer_not_visible_to_answer_cache(self, monkeypatch):
        fake = _FakeRedis()
        monkeypatch.setattr("app.rag.cache._get_redis", lambda: fake)
        # issue #195：语义缓存默认关闭，本用例验证的是命名空间隔离——显式开启。
        monkeypatch.setattr("app.rag.cache.settings.SEMANTIC_CACHE_RETRIEVAL_ENABLED", True)
        monkeypatch.setattr("app.rag.cache.settings.SEMANTIC_CACHE_ANSWER_ENABLED", True)
        embedding = [0.1, 0.2, 0.3, 0.4] * 8

        retrieval_cache = SemanticCache.for_retrieval()
        answer_cache = SemanticCache()

        # 检索阶段写入 answer="" 的条目（模拟 pipeline.search_knowledge_base）
        await retrieval_cache.set("查询", embedding, "", [{"text": "资料"}], organization_id=3)

        # 问答链路绝不能命中 answer 为空的条目（修复前这里会返回空回答）
        assert await answer_cache.get(embedding, organization_id=3, query="查询") is None
        # 检索链路仍能命中自己的缓存（缓存收益保留）
        hit = await retrieval_cache.get(embedding, organization_id=3, query="查询")
        assert hit is not None
        assert hit["sources"] == [{"text": "资料"}]

        # 反向：问答缓存的完整回答也不会流入检索缓存
        await answer_cache.set("查询", embedding, "完整回答", [{"text": "资料"}], organization_id=3)
        retrieval_hit = await retrieval_cache.get(embedding, organization_id=3, query="查询")
        assert retrieval_hit is not None
        assert retrieval_hit["answer"] == ""
        assert (await answer_cache.get(embedding, organization_id=3, query="查询"))[
            "answer"
        ] == "完整回答"

    def test_pipeline_uses_retrieval_namespace(self):
        from app.rag.pipeline import RAGPipeline

        pipeline = RAGPipeline()
        assert pipeline.semantic_cache.prefix == SemanticCache.for_retrieval().prefix
        assert pipeline.semantic_cache.prefix != SemanticCache().prefix
        assert pipeline.semantic_cache.index_key != SemanticCache().index_key

    @pytest.mark.asyncio
    async def test_v1_v2_exact_and_semantic_namespaces_are_not_read(self, monkeypatch):
        fake = _FakeRedis()
        monkeypatch.setattr("app.rag.cache._get_redis", lambda: fake)
        monkeypatch.setattr("app.rag.cache.settings.RAG_ENABLE_CACHE", True)
        monkeypatch.setattr("app.rag.cache.settings.SEMANTIC_CACHE_RETRIEVAL_ENABLED", True)
        monkeypatch.setattr("app.rag.cache.settings.SEMANTIC_CACHE_ANSWER_ENABLED", True)

        old_query = "v1-only-query-20261027"
        old_exact_key = f"rag:cache:org=3|topk=5|q={old_query}"
        old_v2_exact_key = f"rag:cache:org=3|topk=5|prov=v2|q={old_query}"
        fake.values[old_exact_key] = json.dumps([{"text": "legacy mixed"}])
        fake.values[old_v2_exact_key] = json.dumps([{"text": "legacy mixed v2"}])
        assert await RetrievalCache().get(old_query, 3, 5) is None

        embedding = [0.1] * 32
        answer_cache = SemanticCache()
        retrieval_cache = SemanticCache.for_retrieval()
        old_keys = {old_exact_key, old_v2_exact_key}
        for cache, prefix, index_key in (
            (answer_cache, "rag:sem:", "rag:semantic_index"),
            (answer_cache, "rag:sem:v2:", "rag:semantic_index:v2"),
            (retrieval_cache, "rag:sem:retrieval:", "rag:semantic_index:retrieval"),
            (retrieval_cache, "rag:sem:retrieval:v2:", "rag:semantic_index:retrieval:v2"),
        ):
            old_key = f"{prefix}org:3:{cache._hash_key(embedding)}"
            old_keys.add(old_key)
            fake.values[old_key] = json.dumps(
                {
                    "query": "查询",
                    "embedding": embedding,
                    "answer": "legacy answer",
                    "sources": [{"text": "legacy mixed"}],
                }
            )
            fake.members[f"{index_key}:3"] = {old_key: cache._quantize(embedding)}

        assert await answer_cache.get(embedding, organization_id=3, query="查询") is None
        assert await retrieval_cache.get(embedding, organization_id=3, query="查询") is None
        assert old_keys <= set(fake.values), "不得靠删除 v1 数据让隔离测试通过"

    @pytest.mark.asyncio
    async def test_clear_for_org_clears_retrieval_namespace_too(self, monkeypatch):
        """调用点仍以默认实例清理，检索命名空间也必须被清掉，否则文档更新后命中旧内容。"""
        fake = _FakeRedis()
        monkeypatch.setattr("app.rag.cache._get_redis", lambda: fake)
        # issue #195：语义缓存默认关闭，清空语义条目需先显式开启写入。
        monkeypatch.setattr("app.rag.cache.settings.SEMANTIC_CACHE_RETRIEVAL_ENABLED", True)
        embedding = [0.5] * 32

        retrieval_cache = SemanticCache.for_retrieval()
        await retrieval_cache.set("查询", embedding, "", [{"text": "旧资料"}], organization_id=5)
        assert await retrieval_cache.get(embedding, organization_id=5, query="查询") is not None

        await SemanticCache().clear_for_org(5)

        assert await retrieval_cache.get(embedding, organization_id=5, query="查询") is None
        assert not any("org:5:" in key for key in fake.values)


class TestSharedRetrievalCacheInvalidation:
    @pytest.mark.asyncio
    async def test_clear_for_org_from_new_instance_invalidates_shared_memory(self, monkeypatch):
        """Redis 不可用时，新建实例的 clear_for_org 必须清理到 pipeline 单例实际读写的内存缓存。"""
        monkeypatch.setattr("app.rag.cache._get_redis", lambda: None)

        serving = RetrievalCache()  # 模拟 pipeline 单例持有的实例
        await serving.set("缓存查询", 9, 5, [{"text": "旧内容"}])
        assert await serving.get("缓存查询", 9, 5) == [{"text": "旧内容"}]

        await RetrievalCache().clear_for_org(9)  # 调用点行为：每次新建实例

        assert await serving.get("缓存查询", 9, 5) is None

    @pytest.mark.asyncio
    async def test_clear_for_org_redis_branch_unchanged(self, monkeypatch):
        """Redis 可用时仍按前缀清理（v4 键为不透明哈希，不含明文查询/组织 id）。"""
        fake = _FakeRedis()
        monkeypatch.setattr("app.rag.cache._get_redis", lambda: fake)

        serving = RetrievalCache()
        await serving.set("缓存查询2", 9, 5, [{"text": "旧内容"}])
        v4_keys = [key for key in fake.values if key.startswith("rag:cache:v4:")]
        assert len(v4_keys) == 1
        assert "缓存查询2" not in v4_keys[0], "查询明文不得进入 Redis key"
        assert "org=9" not in v4_keys[0], "组织 id 不得明文进入 Redis key"

        await RetrievalCache().clear_for_org(9)

        assert not any(key.startswith("rag:cache:v4:") for key in fake.values)
        assert not any(key.startswith("rag:cache:org=9|") for key in fake.values)

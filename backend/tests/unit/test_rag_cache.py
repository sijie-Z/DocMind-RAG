"""Tests for RAG cache modules (RetrievalCache, SemanticCache)."""

import zlib

import pytest

from app.rag.cache import _KEY_DIGEST_DOMAIN, RetrievalCache, SemanticCache, _key_digest


def test_key_digest_is_a_domain_separated_debug_checksum():
    query = "敏感查询-debug-fingerprint"
    payload = query.encode()
    domain_seed = zlib.crc32(_KEY_DIGEST_DOMAIN)
    query_checksum = zlib.crc32(payload) & 0xFFFFFF
    domain_checksum = zlib.crc32(payload, domain_seed) & 0xFFFFFF
    expected = f"{query_checksum:06x}{domain_checksum:06x}"
    other_domain_checksum = zlib.crc32(payload, zlib.crc32(b"other-domain")) & 0xFFFFFF

    digest = _key_digest(query)
    assert digest == expected
    assert digest == _key_digest(query), "checksum 必须具有确定性"
    assert digest != f"{query_checksum:06x}{other_domain_checksum:06x}"
    assert len(digest) == 12
    assert query not in digest


class TestRetrievalCache:
    @pytest.mark.asyncio
    async def test_get_miss_returns_none(self):
        cache = RetrievalCache()
        result = await cache.get("nonexistent query", 1, 5)
        assert result is None

    @pytest.mark.asyncio
    async def test_set_and_get(self):
        cache = RetrievalCache()
        data = [{"_id": "doc1", "_score": 1.0, "_source": {"content": "test"}}]
        await cache.set("test query", 1, 5, data)
        result = await cache.get("test query", 1, 5)
        assert result is not None
        assert len(result) == 1
        assert result[0]["_id"] == "doc1"

    @pytest.mark.asyncio
    async def test_different_params_miss(self):
        cache = RetrievalCache()
        data = [{"_id": "doc1"}]
        await cache.set("query", 1, 5, data)
        result = await cache.get("query", 1, 10)  # different top_k
        assert result is None

    @pytest.mark.asyncio
    async def test_empty_result_cached(self):
        cache = RetrievalCache()
        await cache.set("empty query", 1, 5, [])
        result = await cache.get("empty query", 1, 5)
        assert result is not None
        assert result == []


class TestSemanticCacheQuantize:
    def test_quantize_returns_int(self):
        cache = SemanticCache()
        embedding = [0.1, 0.2, 0.3, -0.5, 0.9] * 20  # 100 dims
        result = cache._quantize(embedding)
        assert isinstance(result, int)

    def test_quantize_deterministic(self):
        cache = SemanticCache()
        embedding = [0.1, 0.2, 0.3] * 10
        a = cache._quantize(embedding)
        b = cache._quantize(embedding)
        assert a == b

    def test_quantize_empty_returns_zero(self):
        cache = SemanticCache()
        result = cache._quantize([])
        assert result == 0

    def test_quantize_positive_vs_negative(self):
        cache = SemanticCache()
        all_positive = [0.1, 0.2, 0.3, 0.4, 0.5]
        all_negative = [-0.1, -0.2, -0.3, -0.4, -0.5]
        pos_score = cache._quantize(all_positive)
        neg_score = cache._quantize(all_negative)
        assert pos_score != neg_score

    def test_cosine_similarity_identical(self):
        cache = SemanticCache()
        v = [1.0, 2.0, 3.0]
        assert abs(cache._cosine_similarity(v, v) - 1.0) < 1e-6

    def test_cosine_similarity_orthogonal(self):
        cache = SemanticCache()
        assert abs(cache._cosine_similarity([1, 0], [0, 1])) < 1e-6

    def test_cosine_similarity_empty(self):
        cache = SemanticCache()
        assert cache._cosine_similarity([], [1, 2]) == 0.0
        assert cache._cosine_similarity([1, 2], []) == 0.0


class _FakeRedis:
    """Minimal in-memory Redis double for SemanticCache tests."""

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

    async def zrangebyscore(self, key: str, min_score: int, max_score: int) -> list[str]:
        return [
            member
            for member, score in self.members.get(key, {}).items()
            if min_score <= score <= max_score
        ]

    async def get(self, key: str) -> str | None:
        return self.values.get(key)

    async def zrem(self, key: str, member: str) -> None:
        self.members.get(key, {}).pop(member, None)


class TestSemanticCacheOrgIsolation:
    @pytest.mark.asyncio
    async def test_org_isolation(self, monkeypatch):
        # issue #195：语义缓存默认关闭，命名空间隔离用例显式开启并传查询原文。
        monkeypatch.setattr("app.rag.cache.settings.SEMANTIC_CACHE_ANSWER_ENABLED", True)
        cache = SemanticCache()
        fake = _FakeRedis()
        monkeypatch.setattr("app.rag.cache._get_redis", lambda: fake)
        embedding = [0.1, 0.2, 0.3, 0.4] * 8

        await cache.set("query", embedding, "answer", [], organization_id=1)

        hit = await cache.get(embedding, organization_id=1, query="query")
        assert hit is not None
        assert hit["answer"] == "answer"

        miss = await cache.get(embedding, organization_id=2, query="query")
        assert miss is None

    @pytest.mark.asyncio
    async def test_org_scoped_keys(self, monkeypatch):
        monkeypatch.setattr("app.rag.cache.settings.SEMANTIC_CACHE_ANSWER_ENABLED", True)
        cache = SemanticCache()
        fake = _FakeRedis()
        monkeypatch.setattr("app.rag.cache._get_redis", lambda: fake)
        embedding = [0.1] * 32

        await cache.set("query", embedding, "answer", [], organization_id=7)

        assert any(key.startswith("rag:sem:v3:compat:org:7:") for key in fake.values)

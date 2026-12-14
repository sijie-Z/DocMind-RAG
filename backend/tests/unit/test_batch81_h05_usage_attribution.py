"""批次八十一 H-05：匿名公开 KB 检索的 provider 用量归因。

公开检索没有 viewer_user_id，旧实现因此不安装 ``llm_usage_attribution``：
在线 query embedding 与付费 rerank 的 ``record_response_usage`` 全部 no-op，
组织月度预算看不到公开流量成本。

变异点（逐条对应断言）：
- 去掉 ``usage_attribution`` 显式归因 → 记录为空/org-user 丢失，用例红；
- 去掉 embedding ``record_response_usage`` → embedding 记账用例红；
- 把显式归因改成只在 viewer 非空时生效 → 匿名归因用例红。
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from app.core.llm_usage import (
    LLMUsageAttribution,
    current_llm_usage_attribution,
    llm_usage_attribution,
    record_response_usage,
)
from app.rag.pipeline import RAGPipeline
from app.services.embedding_service import EmbeddingConfig, EmbeddingService


def _response(prompt_tokens: int = 7, completion_tokens: int = 0):
    return SimpleNamespace(
        usage=SimpleNamespace(
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
        )
    )


@pytest.mark.asyncio
async def test_explicit_attribution_records_paid_retrieval_usage(monkeypatch):
    """匿名检索（viewer=None）传入显式归因时，provider usage 必须入库。"""
    import app.api.v1.endpoints.token_usage as token_usage_endpoint

    records: list[dict] = []

    async def _capture(**kwargs):
        records.append(kwargs)

    monkeypatch.setattr(token_usage_endpoint, "record_token_usage", _capture)

    pipeline = RAGPipeline()
    seen_attribution: list[LLMUsageAttribution | None] = []

    async def _impl(*_args, **_kwargs):
        seen_attribution.append(current_llm_usage_attribution())
        # 模拟 reranker/embedding 在归因上下文内记录 provider usage。
        await record_response_usage(_response(), model="rerank-model")
        return [], None

    monkeypatch.setattr(pipeline, "_search_knowledge_base_impl", _impl)
    attribution = LLMUsageAttribution(
        organization_id=3,
        user_id=9,
        source="public_kb_search",
        feature="public_kb_search:pub-1",
    )

    await pipeline.search_knowledge_base(
        "制度",
        3,
        viewer_user_id=None,
        usage_attribution=attribution,
    )

    assert seen_attribution == [attribution]
    assert len(records) == 1
    assert records[0]["organization_id"] == 3
    assert records[0]["user_id"] == 9
    assert records[0]["source"] == "public_kb_search"
    assert records[0]["feature"] == "public_kb_search:pub-1"
    assert records[0]["input_tokens"] == 7


@pytest.mark.asyncio
async def test_no_attribution_keeps_internal_retrieval_free(monkeypatch):
    """内部任务（无 viewer、无显式归因）保持旧行为：不伪造归因/不写库。"""
    import app.api.v1.endpoints.token_usage as token_usage_endpoint

    records: list[dict] = []
    seen: list[LLMUsageAttribution | None] = []

    async def _capture(**kwargs):
        records.append(kwargs)

    async def _impl(*_args, **_kwargs):
        seen.append(current_llm_usage_attribution())
        await record_response_usage(_response(), model="rerank-model")
        return [], None

    monkeypatch.setattr(token_usage_endpoint, "record_token_usage", _capture)
    pipeline = RAGPipeline()
    monkeypatch.setattr(pipeline, "_search_knowledge_base_impl", _impl)

    await pipeline.search_knowledge_base("制度", 3)

    assert seen == [None]
    assert records == []


@pytest.mark.asyncio
async def test_embedding_records_usage_under_current_attribution(monkeypatch):
    """在线 embedding 的 response.usage 必须按当前归因入账（M-17/H-05）。"""
    import app.api.v1.endpoints.token_usage as token_usage_endpoint

    records: list[dict] = []

    async def _capture(**kwargs):
        records.append(kwargs)

    monkeypatch.setattr(token_usage_endpoint, "record_token_usage", _capture)

    class _EmbeddingsApi:
        async def create(self, **_kwargs):
            return SimpleNamespace(
                data=[SimpleNamespace(embedding=[0.1, 0.2, 0.3])],
                usage=SimpleNamespace(prompt_tokens=6, completion_tokens=0),
            )

    fake_client = SimpleNamespace(embeddings=_EmbeddingsApi())
    service = EmbeddingService(
        EmbeddingConfig(
            client=fake_client,
            model="embed-model",
            dimension=3,
            source="online",
        )
    )
    attribution = LLMUsageAttribution(
        organization_id=3,
        user_id=9,
        source="public_kb_search",
        feature="public_kb_search:pub-1",
    )
    with llm_usage_attribution(attribution):
        vectors = await service._create_embeddings(["hello"])

    assert vectors == [[0.1, 0.2, 0.3]]
    assert len(records) == 1
    assert records[0]["organization_id"] == 3
    assert records[0]["user_id"] == 9
    assert records[0]["source"] == "public_kb_search"
    assert records[0]["input_tokens"] == 6


@pytest.mark.asyncio
async def test_zhipu_rerank_usage_is_recorded_under_attribution(monkeypatch):
    """H-05 复审：付费 Zhipu rerank 必须按当前归因记账（不依赖 OpenAI 形状）。

    默认镜像不装本地交叉编码器，公开匿名检索会走 Zhipu；旧实现只读
    OpenAI ``usage.prompt_tokens``，Zhipu 的 ``usage.total_tokens`` 被丢弃，
    预算仍看不到公开流量。
    """
    import app.api.v1.endpoints.token_usage as token_usage_endpoint
    from app.rag import reranker

    records: list[dict] = []

    async def _capture(**kwargs):
        records.append(kwargs)

    monkeypatch.setattr(token_usage_endpoint, "record_token_usage", _capture)
    monkeypatch.setattr(reranker, "_resolve_api_key", lambda: "test-key")
    monkeypatch.setattr(reranker, "_resolve_api_url", lambda: "https://rerank.example/v1")
    monkeypatch.setattr(reranker, "_resolve_api_model", lambda: "rerank-model")

    class _Response:
        status_code = 200

        @staticmethod
        def json():
            return {
                "results": [
                    {"index": 1, "relevance_score": 0.2},
                    {"index": 0, "relevance_score": 0.9},
                ],
                "usage": {"total_tokens": 42},
            }

    class _Client:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return False

        async def post(self, *_args, **_kwargs):
            return _Response()

    monkeypatch.setattr("httpx.AsyncClient", lambda: _Client())

    hits = [
        {"chunk_id": "a", "content": "doc a", "filename": "a.pdf"},
        {"chunk_id": "b", "content": "doc b", "filename": "b.pdf"},
    ]
    attribution = LLMUsageAttribution(
        organization_id=3,
        user_id=9,
        source="public_kb_search",
        feature="public_kb_search:pub-1",
    )
    with llm_usage_attribution(attribution):
        ordered, reason = await reranker._rerank_zhipu("找制度", hits, top_n=2)

    assert reason is None
    # Zhipu 结果按响应顺序回填（本例 index 1 → 0）。
    assert ordered[0] is hits[1]
    assert {hit["chunk_id"] for hit in ordered} == {"a", "b"}
    assert len(records) == 1
    assert records[0]["organization_id"] == 3
    assert records[0]["user_id"] == 9
    assert records[0]["source"] == "public_kb_search"
    assert records[0]["feature"] == "public_kb_search:pub-1"
    assert records[0]["model"] == "rerank-model"
    assert records[0]["input_tokens"] == 42

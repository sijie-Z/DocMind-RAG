"""批次六十四 H-05：检索期 LLM usage 入账与预算闸门。

覆盖：
- 查询分解 / HyDE / LLM 重排 provider usage 归因 ``source=rag_retrieval``，
  写 org/user 维度；
- RAGPipeline 在检索入口设置归因上下文（viewer_user_id → user_id）；
- 无归因上下文时保持零写账（旧调用方零回归）；
- 并发调用不丢失、不重复记账；
- ``/knowledge/search`` 配额 429 发生在任何检索/LLM 调用之前。

变异点：
- 删除 query_processor/reranker 中的 ``record_response_usage`` → 对应用例红；
- source 写错（非 rag_retrieval）或漏 org/user → 归因用例红；
- pipeline 不设置归因 → pipeline 上下文用例红；
- 删除端点 ``ensure_monthly_quota`` → 429 用例红。
"""

import asyncio
from types import SimpleNamespace

import pytest

import app.api.v1.endpoints.token_usage as token_usage_module
from app.api.v1.endpoints import knowledge as knowledge_api
from app.core.llm_usage import (
    LLMUsageAttribution,
    current_llm_usage_attribution,
    llm_usage_attribution,
    record_response_usage,
)
from app.exceptions import QuotaExceededError
from app.rag import query_processor
from app.rag import retriever as retriever_module
from app.rag.pipeline import RAGPipeline
from app.rag.reranker import _rerank_llm
from app.rag.retriever import HybridRetriever


def _usage_response(content: str, *, prompt: int = 11, completion: int = 7):
    return SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content=content))],
        usage=SimpleNamespace(prompt_tokens=prompt, completion_tokens=completion),
    )


class _FakeClient:
    """鸭子类型 AsyncOpenAI：create_chat_completion 直接用 .chat.completions.create。"""

    def __init__(self, response):
        self.calls = 0
        self._response = response
        outer = self

        class _Completions:
            async def create(self, **_kwargs):
                outer.calls += 1
                return outer._response

        self.chat = SimpleNamespace(completions=_Completions())


@pytest.fixture
def capture_usage(monkeypatch):
    captured: list[dict] = []

    async def _record(**kwargs):
        captured.append(kwargs)

    monkeypatch.setattr(token_usage_module, "record_token_usage", _record)
    return captured


def _attr(org: int = 7, user: int = 9) -> LLMUsageAttribution:
    return LLMUsageAttribution(
        organization_id=org,
        user_id=user,
        source="rag_retrieval",
        feature="rag_retrieval",
    )


@pytest.mark.asyncio
async def test_decompose_records_rag_retrieval_usage(capture_usage):
    client = _FakeClient(_usage_response('{"sub_questions": ["a", "b"]}'))

    with llm_usage_attribution(_attr()):
        subqueries = await query_processor.decompose_query("复杂问题", client, "deepseek-x", 4)

    assert subqueries == ["复杂问题", "a", "b"]
    assert client.calls == 1
    assert len(capture_usage) == 1
    record = capture_usage[0]
    assert record["source"] == "rag_retrieval"
    assert record["feature"] == "rag_retrieval"
    assert record["organization_id"] == 7
    assert record["user_id"] == 9
    assert (record["input_tokens"], record["output_tokens"]) == (11, 7)
    assert record["model"] == "deepseek-x"


@pytest.mark.asyncio
async def test_hyde_records_rag_retrieval_usage(capture_usage):
    client = _FakeClient(_usage_response("hypothetical document"))

    with llm_usage_attribution(_attr(org=3, user=4)):
        doc = await query_processor.generate_hyde_doc("问题", "factual", client, "deepseek-x")

    assert doc == "hypothetical document"
    assert len(capture_usage) == 1
    assert capture_usage[0]["source"] == "rag_retrieval"
    assert capture_usage[0]["organization_id"] == 3
    assert capture_usage[0]["user_id"] == 4


@pytest.mark.asyncio
async def test_llm_rerank_records_rag_retrieval_usage(capture_usage):
    client = _FakeClient(_usage_response('[{"index": 1, "score": 9}]'))
    candidates = [{"chunk_id": "c1", "text": "候选正文", "filename": "a.txt"}]

    with llm_usage_attribution(_attr(org=5, user=6)):
        ordered, reason = await _rerank_llm("问题", candidates, 1, client)

    assert reason is None
    assert ordered and ordered[0]["chunk_id"] == "c1"
    assert len(capture_usage) == 1
    assert capture_usage[0]["source"] == "rag_retrieval"
    assert capture_usage[0]["organization_id"] == 5
    assert capture_usage[0]["user_id"] == 6
    assert capture_usage[0]["model"]


@pytest.mark.asyncio
async def test_llm_rewrite_records_rag_retrieval_usage(capture_usage):
    """F6：关键词臂的 LLM 查询改写也属于检索期成本，必须入账。"""
    client = _FakeClient(_usage_response('{"queries": ["变体一", "变体二"]}'))

    with llm_usage_attribution(_attr(org=8, user=10)):
        rewrites = await query_processor.rewrite_query_llm("原始问题", client, "deepseek-x")

    assert rewrites == ["原始问题", "变体一", "变体二"]
    assert len(capture_usage) == 1
    record = capture_usage[0]
    assert record["source"] == "rag_retrieval"
    assert record["organization_id"] == 8
    assert record["user_id"] == 10
    assert (record["input_tokens"], record["output_tokens"]) == (11, 7)


@pytest.mark.asyncio
async def test_anonymous_retrieval_can_disable_llm_rewrite(monkeypatch):
    """F5：匿名公开 KB 检索传 False 时，关键词臂不得调用 LLM 改写。"""
    retriever = HybridRetriever()
    called: list[str] = []

    async def _rewrite(*_args, **_kwargs):
        called.append("llm")
        return ["变体"]

    async def _search(_query):
        return {"hits": {"hits": []}}

    monkeypatch.setattr(retriever_module, "rewrite_query_llm", _rewrite)
    monkeypatch.setattr(retriever_module.ElasticsearchTools, "search_documents", _search)

    hits = await retriever._keyword_hits("问题", [], 10, enable_llm_rewrite=False)
    assert hits == []
    assert called == [], "匿名检索不得触发未归因的 LLM 改写"

    hits = await retriever._keyword_hits("问题", [], 10, enable_llm_rewrite=True)
    assert hits == []
    assert called == ["llm"], "用户面检索保持既有 LLM 改写"


@pytest.mark.asyncio
async def test_no_attribution_keeps_legacy_zero_write(capture_usage):
    client = _FakeClient(_usage_response('{"sub_questions": ["a", "b"]}'))

    await query_processor.decompose_query("复杂问题", client, "m", 4)

    assert client.calls == 1
    assert capture_usage == []


@pytest.mark.asyncio
async def test_pipeline_sets_attribution_for_retrieval(monkeypatch):
    pipeline = RAGPipeline()
    seen: list[LLMUsageAttribution | None] = []

    async def _impl(*_args, **_kwargs):
        seen.append(current_llm_usage_attribution())
        return [], None

    monkeypatch.setattr(pipeline, "_search_knowledge_base_impl", _impl)

    results, debug = await pipeline.search_knowledge_base(
        "q", organization_id=12, top_k=3, viewer_user_id=34
    )

    assert results == [] and debug is None
    assert len(seen) == 1
    attribution = seen[0]
    assert attribution is not None
    assert attribution.source == "rag_retrieval"
    assert attribution.organization_id == 12
    assert attribution.user_id == 34
    # 上下文在检索结束后必须复位，绝不泄漏到同一任务后续调用。
    assert current_llm_usage_attribution() is None


@pytest.mark.asyncio
async def test_pipeline_without_viewer_does_not_attribute(monkeypatch):
    pipeline = RAGPipeline()
    seen: list[LLMUsageAttribution | None] = []

    async def _impl(*_args, **_kwargs):
        seen.append(current_llm_usage_attribution())
        return [], None

    monkeypatch.setattr(pipeline, "_search_knowledge_base_impl", _impl)
    await pipeline.search_knowledge_base("q", organization_id=12, viewer_user_id=None)

    assert seen == [None]


@pytest.mark.asyncio
async def test_concurrent_usage_records_no_loss_no_duplicate(capture_usage):
    """8 路并发、每路独立归因：必须恰好 8 条记录，org/user 不串号。"""

    async def _one(index: int) -> None:
        client = _FakeClient(_usage_response('{"sub_questions": ["a", "b"]}'))
        with llm_usage_attribution(_attr(org=100 + index, user=200 + index)):
            await query_processor.decompose_query(f"复杂问题{index}", client, "m", 4)
        await asyncio.sleep(0)  # 强制任务交错，放大竞态

    await asyncio.gather(*(_one(i) for i in range(8)))

    assert len(capture_usage) == 8, "并发下不得丢失或重复记账"
    pairs = {(row["organization_id"], row["user_id"]) for row in capture_usage}
    assert pairs == {(100 + i, 200 + i) for i in range(8)}


@pytest.mark.asyncio
async def test_record_response_usage_skips_zero_usage(capture_usage):
    with llm_usage_attribution(_attr()):
        await record_response_usage(_usage_response("x", prompt=0, completion=0), model="m")
    assert capture_usage == []


# ── /knowledge/search：配额 429 先于任何检索/LLM 调用 ─────────────────────


@pytest.mark.asyncio
async def test_search_quota_429_before_retrieval(monkeypatch):
    async def _org(_user, _db):
        return 1

    async def _quota(*_args, **_kwargs):
        raise QuotaExceededError(detail={"used": 10, "quota": 10, "reset_at": "2027-01-01"})

    search = SimpleNamespace()

    async def _search(**_kwargs):
        raise AssertionError("配额拒绝后不得进入检索/分解/重排")

    search.search_knowledge_with_meta = _search
    monkeypatch.setattr(knowledge_api, "require_organization", _org)
    monkeypatch.setattr(knowledge_api.organization_settings_service, "ensure_monthly_quota", _quota)
    monkeypatch.setattr(knowledge_api, "knowledge_service", search)

    request = SimpleNamespace(
        query="annual report",
        organization_id=None,
        top_k=None,
        search_mode=None,
        document_ids=None,
        metadata_filters=None,
        knowledge_base_id=None,
        debug=False,
    )
    user = SimpleNamespace(id=1, organization_id=1, is_superuser=False)

    with pytest.raises(QuotaExceededError):
        await knowledge_api.search_knowledge(
            request=request, current_user=user, db=SimpleNamespace()
        )

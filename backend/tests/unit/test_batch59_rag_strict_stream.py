"""批次五十九 · RAG 严格边界 / 流式中断 / 降级可见（workstream C）。

契约：
1. 系统模型流失败（建流前或中途）→ 抛 :class:`LLMStreamInterruptedError`，
   不 yield「系统处理异常」文案；聊天层发结构化 error 帧且不落库助手回答。
2. strict 模式「检索成功但无证据」→ 确定性拒答（零 LLM 调用），不依赖提示词。
3. strict 引用校验：只保留真实 1-based 引用；无有效引用不回退前 3 个来源，
   明确标记 best_effort 并落库 meta。
4. 部分降级（重排/召回臂）经 sink 结构化暴露为 warning 事件（不依赖 debug）。

变异点（对应测试转红）：
- 恢复 ``yield "系统处理异常，请重试"`` → test_chat_service_* / pipeline 用例红；
- 删除 strict 空证据拒答 → test_strict_no_evidence_* 红；
- strict 无引用回退 ``sources_list[:3]`` → test_strict_citation_* 红；
- 不写 degradation_sink / 不发 warning → test_degradation_* 红；
- knowledge_base_id 未绕过语义缓存 / 未透传 / 漏白名单错误文案 / 未拦非法长度类型 /
  与 file_ids 分支参数冲突 → Phase 1B KB 用例红。
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import openai
import pytest

from app.models.chat import MessageType
from app.rag.errors import LLMStreamInterruptedError
from app.services.chat_service import RAGEvent, run_rag_pipeline


@pytest.fixture(autouse=True)
def _passthrough_citation_verification(monkeypatch):
    """本文件用假 session 测 RAG 边界；存储原文独立核验由 batch79 用例覆盖。"""

    async def _identity(results, **_kwargs):
        return list(results)

    monkeypatch.setattr("app.services.chat_service.verify_retrieval_results", _identity)


def _hit(chunk_id: str = "d1_c1") -> dict:
    return {
        "chunk_id": chunk_id,
        "document_id": chunk_id.split("_")[0],
        "filename": "handbook.md",
        "snippet": "报销制度正文",
        "text": "报销制度正文",
        "original_text": "报销制度正文",
        "text_provenance": "parser_original",
        "prompt_text": "报销制度正文",
        "score": 1.0,
        "rank_score": 1.0,
        "relevance_score": 0.9,
    }


def _mock_session() -> tuple[MagicMock, list]:
    session = MagicMock()
    added: list = []
    session.add = MagicMock(side_effect=added.append)
    session.flush = AsyncMock()
    session.commit = AsyncMock()
    hist = MagicMock()
    hist.scalars.return_value.all.return_value = []
    hist.scalar_one_or_none = MagicMock(return_value=None)
    # 注意：不把 hist.first() 设为 None——_session_cleared_since 把「行不存在」
    # 当成会话已被删除（True），假会话必须返回非 None 的非 datetime 值（→ False）。
    session.execute = AsyncMock(return_value=hist)
    return session, added


class _RecordingSemanticCache:
    def __init__(self):
        self.set_calls: list = []

    async def get(self, *args, **kwargs):
        return None

    async def set(self, *args, **kwargs):
        self.set_calls.append((args, kwargs))


class _FakeMemory:
    _embedding_provider = object()

    def __init__(self):
        self.store_calls: list = []

    def set_embedding_provider(self, provider):
        return None

    async def get_context(self, _query):
        return ""

    async def store_interaction(self, user_input, answer):
        self.store_calls.append((user_input, answer))


class _FakeRag:
    """可编排的 rag_service 门面：检索结果 / 生成流 / 降级 sink。"""

    def __init__(self, *, hits=None, answer="答案 [1]", stream_error=None, degrade=None):
        self.openai_client = object()
        self._hits = list(hits or [])
        self._answer = answer
        self._stream_error = stream_error
        self._degrade = degrade
        self.search_calls = 0
        self.chat_stream_calls = 0
        self.sink_snapshot: dict = {}

    async def get_embedding(self, _text):
        return None

    async def search_knowledge_base(self, *args, **kwargs):
        self.search_calls += 1
        sink = kwargs.get("degradation_sink")
        if self._degrade and isinstance(sink, dict):
            sink.update(self._degrade)
        return list(self._hits), None

    async def chat_stream(self, _query, _context, _history=None, **_kwargs):
        self.chat_stream_calls += 1
        if self._stream_error is not None:
            raise self._stream_error
        yield self._answer

    def report_grounded(self, _has_sources):
        return None

    def get_last_token_usage(self):
        return None


async def _run(
    fake_rag: _FakeRag,
    *,
    strict_mode: bool,
    file_ids: list[str] | None = None,
    memory: _FakeMemory | None = None,
) -> tuple[list, list, _FakeMemory]:
    session, added = _mock_session()
    queue: asyncio.Queue = asyncio.Queue()
    memory = memory or _FakeMemory()
    with (
        patch("app.services.chat_service.rag_service", new=fake_rag),
        patch("app.services.chat_service._semantic_cache", new=_RecordingSemanticCache()),
        patch(
            "app.services.chat_service.get_memory_system",
            new=MagicMock(return_value=memory),
        ),
    ):
        await run_rag_pipeline(
            session=session,
            user_content="报销制度是什么",
            user_id=1,
            search_org_id=1,
            organization_id=1,
            conversation_id=None,
            file_ids=file_ids or [],
            strict_mode=strict_mode,
            privacy_mode=False,
            event_queue=queue,
        )
    events = []
    while not queue.empty():
        events.append(queue.get_nowait())
    return events, added, memory


def _assistant_messages(added: list) -> list:
    return [m for m in added if getattr(m, "message_type", None) == MessageType.ASSISTANT]


# ── 1. strict 空证据确定性拒答 ─────────────────────────────────────────


@pytest.mark.asyncio
async def test_strict_no_evidence_refuses_without_llm_or_assistant_persist():
    fake_rag = _FakeRag(hits=[])
    events, added, memory = await _run(fake_rag, strict_mode=True, file_ids=["doc-1"])

    errors = [e for e in events if e.type == "error"]
    assert len(errors) == 1
    assert "严格模式下未检索到可用于作答的文档证据" in errors[0].content
    assert errors[0].debug_data == {"error_code": "STRICT_NO_EVIDENCE"}
    assert fake_rag.chat_stream_calls == 0, "strict 空证据必须在 LLM 调用前拒答"
    assert _assistant_messages(added) == [], "拒答不得落库助手回答"
    assert memory.store_calls == [], "拒答不得写入长期记忆"
    assert not any(e.type == "message" for e in events)


@pytest.mark.asyncio
async def test_strict_no_document_scope_refuses_without_search():
    """strict 未绑定文档时不执行组织级检索 → 无证据 → 确定性拒答。"""
    fake_rag = _FakeRag(hits=[_hit()])
    events, added, _memory = await _run(fake_rag, strict_mode=True, file_ids=[])

    assert fake_rag.search_calls == 0
    assert fake_rag.chat_stream_calls == 0
    errors = [e for e in events if e.type == "error"]
    assert len(errors) == 1
    assert errors[0].debug_data == {"error_code": "STRICT_NO_EVIDENCE"}
    assert _assistant_messages(added) == []


@pytest.mark.asyncio
async def test_server_strict_zero_hit_refuses_without_client_strict(monkeypatch):
    """批次 66：默认服务端 strict 不能依赖客户端 strictMode（默认 false）。"""
    from app.core.config import settings

    monkeypatch.setattr(settings, "RAG_SOURCE_PROVENANCE_MODE", "strict")
    fake_rag = _FakeRag(hits=[])
    events, added, memory = await _run(fake_rag, strict_mode=False, file_ids=["doc-1"])

    assert fake_rag.chat_stream_calls == 0, "服务端 strict 零命中必须在 LLM 前拒答"
    errors = [e for e in events if e.type == "error"]
    assert len(errors) == 1
    assert errors[0].debug_data == {"error_code": "STRICT_NO_EVIDENCE"}
    assert _assistant_messages(added) == []
    assert memory.store_calls == []


@pytest.mark.asyncio
async def test_server_strict_unverifiable_citation_refuses_without_client_strict(monkeypatch):
    """批次 66：服务端 strict 下 legacy 命中同样不得进入 LLM。"""
    from app.core.config import settings

    monkeypatch.setattr(settings, "RAG_SOURCE_PROVENANCE_MODE", "strict")
    legacy_hit = {
        "chunk_id": "d1_c1",
        "document_id": "d1",
        "filename": "legacy.md",
        "snippet": "检索增强文本",
        "text": "检索增强文本",
        "score": 1.0,
        "rank_score": 1.0,
        "relevance_score": 0.9,
    }
    fake_rag = _FakeRag(hits=[legacy_hit])
    events, added, _memory = await _run(fake_rag, strict_mode=False, file_ids=["doc-1"])

    assert fake_rag.chat_stream_calls == 0
    errors = [e for e in events if e.type == "error"]
    assert len(errors) == 1
    assert errors[0].debug_data == {"error_code": "STRICT_NO_VERIFIED_CITATION"}
    assert _assistant_messages(added) == []


@pytest.mark.asyncio
async def test_strict_unverifiable_citation_refuses_before_llm():
    """批次 66：有命中但没有可核验引用（legacy/quote 不可定位）→ 显式拒答。"""
    legacy_hit = {
        "chunk_id": "d1_c1",
        "document_id": "d1",
        "filename": "legacy.md",
        "snippet": "检索增强文本",
        "text": "检索增强文本",
        "score": 1.0,
        "rank_score": 1.0,
        "relevance_score": 0.9,
    }
    fake_rag = _FakeRag(hits=[legacy_hit])
    events, added, memory = await _run(fake_rag, strict_mode=True, file_ids=["doc-1"])

    assert fake_rag.chat_stream_calls == 0, "无可核验引用必须在 LLM 调用前拒答"
    errors = [e for e in events if e.type == "error"]
    assert len(errors) == 1
    assert errors[0].debug_data == {"error_code": "STRICT_NO_VERIFIED_CITATION"}
    assert _assistant_messages(added) == []
    assert memory.store_calls == []


# ── 2. strict 引用校验 / best-effort ───────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("answer", "expected_validation"),
    [
        ("这段回答完全没有引用标记", "missing"),
        ("这段回答只引用了不存在的来源 [9]", "invalid"),
    ],
)
async def test_strict_citation_no_valid_reference_marks_best_effort(answer, expected_validation):
    fake_rag = _FakeRag(hits=[_hit()], answer=answer)
    events, added, _memory = await _run(fake_rag, strict_mode=True, file_ids=["doc-1"])

    warnings = [e for e in events if e.type == "warning"]
    assert any(
        w.debug_data
        and w.debug_data.get("best_effort") is True
        and w.debug_data.get("citation_validation") == expected_validation
        for w in warnings
    ), f"必须显式标记 best_effort（{expected_validation}）"

    messages = [e for e in events if e.type == "message"]
    assert len(messages) == 1
    assert messages[0].sources == [], "strict 无有效引用不得回退前 3 个来源"

    assistants = _assistant_messages(added)
    assert len(assistants) == 1
    meta = json.loads(assistants[0].meta_data)
    assert meta["best_effort"] is True
    assert meta["citation_validation"] == expected_validation
    assert meta["sources"] == []
    assert meta["citations_used"] == []


@pytest.mark.asyncio
async def test_strict_citation_valid_reference_kept_without_best_effort():
    fake_rag = _FakeRag(hits=[_hit()], answer="报销制度见 [1]。")
    events, added, _memory = await _run(fake_rag, strict_mode=True, file_ids=["doc-1"])

    messages = [e for e in events if e.type == "message"]
    assert len(messages) == 1
    assert [s["cited"] for s in messages[0].sources] == [True]
    assert not any(
        e.type == "warning" and e.debug_data and e.debug_data.get("best_effort") for e in events
    ), "有有效引用时不得标记 best_effort"

    meta = json.loads(_assistant_messages(added)[0].meta_data)
    assert meta["citation_validation"] == "ok"
    assert meta["citations_used"] == [1]
    assert "best_effort" not in meta


# ── 3. 降级可见 ───────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_degraded_retrieval_surfaces_structured_warning():
    degrade = {
        "rerank": {"status": "degraded", "path": "noop", "reason": "all_rerank_paths_failed"}
    }
    fake_rag = _FakeRag(hits=[_hit()], answer="答案 [1]", degrade=degrade)
    events, _added, _memory = await _run(fake_rag, strict_mode=False)

    warnings = [e for e in events if e.type == "warning"]
    degradation_warnings = [w for w in warnings if w.debug_data and w.debug_data.get("degradation")]
    assert len(degradation_warnings) == 1
    assert degradation_warnings[0].debug_data["degradation"] == degrade
    assert "部分降级" in degradation_warnings[0].content


@pytest.mark.asyncio
async def test_no_degradation_emits_no_degradation_warning():
    fake_rag = _FakeRag(hits=[_hit()], answer="答案 [1]")
    events, _added, _memory = await _run(fake_rag, strict_mode=False)

    assert not any(
        e.type == "warning" and e.debug_data and e.debug_data.get("degradation") for e in events
    )


# ── 4. 流式中断：结构化错误帧且不落库 ─────────────────────────────────


@pytest.mark.asyncio
async def test_chat_service_stream_interruption_emits_error_and_persists_nothing():
    fake_rag = _FakeRag(hits=[_hit()], stream_error=LLMStreamInterruptedError(partial_chars=12))
    events, added, memory = await _run(fake_rag, strict_mode=False, file_ids=["doc-1"])

    errors = [e for e in events if e.type == "error"]
    assert len(errors) == 1
    assert errors[0].debug_data == {
        "error_code": "LLM_STREAM_INTERRUPTED",
        "partial_chars": 12,
    }
    assert "中断" in errors[0].content
    assert not any("系统处理异常" in (e.content or "") for e in events)
    assert not any(e.type == "message" for e in events)
    assert _assistant_messages(added) == [], "中断不得落库助手回答"
    assert memory.store_calls == []


@pytest.mark.asyncio
async def test_pipeline_mid_stream_failure_raises_typed_error_with_partial_chars(monkeypatch):
    """真实 pipeline：先产出 1 个 chunk、随后上游中断 → typed error + partial_chars。"""
    from app.rag.pipeline import RAGPipeline

    async def _stream():
        yield SimpleNamespace(choices=[SimpleNamespace(delta=SimpleNamespace(content="第一段"))])
        raise RuntimeError("upstream stream broke")

    async def _create(*_args, **_kwargs):
        return _stream()

    monkeypatch.setattr("app.rag.pipeline.create_chat_completion", _create)
    pipeline = RAGPipeline(openai_client=object())

    received: list[str] = []
    with pytest.raises(LLMStreamInterruptedError) as exc_info:
        async for chunk in pipeline.chat_stream(
            "问题",
            [_hit()],
            enable_compression=False,
            enable_masking=False,
        ):
            received.append(chunk)

    assert received == ["第一段"], "已生成的部分正文仍然交付给调用方"
    assert exc_info.value.partial_chars == len("第一段")
    assert exc_info.value.error_type == "llm_stream_interrupted"


# ── 5. 严格拒答文案在 RAG error 白名单内 ──────────────────────────────


def test_strict_no_evidence_message_passes_public_whitelist():
    from app.core.error_mapping import public_rag_error_content

    message = (
        "严格模式下未检索到可用于作答的文档证据，已拒绝作答；请先选择相关文档或补充知识库内容后重试"
    )
    assert public_rag_error_content(message) == message

    interrupted = "回答生成中断，已生成的部分内容未保存；请重试"
    assert public_rag_error_content(interrupted) == interrupted


# ── 6. chat SSE/WS 投影：结构化字段真的下发（不是只停在 RAGEvent.debug_data）──


def test_chat_sse_warning_projection_carries_typed_degradation():
    from app.api.v1.endpoints.chat import rag_warning_sse_payload

    degradation = {
        "rerank": {
            "phase": "rerank",
            "code": "rerank_degraded",
            "status": "degraded",
            "path": "noop",
            "reason": "all_rerank_paths_failed",
        },
        "retrieval": {
            "phase": "retrieval",
            "code": "retrieval_degraded",
            "status": "degraded",
            "degraded_arms": ["vector_arm_error"],
            "failed_sub_queries": ["#0:RuntimeError"],
        },
    }
    event = RAGEvent(
        type="warning",
        content="检索能力部分降级（重排或部分召回路径未生效），回答可能不完整",
        conversation_id="c1",
        debug_data={
            "degradation": degradation,
            "citation_validation": "missing",
            "best_effort": True,
        },
    )

    payload = rag_warning_sse_payload(event)

    assert payload["conversationId"] == "c1"
    assert payload["degradation"]["rerank"]["code"] == "rerank_degraded"
    assert payload["degradation"]["rerank"]["phase"] == "rerank"
    assert payload["degradation"]["rerank"]["reason"] == "all_rerank_paths_failed"
    assert payload["degradation"]["retrieval"]["code"] == "retrieval_degraded"
    assert payload["citationValidation"] == "missing"
    assert payload["bestEffort"] is True
    serialized = json.dumps(payload, ensure_ascii=False)
    assert "Traceback" not in serialized
    assert "secret-upstream-body" not in serialized


def test_chat_sse_error_projection_carries_interrupted_code_without_raw_text():
    from app.api.v1.endpoints.chat import rag_error_sse_payload

    event = RAGEvent(
        type="error",
        content="回答生成中断，已生成的部分内容未保存；请重试",
        conversation_id="c1",
        debug_data={"error_code": "LLM_STREAM_INTERRUPTED", "partial_chars": 12},
    )
    payload = rag_error_sse_payload(event)

    assert payload["code"] == "LLM_STREAM_INTERRUPTED"
    assert payload["partial_chars"] == 12
    assert payload["content"] == "回答生成中断，已生成的部分内容未保存；请重试"

    # 白名单外的原始异常文本不得进入错误帧（统一投影仍过 public 白名单）。
    raw = RAGEvent(
        type="error",
        content="RuntimeError: upstream boom secret-upstream-body",
        debug_data={"error_code": "LLM_STREAM_INTERRUPTED", "partial_chars": 3},
    )
    raw_payload = rag_error_sse_payload(raw)
    assert "secret-upstream-body" not in raw_payload["content"]
    assert raw_payload["code"] == "LLM_STREAM_INTERRUPTED"


def test_chat_sse_projection_omits_absent_optional_fields():
    """旧帧键集不涨：无降级/无 code 时不写可选键。"""
    from app.api.v1.endpoints.chat import rag_error_sse_payload, rag_warning_sse_payload

    warning = rag_warning_sse_payload(
        RAGEvent(type="warning", content="落库失败", conversation_id="c2")
    )
    assert set(warning) == {"content", "conversationId"}

    error = rag_error_sse_payload(RAGEvent(type="error", content="无权访问该会话"))
    assert set(error) == {"content"}


# ── 7. 个人 RAG 客户端：禁用 failover（提示词不得跨租户外泄）────────────────


class _RaisingClient:
    """最小 openai 兼容客户端：create 直接抛给定异常（带 base_url 隔离负缓存）。"""

    def __init__(self, error: BaseException, base_url: str):
        self._error = error
        self.base_url = base_url
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

    async def _create(self, **_kwargs):
        raise self._error


def _rate_limit_error() -> openai.RateLimitError:
    return openai.RateLimitError(
        "429",
        response=httpx.Response(429, request=httpx.Request("POST", "http://llm.invalid/v1")),
        body=None,
    )


@pytest.mark.asyncio
async def test_personal_rag_429_never_uses_server_failover(monkeypatch):
    """个人 RAG 客户端 429：不得解析/调用服务端 failover 链（无提示词外泄）。"""
    import app.core.llm_failfast as llm_failfast_mod
    from app.core.config import settings
    from app.core.llm_failures import mark_user_llm_client
    from app.rag.pipeline import USER_LLM_REQUEST_FAILED_MESSAGE, RAGPipeline

    monkeypatch.setattr(settings, "LLM_TRANSIENT_MAX_RETRIES", 0)
    monkeypatch.setattr(settings, "LLM_TRANSIENT_RETRY_BACKOFF_SECONDS", 0.0)

    user_client = _RaisingClient(_rate_limit_error(), "http://user-llm.invalid/v1")
    mark_user_llm_client(user_client)
    chain_resolved: list[int] = []
    provider_calls: list[dict] = []

    class _ServerProvider:
        def __init__(self):
            self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

        async def _create(self, **kwargs):
            provider_calls.append(kwargs)
            raise AssertionError("个人客户端的提示词绝不能被发送到服务端备用 provider")

    def _chain():
        chain_resolved.append(1)
        return (
            llm_failfast_mod.FailoverProvider(
                name="backup",
                base_url="http://backup.invalid/v1",
                api_key="sk-test-not-real",
                model="backup-model",
            ),
        )

    monkeypatch.setattr(llm_failfast_mod, "_failover_chain", _chain)
    monkeypatch.setattr(llm_failfast_mod, "_get_provider_client", lambda _p: _ServerProvider())

    pipeline = RAGPipeline(openai_client=object())
    chunks = [
        chunk
        async for chunk in pipeline.chat_stream(
            "机密问题：本次预算多少",
            [],
            enable_masking=False,
            client_override=user_client,
        )
    ]

    assert chunks == [USER_LLM_REQUEST_FAILED_MESSAGE]
    assert chain_resolved == [], "个人模型客户端不得解析 failover 链"
    assert provider_calls == [], "个人提示词不得触达服务端备用 provider"


@pytest.mark.asyncio
async def test_server_client_override_interruption_is_typed_and_maps_completion_interrupted(
    monkeypatch,
):
    """服务端 client_override（OpenAI 兼容入口形态）→ typed interruption，错误码可达。"""
    from app.api.v1.endpoints.openai_compat import _map_generation_error
    from app.core.config import settings
    from app.rag.pipeline import RAGPipeline

    monkeypatch.setattr(settings, "LLM_TRANSIENT_MAX_RETRIES", 0)
    monkeypatch.setattr(settings, "LLM_TRANSIENT_RETRY_BACKOFF_SECONDS", 0.0)
    server_client = _RaisingClient(_rate_limit_error(), "http://server-llm.invalid/v1")

    pipeline = RAGPipeline(openai_client=object())
    with pytest.raises(LLMStreamInterruptedError):
        async for _chunk in pipeline.chat_stream(
            "q", [], enable_masking=False, client_override=server_client
        ):
            pass  # pragma: no cover

    mapped = _map_generation_error(LLMStreamInterruptedError(partial_chars=0))
    assert mapped.error_code == "COMPLETION_INTERRUPTED"


@pytest.mark.asyncio
async def test_run_rag_pipeline_with_knowledge_base_id_validates_bypasses_cache_and_filters(
    monkeypatch,
):
    """Phase 1B: knowledge_base_id 校验租户归属、绕过组织全量语义缓存并透传检索。"""
    from app.core.config import settings
    from app.services.knowledge_base_service import knowledge_base_service

    # semantic cache 仅在 compat 模式启用；先跑对照组证明缓存链路真处于激活态。
    monkeypatch.setattr(settings, "RAG_SOURCE_PROVENANCE_MODE", "compat")

    class _RecordingFakeRag(_FakeRag):
        def __init__(self, **kwargs):
            super().__init__(**kwargs)
            self.search_kwargs: list[dict] = []

        async def get_embedding(self, _text):
            return [0.1, 0.2, 0.3]

        async def search_knowledge_base(self, *args, **kwargs):
            self.search_kwargs.append(dict(kwargs))
            return await super().search_knowledge_base(*args, **kwargs)

    class _TrackingCache(_RecordingSemanticCache):
        def __init__(self, hit_value=None):
            super().__init__()
            self.get_calls: list = []
            self._hit_value = hit_value

        async def get(self, *args, **kwargs):
            self.get_calls.append((args, kwargs))
            return self._hit_value

    # 对照组：不指定 knowledge_base_id 时语义缓存确实被读、被写。
    control_rag = _RecordingFakeRag(hits=[_hit()])
    control_cache = _TrackingCache(hit_value=None)
    control_session, _ = _mock_session()
    with (
        patch("app.services.chat_service.rag_service", new=control_rag),
        patch("app.services.chat_service._semantic_cache", new=control_cache),
        patch(
            "app.services.chat_service.get_memory_system",
            new=MagicMock(return_value=_FakeMemory()),
        ),
    ):
        await run_rag_pipeline(
            session=control_session,
            user_content="合同违约金条款是什么",
            user_id=1,
            search_org_id=1,
            organization_id=1,
            conversation_id=None,
            file_ids=[],
            strict_mode=False,
            privacy_mode=False,
            event_queue=asyncio.Queue(),
            knowledge_base_id=None,
        )
    assert len(control_cache.get_calls) == 1, "对照组必须命中组织级语义缓存读取路径"
    assert len(control_cache.set_calls) == 1, "对照组必须命中组织级语义缓存写入路径"

    # 实验组：指定 knowledge_base_id 时不得读写组织级语义缓存，且校验租户与透传检索。
    kb_get = AsyncMock(return_value=SimpleNamespace(id="kb-1", organization_id=1))
    monkeypatch.setattr(knowledge_base_service, "get", kb_get)

    fake_rag = _RecordingFakeRag(hits=[_hit()])
    fake_cache = _TrackingCache(hit_value={"answer": "stale org cache answer", "sources": []})
    session, _added = _mock_session()
    queue: asyncio.Queue = asyncio.Queue()

    with (
        patch("app.services.chat_service.rag_service", new=fake_rag),
        patch("app.services.chat_service._semantic_cache", new=fake_cache),
        patch(
            "app.services.chat_service.get_memory_system",
            new=MagicMock(return_value=_FakeMemory()),
        ),
    ):
        await run_rag_pipeline(
            session=session,
            user_content="合同违约金条款是什么",
            user_id=1,
            search_org_id=1,
            organization_id=1,
            conversation_id=None,
            file_ids=[],
            strict_mode=False,
            privacy_mode=False,
            event_queue=queue,
            knowledge_base_id="kb-1",
        )

    kb_get.assert_awaited_once_with(session, 1, "kb-1")
    assert fake_cache.get_calls == [], "指定 knowledge_base_id 时不得读取组织全量语义缓存"
    assert fake_cache.set_calls == [], "指定 knowledge_base_id 时不得写入组织全量语义缓存"
    assert len(fake_rag.search_kwargs) == 1
    assert fake_rag.search_kwargs[0].get("knowledge_base_id") == "kb-1"


@pytest.mark.asyncio
async def test_run_rag_pipeline_cross_org_or_missing_kb_fails_closed(monkeypatch):
    """Phase 1B: 跨组织或不存在的 knowledge_base_id 必须在检索前拒绝且错误文案在白名单内。"""
    from app.api.v1.endpoints.chat import rag_error_sse_payload
    from app.exceptions import NotFoundError
    from app.services.knowledge_base_service import knowledge_base_service

    kb_get = AsyncMock(side_effect=NotFoundError("知识库不存在"))
    monkeypatch.setattr(knowledge_base_service, "get", kb_get)

    fake_rag = _FakeRag(hits=[_hit()])
    session, added = _mock_session()
    queue: asyncio.Queue = asyncio.Queue()

    with (
        patch("app.services.chat_service.rag_service", new=fake_rag),
        patch("app.services.chat_service._semantic_cache", new=_RecordingSemanticCache()),
        patch(
            "app.services.chat_service.get_memory_system",
            new=MagicMock(return_value=_FakeMemory()),
        ),
    ):
        await run_rag_pipeline(
            session=session,
            user_content="合同违约金条款是什么",
            user_id=1,
            search_org_id=1,
            organization_id=1,
            conversation_id=None,
            file_ids=[],
            strict_mode=False,
            privacy_mode=False,
            event_queue=queue,
            knowledge_base_id="kb-other-org",
        )

    events = []
    while not queue.empty():
        events.append(queue.get_nowait())

    errors = [e for e in events if e.type == "error"]
    assert fake_rag.search_calls == 0, "跨组织/非法知识库不得触发任何检索"
    assert fake_rag.chat_stream_calls == 0
    assert _assistant_messages(added) == []
    assert len(errors) == 1
    assert errors[0].content == "目标知识库不存在或无访问权限"
    assert errors[0].debug_data == {"error_code": "KNOWLEDGE_BASE_NOT_FOUND"}
    assert rag_error_sse_payload(errors[0])["content"] == "目标知识库不存在或无访问权限"


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_kb_id", [12345, "k" * 65, "  " + "k" * 63])
async def test_run_rag_pipeline_invalid_kb_id_fails_closed_with_whitelisted_error(
    monkeypatch, bad_kb_id
):
    """Phase 1B (I7): 非字符串或原始长度 >64 的 knowledge_base_id 在校验/检索前拒绝。"""
    from app.api.v1.endpoints.chat import rag_error_sse_payload
    from app.services.knowledge_base_service import knowledge_base_service

    kb_get = AsyncMock()
    monkeypatch.setattr(knowledge_base_service, "get", kb_get)

    fake_rag = _FakeRag(hits=[_hit()])
    session, added = _mock_session()
    queue: asyncio.Queue = asyncio.Queue()

    with (
        patch("app.services.chat_service.rag_service", new=fake_rag),
        patch("app.services.chat_service._semantic_cache", new=_RecordingSemanticCache()),
        patch(
            "app.services.chat_service.get_memory_system",
            new=MagicMock(return_value=_FakeMemory()),
        ),
    ):
        await run_rag_pipeline(
            session=session,
            user_content="合同违约金条款是什么",
            user_id=1,
            search_org_id=1,
            organization_id=1,
            conversation_id=None,
            file_ids=[],
            strict_mode=False,
            privacy_mode=False,
            event_queue=queue,
            knowledge_base_id=bad_kb_id,
        )

    events = []
    while not queue.empty():
        events.append(queue.get_nowait())

    errors = [e for e in events if e.type == "error"]
    assert kb_get.await_count == 0
    assert fake_rag.search_calls == 0
    assert fake_rag.chat_stream_calls == 0
    assert _assistant_messages(added) == []
    assert len(errors) == 1
    assert errors[0].content == "目标知识库参数无效"
    assert errors[0].debug_data == {"error_code": "INVALID_KNOWLEDGE_BASE_ID"}
    assert rag_error_sse_payload(errors[0])["content"] == "目标知识库参数无效"


@pytest.mark.asyncio
async def test_run_rag_pipeline_file_ids_with_knowledge_base_id_validates_without_colliding_kwarg(
    monkeypatch,
):
    """Phase 1B (I6): 同时传 file_ids 与 knowledge_base_id 时校验 KB，按 document_ids 检索且不重复传参。"""
    from app.services.knowledge_base_service import knowledge_base_service

    class _RecordingFakeRag(_FakeRag):
        def __init__(self, **kwargs):
            super().__init__(**kwargs)
            self.search_kwargs: list[dict] = []

        async def search_knowledge_base(self, *args, **kwargs):
            self.search_kwargs.append(dict(kwargs))
            return await super().search_knowledge_base(*args, **kwargs)

    kb_get = AsyncMock(return_value=SimpleNamespace(id="kb-1", organization_id=1))
    monkeypatch.setattr(knowledge_base_service, "get", kb_get)

    fake_rag = _RecordingFakeRag(hits=[_hit()])
    session, _added = _mock_session()
    queue: asyncio.Queue = asyncio.Queue()

    with (
        patch("app.services.chat_service.rag_service", new=fake_rag),
        patch("app.services.chat_service._semantic_cache", new=_RecordingSemanticCache()),
        patch(
            "app.services.chat_service.get_memory_system",
            new=MagicMock(return_value=_FakeMemory()),
        ),
    ):
        await run_rag_pipeline(
            session=session,
            user_content="文档要点",
            user_id=1,
            search_org_id=1,
            organization_id=1,
            conversation_id=None,
            file_ids=["doc-1"],
            strict_mode=False,
            privacy_mode=False,
            event_queue=queue,
            knowledge_base_id="kb-1",
        )

    kb_get.assert_awaited_once_with(session, 1, "kb-1")
    assert len(fake_rag.search_kwargs) == 1
    assert fake_rag.search_kwargs[0].get("document_ids") == ["doc-1"]
    assert "knowledge_base_id" not in fake_rag.search_kwargs[0]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("bad_org_id", "expected_content", "expected_debug"),
    [
        (None, "当前用户未加入任何组织，无法进行知识库问答；请先加入组织后重试", None),
        (0, "目标知识库不存在或无访问权限", {"error_code": "KNOWLEDGE_BASE_NOT_FOUND"}),
        (False, "目标知识库不存在或无访问权限", {"error_code": "KNOWLEDGE_BASE_NOT_FOUND"}),
        (True, "目标知识库不存在或无访问权限", {"error_code": "KNOWLEDGE_BASE_NOT_FOUND"}),
    ],
)
async def test_run_rag_pipeline_kb_without_valid_org_fails_closed(
    monkeypatch, bad_org_id, expected_content, expected_debug
):
    """Phase 1B: knowledge_base_id 搭配非法/缺失 search_org_id 时必须 fail-closed 且零 DB/检索调用。"""
    from app.api.v1.endpoints.chat import rag_error_sse_payload
    from app.services.knowledge_base_service import knowledge_base_service

    kb_get = AsyncMock()
    monkeypatch.setattr(knowledge_base_service, "get", kb_get)

    fake_rag = _FakeRag(hits=[_hit()])
    session, added = _mock_session()
    queue: asyncio.Queue = asyncio.Queue()

    with (
        patch("app.services.chat_service.rag_service", new=fake_rag),
        patch("app.services.chat_service._semantic_cache", new=_RecordingSemanticCache()),
        patch(
            "app.services.chat_service.get_memory_system",
            new=MagicMock(return_value=_FakeMemory()),
        ),
    ):
        await run_rag_pipeline(
            session=session,
            user_content="合同违约金条款是什么",
            user_id=1,
            search_org_id=bad_org_id,
            organization_id=1,
            conversation_id=None,
            file_ids=[],
            strict_mode=False,
            privacy_mode=False,
            event_queue=queue,
            knowledge_base_id="kb-1",
        )

    events = []
    while not queue.empty():
        events.append(queue.get_nowait())

    errors = [e for e in events if e.type == "error"]
    assert kb_get.await_count == 0
    assert fake_rag.search_calls == 0
    assert fake_rag.chat_stream_calls == 0
    assert _assistant_messages(added) == []
    assert len(errors) == 1
    assert errors[0].content == expected_content
    assert errors[0].debug_data == expected_debug
    assert rag_error_sse_payload(errors[0])["content"] == expected_content

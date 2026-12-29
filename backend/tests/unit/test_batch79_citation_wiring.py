"""批次 79：引用核验接线判别测试（不使用 identity-fixture 掩盖生产路径）。

每个用例只替换检索/DB 边界，**不**替换 `verify_retrieval_results` 或其 seam；
删除 chat/public KB/agent tool/agent context/knowledge search 任一处接线，
或删除预置 quote 核验 → 对应用例红。
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.agent import core_tools
from app.agent.registry import ToolResult
from app.agent.service import AgentService
from app.api.v1.endpoints import knowledge as knowledge_api
from app.rag.citation_integrity import chunk_text_sha256, document_process_fingerprint
from app.rag.source_provenance import PARSER_ORIGINAL
from app.schemas.knowledge import KnowledgeSearchRequest
from app.services import public_kb_service
from app.services.chat_service import run_rag_pipeline
from app.services.knowledge_service import KnowledgeService

DOC_ID = "doc-wire"
CHUNK_ID = "chunk-wire"
TEXT = "第十条 存储原文必须可定位，快照漂移必须被拒绝。"
TAMPERED = "被篡改的检索快照：这段文字不在存储原文中。"
VERSION = 2
CONTENT_SHA = "a" * 64


def _stored_row():
    return SimpleNamespace(
        id=CHUNK_ID,
        document_id=DOC_ID,
        document_version=VERSION,
        chunk_sha256=chunk_text_sha256(TEXT),
        chunk_text=TEXT,
        original_text=TEXT,
        version_seq=VERSION,
        content_sha256=CONTENT_SHA,
    )


class _RowResult:
    def all(self):
        return [_stored_row()]


def _is_chunk_state_query(stmt) -> bool:
    text = str(stmt)
    return "document_chunks" in text and "content_sha256" in text


class _VerificationOnlySession:
    """仅供回读 chunk 状态的 DB 替身；其它查询不应发生。"""

    def __init__(self):
        self.closed = False

    async def execute(self, stmt):
        if _is_chunk_state_query(stmt):
            return _RowResult()
        raise AssertionError(f"unexpected query: {stmt}")

    async def close(self):
        self.closed = True


def _tampered_result() -> dict:
    return {
        "document_id": DOC_ID,
        "document_version": VERSION,
        "chunk_id": CHUNK_ID,
        # hash 与存储一致，漂移只发生在快照正文：只有回读存储原文才能发现。
        "chunk_sha256": chunk_text_sha256(TEXT),
        "document_process_fingerprint": document_process_fingerprint(VERSION, CONTENT_SHA),
        "original_text": TAMPERED,
        "text": TAMPERED,
        "snippet": TAMPERED,
        "text_provenance": PARSER_ORIGINAL,
        "filename": "legal.md",
        "score": 0.9,
        "relevance_score": 0.9,
    }


def _mock_chat_session():
    session = MagicMock()
    added: list = []
    session.add = MagicMock(side_effect=added.append)
    session.flush = AsyncMock()
    session.commit = AsyncMock()
    hist = MagicMock()
    hist.scalars.return_value.all.return_value = []
    hist.scalar_one_or_none = MagicMock(return_value=None)

    async def _execute(stmt):
        if _is_chunk_state_query(stmt):
            return _RowResult()
        return hist

    session.execute = AsyncMock(side_effect=_execute)
    return session, added


class _RecordingSemanticCache:
    async def get(self, *args, **kwargs):
        return None

    async def set(self, *args, **kwargs):
        return None


class _FakeMemory:
    _embedding_provider = object()

    def set_embedding_provider(self, provider):
        return None

    async def get_context(self, _query):
        return ""

    async def store_interaction(self, user_input, answer):
        return None


class _ChatRag:
    openai_client = object()

    def __init__(self):
        self.chat_stream_calls = 0

    async def get_embedding(self, _text):
        return None

    async def search_knowledge_base(self, *_args, **_kwargs):
        return [_tampered_result()], None

    async def chat_stream(self, _query, _context, _history=None, **_kwargs):
        self.chat_stream_calls += 1
        yield "不应生成的答案"

    def report_grounded(self, _has_sources):
        return None

    def get_last_token_usage(self):
        return None


@pytest.mark.asyncio
async def test_chat_wiring_rejects_tampered_snapshot_before_llm():
    fake_rag = _ChatRag()
    session, added = _mock_chat_session()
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
            user_content="存储原文是什么",
            user_id=1,
            search_org_id=1,
            organization_id=1,
            conversation_id=None,
            file_ids=[DOC_ID],
            strict_mode=True,
            privacy_mode=False,
            event_queue=queue,
        )

    events = []
    while not queue.empty():
        events.append(queue.get_nowait())
    errors = [event for event in events if event.type == "error"]
    assert errors, "删除 chat 核验接线后本用例会生成答案而不是拒答"
    assert errors[0].debug_data == {"error_code": "STRICT_NO_EVIDENCE"}
    assert fake_rag.chat_stream_calls == 0


@pytest.mark.asyncio
async def test_public_kb_search_wiring_drops_tampered_snapshot(monkeypatch):
    pipeline = MagicMock()
    pipeline.search_knowledge_base = AsyncMock(return_value=([_tampered_result()], None))
    monkeypatch.setattr(public_kb_service, "get_rag_pipeline", lambda: pipeline)
    monkeypatch.setattr(
        public_kb_service,
        "_searchable_whitelist",
        AsyncMock(return_value={DOC_ID: {"title": "公开标题"}}),
    )

    results = await public_kb_service.public_search(
        _VerificationOnlySession(),
        publication=SimpleNamespace(id="pub-wire", organization_id=1, created_by=1),
        query="引用",
        top_k=5,
    )
    assert results == [], "删除 public KB 核验接线后篡改快照会进入公开响应"


@pytest.mark.asyncio
async def test_agent_tool_wiring_returns_structured_failure_on_drift(monkeypatch):
    pipeline = MagicMock()
    pipeline.search_knowledge_base = AsyncMock(return_value=([_tampered_result()], None))
    monkeypatch.setattr("app.dependencies.get_rag_pipeline", lambda: pipeline)
    monkeypatch.setattr("app.core.database.AsyncSessionLocal", lambda: _VerificationOnlySession())

    out = await core_tools.search_knowledge_base("存储原文是什么", organization_id=1)

    assert isinstance(out, ToolResult), "删除 Agent 工具核验接线后会返回来源信封"
    assert out.success is False
    assert out.error is not None and out.error.code == "invalid_configuration"
    assert out.error.raw["status"] == "needs_rebuild"


class _NoopLoop:
    calls = 0

    def __init__(self, **_kwargs):
        type(self).calls += 1

    async def run(self, *_args, **_kwargs):
        yield SimpleNamespace(type="chunk", content="不应运行")


@pytest.mark.asyncio
async def test_agent_context_wiring_refuses_before_per_loop(monkeypatch):
    pipeline = MagicMock()
    pipeline.search_knowledge_base = AsyncMock(return_value=([_tampered_result()], None))
    monkeypatch.setattr("app.dependencies.get_rag_pipeline", lambda: pipeline)
    monkeypatch.setattr("app.core.database.AsyncSessionLocal", lambda: _VerificationOnlySession())
    monkeypatch.setattr("app.agent.service.PERAgentLoop", _NoopLoop)
    _NoopLoop.calls = 0

    service = AgentService(openai_client=object())
    events = [event async for event in service.search_and_chat("引用", organization_id=1)]

    assert events[0]["type"] == "error"
    assert events[0]["debug_data"]["code"] == "source_original_unavailable"
    assert _NoopLoop.calls == 0, "删除 Agent context 核验接线后 PER 环会被启动"


@pytest.mark.asyncio
async def test_knowledge_search_wiring_drops_tampered_snapshot(monkeypatch):
    with patch(
        "app.services.rag_service.RagServiceFacade.search_knowledge_base",
        new=AsyncMock(return_value=([_tampered_result()], None)),
    ):
        results, _debug = await KnowledgeService().search_knowledge_with_meta(
            "引用", 1, top_k=5, db=_VerificationOnlySession()
        )

    assert results == [], "删除 knowledge search 核验接线后篡改快照会进入搜索结果"


@pytest.mark.asyncio
async def test_public_kb_chat_wiring_drops_tampered_snapshot(monkeypatch):
    """匿名公开聊天（public_chat_context）删除核验调用 → 篡改快照进入引用。"""
    pipeline = MagicMock()
    pipeline.search_knowledge_base = AsyncMock(return_value=([_tampered_result()], None))
    monkeypatch.setattr(public_kb_service, "get_rag_pipeline", lambda: pipeline)
    monkeypatch.setattr(
        public_kb_service,
        "_searchable_whitelist",
        AsyncMock(return_value={DOC_ID: {"title": "公开标题"}}),
    )

    context, citations = await public_kb_service.public_chat_context(
        _VerificationOnlySession(),
        publication=SimpleNamespace(id="pub-wire", organization_id=1, created_by=1),
        query="引用",
        top_k=5,
    )
    assert context == [] and citations == [], (
        "删除 public_chat_context 核验调用后篡改快照会进入匿名聊天引用"
    )


@pytest.mark.asyncio
async def test_search_endpoint_passes_db_into_verification(monkeypatch):
    """/knowledge/search 删除 `db=db` 透传 → 服务层跳过核验，篡改快照进入结果。"""
    monkeypatch.setattr(
        knowledge_api.organization_settings_service,
        "ensure_monthly_quota",
        AsyncMock(return_value=None),
    )
    monkeypatch.setattr(knowledge_api, "_diagnose_empty_results", AsyncMock(return_value=("ok", 0)))
    request = KnowledgeSearchRequest(query="引用", organization_id=1, top_k=5)
    user = SimpleNamespace(id=1, organization_id=1, is_superuser=True)

    with patch(
        "app.services.rag_service.RagServiceFacade.search_knowledge_base",
        new=AsyncMock(return_value=([_tampered_result()], None)),
    ):
        out = await knowledge_api.search_knowledge(
            request, current_user=user, db=_VerificationOnlySession()
        )

    assert out["results"] == [], (
        "端点漏传 db=db 时服务层无法回读存储原文，篡改快照会被当作 verified 结果返回"
    )


# ── Phase 3A: anchor_bboxes/section_path 权威透传与 claim_grounding 接线 ──


@pytest.mark.asyncio
async def test_verify_retrieval_results_uses_authoritative_bboxes_and_strips_forged(monkeypatch):
    """变异点：
    - 核验通过行未用 DB 的 anchor_bboxes/section_path 覆盖快照值 → 伪造坐标框被前端绘制；
    - 降级行未剥离快照 anchor_bboxes/section_path → legacy 行误带高亮坐标框。
    """
    from app.rag.citation_integrity import chunk_text_sha256, document_process_fingerprint
    from app.services import chat_service, citation_verification_service

    text = "违约金为每日合同金额的5%。"
    chash = chunk_text_sha256(text)
    fp = document_process_fingerprint(2, "c" * 64)
    db_bbox = [{"page": 3, "x0": 0.1, "y0": 0.2, "x1": 0.8, "y1": 0.25}]
    forged_bbox = [{"page": 1, "x0": 0.0, "y0": 0.0, "x1": 1.0, "y1": 1.0}]

    monkeypatch.setattr(
        citation_verification_service,
        "load_current_chunk_state",
        AsyncMock(
            return_value={
                CHUNK_ID: {
                    "chunk_sha256": chash,
                    "document_id": DOC_ID,
                    "document_version": 2,
                    "original_text": text,
                    "chunk_text": text,
                    "document_content_sha256": "c" * 64,
                    "document_process_fingerprint": fp,
                    "role": "child",
                    "chunk_index": 0,
                    "section_path": "第四章 > 第十二条",
                    "anchor_bboxes": db_bbox,
                }
            }
        ),
    )

    good_snap = {
        "document_id": DOC_ID,
        "chunk_id": CHUNK_ID,
        "document_version": 2,
        "chunk_sha256": chash,
        "document_process_fingerprint": fp,
        "original_text": text,
        "text_provenance": "parser_original",
        "section_path": "伪造章节",
        "anchor_bboxes": forged_bbox,
        "page_number": 3,
    }
    verified = await citation_verification_service.verify_retrieval_results(
        [good_snap],
        query="违约金",
        mode="strict",
        organization_id=1,
        db=_VerificationOnlySession(),
    )
    assert len(verified) == 1
    assert verified[0]["section_path"] == "第四章 > 第十二条"
    assert verified[0]["anchor_bboxes"] == db_bbox

    # build_sources_list 仅对 parser_original 输出 anchorBboxes / sectionPath
    sources = chat_service.build_sources_list(verified, query="违约金")
    assert sources[0]["anchorBboxes"] == db_bbox
    assert sources[0]["sectionPath"] == "第四章 > 第十二条"

    legacy_snap = {
        "document_id": DOC_ID,
        "chunk_id": "legacy-c1",
        "text": "旧文本",
        "text_provenance": "legacy_unverified",
        "section_path": "伪造章节",
        "anchor_bboxes": forged_bbox,
    }
    demoted = await citation_verification_service.verify_retrieval_results(
        [legacy_snap],
        query="旧",
        mode="compat",
        organization_id=1,
        db=_VerificationOnlySession(),
    )
    assert len(demoted) == 1
    assert "anchor_bboxes" not in demoted[0]
    assert "section_path" not in demoted[0]
    assert chat_service.build_sources_list([legacy_snap], query="旧") == []
    monkeypatch.setattr(chat_service.settings, "RAG_SOURCE_PROVENANCE_MODE", "compat")
    legacy_sources = chat_service.build_sources_list([legacy_snap], query="旧")
    assert legacy_sources[0]["anchorBboxes"] == []
    assert legacy_sources[0]["sectionPath"] is None


def test_rag_event_and_share_snapshot_claim_grounding_boundary():
    """变异点：
    - RAGEvent 缺少 claim_grounding 字段 → SSE/WS 无法下发逐断言核验结果；
    - 公开分享 allowlist 泄露 claimGrounding → 破坏公开链接最小字段白名单。
    """
    import inspect

    from app.api.v1.endpoints import chat as chat_api
    from app.services.chat_service import RAGEvent

    evt = RAGEvent(type="message", content="ok", claim_grounding={"status": "verified"})
    assert evt.claim_grounding == {"status": "verified"}
    share_src = inspect.getsource(chat_api.get_shared_conversation)
    assert "claimGrounding" not in share_src

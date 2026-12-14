"""批次八十 P1：引用核验接入 OpenAI 兼容 / 工作流知识面，Markdown 全 DTO。

变异点：
- 工作流知识节点不调用 ``verify_retrieval_results`` → 工作流用例 RED；
- OpenAI ``retrieve_context`` 不传 db / 不核验 → OpenAI 用例 RED；
- 端点 ``_retrieve`` 漏传 db → 端点接线路用例 RED；
- Markdown 导出行删掉 document/chunk id 或 hash → 导出用例 RED。
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from app.agent.commands.builtins import _citation_export_line
from app.api.v1.endpoints import openai_compat as openai_endpoint
from app.rag.citation_integrity import chunk_text_sha256, document_process_fingerprint
from app.rag.source_provenance import PARSER_ORIGINAL
from app.services import openai_compat_service as compat
from app.services.workflow_engine import KnowledgeSearchNodeExecutor, WorkflowState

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
    async def execute(self, stmt):
        if _is_chunk_state_query(stmt):
            return _RowResult()
        raise AssertionError(f"unexpected query: {stmt}")

    async def close(self):
        return None


class _FactoryContext:
    def __init__(self, session):
        self.session = session

    async def __aenter__(self):
        return self.session

    async def __aexit__(self, *args):
        return False


def _tampered_result() -> dict:
    return {
        "document_id": DOC_ID,
        "document_version": VERSION,
        "chunk_id": CHUNK_ID,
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


def _workflow_state() -> WorkflowState:
    return {
        "input": {"text": "存储原文是什么"},
        "messages": [],
        "current_node": None,
        "node_outputs": {},
        "context": {},
        "errors": [],
        "memory": {},
        "iteration_count": 0,
        "tool_results": [],
    }


@pytest.mark.asyncio
async def test_workflow_knowledge_node_verifies_against_stored_original(monkeypatch):
    """工作流知识节点注入会话工厂后，篡改快照必须被 strict 丢弃。"""
    from app.core.config import settings
    from app.schemas.workflow import WorkflowNode

    monkeypatch.setattr(settings, "RAG_SOURCE_PROVENANCE_MODE", "strict")

    async def fake_search(self, query, organization_id, top_k=5, **kwargs):
        return [_tampered_result()], None

    monkeypatch.setattr(
        "app.services.rag_service.RagServiceFacade.search_knowledge_base", fake_search
    )
    node = WorkflowNode(id="n1", type="tool_search", data={}, position={"x": 0, "y": 0})
    executor = KnowledgeSearchNodeExecutor(node)
    executor.organization_id = 1
    executor.user_id = 1
    executor.citation_session_factory = lambda: _FactoryContext(_VerificationOnlySession())

    result = await executor.execute(_workflow_state())

    assert result["context"]["knowledge_context"] == ""
    assert result["context"]["knowledge_sources"] == []
    assert TAMPERED not in result["context"]["knowledge_context"]


@pytest.mark.asyncio
async def test_openai_compat_retrieve_context_verifies_when_db_given(monkeypatch):
    """OpenAI 兼容检索传入 db 时必须回读原文；篡改快照不得进入上下文。"""
    from app.core.config import settings

    monkeypatch.setattr(settings, "RAG_SOURCE_PROVENANCE_MODE", "strict")
    with patch(
        "app.services.rag_service.RagServiceFacade.search_knowledge_base",
        new=AsyncMock(return_value=([_tampered_result()], None)),
    ):
        results = await compat.retrieve_context(
            organization_id=1,
            query="引用",
            user_id=1,
            knowledge_base_id=None,
            top_k=5,
            db=_VerificationOnlySession(),
        )
    assert results == [], "OpenAI 兼容路径未核验，篡改快照进入上下文"


@pytest.mark.asyncio
async def test_openai_endpoint_passes_db_into_retrieval():
    """端点 ``_retrieve`` 必须把请求 db 传给兼容服务（否则核验永远跳过）。"""
    sentinel = object()
    with patch.object(
        openai_endpoint.compat,
        "retrieve_context",
        new=AsyncMock(return_value=[]),
    ) as retrieve:
        await openai_endpoint._retrieve(
            organization_id=1,
            turn=compat.ChatTurn(query="q", history=[], system_prompt=None),
            user_id=1,
            knowledge_base_id=None,
            top_k=5,
            db=sentinel,
        )
    assert retrieve.await_args.kwargs["db"] is sentinel


def test_markdown_export_line_carries_full_citation_dto():
    """Markdown 引用行必须带 document/chunk id、版本与两种 hash。"""
    source = {
        "rank": 1,
        "documentId": DOC_ID,
        "documentVersion": VERSION,
        "chunkId": CHUNK_ID,
        "pageNumber": 3,
        "clauseNo": ["10.2"],
        "startPos": 10,
        "endPos": 42,
        "quote": TEXT,
        "quoteSha256": "q" * 64,
        "chunkSha256": "c" * 64,
        "documentProcessFingerprint": "f" * 64,
        "stale": False,
        "liveSourceStale": False,
        "verified": True,
        "textProvenance": "parser_original",
    }
    line = _citation_export_line(source, 1)
    for expected in (
        DOC_ID,
        f"版本 {VERSION}",
        CHUNK_ID,
        "q" * 64,
        "c" * 64,
        "f" * 12,
        "第 3 页",
        "条款 10.2",
        "字符 10-42",
    ):
        assert expected in line, f"Markdown 引用行缺少 {expected}"

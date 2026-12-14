"""批次四十一：入站 MCP ``ask_knowledge_base``（带引用与配额）。

验收矩阵：

- tools/list：第六个只读工具，annotations 只读，query/top_k/max_answer_chars 有界；
- 成功：viewer_user_id 必传、KB 范围、运行时策略/掩码、答案与引用有界、
  引用去重上限 10、usage(source=mcp/feature=mcp_ask) 与审计落账；
- 无上下文：不调用 LLM、usage 全零、no_context=true；
- 配额：超限在检索/LLM 之前返回安全 ToolError，审计 quota_exceeded；
- 跨组织 / 不存在 KB：同一 not-found 文案，不触发检索；
- 错误映射：检索不可用 / LLM 未配置 / 上游失败只返回固定安全文案，不泄露内部异常；
- 审计/记账失败不破坏已生成的答案；空白 query 拒绝并审计 invalid_query。

变异判别力（任一被删则对应用例红）：
- 跳过配额检查 → 配额用例红；
- 检索不传 viewer_user_id → 成功用例红；
- 跨组织 KB 放行（绕过 resolve_model_target）→ 跨组织用例红；
- 无上下文仍调用 LLM → 无上下文用例红；
- 不记 usage / 不写审计 → 成功与失败用例红；
- 答案/引用不设上限 → 截断/去重用例红；
- ToolError 携带内部异常文本 → 错误映射用例红。
"""

from __future__ import annotations

import json
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx2
import pytest
from mcp.client.session import ClientSession
from mcp.client.streamable_http import streamable_http_client
from mcp.types import TextContent
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

import app.models  # noqa: F401 — 注册全部表，供 create_all
from app.api.v1.endpoints import mcp as mcp_endpoint
from app.core.config import settings
from app.core.database import Base
from app.mcp_server import server as mcp_server_module
from app.mcp_server import tools as mcp_tools
from app.models.knowledge_base import KnowledgeBase
from app.models.organization import Organization, user_organization
from app.models.organization_settings import OrganizationSettings
from app.models.token_usage import TokenUsageRecord
from app.models.user import User
from app.services import openai_compat_service
from app.services.api_key_service import api_key_service

BASE_URL = "http://testserver"
MCP_URL = f"{BASE_URL}/api/v1/mcp/server"

ORG_ID = 42
OTHER_ORG_ID = 43
USER_ID = 7
OTHER_ORG_USER_ID = 8

KB_ALPHA = "kb-alpha"
KB_EMPTY = "kb-empty"
KB_OTHER_ORG = "kb-other"
KB_MISSING = "kb-missing"

ASK_TOOL = "ask_knowledge_base"
AUDIT_ACTION = "mcp_ask_knowledge_base"


class FakeAudit:
    def __init__(self) -> None:
        self.calls: list[dict] = []
        self.fail = False

    async def log_activity(self, **kwargs) -> None:
        if self.fail:
            raise RuntimeError("audit store down")
        self.calls.append(kwargs)


class FakeCompat:
    """替身：检索/生成完全不触网；记录调用参数供断言。"""

    def __init__(self) -> None:
        self.retrieve_results: list[dict] = []
        self.retrieve_error: Exception | None = None
        self.retrieve_calls: list[dict] = []
        self.completion_answer: str = "知识库答案"
        self.completion_error: Exception | None = None
        self.completion_calls: list[dict] = []
        self.usage: tuple[int, int] | None = None

    async def retrieve_context(self, **kwargs):
        self.retrieve_calls.append(kwargs)
        if self.retrieve_error is not None:
            raise self.retrieve_error
        return list(self.retrieve_results)

    async def collect_completion(self, **kwargs):
        self.completion_calls.append(kwargs)
        if self.completion_error is not None:
            raise self.completion_error
        return self.completion_answer

    def current_token_usage(self):
        return self.usage


def _tool_text(result) -> str:
    return "\n".join(block.text for block in result.content if isinstance(block, TextContent))


def _tool_json(result) -> dict:
    return json.loads(_tool_text(result))


@asynccontextmanager
async def _sdk_session(env, raw_key: str):
    headers = {"Authorization": f"Bearer {raw_key}"}
    async with env.inbound.session_lifespan():
        async with httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=env.app),
            base_url=BASE_URL,
            headers=headers,
        ) as http_client:
            async with streamable_http_client(MCP_URL, http_client=http_client) as (read, write):
                async with ClientSession(read, write) as session:
                    yield session


@asynccontextmanager
async def _open_session(env, raw_key: str):
    """已 initialize 的 SDK 会话；同一 inbound 实例只能 run 一次 lifespan。"""
    async with _sdk_session(env, raw_key) as session:
        await session.initialize()
        yield session


async def _call(env, raw_key: str, arguments: dict, tool: str = ASK_TOOL):
    async with _open_session(env, raw_key) as session:
        return await session.call_tool(tool, arguments)


@pytest.fixture
async def env(monkeypatch):
    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)

    async with factory() as session:
        session.add_all(
            [
                Organization(id=ORG_ID, name="Org Own", owner_id=USER_ID),
                Organization(id=OTHER_ORG_ID, name="Org Other", owner_id=OTHER_ORG_USER_ID),
                User(
                    id=USER_ID,
                    username="ask-tool-owner",
                    email="ask-owner@example.com",
                    hashed_password="x",
                    is_active=True,
                    organization_id=ORG_ID,
                ),
                User(
                    id=OTHER_ORG_USER_ID,
                    username="ask-tool-other",
                    email="ask-other@example.com",
                    hashed_password="x",
                    is_active=True,
                    organization_id=OTHER_ORG_ID,
                ),
                KnowledgeBase(id=KB_ALPHA, organization_id=ORG_ID, name="Alpha"),
                KnowledgeBase(id=KB_EMPTY, organization_id=ORG_ID, name="Empty"),
                KnowledgeBase(id=KB_OTHER_ORG, organization_id=OTHER_ORG_ID, name="Other"),
            ]
        )
        await session.execute(
            user_organization.insert(),
            [
                {"user_id": USER_ID, "organization_id": ORG_ID},
                {"user_id": OTHER_ORG_USER_ID, "organization_id": OTHER_ORG_ID},
            ],
        )
        await session.commit()

    fake_audit = FakeAudit()
    fake = FakeCompat()
    usage_recorder = AsyncMock()

    monkeypatch.setattr(mcp_tools, "audit_service", fake_audit)
    monkeypatch.setattr(openai_compat_service, "retrieve_context", fake.retrieve_context)
    monkeypatch.setattr(openai_compat_service, "collect_completion", fake.collect_completion)
    monkeypatch.setattr(openai_compat_service, "current_token_usage", fake.current_token_usage)
    monkeypatch.setattr("app.api.v1.endpoints.token_usage.record_token_usage", usage_recorder)
    monkeypatch.setattr(settings, "MCP_SERVER_ENABLED", True)
    monkeypatch.setattr(settings, "MCP_SERVER_RATE_LIMIT_PER_MINUTE", 1000)
    monkeypatch.setattr(settings, "MCP_SERVER_MAX_TOP_K", 10)
    monkeypatch.setattr(settings, "MCP_SERVER_MAX_CHARS", 20_000)

    inbound = mcp_server_module.create_inbound_mcp_server(session_factory=factory)
    monkeypatch.setattr(mcp_server_module, "get_inbound_mcp_server", lambda: inbound)

    from fastapi import FastAPI

    test_app = FastAPI()
    test_app.include_router(mcp_endpoint.router, prefix="/api/v1/mcp")

    async def make_key(user_id: int = USER_ID) -> str:
        async with factory() as session:
            user = await session.get(User, user_id)
            _, raw = await api_key_service.create_key(
                session,
                user=user,
                name="mcp-ask-test",
                scopes=["knowledge:read"],
                org_id=None,
            )
            return raw

    async def set_org_settings(**values) -> None:
        used_tokens = int(values.pop("used_tokens", 0))
        used_cost = float(values.pop("used_cost", 0.0))
        async with factory() as session:
            row = (
                (
                    await session.execute(
                        select(OrganizationSettings).where(
                            OrganizationSettings.organization_id == ORG_ID
                        )
                    )
                )
                .scalars()
                .first()
            )
            if row is None:
                row = OrganizationSettings(organization_id=ORG_ID)
                session.add(row)
            for key, value in values.items():
                setattr(row, key, value)
            if used_tokens or used_cost:
                session.add(
                    TokenUsageRecord(
                        user_id=USER_ID,
                        organization_id=ORG_ID,
                        model="seed",
                        source="seed",
                        input_tokens=used_tokens,
                        output_tokens=0,
                        cost_usd=used_cost or None,
                    )
                )
            await session.commit()

    yield SimpleNamespace(
        app=test_app,
        inbound=inbound,
        factory=factory,
        make_key=make_key,
        set_org_settings=set_org_settings,
        fake=fake,
        audit=fake_audit,
        usage_recorder=usage_recorder,
    )

    await engine.dispose()


# ── tools/list ───────────────────────────────────────────────────────


async def test_tools_list_exposes_ask_with_readonly_bounded_schema(env):
    raw = await env.make_key()
    async with _sdk_session(env, raw) as session:
        await session.initialize()
        tools = await session.list_tools()
    by_name = {tool.name: tool for tool in tools.tools}
    assert ASK_TOOL in by_name

    tool = by_name[ASK_TOOL]
    assert tool.description
    annotations = tool.annotations
    assert annotations is not None
    assert annotations.read_only_hint is True
    assert annotations.destructive_hint is False
    assert annotations.idempotent_hint is True
    assert annotations.open_world_hint is False

    schema = tool.input_schema
    assert schema["type"] == "object"
    props = schema["properties"]
    assert props["query"]["minLength"] == 1
    assert props["query"]["maxLength"] == 2_000
    assert props["top_k"]["minimum"] == 1
    assert props["top_k"]["default"] == 8
    assert props["max_answer_chars"]["minimum"] == 1
    assert props["max_answer_chars"]["default"] == 4_000
    kb_branches = [
        branch for branch in props["knowledge_base_id"]["anyOf"] if branch.get("type") == "string"
    ]
    assert len(kb_branches) == 1
    assert kb_branches[0]["minLength"] == 1
    assert kb_branches[0]["maxLength"] == 64


# ── 成功路径 ─────────────────────────────────────────────────────────


async def test_ask_success_passes_viewer_acl_and_records_usage_and_audit(env):
    env.fake.retrieve_results = [
        {"document_id": "doc-a", "filename": "a.pdf", "score": 0.9},
        {"document_id": "doc-a", "filename": "a.pdf", "score": 0.8},
        {"document_id": "doc-b", "title": "Budget", "relevance_score": 0.7},
    ]
    env.fake.completion_answer = "根据合同，付款期为 30 天。"
    env.fake.usage = (12, 7)
    raw = await env.make_key()

    result = await _call(env, raw, {"query": "  合同付款期  "})

    assert result.is_error is False
    payload = _tool_json(result)
    assert payload["answer"] == "根据合同，付款期为 30 天。"
    assert payload["no_context"] is False
    assert payload["truncated"] is False
    assert payload["usage"] == {"input_tokens": 12, "output_tokens": 7}

    citations = payload["citations"]
    assert len(citations) == 2
    for citation in citations:
        assert set(citation) == {"cite_id", "document_id", "title", "score"}
        assert citation["cite_id"].startswith("cite_")
    by_doc = {citation["document_id"]: citation for citation in citations}
    assert by_doc["doc-a"]["title"] == "a.pdf"
    assert by_doc["doc-a"]["score"] == 0.9
    assert by_doc["doc-b"]["title"] == "Budget"

    # 检索：组织范围、去空白 query、viewer ACL 必传、KB 全范围、top_k 默认 8
    # 与运行时策略默认 5 取较小值。
    call = env.fake.retrieve_calls[-1]
    assert call["organization_id"] == ORG_ID
    assert call["query"] == "合同付款期"
    assert call["user_id"] == USER_ID
    assert call["knowledge_base_id"] is None
    assert call["top_k"] == 5
    assert call.get("db") is not None, "MCP ask 未传独立核验会话（引用核验被绕过）"

    completion = env.fake.completion_calls[-1]
    assert completion["history"] == []
    assert completion["system_prompt"] is None
    assert completion["enable_masking"] is True
    assert completion["model"]
    assert completion["context_results"] == env.fake.retrieve_results

    env.usage_recorder.assert_awaited_once()
    usage_kwargs = env.usage_recorder.await_args.kwargs
    assert usage_kwargs["source"] == "mcp"
    assert usage_kwargs["feature"] == "mcp_ask"
    assert usage_kwargs["organization_id"] == ORG_ID
    assert usage_kwargs["user_id"] == USER_ID
    assert (usage_kwargs["input_tokens"], usage_kwargs["output_tokens"]) == (12, 7)
    assert usage_kwargs["model"]

    assert len(env.audit.calls) == 1
    audit_call = env.audit.calls[0]
    assert audit_call["action"] == AUDIT_ACTION
    assert audit_call["target_type"] == "mcp_tool"
    detail = json.loads(audit_call["detail"])
    assert detail["outcome"] == "success"
    assert detail["result_count"] == 2
    assert detail["organization_id"] == ORG_ID
    serialized = json.dumps(audit_call, ensure_ascii=False)
    assert "合同付款期" not in serialized
    assert "付款期为 30 天" not in serialized
    assert raw not in serialized


async def test_ask_scopes_retrieval_to_requested_kb(env):
    env.fake.retrieve_results = [{"document_id": "doc-a", "filename": "a.pdf", "score": 0.5}]
    raw = await env.make_key()

    result = await _call(env, raw, {"query": "question", "knowledge_base_id": KB_ALPHA})

    assert result.is_error is False
    assert env.fake.retrieve_calls[-1]["knowledge_base_id"] == KB_ALPHA


# ── 无上下文 ─────────────────────────────────────────────────────────


async def test_ask_no_context_short_circuits_llm_with_zero_usage(env):
    env.fake.retrieve_results = []
    env.fake.completion_error = AssertionError("LLM must not be called when there is no context")
    raw = await env.make_key()

    result = await _call(env, raw, {"query": "nothing relevant"})

    assert result.is_error is False
    payload = _tool_json(result)
    assert payload == {
        "answer": "",
        "citations": [],
        "no_context": True,
        "truncated": False,
        "usage": {"input_tokens": 0, "output_tokens": 0},
    }
    assert env.fake.completion_calls == []
    env.usage_recorder.assert_not_awaited()
    detail = json.loads(env.audit.calls[-1]["detail"])
    assert detail["outcome"] == "success"
    assert detail["no_context"] is True
    assert detail["result_count"] == 0


# ── 配额 ─────────────────────────────────────────────────────────────


async def test_ask_quota_exceeded_before_retrieval_and_llm(env):
    await env.set_org_settings(monthly_token_quota=100, used_tokens=150)
    env.fake.retrieve_results = [{"document_id": "doc-a", "filename": "a.pdf", "score": 0.5}]
    raw = await env.make_key()

    result = await _call(env, raw, {"query": "question"})

    assert result.is_error is True
    text = _tool_text(result)
    assert "Organization monthly token quota exceeded" in text
    # 安全文案不回显用量数字/内部异常。
    assert "150" not in text
    assert env.fake.retrieve_calls == []
    assert env.fake.completion_calls == []
    env.usage_recorder.assert_not_awaited()
    detail = json.loads(env.audit.calls[-1]["detail"])
    assert detail["outcome"] == "quota"


async def test_ask_cost_quota_exceeded_before_retrieval_and_llm(env):
    """批次六十一：成本配额同样在检索/LLM 之前硬停，安全文案不回显金额。"""
    await env.set_org_settings(monthly_cost_quota_usd=1, used_cost=5.0)
    env.fake.retrieve_results = [{"document_id": "doc-a", "filename": "a.pdf", "score": 0.5}]
    raw = await env.make_key()

    result = await _call(env, raw, {"query": "question"})

    assert result.is_error is True
    text = _tool_text(result)
    assert "Organization monthly cost quota exceeded" in text
    assert "5" not in text
    assert env.fake.retrieve_calls == []
    assert env.fake.completion_calls == []
    env.usage_recorder.assert_not_awaited()
    detail = json.loads(env.audit.calls[-1]["detail"])
    assert detail["outcome"] == "quota"


# ── 跨组织 KB ────────────────────────────────────────────────────────


async def test_ask_cross_org_and_missing_kb_share_one_not_found_message(env):
    env.fake.retrieve_results = [{"document_id": "doc-a", "filename": "a.pdf", "score": 0.5}]
    raw = await env.make_key()

    async with _open_session(env, raw) as session:
        other = await session.call_tool(
            ASK_TOOL, {"query": "question", "knowledge_base_id": KB_OTHER_ORG}
        )
        missing = await session.call_tool(
            ASK_TOOL, {"query": "question", "knowledge_base_id": KB_MISSING}
        )

    assert other.is_error is True
    assert missing.is_error is True
    other_text = _tool_text(other)
    missing_text = _tool_text(missing)
    assert "Knowledge base not found" in other_text
    assert "Knowledge base not found" in missing_text
    assert other_text == missing_text
    # 不泄露 resolve_model_target 的内部文案或 KB 存在性。
    assert "无权访问" not in other_text
    assert KB_OTHER_ORG not in other_text
    # 两次失败都不得进入检索/LLM。
    assert env.fake.retrieve_calls == []
    assert env.fake.completion_calls == []
    outcomes = [json.loads(call["detail"])["outcome"] for call in env.audit.calls]
    assert outcomes == ["not_found", "not_found"]


# ── 参数 clamp / 截断 ────────────────────────────────────────────────


async def test_ask_clamps_top_k_to_server_cap_and_runtime_policy(env, monkeypatch):
    monkeypatch.setattr(settings, "MCP_SERVER_MAX_TOP_K", 3)
    env.fake.retrieve_results = [{"document_id": "doc-a", "filename": "a.pdf", "score": 0.5}]
    raw = await env.make_key()

    async with _open_session(env, raw) as session:
        await env.set_org_settings(retrieval_top_k=10)
        await session.call_tool(ASK_TOOL, {"query": "question", "top_k": 99})
        assert env.fake.retrieve_calls[-1]["top_k"] == 3

        await env.set_org_settings(retrieval_top_k=2)
        await session.call_tool(ASK_TOOL, {"query": "question", "top_k": 99})
        assert env.fake.retrieve_calls[-1]["top_k"] == 2


async def test_ask_truncates_answer_to_server_capped_max_chars(env, monkeypatch):
    monkeypatch.setattr(settings, "MCP_SERVER_MAX_CHARS", 50)
    env.fake.retrieve_results = [{"document_id": "doc-a", "filename": "a.pdf", "score": 0.5}]
    env.fake.completion_answer = "x" * 500
    env.fake.usage = (3, 2)
    raw = await env.make_key()

    result = await _call(env, raw, {"query": "question", "max_answer_chars": 10_000})

    assert result.is_error is False
    payload = _tool_json(result)
    assert len(payload["answer"]) == 50
    assert payload["answer"] == "x" * 50
    assert payload["truncated"] is True
    detail = json.loads(env.audit.calls[-1]["detail"])
    assert detail["truncated"] is True


async def test_ask_uses_org_privacy_policy_for_masking(env):
    await env.set_org_settings(allow_privacy_mode=False)
    env.fake.retrieve_results = [{"document_id": "doc-a", "filename": "a.pdf", "score": 0.5}]
    raw = await env.make_key()

    result = await _call(env, raw, {"query": "question"})

    assert result.is_error is False
    assert env.fake.completion_calls[-1]["enable_masking"] is False


# ── 引用去重 / 上限 ─────────────────────────────────────────────────


async def test_ask_citations_are_deduped_capped_and_keep_best_score(env):
    results = [
        {"document_id": f"doc-{index}", "filename": f"f{index}.pdf", "score": 0.50 + index / 100}
        for index in range(10)
    ]
    # 第 11/12 条：前 10 个文档已满，重复文档仍应合并更高分；新文档必须被丢弃。
    results.append({"document_id": "doc-0", "filename": "f0.pdf", "score": 0.99})
    results.append({"document_id": "doc-10", "filename": "f10.pdf", "score": 0.95})
    env.fake.retrieve_results = results
    raw = await env.make_key()

    result = await _call(env, raw, {"query": "question"})

    assert result.is_error is False
    citations = _tool_json(result)["citations"]
    assert len(citations) == 10
    document_ids = [citation["document_id"] for citation in citations]
    assert len(set(document_ids)) == 10
    assert "doc-10" not in document_ids
    by_doc = {citation["document_id"]: citation for citation in citations}
    assert by_doc["doc-0"]["score"] == 0.99
    cite_ids = [citation["cite_id"] for citation in citations]
    assert len(set(cite_ids)) == 10


# ── 错误映射 ─────────────────────────────────────────────────────────


async def test_ask_error_mapping_never_leaks_internal_text(env):
    from app.rag.errors import LLMNotConfiguredError, RetrievalUnavailableError

    env.fake.retrieve_error = RetrievalUnavailableError(
        "ES at 10.0.0.5 refused; token=sk-retrieval-secret"
    )
    raw = await env.make_key()

    async with _open_session(env, raw) as session:
        retrieval = await session.call_tool(ASK_TOOL, {"query": "question"})
        assert retrieval.is_error is True
        retrieval_text = _tool_text(retrieval)
        assert "Knowledge retrieval is temporarily unavailable" in retrieval_text
        assert "10.0.0.5" not in retrieval_text
        assert "sk-retrieval-secret" not in retrieval_text

        env.fake.retrieve_error = None
        env.fake.retrieve_results = [{"document_id": "doc-a", "filename": "a.pdf", "score": 0.5}]
        env.fake.usage = (5, 0)

        env.fake.completion_error = LLMNotConfiguredError("OPENAI_API_KEY=sk-live-secret")
        not_configured = await session.call_tool(ASK_TOOL, {"query": "question"})
        assert not_configured.is_error is True
        nc_text = _tool_text(not_configured)
        assert "LLM service is not configured" in nc_text
        assert "sk-live-secret" not in nc_text

        from app.core.llm_failures import UserLLMRequestError

        env.fake.completion_error = UserLLMRequestError("upstream 500 body=sk-upstream")
        upstream = await session.call_tool(ASK_TOOL, {"query": "question"})
        assert upstream.is_error is True
        up_text = _tool_text(upstream)
        assert "Answer generation failed" in up_text
        assert "sk-upstream" not in up_text

        env.fake.completion_error = RuntimeError("db password=root-secret")
        unexpected = await session.call_tool(ASK_TOOL, {"query": "question"})
        assert unexpected.is_error is True
        un_text = _tool_text(unexpected)
        assert "Answer generation failed" in un_text
        assert "root-secret" not in un_text
        assert "Traceback" not in un_text

    outcomes = [json.loads(call["detail"])["outcome"] for call in env.audit.calls]
    assert outcomes == [
        "retrieval_unavailable",
        "generation_failed",
        "generation_failed",
        "generation_failed",
    ]
    # 上游失败前已产生的 token 也如实入账（两次成功的失败调用之间有 3 次
    # generation_failed：LLMNotConfigured / UserLLMRequestError / RuntimeError）。
    assert env.usage_recorder.await_count == 3
    for call in env.usage_recorder.await_args_list:
        assert call.kwargs["source"] == "mcp"
        assert call.kwargs["feature"] == "mcp_ask"
        assert (call.kwargs["input_tokens"], call.kwargs["output_tokens"]) == (5, 0)


# ── 韧性 ─────────────────────────────────────────────────────────────


async def test_ask_audit_and_usage_failures_do_not_break_answer(env):
    env.audit.fail = True
    env.usage_recorder.side_effect = RuntimeError("ledger down")
    env.fake.retrieve_results = [{"document_id": "doc-a", "filename": "a.pdf", "score": 0.5}]
    env.fake.completion_answer = "答案仍然返回"
    env.fake.usage = (4, 6)
    raw = await env.make_key()

    result = await _call(env, raw, {"query": "question"})

    assert result.is_error is False
    assert _tool_json(result)["answer"] == "答案仍然返回"


async def test_ask_whitespace_query_is_rejected_and_audited(env):
    raw = await env.make_key()

    result = await _call(env, raw, {"query": "   "})

    assert result.is_error is True
    assert "query must not be empty" in _tool_text(result)
    assert env.fake.retrieve_calls == []
    assert env.fake.completion_calls == []
    detail = json.loads(env.audit.calls[-1]["detail"])
    assert detail["outcome"] == "invalid_query"

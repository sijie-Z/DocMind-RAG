"""批次三十一：入站 MCP 只读工具扩展（知识库/文档列表与文档元数据）。

验收矩阵：

- tools/list 暴露六个工具；只读工具 annotations 只读、参数有界；
- list_knowledge_bases：组织隔离、名称搜索、分页、document_count 按 viewer ACL；
- list_documents：kb/status 过滤、分页、私有/跨组织不可见、跨组织 kb 空页同形、
  不返回正文；
- get_document_metadata：字段完整且无正文、ACL、跨组织/私有/不存在统一 not-found；
- 审计：每次调用落 mcp_tool_call，字段有界且不含搜索词/文件名/正文/key；
  DB/服务失败 → 有界 ToolError + outcome=error；
- 非法参数（Pydantic 边界）→ 有界工具错误，不是 500。

变异判别力（任一被删则对应用例红）：
- 去掉知识库/文档查询的组织过滤 → 组织隔离用例红；
- 去掉私有 ACL 条件 → 私有文档用例红；
- 忽略分页 offset/limit → 分页用例红；
- 忽略 status 过滤 → 状态过滤用例红；
- metadata 返回正文 → 字段集合用例红；
- 去掉 ok/error 审计 → 审计用例红；
- 跨组织与不存在 not-found 文案不一致 → 统一 not-found 用例红。
"""

from __future__ import annotations

import json
from contextlib import asynccontextmanager
from types import SimpleNamespace

import httpx2
import pytest
from mcp.client.session import ClientSession
from mcp.client.streamable_http import streamable_http_client
from mcp.types import TextContent
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

import app.models  # noqa: F401 — 注册全部表，供 create_all
from app.api.v1.endpoints import mcp as mcp_endpoint
from app.core.config import settings
from app.core.database import Base
from app.exceptions import NotFoundError
from app.mcp_server import server as mcp_server_module
from app.mcp_server import tools as mcp_tools
from app.mcp_server.auth import MCPIdentity
from app.models.document import (
    Document,
    DocumentAcl,
    DocumentStatus,
    DocumentType,
    DocumentVisibility,
)
from app.models.knowledge_base import KnowledgeBase
from app.models.organization import Organization, user_organization
from app.models.user import User
from app.services.api_key_service import api_key_service
from app.services.mcp_catalog_service import mcp_catalog_service

BASE_URL = "http://testserver"
MCP_URL = f"{BASE_URL}/api/v1/mcp/server"

ORG_ID = 42
OTHER_ORG_ID = 43
USER_ID = 7
OTHER_ORG_USER_ID = 8
PEER_USER_ID = 10
SUPERUSER_USER_ID = 12

KB_ALPHA = "kb-alpha"
KB_BETA = "kb-beta"
KB_EMPTY = "kb-empty"
KB_OTHER_ORG = "kb-other"

DOC_PUBLIC = "doc-public"
DOC_PRIVATE_OWN = "doc-private-own"
DOC_PRIVATE_PEER = "doc-private-peer"
DOC_PRIVATE_GRANTED = "doc-private-granted"
DOC_EXTRA_PARSED = "doc-extra-parsed"
DOC_EXTRA_FAILED = "doc-extra-failed"
DOC_OTHER_ORG = "doc-other-org"

VISIBLE_DOC_IDS = {
    DOC_PUBLIC,
    DOC_PRIVATE_OWN,
    DOC_PRIVATE_GRANTED,
    DOC_EXTRA_PARSED,
    DOC_EXTRA_FAILED,
}

METADATA_KEYS = {
    "id",
    "title",
    "filename",
    "knowledge_base_id",
    "status",
    "file_size",
    "content_type",
    "created_at",
    "updated_at",
}
LIST_DOCUMENT_KEYS = {
    "id",
    "title",
    "filename",
    "knowledge_base_id",
    "status",
    "file_size",
    "created_at",
    "updated_at",
}


class FakeAudit:
    def __init__(self) -> None:
        self.calls: list[dict] = []

    async def log_activity(self, **kwargs) -> None:
        self.calls.append(kwargs)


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
                    username="read-tools-owner",
                    email="read-tools-owner@example.com",
                    hashed_password="x",
                    is_active=True,
                    organization_id=ORG_ID,
                ),
                User(
                    id=OTHER_ORG_USER_ID,
                    username="read-tools-other",
                    email="read-tools-other@example.com",
                    hashed_password="x",
                    is_active=True,
                    organization_id=OTHER_ORG_ID,
                ),
                User(
                    id=PEER_USER_ID,
                    username="read-tools-peer",
                    email="read-tools-peer@example.com",
                    hashed_password="x",
                    is_active=True,
                    organization_id=ORG_ID,
                ),
                User(
                    id=SUPERUSER_USER_ID,
                    username="read-tools-superuser",
                    email="read-tools-superuser@example.com",
                    hashed_password="x",
                    is_active=True,
                    is_superuser=True,
                    organization_id=ORG_ID,
                ),
                KnowledgeBase(
                    id=KB_ALPHA,
                    organization_id=ORG_ID,
                    name="Alpha Contracts",
                    description="Contracts and addenda",
                    created_by=USER_ID,
                ),
                KnowledgeBase(
                    id=KB_BETA,
                    organization_id=ORG_ID,
                    name="Beta Policies",
                    created_by=USER_ID,
                ),
                KnowledgeBase(
                    id=KB_EMPTY,
                    organization_id=ORG_ID,
                    name="Empty KB",
                    created_by=USER_ID,
                ),
                KnowledgeBase(
                    id=KB_OTHER_ORG,
                    organization_id=OTHER_ORG_ID,
                    name="Other Org KB",
                    created_by=OTHER_ORG_USER_ID,
                ),
                Document(
                    id=DOC_PUBLIC,
                    filename="public.pdf",
                    file_path="42/public.pdf",
                    file_size=1024,
                    file_type=DocumentType.PDF,
                    mime_type="application/pdf",
                    title="Public Contract",
                    status=DocumentStatus.INDEXED,
                    organization_id=ORG_ID,
                    knowledge_base_id=KB_ALPHA,
                    uploaded_by=USER_ID,
                    visibility=DocumentVisibility.ORGANIZATION,
                ),
                Document(
                    id=DOC_PRIVATE_OWN,
                    filename="own.pdf",
                    file_path="42/own.pdf",
                    file_size=2048,
                    file_type=DocumentType.PDF,
                    status=DocumentStatus.INDEXED,
                    organization_id=ORG_ID,
                    knowledge_base_id=KB_ALPHA,
                    uploaded_by=USER_ID,
                    visibility=DocumentVisibility.PRIVATE,
                ),
                Document(
                    id=DOC_PRIVATE_PEER,
                    filename="peer-secret.pdf",
                    file_path="42/peer-secret.pdf",
                    file_size=4096,
                    file_type=DocumentType.PDF,
                    status=DocumentStatus.INDEXED,
                    organization_id=ORG_ID,
                    knowledge_base_id=KB_BETA,
                    uploaded_by=PEER_USER_ID,
                    visibility=DocumentVisibility.PRIVATE,
                ),
                Document(
                    id=DOC_PRIVATE_GRANTED,
                    filename="granted.txt",
                    file_path="42/granted.txt",
                    file_size=512,
                    file_type=DocumentType.TXT,
                    mime_type="text/plain",
                    status=DocumentStatus.INDEXED,
                    organization_id=ORG_ID,
                    knowledge_base_id=KB_BETA,
                    uploaded_by=PEER_USER_ID,
                    visibility=DocumentVisibility.PRIVATE,
                ),
                Document(
                    id=DOC_EXTRA_PARSED,
                    filename="extra-parsed.txt",
                    file_path="42/extra-parsed.txt",
                    file_size=128,
                    file_type=DocumentType.TXT,
                    title="Parsed Extra",
                    status=DocumentStatus.PARSED,
                    organization_id=ORG_ID,
                    uploaded_by=USER_ID,
                    visibility=DocumentVisibility.ORGANIZATION,
                ),
                Document(
                    id=DOC_EXTRA_FAILED,
                    filename="extra-failed.txt",
                    file_path="42/extra-failed.txt",
                    file_size=64,
                    file_type=DocumentType.TXT,
                    status=DocumentStatus.FAILED,
                    organization_id=ORG_ID,
                    uploaded_by=USER_ID,
                    visibility=DocumentVisibility.ORGANIZATION,
                ),
                Document(
                    id=DOC_OTHER_ORG,
                    filename="other-org.pdf",
                    file_path="43/other-org.pdf",
                    file_size=1024,
                    file_type=DocumentType.PDF,
                    status=DocumentStatus.INDEXED,
                    organization_id=OTHER_ORG_ID,
                    knowledge_base_id=KB_OTHER_ORG,
                    uploaded_by=OTHER_ORG_USER_ID,
                    visibility=DocumentVisibility.ORGANIZATION,
                ),
                DocumentAcl(
                    id="acl-granted",
                    document_id=DOC_PRIVATE_GRANTED,
                    subject_type="user",
                    subject_id=USER_ID,
                ),
            ]
        )
        await session.execute(
            user_organization.insert(),
            [
                {"user_id": USER_ID, "organization_id": ORG_ID},
                {"user_id": PEER_USER_ID, "organization_id": ORG_ID},
                {"user_id": SUPERUSER_USER_ID, "organization_id": ORG_ID},
                {"user_id": OTHER_ORG_USER_ID, "organization_id": OTHER_ORG_ID},
            ],
        )
        await session.commit()

    fake_audit = FakeAudit()
    monkeypatch.setattr(mcp_tools, "audit_service", fake_audit)
    monkeypatch.setattr(settings, "MCP_SERVER_ENABLED", True)
    monkeypatch.setattr(settings, "MCP_SERVER_RATE_LIMIT_PER_MINUTE", 1000)

    inbound = mcp_server_module.create_inbound_mcp_server(session_factory=factory)
    monkeypatch.setattr(mcp_server_module, "get_inbound_mcp_server", lambda: inbound)

    from fastapi import FastAPI

    test_app = FastAPI()
    test_app.include_router(mcp_endpoint.router, prefix="/api/v1/mcp")

    async def make_key(
        *,
        scopes=("knowledge:read",),
        user_id=USER_ID,
        org_id=None,
    ) -> str:
        async with factory() as session:
            user = await session.get(User, user_id)
            _, raw = await api_key_service.create_key(
                session,
                user=user,
                name="mcp-read-tools-test",
                scopes=list(scopes),
                org_id=org_id,
            )
            return raw

    yield SimpleNamespace(
        app=test_app,
        inbound=inbound,
        factory=factory,
        make_key=make_key,
        audit=fake_audit,
    )

    await engine.dispose()


# ── tools/list ───────────────────────────────────────────────────────


async def test_tools_list_exposes_six_readonly_tools_with_bounded_params(env):
    raw = await env.make_key()
    async with _sdk_session(env, raw) as session:
        await session.initialize()
        tools = await session.list_tools()
    by_name = {tool.name: tool for tool in tools.tools}
    assert set(by_name) == {
        "search_knowledge_base",
        "get_document",
        "list_knowledge_bases",
        "list_documents",
        "get_document_metadata",
        "ask_knowledge_base",
    }
    for name in (
        "list_knowledge_bases",
        "list_documents",
        "get_document_metadata",
        "ask_knowledge_base",
    ):
        annotations = by_name[name].annotations
        assert annotations is not None
        assert annotations.read_only_hint is True
        assert annotations.destructive_hint is False
        assert by_name[name].input_schema["type"] == "object"

    kb_schema = by_name["list_knowledge_bases"].input_schema["properties"]
    assert kb_schema["page"]["minimum"] == 1
    assert kb_schema["page"]["maximum"] == 100000
    assert kb_schema["page_size"]["maximum"] == 100
    assert kb_schema["page_size"]["minimum"] == 1
    search_string_branches = [
        branch for branch in kb_schema["search"]["anyOf"] if branch.get("type") == "string"
    ]
    assert len(search_string_branches) == 1
    assert search_string_branches[0]["maxLength"] == 200

    doc_schema = by_name["list_documents"].input_schema["properties"]
    assert doc_schema["page_size"]["maximum"] == 100
    assert doc_schema["page"]["maximum"] == 100000
    status_schema = doc_schema["status"]
    status_enum_branches = [branch for branch in status_schema.get("anyOf", []) if "enum" in branch]
    assert len(status_enum_branches) == 1
    assert set(status_enum_branches[0]["enum"]) == {
        "pending",
        "uploaded",
        "parsing",
        "parsed",
        "indexed",
        "failed",
    }


# ── list_knowledge_bases ─────────────────────────────────────────────


async def test_list_knowledge_bases_org_scope_fields_search_and_counts(env):
    raw = await env.make_key()
    async with _sdk_session(env, raw) as session:
        await session.initialize()
        result = await session.call_tool("list_knowledge_bases", {"page_size": 100})
        search = await session.call_tool("list_knowledge_bases", {"search": "Beta"})
    assert result.is_error is False
    payload = _tool_json(result)
    assert payload["total"] == 3
    assert payload["count"] == 3
    assert payload["page"] == 1
    assert payload["page_size"] == 100
    by_id = {row["id"]: row for row in payload["results"]}
    assert set(by_id) == {KB_ALPHA, KB_BETA, KB_EMPTY}
    assert KB_OTHER_ORG not in by_id
    assert set(by_id[KB_ALPHA]) == {
        "id",
        "name",
        "description",
        "document_count",
        "updated_at",
    }
    assert by_id[KB_ALPHA]["name"] == "Alpha Contracts"
    assert by_id[KB_ALPHA]["description"] == "Contracts and addenda"
    assert by_id[KB_ALPHA]["document_count"] == 2
    assert by_id[KB_BETA]["document_count"] == 1
    assert by_id[KB_EMPTY]["document_count"] == 0

    searched = _tool_json(search)
    assert searched["total"] == 1
    assert [row["id"] for row in searched["results"]] == [KB_BETA]


async def test_list_knowledge_bases_pagination_is_applied(env):
    raw = await env.make_key()
    async with _sdk_session(env, raw) as session:
        await session.initialize()
        first = _tool_json(
            await session.call_tool("list_knowledge_bases", {"page": 1, "page_size": 1})
        )
        second = _tool_json(
            await session.call_tool("list_knowledge_bases", {"page": 2, "page_size": 1})
        )
        third = _tool_json(
            await session.call_tool("list_knowledge_bases", {"page": 3, "page_size": 1})
        )
    for payload in (first, second, third):
        assert payload["count"] == 1
        assert payload["total"] == 3
    ids = {first["results"][0]["id"], second["results"][0]["id"], third["results"][0]["id"]}
    assert ids == {KB_ALPHA, KB_BETA, KB_EMPTY}


async def test_other_org_key_sees_only_its_own_catalog(env):
    raw = await env.make_key(user_id=OTHER_ORG_USER_ID)
    async with _sdk_session(env, raw) as session:
        await session.initialize()
        kbs = _tool_json(await session.call_tool("list_knowledge_bases", {"page_size": 100}))
        docs = _tool_json(await session.call_tool("list_documents", {"page_size": 100}))
    assert {row["id"] for row in kbs["results"]} == {KB_OTHER_ORG}
    assert kbs["total"] == 1
    assert {row["id"] for row in docs["results"]} == {DOC_OTHER_ORG}
    assert docs["total"] == 1


# ── list_documents ───────────────────────────────────────────────────


async def test_list_documents_excludes_private_peer_and_other_org(env):
    raw = await env.make_key()
    async with _sdk_session(env, raw) as session:
        await session.initialize()
        result = await session.call_tool("list_documents", {"page_size": 100})
    assert result.is_error is False
    payload = _tool_json(result)
    assert payload["total"] == len(VISIBLE_DOC_IDS)
    assert payload["count"] == len(VISIBLE_DOC_IDS)
    by_id = {row["id"]: row for row in payload["results"]}
    assert set(by_id) == VISIBLE_DOC_IDS
    assert DOC_PRIVATE_PEER not in by_id
    assert DOC_OTHER_ORG not in by_id
    for row in payload["results"]:
        assert set(row) == LIST_DOCUMENT_KEYS
        assert "content" not in row
        assert "chunk_text" not in row
    assert by_id[DOC_PUBLIC]["status"] == "indexed"
    assert by_id[DOC_PUBLIC]["knowledge_base_id"] == KB_ALPHA
    assert by_id[DOC_PUBLIC]["title"] == "Public Contract"
    assert "peer-secret.pdf" not in json.dumps(payload)


async def test_list_documents_pagination_is_applied(env):
    raw = await env.make_key()
    async with _sdk_session(env, raw) as session:
        await session.initialize()
        payloads = [
            _tool_json(await session.call_tool("list_documents", {"page": page, "page_size": 2}))
            for page in (1, 2, 3)
        ]
    assert [payload["count"] for payload in payloads] == [2, 2, 1]
    assert {payload["total"] for payload in payloads} == {5}
    seen = [row["id"] for payload in payloads for row in payload["results"]]
    assert len(seen) == len(set(seen)) == 5
    assert set(seen) == VISIBLE_DOC_IDS


async def test_list_documents_status_filter(env):
    raw = await env.make_key()
    async with _sdk_session(env, raw) as session:
        await session.initialize()
        parsed = _tool_json(await session.call_tool("list_documents", {"status": "parsed"}))
        indexed = _tool_json(
            await session.call_tool("list_documents", {"status": "indexed", "page_size": 100})
        )
    assert {row["id"] for row in parsed["results"]} == {DOC_EXTRA_PARSED}
    assert parsed["total"] == 1
    assert {row["id"] for row in indexed["results"]} == {
        DOC_PUBLIC,
        DOC_PRIVATE_OWN,
        DOC_PRIVATE_GRANTED,
    }
    assert indexed["total"] == 3


async def test_list_documents_kb_filter_and_cross_org_kb_empty_parity(env):
    raw = await env.make_key()
    async with _sdk_session(env, raw) as session:
        await session.initialize()
        alpha = _tool_json(
            await session.call_tool(
                "list_documents", {"knowledge_base_id": KB_ALPHA, "page_size": 100}
            )
        )
        beta = _tool_json(
            await session.call_tool(
                "list_documents", {"knowledge_base_id": KB_BETA, "page_size": 100}
            )
        )
        cross_org = _tool_json(
            await session.call_tool("list_documents", {"knowledge_base_id": KB_OTHER_ORG})
        )
        missing = _tool_json(
            await session.call_tool("list_documents", {"knowledge_base_id": "kb-missing"})
        )
    assert {row["id"] for row in alpha["results"]} == {DOC_PUBLIC, DOC_PRIVATE_OWN}
    assert alpha["total"] == 2
    # Beta 中他人私有文档不可见，只剩显式授权文档。
    assert {row["id"] for row in beta["results"]} == {DOC_PRIVATE_GRANTED}
    assert beta["total"] == 1
    assert cross_org == missing
    assert cross_org["count"] == 0
    assert cross_org["total"] == 0


# ── get_document_metadata ────────────────────────────────────────────


async def test_get_document_metadata_fields_without_content(env):
    raw = await env.make_key()
    async with _sdk_session(env, raw) as session:
        await session.initialize()
        public = await session.call_tool("get_document_metadata", {"document_id": DOC_PUBLIC})
        own = await session.call_tool("get_document_metadata", {"document_id": DOC_PRIVATE_OWN})
        granted = await session.call_tool(
            "get_document_metadata", {"document_id": DOC_PRIVATE_GRANTED}
        )
    assert public.is_error is False
    payload = _tool_json(public)
    assert set(payload) == METADATA_KEYS
    assert "content" not in payload
    assert payload["id"] == DOC_PUBLIC
    assert payload["title"] == "Public Contract"
    assert payload["filename"] == "public.pdf"
    assert payload["knowledge_base_id"] == KB_ALPHA
    assert payload["status"] == "indexed"
    assert payload["file_size"] == 1024
    assert payload["content_type"] == "application/pdf"
    assert own.is_error is False
    assert _tool_json(own)["filename"] == "own.pdf"
    assert granted.is_error is False
    assert _tool_json(granted)["filename"] == "granted.txt"
    assert _tool_json(granted)["content_type"] == "text/plain"


async def test_get_document_metadata_uniform_not_found(env):
    raw = await env.make_key()
    async with _sdk_session(env, raw) as session:
        await session.initialize()
        peer_private = await session.call_tool(
            "get_document_metadata", {"document_id": DOC_PRIVATE_PEER}
        )
        cross_org = await session.call_tool("get_document_metadata", {"document_id": DOC_OTHER_ORG})
        missing = await session.call_tool(
            "get_document_metadata", {"document_id": "doc-does-not-exist"}
        )
    assert peer_private.is_error is True
    assert cross_org.is_error is True
    assert missing.is_error is True
    texts = {_tool_text(peer_private), _tool_text(cross_org), _tool_text(missing)}
    assert len(texts) == 1
    text = texts.pop()
    assert "Document not found" in text
    assert "peer-secret" not in text
    assert "other-org" not in text


async def test_superuser_key_cannot_bypass_viewer_acl_in_read_tools(env):
    raw = await env.make_key(user_id=SUPERUSER_USER_ID)
    async with _sdk_session(env, raw) as session:
        await session.initialize()
        docs = _tool_json(await session.call_tool("list_documents", {"page_size": 100}))
        peer = await session.call_tool("get_document_metadata", {"document_id": DOC_PRIVATE_PEER})
        cross_org = await session.call_tool("get_document_metadata", {"document_id": DOC_OTHER_ORG})
    ids = {row["id"] for row in docs["results"]}
    # 超管 key 没有 ACL 旁路：组织可见文档可见，他人私有（含 viewer 7 的私有
    # 文档）与他组织文档都不可见。
    assert ids == {DOC_PUBLIC, DOC_EXTRA_PARSED, DOC_EXTRA_FAILED}
    assert DOC_PRIVATE_OWN not in ids
    assert DOC_PRIVATE_GRANTED not in ids
    assert DOC_PRIVATE_PEER not in ids
    assert DOC_OTHER_ORG not in ids
    assert peer.is_error is True
    assert cross_org.is_error is True
    assert _tool_text(peer) == _tool_text(cross_org)


# ── 审计 / 错误边界 ──────────────────────────────────────────────────


async def test_metadata_helper_normalizes_all_not_found_messages(env):
    """helper 层也必须统一 not-found 文案（工具层还会再归一化一次）。

    变异「跨组织 not-found 文案不同」只有在 helper 层才有可观察差异；工具层
    的 ``except ...: raise ToolError(NOT_FOUND_MESSAGE)`` 是第二道防线。
    """
    identity = MCPIdentity(
        user_id=USER_ID,
        organization_id=ORG_ID,
        api_key_id="test-key",
        session_factory=env.factory,
    )

    async def message(document_id: str) -> str:
        with pytest.raises(NotFoundError) as excinfo:
            await mcp_tools._load_visible_document_metadata(identity, document_id)
        return excinfo.value.message

    messages = {
        await message(DOC_PRIVATE_PEER),
        await message(DOC_OTHER_ORG),
        await message("doc-does-not-exist"),
    }
    assert messages == {mcp_tools.NOT_FOUND_MESSAGE}


async def test_read_tools_audit_is_minimal_and_has_no_sensitive_data(env):
    raw = await env.make_key()
    secret_search = "SECRET-SEARCH-TERM"
    async with _sdk_session(env, raw) as session:
        await session.initialize()
        await session.call_tool("list_knowledge_bases", {"search": secret_search})
        await session.call_tool("list_documents", {"page_size": 100})
        await session.call_tool("get_document_metadata", {"document_id": DOC_PUBLIC})
    assert len(env.audit.calls) == 3
    expected = [
        ("list_knowledge_bases", "ok", 0),
        ("list_documents", "ok", 5),
        ("get_document_metadata", "ok", 1),
    ]
    observed = []
    for call in env.audit.calls:
        assert call["action"] == "mcp_tool_call"
        assert call["target_type"] == "mcp_tool"
        detail = json.loads(call["detail"])
        assert set(detail) == {
            "tool",
            "organization_id",
            "result_count",
            "latency_ms",
            "outcome",
        }
        assert detail["organization_id"] == ORG_ID
        assert detail["latency_ms"] >= 0
        serialized = json.dumps(call, ensure_ascii=False)
        assert secret_search not in serialized
        assert "public.pdf" not in serialized
        assert "Public Contract" not in serialized
        assert raw not in serialized
        observed.append((detail["tool"], detail["outcome"], detail["result_count"]))
    assert observed == expected


async def test_read_tool_backend_failure_is_bounded_and_audited(env, monkeypatch):
    async def boom(*_args, **_kwargs):
        raise RuntimeError("SELECT * FROM secret_table WHERE token='leak'")

    monkeypatch.setattr(mcp_catalog_service, "list_visible_documents", boom)
    raw = await env.make_key()
    async with _sdk_session(env, raw) as session:
        await session.initialize()
        result = await session.call_tool("list_documents", {"page_size": 10})
    assert result.is_error is True
    text = _tool_text(result)
    assert "Document listing is temporarily unavailable" in text
    assert "SELECT" not in text
    assert "secret_table" not in text
    assert "Traceback" not in text
    detail = json.loads(env.audit.calls[-1]["detail"])
    assert detail["tool"] == "list_documents"
    assert detail["outcome"] == "error"
    assert detail["result_count"] == 0


async def test_get_document_metadata_failure_is_bounded_and_audited(env, monkeypatch):
    async def boom(*_args, **_kwargs):
        raise RuntimeError("db password leaked")

    monkeypatch.setattr(mcp_tools, "_load_visible_document_metadata", boom)
    raw = await env.make_key()
    async with _sdk_session(env, raw) as session:
        await session.initialize()
        result = await session.call_tool("get_document_metadata", {"document_id": DOC_PUBLIC})
    assert result.is_error is True
    text = _tool_text(result)
    assert "Document metadata is unavailable" in text
    assert "password" not in text
    detail = json.loads(env.audit.calls[-1]["detail"])
    assert detail["outcome"] == "error"
    assert detail["result_count"] == 0


async def test_page_upper_bound_is_bounded_and_inclusive(env):
    raw = await env.make_key()
    async with _sdk_session(env, raw) as session:
        await session.initialize()
        too_big_kb = await session.call_tool("list_knowledge_bases", {"page": 100_001})
        too_big_docs = await session.call_tool("list_documents", {"page": 100_001})
        at_cap = _tool_json(await session.call_tool("list_documents", {"page": 100_000}))
    for result in (too_big_kb, too_big_docs):
        assert result.is_error is True
        text = _tool_text(result)
        assert "less than or equal to 100000" in text
        assert "Traceback" not in text
    # 上界本身必须可用：空页 + 真实 total，而不是错误。
    assert at_cap["count"] == 0
    assert at_cap["total"] == 5


async def test_invalid_params_are_bounded_tool_errors_not_500(env):
    raw = await env.make_key()
    async with _sdk_session(env, raw) as session:
        await session.initialize()
        bad_size = await session.call_tool("list_knowledge_bases", {"page_size": 0})
        bad_page = await session.call_tool("list_documents", {"page": 0})
        bad_status = await session.call_tool("list_documents", {"status": "archived"})
    for result in (bad_size, bad_page, bad_status):
        assert result.is_error is True
        text = _tool_text(result)
        assert "Traceback" not in text
        assert "INTERNAL" not in text
    assert "greater than or equal to 1" in _tool_text(bad_size)
    assert "greater than or equal to 1" in _tool_text(bad_page)
    # pydantic 2.14 不再在校验错误里回显非法输入值；断言字段名与合法枚举值即可
    # 证明这是有界的参数校验错误（2.13 仍会附带输入值 "archived"）。
    bad_status_text = _tool_text(bad_status)
    assert "status" in bad_status_text
    assert "archived" in bad_status_text or "indexed" in bad_status_text


# ── 批次六十一：检索工具组织预算闸门 ─────────────────────────────────────


@pytest.mark.asyncio
async def test_search_knowledge_base_blocked_by_org_quota(env):
    """MCP search_knowledge_base 在检索/查询改写前受组织预算约束。"""
    from datetime import UTC, datetime

    from app.models.organization_settings import OrganizationSettings
    from app.models.token_usage import TokenUsageRecord

    async with env.factory() as db:
        db.add_all(
            [
                OrganizationSettings(organization_id=ORG_ID, monthly_cost_quota_usd=1),
                TokenUsageRecord(
                    user_id=USER_ID,
                    organization_id=ORG_ID,
                    model="m",
                    source="rag_chat",
                    input_tokens=1,
                    output_tokens=0,
                    cost_usd=5.0,
                    created_at=datetime.now(UTC),
                ),
            ]
        )
        await db.commit()

    raw = await env.make_key()
    async with _sdk_session(env, raw) as session:
        await session.initialize()
        result = await session.call_tool("search_knowledge_base", {"query": "合同"})

    assert result.is_error is True
    text = result.content[0].text if result.content else ""
    assert "quota" in text.lower()
    assert "5" not in text
    detail = json.loads(env.audit.calls[-1]["detail"])
    assert detail["outcome"] == "quota"

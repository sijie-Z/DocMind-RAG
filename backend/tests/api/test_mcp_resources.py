"""批次四十三：入站 MCP Resources（文档作为可浏览资源）。

验收矩阵：

- 发现：initialize 宣告 ``resources`` capability；``resources/list`` 仅返回
  key 绑定组织内 viewer 可见文档，≤100、``updated_at`` 倒序、字段完整
  （uri/name/mimeType/description/size/annotations/readOnlyHint），
  不含正文、存储路径或跨组织/他人私有文档；空组织返回空列表；
- 读取：``docmind://documents/{id}`` 返回有界文本；超限/预览不完整时文本尾部
  有明确 ``[truncated]`` 标记；私有文档 ACL 生效（本人/授权可读，他人私有不可）；
- 边界：跨组织 / 无权 / 不存在统一同一条 not-found；非法 URI / 其它 scheme /
  多路径段返回固定 ``Unsupported resource URI`` 且为 -32602（INVALID_PARAMS）；
- 故障：列表查询/投影与正文读取异常都返回固定 -32603 安全文案，不含
  DB DSN、MinIO 路径或原始异常文本；
- 审计：``mcp_resource_read`` 只含 resource/org/document_id/chars/latency/outcome，
  绝不含正文或原始 key；
- 回归：现有六个工具与 tools/list 行为不变；未注册资源模板时为空列表。

变异判别力（任一被删则对应用例红）：
- 去掉组织过滤 → 跨组织列表/读取用例红；
- 去掉 viewer ACL → 私有文档列表/读取用例红；
- 去掉正文上限或截断标记 → 有界读取用例红；
- 放行非法 URI/scheme → 非法 URI 用例红；
- 非法 URI 使用通用 ResourceError（-32603）→ 非法 URI code 用例红；
- 列表/读取故障映射成 code 0 或泄露异常文本 → 故障用例红；
- 去掉审计 → 审计用例红；
- 列表投影带正文/路径 → 列表字段用例红；
- 资源未注册/覆写失效 → capability 与发现用例红。
"""

from __future__ import annotations

import json
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import httpx2
import pytest
from mcp.client.session import ClientSession
from mcp.client.streamable_http import streamable_http_client
from mcp.shared.exceptions import MCPError
from mcp.types import INTERNAL_ERROR, INVALID_PARAMS
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

import app.models  # noqa: F401 — 注册全部表，供 create_all
from app.api.v1.endpoints import mcp as mcp_endpoint
from app.core.config import settings
from app.core.database import Base
from app.mcp_server import resources as mcp_resources
from app.mcp_server import server as mcp_server_module
from app.mcp_server import tools as mcp_tools
from app.models.document import (
    Document,
    DocumentAcl,
    DocumentChunk,
    DocumentStatus,
    DocumentType,
    DocumentVisibility,
)
from app.models.organization import Organization, user_organization
from app.models.user import User
from app.services.api_key_service import api_key_service

BASE_URL = "http://testserver"
MCP_URL = f"{BASE_URL}/api/v1/mcp/server"

ORG_ID = 42
OTHER_ORG_ID = 43
EMPTY_ORG_ID = 44
USER_ID = 7
OTHER_ORG_USER_ID = 8
PEER_USER_ID = 10
EMPTY_ORG_USER_ID = 14

DOC_PUBLIC = "doc-public"
DOC_PRIVATE_OWN = "doc-private-own"
DOC_PRIVATE_PEER = "doc-private-peer"
DOC_PRIVATE_GRANTED = "doc-private-granted"
DOC_EXTRA_PARSED = "doc-extra-parsed"
DOC_EXTRA_FAILED = "doc-extra-failed"
DOC_OTHER_ORG = "doc-other-org"

PUBLIC_TEXT = "Hello resource world"
OWNER_TEXT = "Owner private text"
GRANTED_TEXT = "Granted secret round-trip"

VISIBLE_DOC_IDS = {
    DOC_PUBLIC,
    DOC_PRIVATE_OWN,
    DOC_PRIVATE_GRANTED,
    DOC_EXTRA_PARSED,
    DOC_EXTRA_FAILED,
}

NOT_FOUND = "Document not found"
UNSUPPORTED_URI = "Unsupported resource URI"


class FakeAudit:
    def __init__(self) -> None:
        self.calls: list[dict] = []

    async def log_activity(self, **kwargs) -> None:
        self.calls.append(kwargs)


def _ts(day: int = 1, hour: int = 10) -> datetime:
    return datetime(2026, 12, day, hour, 0, tzinfo=UTC)


def _document(
    document_id: str,
    *,
    filename: str,
    file_type: DocumentType,
    organization_id: int = ORG_ID,
    uploaded_by: int = USER_ID,
    visibility: DocumentVisibility = DocumentVisibility.ORGANIZATION,
    updated_at: datetime | None = None,
    file_size: int = 1024,
    mime_type: str | None = None,
    status: DocumentStatus = DocumentStatus.INDEXED,
) -> Document:
    return Document(
        id=document_id,
        filename=filename,
        file_path=f"{organization_id}/{filename}",
        file_size=file_size,
        file_type=file_type,
        mime_type=mime_type,
        title=filename,
        status=status,
        organization_id=organization_id,
        uploaded_by=uploaded_by,
        visibility=visibility,
        updated_at=updated_at,
    )


def _chunk(document_id: str, index: int, text: str) -> DocumentChunk:
    return DocumentChunk(
        id=f"{document_id}-chunk-{index}",
        document_id=document_id,
        chunk_index=index,
        chunk_text=text,
        original_text=text,
        chunk_length=len(text),
        meta_data={"text_provenance": "parser_original"},
    )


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


async def _expect_mcp_error(session, uri: str) -> MCPError:
    with pytest.raises(MCPError) as excinfo:
        await session.read_resource(uri)
    return excinfo.value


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
                Organization(id=EMPTY_ORG_ID, name="Org Empty", owner_id=EMPTY_ORG_USER_ID),
                User(
                    id=USER_ID,
                    username="resources-owner",
                    email="resources-owner@example.com",
                    hashed_password="x",
                    is_active=True,
                    organization_id=ORG_ID,
                ),
                User(
                    id=OTHER_ORG_USER_ID,
                    username="resources-other",
                    email="resources-other@example.com",
                    hashed_password="x",
                    is_active=True,
                    organization_id=OTHER_ORG_ID,
                ),
                User(
                    id=PEER_USER_ID,
                    username="resources-peer",
                    email="resources-peer@example.com",
                    hashed_password="x",
                    is_active=True,
                    organization_id=ORG_ID,
                ),
                User(
                    id=EMPTY_ORG_USER_ID,
                    username="resources-empty",
                    email="resources-empty@example.com",
                    hashed_password="x",
                    is_active=True,
                    organization_id=EMPTY_ORG_ID,
                ),
                _document(
                    DOC_PUBLIC,
                    filename="public.pdf",
                    file_type=DocumentType.PDF,
                    file_size=1024,
                    mime_type="application/pdf",
                    updated_at=_ts(1),
                ),
                _document(
                    DOC_PRIVATE_OWN,
                    filename="own.pdf",
                    file_type=DocumentType.PDF,
                    file_size=2048,
                    visibility=DocumentVisibility.PRIVATE,
                    updated_at=_ts(2),
                ),
                _document(
                    DOC_PRIVATE_PEER,
                    filename="peer-secret.pdf",
                    file_type=DocumentType.PDF,
                    file_size=4096,
                    uploaded_by=PEER_USER_ID,
                    visibility=DocumentVisibility.PRIVATE,
                    updated_at=_ts(3),
                ),
                _document(
                    DOC_PRIVATE_GRANTED,
                    filename="granted.txt",
                    file_type=DocumentType.TXT,
                    file_size=512,
                    mime_type="text/plain",
                    uploaded_by=PEER_USER_ID,
                    visibility=DocumentVisibility.PRIVATE,
                    updated_at=_ts(4),
                ),
                _document(
                    DOC_EXTRA_PARSED,
                    filename="extra-parsed.txt",
                    file_type=DocumentType.TXT,
                    file_size=128,
                    status=DocumentStatus.PARSED,
                    updated_at=_ts(1, hour=9),
                ),
                _document(
                    DOC_EXTRA_FAILED,
                    filename="extra-failed.txt",
                    file_type=DocumentType.TXT,
                    file_size=64,
                    status=DocumentStatus.FAILED,
                    updated_at=None,
                ),
                _document(
                    DOC_OTHER_ORG,
                    filename="other-org.pdf",
                    file_type=DocumentType.PDF,
                    organization_id=OTHER_ORG_ID,
                    uploaded_by=OTHER_ORG_USER_ID,
                    updated_at=_ts(5),
                ),
                _chunk(DOC_PUBLIC, 0, PUBLIC_TEXT),
                _chunk(DOC_PRIVATE_OWN, 0, OWNER_TEXT),
                _chunk(DOC_PRIVATE_GRANTED, 0, GRANTED_TEXT),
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
                {"user_id": OTHER_ORG_USER_ID, "organization_id": OTHER_ORG_ID},
                {"user_id": EMPTY_ORG_USER_ID, "organization_id": EMPTY_ORG_ID},
            ],
        )
        await session.commit()

    fake_audit = FakeAudit()
    monkeypatch.setattr(mcp_tools, "audit_service", fake_audit)
    monkeypatch.setattr(mcp_resources, "audit_service", fake_audit)
    monkeypatch.setattr(settings, "MCP_SERVER_ENABLED", True)
    monkeypatch.setattr(settings, "MCP_SERVER_RATE_LIMIT_PER_MINUTE", 1000)
    monkeypatch.setattr(settings, "MCP_SERVER_MAX_CHARS", 20_000)

    inbound = mcp_server_module.create_inbound_mcp_server(session_factory=factory)
    monkeypatch.setattr(mcp_server_module, "get_inbound_mcp_server", lambda: inbound)

    from fastapi import FastAPI

    test_app = FastAPI()
    test_app.include_router(mcp_endpoint.router, prefix="/api/v1/mcp")

    async def make_key(*, user_id=USER_ID, org_id=None) -> str:
        async with factory() as session:
            user = await session.get(User, user_id)
            _, raw = await api_key_service.create_key(
                session,
                user=user,
                name="mcp-resources-test",
                scopes=["knowledge:read"],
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


def _resource_calls(audit: FakeAudit) -> list[dict]:
    return [call for call in audit.calls if call.get("action") == "mcp_resource_read"]


# ── discovery ────────────────────────────────────────────────────────


async def test_initialize_advertises_resources_capability(env):
    raw = await env.make_key()
    async with _sdk_session(env, raw) as session:
        init = await session.initialize()
        # mcp 2.3.0 无条件宣告 resources capability（只要处理器存在），因此
        # 仅断言 capability 抓不住「覆写被删除/改名」。这里必须同时证明
        # resources/list 真的由我们的覆写产出内容：删掉 DocumentResourceServer
        # 的 list_resources 覆写后本用例必须红。
        listed = await session.list_resources()
    assert init.server_info.name == "docmind-knowledge"
    assert init.capabilities.resources is not None
    assert init.capabilities.resources.subscribe is False
    uris = {resource.uri for resource in listed.resources}
    assert f"docmind://documents/{DOC_PUBLIC}" in uris
    assert len(listed.resources) == len(VISIBLE_DOC_IDS)


async def test_resources_list_fields_scope_and_order(env):
    raw = await env.make_key()
    async with _sdk_session(env, raw) as session:
        await session.initialize()
        result = await session.list_resources()

    by_name = {resource.name: resource for resource in result.resources}
    assert set(by_name) == {
        "public.pdf",
        "own.pdf",
        "granted.txt",
        "extra-parsed.txt",
        "extra-failed.txt",
    }
    returned_ids = {resource.uri.rsplit("/", 1)[-1] for resource in result.resources}
    assert returned_ids == VISIBLE_DOC_IDS
    assert DOC_PRIVATE_PEER not in returned_ids
    assert DOC_OTHER_ORG not in returned_ids

    # updated_at desc；NULL 排最后。
    assert [resource.uri for resource in result.resources] == [
        f"docmind://documents/{DOC_PRIVATE_GRANTED}",
        f"docmind://documents/{DOC_PRIVATE_OWN}",
        f"docmind://documents/{DOC_PUBLIC}",
        f"docmind://documents/{DOC_EXTRA_PARSED}",
        f"docmind://documents/{DOC_EXTRA_FAILED}",
    ]

    public = by_name["public.pdf"]
    assert public.uri == f"docmind://documents/{DOC_PUBLIC}"
    # 读取返回的是解析文本，不是源文件二进制：载荷 mimeType 为 text/plain，
    # 源文件类型在 _meta.sourceMimeType 与 description 中；size 留空避免
    # 把源文件字节数误读成资源正文大小。
    assert public.mime_type == "text/plain"
    assert public.size is None
    assert "PDF" in public.description
    assert "1.0 KB" in public.description
    assert "updated" in public.description
    assert public.annotations is not None
    assert public.annotations.audience == ["assistant"]
    assert public.meta == {
        "readOnlyHint": True,
        "sourceMimeType": "application/pdf",
    }

    granted = by_name["granted.txt"]
    assert granted.mime_type == "text/plain"
    assert granted.size is None
    assert granted.meta["sourceMimeType"] == "text/plain"

    # 列表绝不带正文或存储路径。
    serialized = "\n".join(str(resource) for resource in result.resources)
    assert PUBLIC_TEXT not in serialized
    assert GRANTED_TEXT not in serialized
    assert "file_path" not in serialized
    assert "minio" not in serialized.lower()
    assert "/42/" not in serialized
    assert "peer-secret" not in serialized


async def test_resources_list_empty_organization(env):
    raw = await env.make_key(user_id=EMPTY_ORG_USER_ID, org_id=EMPTY_ORG_ID)
    async with _sdk_session(env, raw) as session:
        await session.initialize()
        result = await session.list_resources()
    assert result.resources == []


async def test_resources_list_capped_at_100_most_recent(env):
    base = datetime(2027, 1, 1, tzinfo=UTC)
    async with env.factory() as session:
        session.add_all(
            [
                _document(
                    f"cap-{index:03d}",
                    filename=f"cap-{index:03d}.txt",
                    file_type=DocumentType.TXT,
                    updated_at=base + timedelta(minutes=index),
                )
                for index in range(105)
            ]
        )
        await session.commit()

    raw = await env.make_key()
    async with _sdk_session(env, raw) as session:
        await session.initialize()
        result = await session.list_resources()

    assert len(result.resources) == 100
    uris = [resource.uri for resource in result.resources]
    assert uris[0] == "docmind://documents/cap-104"
    assert uris[-1] == "docmind://documents/cap-005"
    assert "docmind://documents/cap-004" not in uris
    assert "docmind://documents/cap-000" not in uris


# ── reads ────────────────────────────────────────────────────────────


async def test_resource_read_returns_bounded_text(env):
    raw = await env.make_key()
    async with _sdk_session(env, raw) as session:
        await session.initialize()
        result = await session.read_resource(f"docmind://documents/{DOC_PUBLIC}")

    assert len(result.contents) == 1
    content = result.contents[0]
    assert content.uri == f"docmind://documents/{DOC_PUBLIC}"
    assert content.text == PUBLIC_TEXT
    # 载荷是解析文本；源文件 MIME 在 _meta.sourceMimeType。
    assert content.mime_type == "text/plain"
    assert content.meta == {
        "document_id": DOC_PUBLIC,
        "truncated": False,
        "preview_chars": len(PUBLIC_TEXT),
        "sourceMimeType": "application/pdf",
    }

    calls = _resource_calls(env.audit)
    assert len(calls) == 1
    detail = json.loads(calls[0]["detail"])
    assert detail["document_id"] == DOC_PUBLIC
    assert detail["chars"] == len(PUBLIC_TEXT)
    assert detail["outcome"] == "ok"
    assert PUBLIC_TEXT not in calls[0]["detail"]


async def test_resource_read_truncates_and_marks(env, monkeypatch):
    monkeypatch.setattr(settings, "MCP_SERVER_MAX_CHARS", 5)
    raw = await env.make_key()
    async with _sdk_session(env, raw) as session:
        await session.initialize()
        result = await session.read_resource(f"docmind://documents/{DOC_PUBLIC}")

    content = result.contents[0]
    assert content.text == PUBLIC_TEXT[:5] + "\n\n[truncated]"
    assert content.text.startswith("Hello")
    assert content.text.endswith("\n\n[truncated]")
    assert content.text[:5] == PUBLIC_TEXT[:5]
    assert content.mime_type == "text/plain"
    assert content.meta["truncated"] is True
    assert content.meta["preview_chars"] == len(PUBLIC_TEXT)
    assert content.meta["sourceMimeType"] == "application/pdf"

    calls = _resource_calls(env.audit)
    assert len(calls) == 1
    detail = json.loads(calls[0]["detail"])
    assert detail["outcome"] == "ok"
    assert detail["chars"] == len(content.text)


async def test_resource_read_private_owner_and_granted_allowed(env):
    raw = await env.make_key()
    async with _sdk_session(env, raw) as session:
        await session.initialize()
        own = await session.read_resource(f"docmind://documents/{DOC_PRIVATE_OWN}")
        granted = await session.read_resource(f"docmind://documents/{DOC_PRIVATE_GRANTED}")
    assert own.contents[0].text == OWNER_TEXT
    assert granted.contents[0].text == GRANTED_TEXT
    assert granted.contents[0].mime_type == "text/plain"


# ── unified not-found / ACL ──────────────────────────────────────────


async def test_resource_read_cross_org_private_and_missing_share_not_found(env):
    raw = await env.make_key()
    async with _sdk_session(env, raw) as session:
        await session.initialize()
        errors = [
            await _expect_mcp_error(session, f"docmind://documents/{DOC_OTHER_ORG}"),
            await _expect_mcp_error(session, f"docmind://documents/{DOC_PRIVATE_PEER}"),
            await _expect_mcp_error(session, f"docmind://documents/{DOC_PUBLIC}-missing"),
        ]

    assert {error.code for error in errors} == {INVALID_PARAMS}
    assert {error.message for error in errors} == {NOT_FOUND}
    assert {str(error.data.get("uri")) for error in errors} == {
        f"docmind://documents/{DOC_OTHER_ORG}",
        f"docmind://documents/{DOC_PRIVATE_PEER}",
        f"docmind://documents/{DOC_PUBLIC}-missing",
    }

    calls = _resource_calls(env.audit)
    assert [json.loads(call["detail"])["outcome"] for call in calls] == [
        "not_found",
        "not_found",
        "not_found",
    ]
    assert [json.loads(call["detail"])["document_id"] for call in calls] == [
        DOC_OTHER_ORG,
        DOC_PRIVATE_PEER,
        f"{DOC_PUBLIC}-missing",
    ]


# ── malformed URIs ───────────────────────────────────────────────────


@pytest.mark.parametrize(
    "uri",
    [
        "http://example.com/doc-public",
        "https://example.com/doc-public",
        "docmind://knowledge-bases/doc-public",
        "docmind://documents/",
        "docmind://documents",
        "docmind://documents/doc-public/extra",
        "docmind://documents/..%2F..%2Fetc%2Fpasswd",
        "file:///etc/passwd",
    ],
)
async def test_resource_read_rejects_malformed_uri(env, uri):
    raw = await env.make_key()
    async with _sdk_session(env, raw) as session:
        await session.initialize()
        error = await _expect_mcp_error(session, uri)
    assert error.message == UNSUPPORTED_URI
    # 非法 URI 是客户端参数错误：SDK 把 ResourceNotFoundError 映射为 -32602。
    assert error.code == INVALID_PARAMS
    assert "Traceback" not in error.message
    assert "File" not in error.message

    calls = _resource_calls(env.audit)
    assert len(calls) == 1
    detail = json.loads(calls[0]["detail"])
    assert detail["outcome"] == "invalid_uri"
    assert detail["document_id"] is None
    assert detail["chars"] == 0


# ── failure paths: fixed safe errors, no leak ───────────────────────


class _FailingCatalog:
    async def list_resource_documents(self, *args, **kwargs):
        raise RuntimeError("mysql://root:secret@db.internal/prod")


async def test_resources_list_query_failure_is_fixed_internal_error(env, monkeypatch):
    monkeypatch.setattr(mcp_resources, "mcp_catalog_service", _FailingCatalog())
    raw = await env.make_key()
    async with _sdk_session(env, raw) as session:
        await session.initialize()
        with pytest.raises(MCPError) as excinfo:
            await session.list_resources()

    error = excinfo.value
    # legacy dispatcher 对未知异常会给 code=0；这里必须显式 -32603。
    assert error.code == INTERNAL_ERROR
    assert error.message == mcp_resources.UNAVAILABLE_MESSAGE
    assert "secret" not in error.message.lower()
    assert "mysql" not in error.message.lower()


async def test_resources_list_projection_failure_is_fixed_internal_error(env, monkeypatch):
    def boom(document):
        raise RuntimeError("minio://bucket/secret-object")

    monkeypatch.setattr(mcp_resources, "_project_resource", boom)
    raw = await env.make_key()
    async with _sdk_session(env, raw) as session:
        await session.initialize()
        with pytest.raises(MCPError) as excinfo:
            await session.list_resources()

    error = excinfo.value
    assert error.code == INTERNAL_ERROR
    assert error.message == mcp_resources.UNAVAILABLE_MESSAGE
    assert "minio" not in error.message.lower()
    assert "secret" not in error.message.lower()


async def test_resource_read_content_failure_is_fixed_safe_error(env, monkeypatch):
    async def boom(db, document_id):
        raise RuntimeError("minio://bucket/private/object")

    monkeypatch.setattr(mcp_resources, "load_document_preview_text", boom)
    raw = await env.make_key()
    async with _sdk_session(env, raw) as session:
        await session.initialize()
        error = await _expect_mcp_error(session, f"docmind://documents/{DOC_PUBLIC}")

    assert error.code == INTERNAL_ERROR
    assert error.message == mcp_resources.CONTENT_UNAVAILABLE_MESSAGE
    assert "minio" not in error.message.lower()
    assert "bucket" not in error.message.lower()

    calls = _resource_calls(env.audit)
    assert len(calls) == 1
    detail = json.loads(calls[0]["detail"])
    assert detail["outcome"] == "error"
    assert detail["chars"] == 0
    assert PUBLIC_TEXT not in calls[0]["detail"]


# ── regression: existing tools unchanged ─────────────────────────────


async def test_existing_six_tools_still_work_alongside_resources(env):
    raw = await env.make_key()
    async with _sdk_session(env, raw) as session:
        await session.initialize()
        tools = await session.list_tools()
        listed = await session.call_tool("list_documents", {"page_size": 100})
        document = await session.call_tool("get_document", {"document_id": DOC_PUBLIC})
        templates = await session.list_resource_templates()

    assert {tool.name for tool in tools.tools} == {
        "search_knowledge_base",
        "get_document",
        "list_knowledge_bases",
        "list_documents",
        "get_document_metadata",
        "ask_knowledge_base",
    }
    listed_payload = json.loads(listed.content[0].text)
    assert listed_payload["total"] == len(VISIBLE_DOC_IDS)
    assert {row["id"] for row in listed_payload["results"]} == VISIBLE_DOC_IDS

    document_payload = json.loads(document.content[0].text)
    assert document_payload["document_id"] == DOC_PUBLIC
    assert document_payload["content"] == PUBLIC_TEXT
    assert document_payload["truncated"] is False

    # 不注册资源模板：发现只依赖 resources/list。
    assert templates.resource_templates == []


async def test_resource_audit_never_contains_body_or_raw_key(env):
    raw = await env.make_key()
    async with _sdk_session(env, raw) as session:
        await session.initialize()
        await session.read_resource(f"docmind://documents/{DOC_PRIVATE_GRANTED}")

    calls = _resource_calls(env.audit)
    assert len(calls) == 1
    call = calls[0]
    assert call["target_type"] == "mcp_resource"
    assert call["target_id"] == "document"
    assert set(json.loads(call["detail"])) == {
        "resource",
        "organization_id",
        "document_id",
        "chars",
        "latency_ms",
        "outcome",
    }
    serialized = json.dumps(call, ensure_ascii=False)
    assert GRANTED_TEXT not in serialized
    assert raw not in serialized
    assert "Authorization" not in serialized

"""入站 MCP Server 的只读知识库工具（批次十六，批次三十一/四十一扩展）。

只暴露六个只读工具，且都不产生写副作用：

- ``search_knowledge_base``：组织范围检索。**必须**把认证用户的 id 作为
  ``viewer_user_id`` 传给检索层（否则私有文档会进入结果，且共享检索缓存
  会按无 viewer 命名空间串味）。``top_k`` 被钳制到 ``MCP_SERVER_MAX_TOP_K``。
- ``get_document``：先按 key 绑定组织 + viewer ACL 取文档；跨组织、私有不可见
  统一返回同一条 not-found 文案（不泄露存在性）。正文截断到
  ``MCP_SERVER_MAX_CHARS`` 并显式标记 ``truncated``。
- ``list_knowledge_bases``：分页列出 key 绑定组织内的知识库（可选名称搜索），
  ``document_count`` 只统计同一 viewer 可见的文档。
- ``list_documents``：分页列出 viewer 可见文档的元数据（可选知识库/状态过滤），
  **不返回正文**；跨组织 kb_id 与不存在的 kb_id 同样返回空页。
- ``get_document_metadata``：读取单个 viewer 可见文档的元数据（无正文）；
  跨组织/私有不可见与不存在统一 ``Document not found``。
- ``ask_knowledge_base``：组织/viewer ACL 内检索 + 生成带引用的单轮问答。
  复用 OpenAI 兼容链路（``openai_compat_service``）的检索、掩码、用量与
  运行时策略；调用前强制月度 token 配额，无检索结果时不调用 LLM
  （``no_context=true``）。答案与引用均有界，错误只返回固定安全文案。

审计：每次工具调用写 ``mcp_tool_call``，只含 tool / org / 结果数 / latency /
outcome，绝不含查询词、文件名、文档正文或原始 API key。
``ask_knowledge_base`` 另写 ``mcp_ask_knowledge_base``（含 outcome/token 用量，
同样不含查询词、答案正文或密钥）。
"""

from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass
from datetime import datetime
from typing import Annotated, Any, Literal

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import ToolAnnotations
from pydantic import Field

from app.core.config import settings
from app.core.request_id import get_request_id
from app.core.security import get_document_for_user
from app.exceptions import (
    AuthorizationError,
    NotFoundError,
    OrgCostQuotaExceededError,
    QuotaExceededError,
    ValidationError,
)
from app.mcp_server.auth import MCPIdentity, get_mcp_identity
from app.models.document import DocumentStatus
from app.rag.errors import LLMNotConfiguredError, RetrievalUnavailableError
from app.rag.source_provenance import SourceProvenanceUnavailableError
from app.services import openai_compat_service as compat
from app.services.audit_service import audit_service
from app.services.document_preview import load_document_preview_text
from app.services.knowledge_service import knowledge_service
from app.services.mcp_catalog_service import (
    DEFAULT_PAGE_SIZE,
    MAX_PAGE,
    MAX_PAGE_SIZE,
    MAX_SEARCH_LENGTH,
    mcp_catalog_service,
)
from app.services.organization_settings_service import organization_settings_service

logger = logging.getLogger(__name__)

DEFAULT_TOP_K = 5
DEFAULT_MAX_CHARS = 4_000
SNIPPET_MAX_CHARS = 500
MAX_DOCUMENT_IDS = 50
NOT_FOUND_MESSAGE = "Document not found"

#: ask_knowledge_base 默认参数：检索分块数 / 答案字符上限。
DEFAULT_ASK_TOP_K = 8
DEFAULT_MAX_ANSWER_CHARS = 4_000
ASK_KB_NOT_FOUND_MESSAGE = "Knowledge base not found"

_READ_ONLY = ToolAnnotations(
    readOnlyHint=True,
    destructiveHint=False,
    idempotentHint=True,
    openWorldHint=False,
)


@dataclass(frozen=True)
class _MCPViewer:
    """传给 ``get_document_for_user`` 的最小 viewer 投影。

    MCP 入口不允许 superuser 旁路：即使 key 属于平台超管，也只按 key 绑定
    组织 + 文档 ACL 判定。这里显式把 ``is_superuser`` 固定为 False，避免
    ``get_document_for_user`` 的 superuser 分支绕过 viewer ACL。
    """

    id: int
    organization_id: int
    is_superuser: bool = False


def _configured_max_top_k() -> int:
    return max(1, int(getattr(settings, "MCP_SERVER_MAX_TOP_K", 10) or 10))


def _configured_max_chars() -> int:
    return max(1, int(getattr(settings, "MCP_SERVER_MAX_CHARS", 20_000) or 20_000))


def _require_identity() -> MCPIdentity:
    identity = get_mcp_identity()
    if identity is None:
        # 理论上只在接线错误时出现；不把内部状态/堆栈暴露给客户端。
        raise ToolError("MCP request context is unavailable")
    return identity


async def _audit_tool_call(
    identity: MCPIdentity,
    *,
    tool: str,
    started_at: float,
    result_count: int,
    outcome: str,
) -> None:
    """写一条最小审计；失败只告警，不影响工具响应。"""
    detail = json.dumps(
        {
            "tool": tool,
            "organization_id": identity.organization_id,
            "result_count": result_count,
            "latency_ms": max(0, int((time.perf_counter() - started_at) * 1000)),
            "outcome": outcome,
        },
        ensure_ascii=False,
    )
    try:
        await audit_service.log_activity(
            user_id=identity.user_id,
            action="mcp_tool_call",
            target_type="mcp_tool",
            target_id=tool,
            detail=detail,
        )
    except Exception as exc:  # noqa: BLE001 — 审计失败不得反噬只读工具
        logger.warning("mcp tool audit failed: %s", type(exc).__name__)


def _usage_payload(usage: tuple[int, int] | None) -> dict[str, int]:
    """(input, output) → 有界非负 usage 负载；无用量时如实例零。"""
    input_tokens, output_tokens = usage if usage else (0, 0)
    return {
        "input_tokens": max(0, int(input_tokens)),
        "output_tokens": max(0, int(output_tokens)),
    }


async def _audit_ask_call(
    identity: MCPIdentity,
    *,
    started_at: float,
    outcome: str,
    result_count: int = 0,
    knowledge_base_id: str | None = None,
    usage: tuple[int, int] | None = None,
    no_context: bool = False,
    truncated: bool = False,
) -> None:
    """写 ``mcp_ask_knowledge_base`` 审计：不含查询词/答案正文/密钥。"""
    input_tokens, output_tokens = usage if usage else (0, 0)
    detail = json.dumps(
        {
            "tool": "ask_knowledge_base",
            "organization_id": identity.organization_id,
            "knowledge_base_id": knowledge_base_id,
            "result_count": max(0, int(result_count)),
            "latency_ms": max(0, int((time.perf_counter() - started_at) * 1000)),
            "outcome": outcome,
            "input_tokens": max(0, int(input_tokens)),
            "output_tokens": max(0, int(output_tokens)),
            "no_context": bool(no_context),
            "truncated": bool(truncated),
        },
        ensure_ascii=False,
    )
    try:
        await audit_service.log_activity(
            user_id=identity.user_id,
            action="mcp_ask_knowledge_base",
            target_type="mcp_tool",
            target_id="ask_knowledge_base",
            detail=detail,
        )
    except Exception as exc:  # noqa: BLE001 — 审计失败不得反噬已生成的答案
        logger.warning("mcp ask audit failed: %s", type(exc).__name__)


async def _record_ask_usage(
    identity: MCPIdentity,
    *,
    model: str,
    usage: tuple[int, int] | None,
) -> None:
    """记 MCP 问答 token 用量（source=mcp / feature=mcp_ask）；失败只告警。"""
    if not usage:
        return
    try:
        async with identity.session_factory() as db:
            await compat.record_usage(
                db=db,
                user_id=identity.user_id,
                organization_id=identity.organization_id,
                model=model,
                usage=usage,
                request_id=get_request_id(),
                source="mcp",
                feature="mcp_ask",
            )
    except Exception as exc:  # noqa: BLE001 — 记账失败不得反噬已经生成的回答
        logger.warning("mcp ask token usage recording failed: %s", type(exc).__name__)


def _project_search_results(results: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """只保留 plan 约定的最小字段，并对 snippet 做有界截断。"""
    projected: list[dict[str, Any]] = []
    for item in results:
        if not isinstance(item, dict):
            continue
        document_id = item.get("id") or item.get("document_id") or ""
        source = item.get("source") if isinstance(item.get("source"), dict) else {}
        metadata = item.get("metadata") if isinstance(item.get("metadata"), dict) else {}
        title = source.get("filename") or metadata.get("filename") or item.get("filename") or ""
        snippet = item.get("content") or metadata.get("snippet") or item.get("text") or ""
        if not isinstance(snippet, str):
            snippet = str(snippet)
        score = item.get("score")
        projected.append(
            {
                "document_id": str(document_id),
                "title": str(title),
                "snippet": snippet[:SNIPPET_MAX_CHARS],
                "score": float(score) if isinstance(score, int | float) else None,
            }
        )
    return projected


async def _load_visible_document(
    identity: MCPIdentity,
    document_id: str,
) -> str:
    """按 key 绑定组织 + viewer ACL 取文档；返回 filename（session 关闭后仍安全）。"""
    from app.models.document import Document

    async with identity.session_factory() as db:
        document = await db.get(Document, document_id)
        if document is None or document.organization_id != identity.organization_id:
            raise NotFoundError(NOT_FOUND_MESSAGE)

        viewer = _MCPViewer(
            id=identity.user_id,
            organization_id=identity.organization_id,
        )
        try:
            visible = await get_document_for_user(db, viewer, document_id)
        except (NotFoundError, AuthorizationError):
            # 跨组织 / 私有不可见统一成同一条文案，不泄露文档是否存在。
            raise NotFoundError(NOT_FOUND_MESSAGE) from None
        return visible.filename or ""


def _isoformat(value: datetime | None) -> str | None:
    return value.isoformat() if isinstance(value, datetime) else None


def _status_value(value: Any) -> str | None:
    if value is None:
        return None
    return str(getattr(value, "value", value))


async def _load_visible_document_metadata(
    identity: MCPIdentity,
    document_id: str,
) -> dict[str, Any]:
    """按 key 绑定组织 + viewer ACL 取文档元数据（无正文）。"""
    from app.models.document import Document

    async with identity.session_factory() as db:
        document = await db.get(Document, document_id)
        if document is None or document.organization_id != identity.organization_id:
            raise NotFoundError(NOT_FOUND_MESSAGE)

        viewer = _MCPViewer(
            id=identity.user_id,
            organization_id=identity.organization_id,
        )
        try:
            visible = await get_document_for_user(db, viewer, document_id)
        except (NotFoundError, AuthorizationError):
            # 跨组织 / 私有不可见统一成同一条文案，不泄露文档是否存在。
            raise NotFoundError(NOT_FOUND_MESSAGE) from None
        return {
            "id": visible.id,
            "title": visible.title,
            "filename": visible.filename,
            "knowledge_base_id": visible.knowledge_base_id,
            "status": _status_value(visible.status),
            "file_size": visible.file_size,
            "content_type": visible.mime_type,
            "created_at": _isoformat(visible.created_at),
            "updated_at": _isoformat(visible.updated_at),
        }


def register_readonly_tools(server: MCPServer) -> None:
    """把只读知识库工具注册到入站 MCPServer。"""

    @server.tool(
        name="search_knowledge_base",
        description=(
            "Search the organization's knowledge base. Read-only. Returns the "
            "smallest usable result set: document_id, title, snippet, score."
        ),
        annotations=_READ_ONLY,
        structured_output=False,
    )
    async def search_knowledge_base(
        query: Annotated[
            str,
            Field(
                description="Natural-language search query.",
                min_length=1,
                max_length=2_000,
            ),
        ],
        top_k: Annotated[
            int,
            Field(
                description=(
                    "Maximum number of chunks to return. Values above the server limit are clamped."
                ),
                ge=1,
            ),
        ] = DEFAULT_TOP_K,
        mode: Annotated[
            Literal["hybrid", "vector"],
            Field(description="Retrieval mode: hybrid (default) or vector."),
        ] = "hybrid",
        document_ids: Annotated[
            list[str] | None,
            Field(
                description=(
                    "Optional document-id allow-list. Only documents in the "
                    "authenticated organization can match."
                ),
                max_length=MAX_DOCUMENT_IDS,
            ),
        ] = None,
    ) -> dict[str, Any]:
        identity = _require_identity()
        started_at = time.perf_counter()
        effective_query = query.strip()
        if not effective_query:
            await _audit_tool_call(
                identity,
                tool="search_knowledge_base",
                started_at=started_at,
                result_count=0,
                outcome="invalid_query",
            )
            raise ToolError("query must not be empty")

        effective_top_k = min(top_k, _configured_max_top_k())
        scoped_document_ids = [
            value for value in (document_ids or []) if isinstance(value, str) and value.strip()
        ] or None

        # 批次六十一：检索期可能触发 LLM 查询改写；MCP 机器入口同样受组织预算
        # 约束（MCP key 不携带超管语义，不启用旁路）。
        try:
            async with identity.session_factory() as quota_db:
                await organization_settings_service.ensure_monthly_quota(
                    quota_db,
                    identity.organization_id,
                    user=None,
                    request=None,
                )
        except QuotaExceededError:
            await _audit_tool_call(
                identity,
                tool="search_knowledge_base",
                started_at=started_at,
                result_count=0,
                outcome="quota",
            )
            raise ToolError("Organization monthly quota exceeded") from None

        try:
            # 批次八十 P1：MCP 机器入口同样必须独立回读存储原文核验引用；
            # 此前未传 db，knowledge_service 跳过核验，检索快照直接成为证据。
            async with identity.session_factory() as verification_db:
                results, _ = await knowledge_service.search_knowledge_with_meta(
                    query=effective_query,
                    organization_id=identity.organization_id,
                    top_k=effective_top_k,
                    search_mode=mode,
                    document_ids=scoped_document_ids,
                    # 必传：私有文档 ACL 与检索缓存都依赖真实 viewer。
                    viewer_user_id=identity.user_id,
                    strict=True,
                    db=verification_db,
                )
            projected = _project_search_results(results)
        except RetrievalUnavailableError:
            await _audit_tool_call(
                identity,
                tool="search_knowledge_base",
                started_at=started_at,
                result_count=0,
                outcome="retrieval_unavailable",
            )
            raise ToolError("Knowledge retrieval is temporarily unavailable") from None
        except SourceProvenanceUnavailableError:
            await _audit_tool_call(
                identity,
                tool="search_knowledge_base",
                started_at=started_at,
                result_count=0,
                outcome="source_original_unavailable",
            )
            raise ToolError(
                "Knowledge retrieval is unavailable until source documents are rebuilt"
            ) from None
        except Exception:
            await _audit_tool_call(
                identity,
                tool="search_knowledge_base",
                started_at=started_at,
                result_count=0,
                outcome="error",
            )
            raise ToolError("Knowledge retrieval failed") from None

        await _audit_tool_call(
            identity,
            tool="search_knowledge_base",
            started_at=started_at,
            result_count=len(projected),
            outcome="ok",
        )
        return {"count": len(projected), "results": projected}

    @server.tool(
        name="get_document",
        description=(
            "Read a document's text from the authenticated organization. Read-only. "
            "Returns a bounded content excerpt and an explicit truncated flag."
        ),
        annotations=_READ_ONLY,
        structured_output=False,
    )
    async def get_document(
        document_id: Annotated[
            str,
            Field(description="Document id returned by search_knowledge_base.", min_length=1),
        ],
        max_chars: Annotated[
            int,
            Field(
                description=(
                    "Maximum characters to return. Values above the server limit are clamped."
                ),
                ge=1,
            ),
        ] = DEFAULT_MAX_CHARS,
    ) -> dict[str, Any]:
        identity = _require_identity()
        started_at = time.perf_counter()
        effective_max_chars = min(max_chars, _configured_max_chars())

        try:
            document_filename = await _load_visible_document(identity, document_id)
        except (NotFoundError, AuthorizationError):
            await _audit_tool_call(
                identity,
                tool="get_document",
                started_at=started_at,
                result_count=0,
                outcome="not_found",
            )
            raise ToolError(NOT_FOUND_MESSAGE) from None
        except Exception:
            await _audit_tool_call(
                identity,
                tool="get_document",
                started_at=started_at,
                result_count=0,
                outcome="error",
            )
            raise ToolError("Document could not be read") from None

        try:
            async with identity.session_factory() as db:
                preview = await load_document_preview_text(db, document_id)
            content = preview.content or ""
        except Exception:
            await _audit_tool_call(
                identity,
                tool="get_document",
                started_at=started_at,
                result_count=0,
                outcome="error",
            )
            raise ToolError("Document content is unavailable") from None

        truncated = bool(preview.truncated) or len(content) > effective_max_chars
        await _audit_tool_call(
            identity,
            tool="get_document",
            started_at=started_at,
            result_count=1,
            outcome="ok",
        )
        return {
            "document_id": document_id,
            "title": document_filename,
            "content": content[:effective_max_chars],
            "truncated": truncated,
            "total_chars": len(content),
            "text_provenance": getattr(preview, "text_provenance", None),
        }

    @server.tool(
        name="list_knowledge_bases",
        description=(
            "List the authenticated organization's knowledge bases. Read-only. "
            "Returns paginated id, name, description, document_count and updated_at; "
            "document_count counts only documents visible to the API key's user. "
            "Never returns document content."
        ),
        annotations=_READ_ONLY,
        structured_output=False,
    )
    async def list_knowledge_bases(
        page: Annotated[
            int,
            Field(description="1-based page number (1-100000).", ge=1, le=MAX_PAGE),
        ] = 1,
        page_size: Annotated[
            int,
            Field(description="Page size (1-100).", ge=1, le=MAX_PAGE_SIZE),
        ] = DEFAULT_PAGE_SIZE,
        search: Annotated[
            str | None,
            Field(
                description=(
                    "Optional knowledge-base name filter (substring, max 200 characters)."
                ),
                max_length=MAX_SEARCH_LENGTH,
            ),
        ] = None,
    ) -> dict[str, Any]:
        identity = _require_identity()
        started_at = time.perf_counter()
        try:
            async with identity.session_factory() as db:
                rows, total, counts = await mcp_catalog_service.list_visible_knowledge_bases(
                    db,
                    identity.organization_id,
                    identity.user_id,
                    page=page,
                    page_size=page_size,
                    search=search,
                )
        except ValueError:
            await _audit_tool_call(
                identity,
                tool="list_knowledge_bases",
                started_at=started_at,
                result_count=0,
                outcome="invalid_params",
            )
            raise ToolError("Invalid parameters") from None
        except Exception:
            await _audit_tool_call(
                identity,
                tool="list_knowledge_bases",
                started_at=started_at,
                result_count=0,
                outcome="error",
            )
            raise ToolError("Knowledge base listing is temporarily unavailable") from None

        results = [
            {
                "id": knowledge_base.id,
                "name": knowledge_base.name,
                "description": knowledge_base.description,
                "document_count": int(counts.get(knowledge_base.id, 0)),
                "updated_at": _isoformat(knowledge_base.updated_at),
            }
            for knowledge_base in rows
        ]
        await _audit_tool_call(
            identity,
            tool="list_knowledge_bases",
            started_at=started_at,
            result_count=len(results),
            outcome="ok",
        )
        return {
            "count": len(results),
            "total": int(total),
            "page": page,
            "page_size": page_size,
            "results": results,
        }

    @server.tool(
        name="list_documents",
        description=(
            "List metadata for documents the API key's user can access. Read-only. "
            "Optionally filter by knowledge_base_id or processing status. Returns id, "
            "title, filename, knowledge_base_id, status, file_size and timestamps; "
            "never returns document content. Private documents follow the viewer ACL."
        ),
        annotations=_READ_ONLY,
        structured_output=False,
    )
    async def list_documents(
        knowledge_base_id: Annotated[
            str | None,
            Field(
                description=(
                    "Optional knowledge-base id. Cross-organization ids return the same "
                    "empty page as unknown ids."
                ),
                min_length=1,
                max_length=64,
            ),
        ] = None,
        status: Annotated[
            Literal["pending", "uploaded", "parsing", "parsed", "indexed", "failed"] | None,
            Field(description="Optional processing-status filter."),
        ] = None,
        page: Annotated[
            int,
            Field(description="1-based page number (1-100000).", ge=1, le=MAX_PAGE),
        ] = 1,
        page_size: Annotated[
            int,
            Field(description="Page size (1-100).", ge=1, le=MAX_PAGE_SIZE),
        ] = DEFAULT_PAGE_SIZE,
    ) -> dict[str, Any]:
        identity = _require_identity()
        started_at = time.perf_counter()
        try:
            status_value = DocumentStatus(status) if status is not None else None
            async with identity.session_factory() as db:
                rows, total = await mcp_catalog_service.list_visible_documents(
                    db,
                    identity.organization_id,
                    identity.user_id,
                    knowledge_base_id=knowledge_base_id,
                    status=status_value,
                    page=page,
                    page_size=page_size,
                )
        except ValueError:
            await _audit_tool_call(
                identity,
                tool="list_documents",
                started_at=started_at,
                result_count=0,
                outcome="invalid_params",
            )
            raise ToolError("Invalid parameters") from None
        except Exception:
            await _audit_tool_call(
                identity,
                tool="list_documents",
                started_at=started_at,
                result_count=0,
                outcome="error",
            )
            raise ToolError("Document listing is temporarily unavailable") from None

        results = [
            {
                "id": document.id,
                "title": document.title,
                "filename": document.filename,
                "knowledge_base_id": document.knowledge_base_id,
                "status": _status_value(document.status),
                "file_size": document.file_size,
                "created_at": _isoformat(document.created_at),
                "updated_at": _isoformat(document.updated_at),
            }
            for document in rows
        ]
        await _audit_tool_call(
            identity,
            tool="list_documents",
            started_at=started_at,
            result_count=len(results),
            outcome="ok",
        )
        return {
            "count": len(results),
            "total": int(total),
            "page": page,
            "page_size": page_size,
            "results": results,
        }

    @server.tool(
        name="get_document_metadata",
        description=(
            "Read a document's metadata from the authenticated organization. Read-only. "
            "Returns id, title, filename, knowledge_base_id, status, file_size, "
            "content_type and timestamps; never returns document content. Private "
            "documents follow the viewer ACL; invisible and missing documents share "
            "one not-found text."
        ),
        annotations=_READ_ONLY,
        structured_output=False,
    )
    async def get_document_metadata(
        document_id: Annotated[
            str,
            Field(
                description="Document id returned by search_knowledge_base or list_documents.",
                min_length=1,
                max_length=64,
            ),
        ],
    ) -> dict[str, Any]:
        identity = _require_identity()
        started_at = time.perf_counter()
        try:
            metadata = await _load_visible_document_metadata(identity, document_id)
        except (NotFoundError, AuthorizationError):
            await _audit_tool_call(
                identity,
                tool="get_document_metadata",
                started_at=started_at,
                result_count=0,
                outcome="not_found",
            )
            raise ToolError(NOT_FOUND_MESSAGE) from None
        except Exception:
            await _audit_tool_call(
                identity,
                tool="get_document_metadata",
                started_at=started_at,
                result_count=0,
                outcome="error",
            )
            raise ToolError("Document metadata is unavailable") from None

        await _audit_tool_call(
            identity,
            tool="get_document_metadata",
            started_at=started_at,
            result_count=1,
            outcome="ok",
        )
        return metadata

    @server.tool(
        name="ask_knowledge_base",
        description=(
            "Answer a question from the organization's knowledge base. Read-only. "
            "Retrieves relevant chunks within the key-bound organization and the "
            "viewer's document ACL, then generates one bounded answer with deduplicated "
            "citations (cite_id, document_id, title, score). Subject to the "
            "organization's monthly token quota; when no relevant context is found it "
            "returns no_context=true without calling the LLM. Single-turn: no "
            "conversation memory or streaming."
        ),
        annotations=_READ_ONLY,
        structured_output=False,
    )
    async def ask_knowledge_base(
        query: Annotated[
            str,
            Field(
                description="Natural-language question.",
                min_length=1,
                max_length=2_000,
            ),
        ],
        knowledge_base_id: Annotated[
            str | None,
            Field(
                description=(
                    "Optional knowledge-base id to scope retrieval. Cross-organization "
                    "ids return the same not-found text as unknown ids."
                ),
                min_length=1,
                max_length=64,
            ),
        ] = None,
        top_k: Annotated[
            int,
            Field(
                description=(
                    "Maximum retrieved chunks. Values above the server cap or the "
                    "organization runtime limit are clamped."
                ),
                ge=1,
            ),
        ] = DEFAULT_ASK_TOP_K,
        max_answer_chars: Annotated[
            int,
            Field(
                description=(
                    "Maximum answer characters. Values above the server limit are clamped."
                ),
                ge=1,
            ),
        ] = DEFAULT_MAX_ANSWER_CHARS,
    ) -> dict[str, Any]:
        identity = _require_identity()
        started_at = time.perf_counter()
        effective_query = query.strip()
        if not effective_query:
            await _audit_ask_call(identity, started_at=started_at, outcome="invalid_query")
            raise ToolError("query must not be empty")

        effective_max_answer_chars = min(max_answer_chars, _configured_max_chars())

        # 配额 → KB 目标 → 运行时策略：全部在检索/LLM 之前完成。
        # MCP key 不携带平台超管语义：不传 user（不启用超管旁路），与 ACL
        # viewer 投影一致，月度 token 配额对机器入口强制生效。
        try:
            async with identity.session_factory() as db:
                await organization_settings_service.ensure_monthly_quota(
                    db,
                    identity.organization_id,
                    user=None,
                    request=None,
                )
                requested_model = (
                    compat.SUPPORTED_MODEL
                    if knowledge_base_id is None
                    else f"{compat.MODEL_PREFIX}{knowledge_base_id.strip()}"
                )
                target = await compat.resolve_model_target(
                    db, requested_model, identity.organization_id
                )
                org_policy = await organization_settings_service.get_runtime_policy(
                    db, identity.organization_id
                )
        except OrgCostQuotaExceededError:
            await _audit_ask_call(identity, started_at=started_at, outcome="quota")
            raise ToolError("Organization monthly cost quota exceeded") from None
        except QuotaExceededError:
            await _audit_ask_call(identity, started_at=started_at, outcome="quota")
            raise ToolError("Organization monthly token quota exceeded") from None
        except (NotFoundError, ValidationError):
            # 跨组织 / 不存在 / 格式非法统一同一条安全文案（不泄露存在性）。
            await _audit_ask_call(identity, started_at=started_at, outcome="not_found")
            raise ToolError(ASK_KB_NOT_FOUND_MESSAGE) from None
        except Exception:  # noqa: BLE001 — 内部状态/堆栈不得外泄
            await _audit_ask_call(identity, started_at=started_at, outcome="error")
            raise ToolError("Knowledge base lookup is temporarily unavailable") from None

        model = compat.effective_model(org_policy)
        enable_masking = bool(getattr(org_policy, "allow_privacy_mode", True))
        runtime_top_k = max(1, int(compat.retrieval_top_k(org_policy)))
        effective_top_k = max(1, min(int(top_k), _configured_max_top_k(), runtime_top_k))

        try:
            # 批次八十 P1：MCP ask 与 OpenAI 兼容面共用同一检索编排；传 db
            # 触发独立引用核验（strict 丢弃无法证明的来源）。
            async with identity.session_factory() as verification_db:
                context_results = await compat.retrieve_context(
                    organization_id=identity.organization_id,
                    query=effective_query,
                    user_id=identity.user_id,
                    knowledge_base_id=target.knowledge_base_id,
                    top_k=effective_top_k,
                    db=verification_db,
                )
        except (RetrievalUnavailableError, SourceProvenanceUnavailableError):
            await _audit_ask_call(
                identity,
                started_at=started_at,
                outcome="retrieval_unavailable",
                knowledge_base_id=target.knowledge_base_id,
            )
            raise ToolError("Knowledge retrieval is temporarily unavailable") from None
        except Exception:  # noqa: BLE001 — 检索故障不得伪装成「没有资料」
            await _audit_ask_call(
                identity,
                started_at=started_at,
                outcome="retrieval_unavailable",
                knowledge_base_id=target.knowledge_base_id,
            )
            raise ToolError("Knowledge retrieval is temporarily unavailable") from None

        if not context_results:
            # 无上下文 → 不调用 LLM，不产生 token 用量（no_context 语义）。
            await _audit_ask_call(
                identity,
                started_at=started_at,
                outcome="success",
                result_count=0,
                knowledge_base_id=target.knowledge_base_id,
                no_context=True,
            )
            return {
                "answer": "",
                "citations": [],
                "no_context": True,
                "truncated": False,
                "usage": _usage_payload(None),
            }

        try:
            answer = await compat.collect_completion(
                query=effective_query,
                context_results=context_results,
                history=[],
                system_prompt=None,
                model=model,
                enable_masking=enable_masking,
            )
        except Exception as exc:  # noqa: BLE001 — 只返回固定安全文案
            # 上游失败前也可能已消耗 token（pipeline 在 finally 里估算）；
            # 如实入账，不把失败调用的成本丢掉。
            usage = compat.current_token_usage()
            await _record_ask_usage(identity, model=model, usage=usage)
            logger.warning("mcp ask generation failed: %s", type(exc).__name__)
            message = (
                "LLM service is not configured"
                if isinstance(exc, LLMNotConfiguredError)
                else "Answer generation failed"
            )
            await _audit_ask_call(
                identity,
                started_at=started_at,
                outcome="generation_failed",
                knowledge_base_id=target.knowledge_base_id,
                usage=usage,
            )
            raise ToolError(message) from None

        usage = compat.current_token_usage()
        await _record_ask_usage(identity, model=model, usage=usage)
        citations = compat.build_mcp_citations(context_results)
        raw_answer = answer if isinstance(answer, str) else str(answer or "")
        truncated = len(raw_answer) > effective_max_answer_chars
        await _audit_ask_call(
            identity,
            started_at=started_at,
            outcome="success",
            result_count=len(citations),
            knowledge_base_id=target.knowledge_base_id,
            usage=usage,
            truncated=truncated,
        )
        return {
            "answer": raw_answer[:effective_max_answer_chars],
            "citations": citations,
            "no_context": False,
            "truncated": truncated,
            "usage": _usage_payload(usage),
        }

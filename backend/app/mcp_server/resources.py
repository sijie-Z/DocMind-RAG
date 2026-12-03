"""入站 MCP Server 的文档资源（批次四十三）：``docmind://documents/{id}``。

MCP 客户端除了 tools 还能以 resources 方式发现和读取内容。本模块只提供
**只读**资源，复用既有 ACL 与有界正文读取，不新增存储、不改现有六个工具：

- **注册方式**：mcp SDK 2.3.0 的 ``MCPServer`` 把 ``resources/list`` 与
  ``resources/read`` 分派到公开方法 :meth:`MCPServer.list_resources` /
  :meth:`MCPServer.read_resource`（见 ``mcp.server.mcpserver.server`` 的
  ``_handle_list_resources`` / ``_handle_read_resource``）。
  :class:`DocumentResourceServer` 只覆写这两个公开方法，协议处理、能力宣告
  （``resources`` capability）与 tools 面仍由 SDK 负责。
- **列表**：仅 key 绑定组织内、viewer ACL 可见的文档；按 ``updated_at``
  倒序最多 ``MAX_RESOURCE_DOCUMENTS`` 条。每个资源只含 uri / 文件名 /
  简短描述（源文件类型、大小、更新时间）与只读标记；``mimeType`` 固定为
  ``text/plain``（读取返回的是解析文本而非源文件二进制），源文件 MIME 放在
  ``_meta.sourceMimeType``，源文件字节数只出现在描述里，``size`` 留空以避免
  把「源文件大小」误读成「资源正文大小」；**绝不返回正文、MinIO URL/路径或
  跨组织文档**。内部查询/投影失败统一映射为 -32603 固定安全文案。
- **读取**：只接受 ``docmind://documents/{id}``。组织 + viewer ACL 校验，
  跨组织 / 私有不可见 / 不存在统一返回同一条 not-found 文案（不泄露存在性）；
  正文复用 ``get_document`` 的有界读取（``load_document_preview_text``），
  超过 ``MCP_SERVER_MAX_CHARS`` 或预览本身不完整时在文本尾部追加明确
  ``[truncated]`` 标记。读取内容的 ``mimeType`` 为 ``text/plain``，源文件
  MIME 在 contents ``_meta.sourceMimeType``；``_meta.preview_chars`` 是本次
  实际返回的预览文本长度（截断时不是全文长度），``_meta.truncated`` 显式标注。
  非法 scheme/路径返回固定 ``Unsupported resource URI``（-32602）。
- **审计**：每次读取写 ``mcp_resource_read``，只含 resource / organization_id /
  document_id / chars / latency / outcome；绝不含正文、文件名或原始 API key。
"""

from __future__ import annotations

import json
import logging
import re
import time
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from urllib.parse import quote, unquote

from mcp.server.lowlevel.helper_types import ReadResourceContents
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ResourceError, ResourceNotFoundError
from mcp.shared.exceptions import MCPError
from mcp.types import INTERNAL_ERROR, Annotations
from mcp.types import Resource as MCPResource
from pydantic import AnyUrl

from app.core.config import settings
from app.core.security import get_document_for_user
from app.exceptions import AuthorizationError, NotFoundError
from app.mcp_server.auth import MCPIdentity, get_mcp_identity
from app.mcp_server.tools import NOT_FOUND_MESSAGE, _MCPViewer
from app.models.document import DocumentType
from app.services.audit_service import audit_service
from app.services.document_preview import load_document_preview_text
from app.services.mcp_catalog_service import MAX_PAGE_SIZE, mcp_catalog_service

logger = logging.getLogger(__name__)

#: 资源 URI 前缀；文档资源 URI 固定为 ``docmind://documents/{document_id}``。
RESOURCE_URI_PREFIX = "docmind://documents/"
#: 单次 resources/list 的硬上限（计划：不做分页，最多 100 条）。
MAX_RESOURCE_DOCUMENTS = min(100, MAX_PAGE_SIZE)
#: 正文被截断时追加在文本尾部的显式标记。
TRUNCATED_MARKER = "[truncated]"

UNSUPPORTED_URI_MESSAGE = "Unsupported resource URI"
UNAVAILABLE_MESSAGE = "Document resources are temporarily unavailable"
CONTENT_UNAVAILABLE_MESSAGE = "Document content is unavailable"
CONTEXT_UNAVAILABLE_MESSAGE = "MCP request context is unavailable"

#: 文档 id 的安全字符集（DB 列为 String(36)；这里放宽到 64 并排除路径分隔符、
#: 百分号编码后的斜杠、控制字符等，避免非法 URI 进入查询路径）。
_DOCUMENT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,63}$")

_MIME_BY_FILE_TYPE: dict[DocumentType, str] = {
    DocumentType.PDF: "application/pdf",
    DocumentType.WORD: ("application/vnd.openxmlformats-officedocument.wordprocessingml.document"),
    DocumentType.EXCEL: "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    DocumentType.PPT: ("application/vnd.openxmlformats-officedocument.presentationml.presentation"),
    DocumentType.TXT: "text/plain",
    DocumentType.OTHER: "application/octet-stream",
}


@dataclass(frozen=True)
class _ResourceDocument:
    """列表/读取所需的文档最小投影（session 关闭后仍可安全使用）。"""

    id: str
    filename: str
    file_type: Any
    file_size: int | None
    created_at: datetime | None
    updated_at: datetime | None


def is_valid_document_id(value: Any) -> bool:
    """文档 id 能否无损、安全地写进资源 URI。"""
    return isinstance(value, str) and _DOCUMENT_ID_RE.fullmatch(value) is not None


def document_resource_uri(document_id: str) -> str:
    """构造资源 URI；id 做百分号编码，保证列表与读取使用同一形态。"""
    return f"{RESOURCE_URI_PREFIX}{quote(document_id, safe='')}"


def parse_document_resource_uri(uri: str) -> str:
    """解析 ``docmind://documents/{id}``；其它 scheme/路径一律安全错误。

    只接受恰好一个路径段；百分号编码先解码再用白名单字符集校验（``%2F``
    解码出的 ``/`` 会被拒绝）。错误文案固定，不包含内部信息。使用
    ``ResourceNotFoundError`` 而不是通用 ``ResourceError``：SDK 的
    ``_handle_read_resource`` 会把前者映射为 -32602（INVALID_PARAMS），
    把后者映射为 -32603；非法 URI 属于客户端参数错误。
    """
    if not isinstance(uri, str) or not uri.startswith(RESOURCE_URI_PREFIX):
        raise ResourceNotFoundError(UNSUPPORTED_URI_MESSAGE)
    raw = uri[len(RESOURCE_URI_PREFIX) :]
    if not raw or "/" in raw or "?" in raw or "#" in raw:
        raise ResourceNotFoundError(UNSUPPORTED_URI_MESSAGE)
    document_id = unquote(raw)
    if not is_valid_document_id(document_id):
        raise ResourceNotFoundError(UNSUPPORTED_URI_MESSAGE)
    return document_id


def resource_mime_type(file_type: Any) -> str:
    """按文档类型给 mimeType；未知类型退回二进制安全默认值。"""
    value = getattr(file_type, "value", file_type)
    try:
        return _MIME_BY_FILE_TYPE.get(DocumentType(value), "application/octet-stream")
    except ValueError:
        return "application/octet-stream"


def _isoformat(value: datetime | None) -> str | None:
    return value.isoformat() if isinstance(value, datetime) else None


def _size_label(file_size: int | None) -> str:
    """人类可读大小；有界短字符串（最大约 ``999.9 MB`` 量级）。"""
    if not isinstance(file_size, int) or isinstance(file_size, bool) or file_size < 0:
        return "unknown size"
    if file_size < 1024:
        return f"{file_size} B"
    kb = file_size / 1024
    if kb < 1024:
        return f"{kb:.1f} KB"
    return f"{kb / 1024:.1f} MB"


def _type_label(file_type: Any) -> str:
    value = getattr(file_type, "value", file_type)
    return str(value).upper() if value else "FILE"


def _resource_description(document: _ResourceDocument) -> str:
    """简短描述：类型 + 大小 + 更新时间；不包含路径/正文。"""
    stamp = _isoformat(document.updated_at or document.created_at) or "unknown time"
    return (
        f"{_type_label(document.file_type)} · {_size_label(document.file_size)} · updated {stamp}"
    )


def _project_resource(document: _ResourceDocument) -> MCPResource:
    updated = _isoformat(document.updated_at or document.created_at)
    return MCPResource(
        uri=document_resource_uri(document.id),
        name=document.filename or document.id,
        description=_resource_description(document),
        # 读取返回的是解析文本，不是源文件二进制：mimeType 描述载荷类型，
        # 源类型/源字节数只在 description 与 _meta.sourceMimeType 中出现。
        mime_type="text/plain",
        size=None,
        # MCP annotations 没有 readOnly 字段（audience/priority/lastModified）；
        # 只读语义放在 _meta.readOnlyHint（与 ToolAnnotations 同名），客户端可忽略。
        annotations=Annotations(audience=["assistant"], last_modified=updated),
        meta={
            "readOnlyHint": True,
            "sourceMimeType": resource_mime_type(document.file_type),
        },
    )


def _configured_max_chars() -> int:
    """与 ``get_document`` 相同的服务端字符上限。"""
    return max(1, int(getattr(settings, "MCP_SERVER_MAX_CHARS", 20_000) or 20_000))


async def _load_visible_document(
    identity: MCPIdentity,
    document_id: str,
) -> _ResourceDocument:
    """按 key 绑定组织 + viewer ACL 取文档；跨组织/私有不可见统一 not-found。"""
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
        return _ResourceDocument(
            id=visible.id,
            filename=visible.filename or "",
            file_type=visible.file_type,
            file_size=visible.file_size,
            created_at=visible.created_at,
            updated_at=visible.updated_at,
        )


async def _audit_resource_read(
    identity: MCPIdentity,
    *,
    document_id: str | None,
    chars: int,
    outcome: str,
    started_at: float,
) -> None:
    """写一条 ``mcp_resource_read`` 审计；失败只告警，不影响资源读取。"""
    detail = json.dumps(
        {
            "resource": "document",
            "organization_id": identity.organization_id,
            "document_id": document_id,
            "chars": max(0, int(chars)),
            "latency_ms": max(0, int((time.perf_counter() - started_at) * 1000)),
            "outcome": outcome,
        },
        ensure_ascii=False,
    )
    try:
        await audit_service.log_activity(
            user_id=identity.user_id,
            action="mcp_resource_read",
            target_type="mcp_resource",
            target_id="document",
            detail=detail,
        )
    except Exception as exc:  # noqa: BLE001 — 审计失败不得反噬只读资源
        logger.warning("mcp resource audit failed: %s", type(exc).__name__)


async def list_document_resources() -> list[MCPResource]:
    """列出 key 绑定组织内 viewer 可见文档；≤100、updated_at 倒序、无正文。"""
    identity = get_mcp_identity()
    if identity is None:
        # resources/list 的 SDK 处理器没有像 resources/read 那样把通用异常
        # 转成 MCPError；legacy dispatcher 对未知异常固定 code=0。这里直接抛
        # MCPError，保证客户端拿到固定 -32603 安全文案。
        raise MCPError(INTERNAL_ERROR, CONTEXT_UNAVAILABLE_MESSAGE)

    try:
        async with identity.session_factory() as db:
            documents = await mcp_catalog_service.list_resource_documents(
                db,
                identity.organization_id,
                identity.user_id,
                limit=MAX_RESOURCE_DOCUMENTS,
            )
        # 投影也必须在守护范围内：单个文档的字段异常同样不得以 code=0 或
        # 原始异常文本泄露到客户端。
        return [
            _project_resource(document)
            for document in documents
            if is_valid_document_id(document.id)
        ]
    except Exception as exc:  # noqa: BLE001 — 内部状态/堆栈不得外泄
        logger.warning("mcp resource listing failed: %s", type(exc).__name__)
        raise MCPError(INTERNAL_ERROR, UNAVAILABLE_MESSAGE) from None


async def read_document_resource(uri: str) -> list[ReadResourceContents]:
    """读取一个文档资源：有界正文 + 截断标记；所有失败均为固定安全文案。"""
    identity = get_mcp_identity()
    if identity is None:
        raise ResourceError(CONTEXT_UNAVAILABLE_MESSAGE)
    started_at = time.perf_counter()

    try:
        document_id = parse_document_resource_uri(uri)
    except ResourceError:
        await _audit_resource_read(
            identity,
            document_id=None,
            chars=0,
            outcome="invalid_uri",
            started_at=started_at,
        )
        raise

    try:
        document = await _load_visible_document(identity, document_id)
    except (NotFoundError, AuthorizationError):
        await _audit_resource_read(
            identity,
            document_id=document_id,
            chars=0,
            outcome="not_found",
            started_at=started_at,
        )
        raise ResourceNotFoundError(NOT_FOUND_MESSAGE) from None
    except Exception as exc:  # noqa: BLE001 — 不暴露内部状态
        logger.warning("mcp resource document lookup failed: %s", type(exc).__name__)
        await _audit_resource_read(
            identity,
            document_id=document_id,
            chars=0,
            outcome="error",
            started_at=started_at,
        )
        raise ResourceError(UNAVAILABLE_MESSAGE) from None

    try:
        async with identity.session_factory() as db:
            preview = await load_document_preview_text(db, document_id)
        content = preview.content or ""
    except Exception as exc:  # noqa: BLE001 — 不暴露 ES/MinIO 细节
        logger.warning("mcp resource content read failed: %s", type(exc).__name__)
        await _audit_resource_read(
            identity,
            document_id=document_id,
            chars=0,
            outcome="error",
            started_at=started_at,
        )
        raise ResourceError(CONTENT_UNAVAILABLE_MESSAGE) from None

    max_chars = _configured_max_chars()
    truncated = bool(getattr(preview, "truncated", False)) or len(content) > max_chars
    text = content[:max_chars]
    if truncated:
        text = f"{text}\n\n{TRUNCATED_MARKER}"

    await _audit_resource_read(
        identity,
        document_id=document_id,
        chars=len(text),
        outcome="ok",
        started_at=started_at,
    )
    return [
        ReadResourceContents(
            content=text,
            # 载荷是解析后的文本，不是源文件二进制。
            mime_type="text/plain",
            meta={
                "document_id": document_id,
                "truncated": truncated,
                # 预览读取到的可用文本长度：全文可能更长；本次实际返回的
                # 文本还受 MCP_SERVER_MAX_CHARS 限制（见 truncated）。
                "preview_chars": len(content),
                "sourceMimeType": resource_mime_type(document.file_type),
            },
        )
    ]


class DocumentResourceServer(MCPServer):
    """带 ``docmind://documents/{id}`` 资源的 MCPServer。

    mcp 2.3.0 的 ``resources/list`` / ``resources/read`` 处理器直接调用公开
    方法 ``list_resources`` / ``read_resource``；覆写它们即可按请求身份动态
    产出资源，而协议校验、能力宣告与工具注册保持 SDK 原有行为。
    """

    async def list_resources(self) -> list[MCPResource]:
        return await list_document_resources()

    async def read_resource(
        self, uri: AnyUrl | str, context: Any = None
    ) -> list[ReadResourceContents]:
        return await read_document_resource(str(uri))

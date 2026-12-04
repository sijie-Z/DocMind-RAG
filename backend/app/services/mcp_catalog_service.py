"""入站 MCP Server 的 viewer-aware 只读目录查询（批次三十一）。

三个新 MCP 工具（知识库列表、文档列表、文档元数据）都需要「组织 + viewer ACL」
双重收窄的**只读**查询。本模块只提供这些查询，不触碰任何写路径：

- 组织隔离：所有条件都以 ``organization_id`` 为第一过滤项；跨组织 id 与
  不存在的 id 在同一结果形态（空列表 / not-found），不泄露存在性。
- viewer ACL：与 :func:`app.core.security.get_document_for_user` 同口径 ——
  ``visibility=organization`` 全员可见；``private`` 仅上传者或
  ``document_acl`` 中显式授权的 user 可见。函数签名没有 superuser 参数，
  因此不存在旁路。
- 分页/搜索/状态闭集在此层再校验一次（MCP 层还有 Pydantic 边界），
  非法值抛 ``ValueError``，由工具层转成有界 ``ToolError``。
- 知识库没有独立 ACL：组织成员可见本组织全部知识库；``document_count``
  只统计同一 viewer 可见的文档，与 ``list_documents`` 口径一致。

本模块不记录查询词、文件名或正文，审计由 MCP 工具层负责。
"""

from __future__ import annotations

from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ColumnElement

from app.models.document import (
    Document,
    DocumentAcl,
    DocumentStatus,
    DocumentVisibility,
)
from app.models.knowledge_base import KnowledgeBase

MAX_PAGE_SIZE = 100
MAX_PAGE = 100_000
DEFAULT_PAGE_SIZE = 20
MAX_SEARCH_LENGTH = 200


def _validate_organization_id(organization_id: int) -> int:
    if (
        isinstance(organization_id, bool)
        or not isinstance(organization_id, int)
        or organization_id < 1
    ):
        raise ValueError("organization_id must be a positive integer")
    return organization_id


def _validate_viewer_user_id(viewer_user_id: int) -> int:
    if (
        isinstance(viewer_user_id, bool)
        or not isinstance(viewer_user_id, int)
        or viewer_user_id < 1
    ):
        raise ValueError("viewer_user_id must be a positive integer")
    return viewer_user_id


def _normalize_pagination(page: int, page_size: int) -> tuple[int, int]:
    if isinstance(page, bool) or not isinstance(page, int) or page < 1 or page > MAX_PAGE:
        raise ValueError(f"page must be an integer between 1 and {MAX_PAGE}")
    if (
        isinstance(page_size, bool)
        or not isinstance(page_size, int)
        or page_size < 1
        or page_size > MAX_PAGE_SIZE
    ):
        raise ValueError(f"page_size must be an integer between 1 and {MAX_PAGE_SIZE}")
    return page, page_size


def _escape_like(term: str) -> str:
    """把 LIKE 通配符转义成字面量（先转义反斜杠，再转义 % 与 _）。"""
    return term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _normalize_search(search: str | None) -> str | None:
    if search is None:
        return None
    if not isinstance(search, str):
        raise ValueError("search must be a string")
    term = search.strip()
    if not term:
        return None
    if len(term) > MAX_SEARCH_LENGTH:
        raise ValueError(f"search must be at most {MAX_SEARCH_LENGTH} characters")
    return term


def _visible_document_condition(
    organization_id: int,
    viewer_user_id: int,
) -> ColumnElement[bool]:
    """组织 + viewer ACL 的文档可见性条件（与 get_document_for_user 同口径）。"""
    acl_grant = (
        select(DocumentAcl.id)
        .where(
            DocumentAcl.document_id == Document.id,
            DocumentAcl.subject_type == "user",
            DocumentAcl.subject_id == viewer_user_id,
        )
        .exists()
    )
    return and_(
        Document.organization_id == organization_id,
        or_(
            Document.visibility.is_(None),
            Document.visibility != DocumentVisibility.PRIVATE,
            Document.uploaded_by == viewer_user_id,
            acl_grant,
        ),
    )


class MCPCatalogService:
    """只读目录查询（无进程内状态；每次调用都要求显式 org + viewer）。"""

    async def list_visible_knowledge_bases(
        self,
        db: AsyncSession,
        organization_id: int,
        viewer_user_id: int,
        *,
        page: int = 1,
        page_size: int = DEFAULT_PAGE_SIZE,
        search: str | None = None,
    ) -> tuple[list[KnowledgeBase], int, dict[str, int]]:
        """返回 ``(当前页知识库, 组织内匹配总数, {kb_id: 可见文档数})``。"""
        org_id = _validate_organization_id(organization_id)
        viewer_id = _validate_viewer_user_id(viewer_user_id)
        safe_page, safe_size = _normalize_pagination(page, page_size)
        term = _normalize_search(search)

        conditions = [KnowledgeBase.organization_id == org_id]
        if term:
            # % / _ / \ 全部按字面量匹配；否则搜索 "100%" 会退化成全表通配。
            conditions.append(KnowledgeBase.name.like(f"%{_escape_like(term)}%", escape="\\"))

        total = int(
            (await db.execute(select(func.count(KnowledgeBase.id)).where(*conditions))).scalar()
            or 0
        )
        rows = (
            (
                await db.execute(
                    select(KnowledgeBase)
                    .where(*conditions)
                    .order_by(KnowledgeBase.created_at.desc(), KnowledgeBase.id.desc())
                    .offset((safe_page - 1) * safe_size)
                    .limit(safe_size)
                )
            )
            .scalars()
            .all()
        )
        knowledge_bases = list(rows)
        counts = await self._visible_document_counts(
            db,
            org_id,
            viewer_id,
            [knowledge_base.id for knowledge_base in knowledge_bases],
        )
        return knowledge_bases, total, counts

    async def list_visible_documents(
        self,
        db: AsyncSession,
        organization_id: int,
        viewer_user_id: int,
        *,
        knowledge_base_id: str | None = None,
        status: DocumentStatus | None = None,
        page: int = 1,
        page_size: int = DEFAULT_PAGE_SIZE,
    ) -> tuple[list[Document], int]:
        """返回 ``(当前页可见文档, 匹配总数)``；不返回正文。"""
        org_id = _validate_organization_id(organization_id)
        viewer_id = _validate_viewer_user_id(viewer_user_id)
        safe_page, safe_size = _normalize_pagination(page, page_size)

        conditions: list[ColumnElement[bool]] = [_visible_document_condition(org_id, viewer_id)]

        if knowledge_base_id is not None:
            if not isinstance(knowledge_base_id, str) or not knowledge_base_id.strip():
                raise ValueError("knowledge_base_id must be a non-empty string")
            kb_id = knowledge_base_id.strip()
            # 先按「本组织 + id」确认知识库；跨组织与不存在同形——直接返回
            # 空页，绝不让跨组织 kb_id 参与文档过滤（即便数据异常也不命中）。
            kb_exists = (
                await db.execute(
                    select(KnowledgeBase.id).where(
                        KnowledgeBase.id == kb_id,
                        KnowledgeBase.organization_id == org_id,
                    )
                )
            ).scalar_one_or_none()
            if kb_exists is None:
                return [], 0
            conditions.append(Document.knowledge_base_id == kb_id)

        if status is not None:
            if not isinstance(status, DocumentStatus):
                raise ValueError("status must be a DocumentStatus value")
            conditions.append(Document.status == status)

        total = int(
            (await db.execute(select(func.count(Document.id)).where(*conditions))).scalar() or 0
        )
        rows = (
            (
                await db.execute(
                    select(Document)
                    .where(*conditions)
                    .order_by(Document.created_at.desc(), Document.id.desc())
                    .offset((safe_page - 1) * safe_size)
                    .limit(safe_size)
                )
            )
            .scalars()
            .all()
        )
        return list(rows), total

    async def list_resource_documents(
        self,
        db: AsyncSession,
        organization_id: int,
        viewer_user_id: int,
        *,
        limit: int = MAX_PAGE_SIZE,
    ) -> list[Document]:
        """MCP 资源列表：org + viewer ACL 可见文档，updated_at 倒序，最多 ``limit`` 条。

        只返回文档行供资源投影使用；不读取正文。``limit`` 上限与分页上限一致
        （100），调用方传更大值直接拒绝而不是静默放大。
        """
        org_id = _validate_organization_id(organization_id)
        viewer_id = _validate_viewer_user_id(viewer_user_id)
        if (
            isinstance(limit, bool)
            or not isinstance(limit, int)
            or limit < 1
            or limit > MAX_PAGE_SIZE
        ):
            raise ValueError(f"limit must be an integer between 1 and {MAX_PAGE_SIZE}")

        rows = (
            (
                await db.execute(
                    select(Document)
                    .where(_visible_document_condition(org_id, viewer_id))
                    .order_by(
                        Document.updated_at.desc(),
                        Document.created_at.desc(),
                        Document.id.desc(),
                    )
                    .limit(limit)
                )
            )
            .scalars()
            .all()
        )
        return list(rows)

    async def _visible_document_counts(
        self,
        db: AsyncSession,
        organization_id: int,
        viewer_user_id: int,
        knowledge_base_ids: list[str],
    ) -> dict[str, int]:
        if not knowledge_base_ids:
            return {}
        rows = (
            await db.execute(
                select(Document.knowledge_base_id, func.count(Document.id))
                .where(
                    _visible_document_condition(organization_id, viewer_user_id),
                    Document.knowledge_base_id.in_(knowledge_base_ids),
                )
                .group_by(Document.knowledge_base_id)
            )
        ).all()
        # 无可见文档的知识库也必须以 0 出现，调用方无需再猜「缺失=0」。
        counts = {knowledge_base_id: 0 for knowledge_base_id in knowledge_base_ids}
        counts.update({row[0]: int(row[1]) for row in rows if row[0] is not None})
        return counts


mcp_catalog_service = MCPCatalogService()

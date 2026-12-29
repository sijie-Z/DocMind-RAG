"""
知识库API端点
"""

import asyncio
import json
import logging
import time
from contextlib import suppress
from datetime import datetime
from typing import Any

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import Response
from sqlalchemy import desc, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1.endpoints.notifications import create_notification
from app.core.config import settings
from app.core.database import get_db
from app.core.elasticsearch import get_elasticsearch
from app.core.kafka_client import kafka_producer
from app.core.security import (
    get_current_user,
    get_document_for_user,
    get_user_org_id,
    is_platform_admin_unbound,
    permission_required,
    require_org_admin,
    require_organization,
    require_scope,
)
from app.exceptions import (
    AppError,
    AuthorizationError,
    ConflictError,
    ExternalServiceError,
    NotFoundError,
    ServiceUnavailableError,
    ValidationError,
)
from app.models.document import Document, DocumentStatus
from app.models.knowledge_job import KnowledgeJobStatus, KnowledgeProcessingJob
from app.models.rbac import PermissionType
from app.models.user import User
from app.rag.errors import RetrievalUnavailableError
from app.rag.query_processor import effective_search_mode
from app.rag.source_provenance import SourceProvenanceUnavailableError
from app.schemas.knowledge import (
    BatchDeleteRequest,
    KnowledgeBuildResponse,
    KnowledgeSearchRequest,
    KnowledgeSearchResponse,
    SearchSuggestionResponse,
    SimilarityResponse,
)
from app.schemas.retrieval_eval import (
    RetrievalEvalCaseCapture,
    RetrievalEvalCaseCreate,
    RetrievalEvalCaseUpdate,
    RetrievalEvalRunRequest,
)
from app.services import retrieval_eval_service
from app.services.audit_service import audit_service
from app.services.embedding_service import embedding_service
from app.services.index_progress import IndexErrorCode, build_error_detail, pipeline_payload
from app.services.knowledge_service import knowledge_service
from app.services.organization_settings_service import (
    organization_settings_service,
)
from evals.harness import RetrievalObservation


async def _diagnose_empty_results(organization_id: int) -> tuple[str, int | None]:
    """结果为空时，说清是「没匹配到」还是「你所在组织没有任何已索引内容」。

    这两件事在响应里本来是同形的（都是 `results: []`），但性质完全不同：
    「没匹配到」是正常的检索结果，「自己组织的索引是空的」是严重故障。
    调用方没有这个信号，就只能把故障当成正常结果 —— 这正是 issue #182。

    issue #257：计数必须按调用者所在组织过滤。此前这里是**全索引** count ——
    任何租户搜出空结果都会收到全库 chunk 总量（跨租户信息）；而且「索引是空的」
    对多租户共享索引根本不成立：别的组织有数据时，自己组织为空会被误报成 `ok`
    （明明没有可检索内容却被当成正常）。现在与搜索本身的口径一致。

    返回 (index_status, index_doc_count)：
      `index_error`  —— 索引配置有问题（维度不匹配等），检索不可能工作
      `empty_index`  —— 你所在组织没有任何已索引内容
      `ok`           —— 你所在组织索引里有数据，只是这次没匹配到
      `unknown`      —— 诊断本身失败（不掩盖，如实报）
    """
    from app.core.elasticsearch import get_index_error, resolve_read_index_name

    if get_index_error():
        return "index_error", None
    try:
        client = await get_elasticsearch()
        res = await client.count(
            index=resolve_read_index_name(),
            query={"bool": {"filter": [{"term": {"organization_id": str(organization_id)}}]}},
        )
        n = int(res.get("count", 0))
        return ("empty_index" if n == 0 else "ok"), n
    except Exception as e:  # noqa: BLE001 — 诊断失败不该让搜索本身失败，但必须如实标注
        logger.warning("诊断空结果失败: %s", e)
        return "unknown", None


async def _diagnose_document_scope(
    db: AsyncSession, organization_id: int, document_ids: list[str]
) -> list[dict[str, Any]]:
    """所选文档自身的索引状态（空结果诊断用）。

    只返回本组织文档；跨组织/不存在的 id 标记 found=False（不回显标题），
    避免把别的租户的文档状态当成可诊断信息。
    """
    ids = [doc_id for doc_id in document_ids if isinstance(doc_id, str) and doc_id][:50]
    if not ids:
        return []
    try:
        rows = (
            await db.execute(
                select(Document.id, Document.title, Document.status, Document.chunk_count).where(
                    Document.id.in_(ids),
                    Document.organization_id == organization_id,
                )
            )
        ).all()
    except Exception as e:  # noqa: BLE001 — 诊断失败不得把一次正常空结果变成 500
        logger.warning("诊断所选文档状态失败: %s", e)
        return []
    by_id = {row[0]: row for row in rows}
    scope: list[dict[str, Any]] = []
    for doc_id in ids:
        row = by_id.get(doc_id)
        if row is None:
            scope.append(
                {
                    "document_id": doc_id,
                    "found": False,
                    "title": None,
                    "status": None,
                    "chunk_count": None,
                }
            )
            continue
        status = row[2].value if hasattr(row[2], "value") else str(row[2])
        scope.append(
            {
                "document_id": row[0],
                "found": True,
                "title": row[1],
                "status": status,
                "chunk_count": row[3],
            }
        )
    return scope


router = APIRouter()
logger = logging.getLogger(__name__)

# 持有后台任务引用，避免 asyncio 在任务完成前将其当作垃圾回收
_background_tasks: set[asyncio.Task] = set()


@router.get(
    "/",
    response_model=dict[str, Any],
    # issue #496：知识库读路径统一要求 knowledge:read（JWT 用户无 api_key_scopes → 全量）。
    dependencies=[
        Depends(require_scope("knowledge:read")),
        Depends(permission_required([PermissionType.VIEW_KNOWLEDGE_BASE])),
    ],
)
async def list_knowledge_bases(
    page: int = Query(1, ge=1),
    page_size: int = Query(10, ge=1, le=100),
    search: str | None = None,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """
    获取知识库列表 (真实数据)
    """
    try:
        # 1. 构建查询条件。非超管的权限与资源必须使用同一个有效组织：
        # org-bound key 不随 raw primary 漂移，JWT 沿用已校验的 primary/token 回退。
        # 不再以 uploader-only 作为无组织兜底，避免带回前组织的历史文档。
        # 显式未绑定平台超管保留全局列表语义；组织绑定超管 Key（V4-H3）
        # 只在绑定组织内有效，必须同样施加租户过滤。
        if is_platform_admin_unbound(current_user):
            conditions = []
        else:
            effective_org_id = await require_organization(current_user, db)
            conditions = [Document.organization_id == effective_org_id]

        if search:
            conditions.append(Document.title.contains(search))

        # 文档级 ACL：私有文档对无权者连标题/文件名都不暴露（与详情端点
        # 返回 404 的口径一致）。未绑定超管保留审计可见性。
        if not is_platform_admin_unbound(current_user):
            from app.services.document_acl import get_blocked_document_ids

            blocked = await get_blocked_document_ids(db, effective_org_id, current_user.id)
            if blocked:
                conditions.append(Document.id.notin_(blocked))

        # 2. 查询总数
        total_query = select(func.count(Document.id)).where(*conditions)
        total_result = await db.execute(total_query)
        total = total_result.scalar() or 0

        # 3. 查询分页数据
        skip = (page - 1) * page_size
        query = (
            select(Document)
            .where(*conditions)
            .order_by(desc(Document.created_at))
            .offset(skip)
            .limit(page_size)
        )
        result = await db.execute(query)
        documents = result.scalars().all()

        # 4. 转换数据
        data = []
        for doc in documents:
            # 映射状态（词表收敛：唯一词表 = DB 枚举原词，INDEXED → "indexed"，
            # 与详情端点 documents.py 对齐；此前改写为 "completed" 造成双词表）
            status_map: dict[Any, str] = {
                DocumentStatus.PENDING: "pending",
                DocumentStatus.UPLOADED: "uploaded",
                DocumentStatus.PARSING: "parsing",
                DocumentStatus.PARSED: "parsed",
                DocumentStatus.INDEXED: "indexed",
                DocumentStatus.FAILED: "failed",
            }

            # 声明 doc_status 为 Any 类型，以避免 pyright 中 status_map.get 方法对于 SQLAlchemy Column 参数的匹配报错
            doc_status: Any = doc.status
            # raw_status 冗余携带原词（与详情端点同构），供前端双词容忍兼容层消费
            raw_status = doc.status.value if hasattr(doc.status, "value") else str(doc.status)

            data.append(
                {
                    "id": doc.id,
                    "title": doc.title or doc.filename,
                    "file_name": doc.filename,
                    "file_type": doc.file_type.value
                    if hasattr(doc.file_type, "value")
                    else str(doc.file_type),
                    "file_size": doc.file_size,
                    "tags": doc.keywords if doc.keywords else [],
                    "description": doc.description,
                    "parse_error": doc.parse_error,
                    # 结构化进度：与 parse_error/status 并行，不改变既有语义。
                    "index_pipeline": pipeline_payload(doc),
                    "created_at": doc.created_at.isoformat() if doc.created_at else "",
                    "updated_at": doc.updated_at.isoformat() if doc.updated_at else "",
                    "status": status_map.get(doc_status, "failed"),
                    "raw_status": raw_status,
                    "is_enabled": bool(getattr(doc, "is_enabled", True)),
                    # 前端据此渲染私有徽标；枚举与迁移 028 一致存小写 value
                    "visibility": (
                        doc.visibility.value
                        if hasattr(doc.visibility, "value")
                        else str(getattr(doc, "visibility", "organization"))
                    ),
                }
            )

        return {
            "success": True,
            "message": "获取成功",
            "data": {"data": data, "total": total, "page": page, "page_size": page_size},
        }
    except AppError:
        raise
    except Exception as e:
        raise AppError(f"获取知识库列表失败: {str(e)}")


@router.post(
    "/search",
    response_model=KnowledgeSearchResponse,
    dependencies=[
        Depends(permission_required([PermissionType.SEARCH_KNOWLEDGE_BASE])),
        Depends(require_scope("knowledge:read")),
    ],
)
async def search_knowledge(
    request: KnowledgeSearchRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """
    搜索知识库
    """
    # 普通用户只能搜索自己组织的知识库，客户端传入的 organization_id 不能越权；
    # S3 安全加固：无组织用户直接 403，不再兜底到 1 号组织
    if is_platform_admin_unbound(current_user) and request.organization_id:
        effective_org_id = request.organization_id
    else:
        effective_org_id = await require_organization(current_user, db)

    # 批次六十一：检索期可能触发 LLM 查询改写——调用前过组织预算闸门。
    await organization_settings_service.ensure_monthly_quota(
        db, effective_org_id, user=current_user
    )

    try:
        # issue #225 决策 7A：显式 search_mode（hybrid/vector/keyword）强制本次
        # 检索臂组合；缺省（None）走自动路由。旧的 `search_type` 兜底已移除——
        # 该字段从来不在请求 schema 里（一直被解析器静默丢弃、从未生效过），
        # 保留 getattr 只会制造「它能用」的假象；前端已改发 search_mode。
        requested_mode = request.search_mode.value if request.search_mode else None

        # 执行搜索
        _t0 = time.perf_counter()
        # B4（D5）：top_k 解析优先级 = 显式请求 > 组织设置 > 既有平台默认。
        # 未设置组织值时回退 settings.TOP_K_RESULTS（10），不改变既有默认语义。
        if request.top_k is not None:
            effective_top_k = request.top_k
        else:
            effective_top_k = await organization_settings_service.resolve_retrieval_top_k(
                db, effective_org_id, fallback=settings.TOP_K_RESULTS
            )
        # 批次六十九：每次检索都承接真实 rerank provider/降级状态（不依赖 debug）。
        rerank_status: dict[str, Any] = {}
        results, debug_info = await knowledge_service.search_knowledge_with_meta(
            query=request.query,
            organization_id=effective_org_id,
            top_k=effective_top_k,
            search_mode=requested_mode,
            document_ids=request.document_ids or None,
            metadata_filters=request.metadata_filters,
            knowledge_base_id=request.knowledge_base_id,
            debug=request.debug,
            viewer_user_id=current_user.id,
            rerank_status_sink=rerank_status,
            db=db,
        )
        elapsed = time.perf_counter() - _t0

        # 转换为前端期待的格式
        formatted_results = []
        for rank, r in enumerate(results, start=1):
            # Safety check for empty results
            if not r:
                continue
            # Ensure source exists
            source = r.get("source") or {}
            if not source.get("filename"):
                source["filename"] = r.get("filename", "未知文件")
            formatted_results.append(
                {
                    "id": str(r.get("id") or r.get("document_id") or ""),
                    "text": r.get("text") or r.get("content") or "",
                    # O 派生展示正文 + 逐条溯源；legacy 行不得被当作原文证据。
                    "content": r.get("content"),
                    "text_provenance": r.get("text_provenance"),
                    # 人工修正文本标记独立透传；下游展示/严格模式不得把它当 parser 原文。
                    "retrieval_text_provenance": r.get("retrieval_text_provenance"),
                    "score": r.get("score") or r.get("relevance_score") or 0,
                    # issue #185：重排绝对分单独透传（score 是相对排序分）；
                    # null 表示无重排分，前端不得按百分比相关度展示。
                    "relevance_score": r.get("relevance_score"),
                    "metadata": r.get("metadata") or {},
                    "source": source,
                    "has_keyword": r.get("has_keyword", False),
                    "has_vector": r.get("has_vector", False),
                    "rewrite_hits": r.get("rewrite_hits", 1),
                    "fresh_factor": r.get("fresh_factor", 1.0),
                    # issue #197：PDF 来源页码透传（非 PDF / 旧索引为 null）
                    "page_number": r.get("page_number"),
                    # 批次 66：统一引用 DTO（page 为规范字段名，page_number 保留兼容）。
                    "document_id": r.get("document_id"),
                    "document_version": r.get("document_version"),
                    "page": r.get("page", r.get("page_number")),
                    "start_pos": r.get("start_pos"),
                    "end_pos": r.get("end_pos"),
                    "quote": r.get("quote") or "",
                    "quote_sha256": r.get("quote_sha256"),
                    "chunk_sha256": r.get("chunk_sha256"),
                    # 批次 79：内容/处理契约指纹与实时源过期必须逐层透传；
                    # 端点显式投影漏字段会让 response_model 回落到 null/false。
                    "document_process_fingerprint": r.get("document_process_fingerprint"),
                    "stale": bool(r.get("stale")),
                    "live_source_stale": bool(r.get("live_source_stale")),
                    "verified": bool(r.get("verified")),
                    # 分块身份与条号：检索自测/引用定位用。
                    "rank": rank,
                    "chunk_id": r.get("chunk_id"),
                    "chunk_index": r.get("chunk_index"),
                    "section_title": r.get("section_title"),
                    "clause_no": r.get("clause_no") or [],
                    "section_no": r.get("section_no") or [],
                }
            )

        # 结果为空时，必须能区分「没匹配到」与「你所在组织没有任何已索引内容」——
        # 两者在响应里同形（都是 results: []），但后者是严重故障。
        # 没有这一层，调用方（前端 / 测试 / 监控）会把故障当成正常结果（issue #182）。
        # issue #257：诊断按调用者组织过滤（effective_org_id 已由 require_organization 解析）。
        index_status = "ok"
        index_doc_count: int | None = None
        document_scope: list[dict[str, Any]] | None = None
        if not formatted_results:
            index_status, index_doc_count = await _diagnose_empty_results(effective_org_id)
            if request.document_ids:
                document_scope = await _diagnose_document_scope(
                    db, effective_org_id, request.document_ids
                )

        return {
            "query": request.query,
            "results": formatted_results,
            "total_count": len(formatted_results),
            # 回显语义与生效语义一致（issue #225）：显式模式回显所传值；自动路由
            # 回显本次顶层查询实际路由档位映射的公开模式名（此前无条件回显
            # "hybrid"，与真实路由不符）。
            "search_mode": effective_search_mode(request.query, requested_mode),
            "search_time": round(elapsed, 4),
            "index_status": index_status,
            "index_doc_count": index_doc_count,
            "effective_top_k": effective_top_k,
            "document_ids": request.document_ids or None,
            "document_scope": document_scope,
            "debug": debug_info,
            # 批次六十九：实际重排路径与降级状态（不让「默认 local」冒充真实部署）。
            "rerank_provider": rerank_status.get("rerank_provider", "none"),
            "rerank_degraded": bool(rerank_status.get("rerank_degraded", False)),
            "rerank_status": rerank_status.get("rerank_status"),
            "rerank_model": rerank_status.get("rerank_model"),
        }

    except RetrievalUnavailableError as e:
        # issue #292：检索后端服务故障/超时如实 502，而不是 200 + 空数组
        # （「服务坏了」不得呈现成「没搜到」；index_status 诊断在故障下也不可信）。
        logger.error(f"搜索失败（检索后端不可用, kind={e.kind}）: {e}")
        raise ExternalServiceError(
            "知识库检索服务暂不可用，请稍后重试",
            error_code="RETRIEVAL_UNAVAILABLE",
            detail={"kind": e.kind},
        ) from e
    except SourceProvenanceUnavailableError as e:
        # strict 模式拒答是「需重建」的确定性状态，不是空结果/服务故障。
        logger.warning(f"搜索被拒绝（原文不可用）: {e}")
        raise ConflictError(
            "知识库原文尚未完成迁移，无法在 strict 模式下返回检索结果；请先重建相关文档",
            error_code="SOURCE_ORIGINAL_UNAVAILABLE",
            detail=e.as_dict(),
        ) from e
    except Exception as e:
        logger.error(f"搜索失败: {str(e)}")
        raise AppError(f"搜索知识库失败: {str(e)}")


@router.get(
    "/suggestions",
    response_model=SearchSuggestionResponse,
    dependencies=[
        Depends(require_scope("knowledge:read")),
        Depends(
            permission_required(
                [PermissionType.SEARCH_KNOWLEDGE_BASE], organization_id_param="organization_id"
            )
        ),
    ],
)
async def get_search_suggestions(
    q: str = Query(..., min_length=2, description="搜索查询"),
    organization_id: int = Query(..., description="组织ID"),
    limit: int = Query(5, ge=1, le=10, description="建议数量"),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """
    获取搜索建议
    """
    # S3 安全加固：无组织用户直接 403，不再兜底到 1 号组织；
    # 非超管只能访问自己组织的知识库
    effective_org_id = await require_organization(current_user, db)
    if not is_platform_admin_unbound(current_user) and organization_id != effective_org_id:
        raise AuthorizationError("无权访问该组织的知识库")

    # 批次六十一：复杂查询建议可能触发 LLM 分解——建议前过组织预算闸门。
    await organization_settings_service.ensure_monthly_quota(
        db, effective_org_id, user=current_user
    )

    try:
        suggestions = await knowledge_service.get_search_suggestions(
            query=q,
            organization_id=effective_org_id,
            limit=limit,
            viewer_user_id=current_user.id,
        )

        return {
            "success": True,
            # `SearchSuggestionResponse.query` 是必填字段（描述即「原始查询」），
            # 缺了它响应模型校验必然失败 —— 即本端点不可能返回 200（issue #91）。
            "query": q,
            "suggestions": suggestions,
        }

    except Exception as e:
        raise AppError(f"获取搜索建议失败: {str(e)}")


@router.get(
    "/stats/{organization_id}",
    response_model=dict,
    dependencies=[
        Depends(require_scope("knowledge:read")),
        Depends(
            permission_required(
                [PermissionType.VIEW_KNOWLEDGE_BASE], organization_id_param="organization_id"
            )
        ),
    ],
)
async def get_knowledge_stats(
    organization_id: int,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """
    获取知识库统计信息
    """
    # S3 安全加固：无组织用户直接 403，不再兜底到 1 号组织；
    # 非超管只能访问自己组织的知识库
    effective_org_id = await require_organization(current_user, db)
    if not is_platform_admin_unbound(current_user) and organization_id != effective_org_id:
        raise AuthorizationError("无权访问该组织的知识库")

    try:
        stats = await knowledge_service.get_knowledge_stats(effective_org_id)

        return {
            "success": True,
            "stats": {
                "total_files": stats["total_documents"],
                "file_types": {},  # 可以进一步实现
                "recent_searches": [],
            },
        }

    except Exception as e:
        raise AppError(f"获取知识库统计失败: {str(e)}")


@router.get(
    "/graph/stats",
    response_model=dict,
    dependencies=[
        Depends(require_scope("knowledge:read")),
        Depends(permission_required([PermissionType.VIEW_KNOWLEDGE_BASE])),
    ],
)
async def get_graph_rag_stats(
    current_user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)
):
    """
    获取GraphRAG知识图谱统计信息
    """
    # 安全加固：图谱按组织隔离，普通用户只能看自己组织的统计；
    # S3：无组织用户直接 403，不再兜底到 1 号组织
    effective_org = await require_organization(current_user, db)

    try:
        from app.services.graph_rag_service import graph_rag_service

        analytics = await graph_rag_service.get_analytics(effective_org)

        return {
            "success": True,
            "data": {
                "total_entities": analytics["total_entities"],
                "total_relations": analytics.get("total_relations", 0),
                "total_mentions": analytics.get("total_mentions", 0),
                "last_build_at": analytics.get("last_build_at"),
                "type_distribution": analytics["type_distribution"],
                "entity_types": analytics["entity_types"],
                "entity_type_labels_cn": {k: v for k, v in analytics["entity_types"].items()},
            },
        }
    except Exception as e:
        raise AppError(f"获取知识图谱统计失败: {str(e)}")


@router.delete(
    "/graph/clear",
    response_model=dict,
    dependencies=[Depends(permission_required([PermissionType.DOCUMENT_DELETE]))],
)
async def clear_graph_rag(
    current_user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)
):
    """
    清空GraphRAG知识图谱
    """
    # 安全加固：管理员只清空自己组织的图谱；S3：无组织用户直接 403。
    # W0-1：组织管理员按 per-org 角色判定（超管旁路），role='admin' 不再放行。
    effective_org = await require_organization(current_user, db)
    await require_org_admin(db, current_user, effective_org)
    try:
        from app.services.graph_rag_service import graph_rag_service

        await graph_rag_service.clear(effective_org)

        return {"success": True, "message": "知识图谱已清空"}
    except Exception as e:
        raise AppError(f"清空知识图谱失败: {str(e)}")


@router.post(
    "/rebuild/{document_id}",
    response_model=KnowledgeBuildResponse,
    dependencies=[Depends(permission_required([PermissionType.REBUILD_DOCUMENT_INDEX]))],
)
async def rebuild_document_knowledge(
    document_id: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """投递单文档重建任务；旧索引由 Worker 在替换阶段删除。"""
    try:
        doc = await get_document_for_user(db, current_user, document_id)

        # 1. 先落库任务行（commit 拿到自增 id）。入口不预删旧 ES：
        #    Worker 完成解析、向量化和 DB chunk 准备后才进入替换阶段。
        job = KnowledgeProcessingJob(
            document_id=document_id,
            organization_id=doc.organization_id,
            trigger_type="reprocess",
            status=KnowledgeJobStatus.QUEUED,
            retry_count=0,
            # A3-P0：先按「本机兜底候选」落库；Kafka 投递确认后清除。
            # 覆盖「job 已落库、进程在投递/清除之间退出」的孤儿窗口：
            # 启动对账最多多重跑一次（文档锁互斥、处理幂等）。
            local_fallback=True,
        )
        db.add(job)
        await db.commit()

        # 2. 条件更新文档状态：已 INDEXED 的文档不因重建请求回退为 PENDING
        #    （worker 接单后会以 PARSING 接管；此处只禁止覆盖终端态）。
        await db.execute(
            update(Document)
            .where(
                Document.id == document_id,
                Document.status != DocumentStatus.INDEXED,
            )
            .values(
                status=DocumentStatus.PENDING,
                parse_error=None,
                # 重建入口清除旧错误码/详情：只改状态 reporting，不改重试语义。
                index_error_code=None,
                index_error_detail=None,
                index_progress=0,
            )
            .execution_options(synchronize_session=False)
        )
        await db.commit()

        sent = False
        _transport = "unknown"
        schedule_local = False
        try:
            message = {
                "document_id": document_id,
                "organization_id": doc.organization_id,
                "job_id": job.id,
                "file_path": doc.file_path,
                "filename": doc.filename,
                "file_type": doc.file_type.value
                if hasattr(doc.file_type, "value")
                else str(doc.file_type),
                "action": "process",
            }
            from app.core.document_queue import publish_document_task

            sent, _transport = await publish_document_task(
                message,
                kafka_client=kafka_producer,
                topic=settings.KAFKA_FILE_PROCESSING_TOPIC,
            )
        except Exception as e:
            logger.warning(f"发送文档重建任务失败，改为进程内处理: {e}")

        if sent:
            # A3-P0：投递已确认 → 清除本机兜底标记（防止启动对账重复调度
            # 在途 Kafka 任务）；清除前崩溃则最多多重跑一次，任务不丢。
            job.local_fallback = False
            await db.commit()
        else:
            # 标记已在任务落库时写入（local_fallback=True），此处只需调度；
            # 进程在任务完成前退出时由启动对账回收。
            schedule_local = True

        # 重建时按组织清空 RAG 缓存并 bump ACL 代次（viewer 分域键含代次）
        from app.rag.cache import clear_all_for_org

        await clear_all_for_org(doc.organization_id)

        if schedule_local:
            try:
                from app.worker.doc_processor import processor

                # 先建协程再装成 task：create_task 失败时显式 close()，避免
                # "coroutine was never awaited" 泄漏（与上传路径同款收尾）。
                coro = processor.process(document_id, job.id)
                try:
                    task = asyncio.create_task(coro)
                except Exception:
                    coro.close()
                    raise
                _background_tasks.add(task)
                task.add_done_callback(_background_tasks.discard)
                logger.info(
                    "Document queue unavailable (transport=%s); scheduled in-process rebuild",
                    _transport,
                )
            except Exception as proc_err:
                # A3 窄口：本地调度失败 ≠ 任务终局。此刻旧 ES 仍保留、Kafka
                # 未送达；若把 job 收敛为 FAILED，它将掉出启动对账的扫描范围
                # （只扫 local_fallback 且 QUEUED/PROCESSING 的任务），重建就
                # 永远不会执行。
                # 修复：job 保持落库时的 QUEUED + local_fallback=True，只如实
                # 记录失败原因；下次进程启动由 reconcile_local_jobs 回收重跑
                # （文档锁互斥、处理幂等）。复用既有 A3-P0 机制，不新增列。
                # 通知参数必须在下方可能的 rollback 之前快照：rollback 会过期
                # session 内全部 ORM 实例（含 current_user/doc），异步上下文里
                # 的懒加载会抛 MissingGreenlet 并掩盖原始调度错误。
                notify_user_id = current_user.id
                doc_label = doc.title or doc.filename
                logger.error(f"本地重建任务启动失败: {proc_err}")
                try:
                    await db.execute(
                        update(KnowledgeProcessingJob)
                        .where(
                            KnowledgeProcessingJob.id == job.id,
                            KnowledgeProcessingJob.status.in_(
                                [
                                    KnowledgeJobStatus.QUEUED,
                                    KnowledgeJobStatus.PROCESSING,
                                ]
                            ),
                        )
                        .values(
                            error_message=(f"本地处理任务启动失败（待启动对账重试）: {proc_err}"),
                            index_stage="parse",
                            index_progress=0,
                            index_error_code=IndexErrorCode.JOB_SCHEDULE_FAILED.value,
                            index_error_detail=build_error_detail("parse", proc_err, job_id=job.id),
                        )
                        .execution_options(synchronize_session=False)
                    )
                    await db.commit()
                except Exception as mark_err:
                    # 任务行已在重建开始时以 QUEUED + local_fallback 落库；
                    # 原因写入失败不影响对账回收，只留痕。回滚会话，避免后续
                    # 通知写入被 PendingRollback 状态连带失败、掩盖原始错误。
                    logger.error(
                        f"本地重建任务失败原因写入失败（任务仍可被对账回收）: {mark_err}",
                        exc_info=True,
                    )
                    with suppress(Exception):
                        await db.rollback()

                await create_notification(
                    db,
                    user_id=notify_user_id,
                    title="知识库重建任务暂未启动",
                    content=(
                        f"文档《{doc_label}》重建任务启动失败："
                        f"{str(proc_err)}。任务已留在待回收队列，服务重启后会自动重试。"
                    ),
                    type="knowledge",
                    target_route="Knowledge",
                    target_id=str(document_id),
                )

                raise AppError(f"本地处理任务启动失败: {str(proc_err)}")

        await create_notification(
            db,
            user_id=current_user.id,
            title="知识库重建任务已提交",
            content=(
                f"文档《{doc.title or doc.filename}》正在重建索引"
                + ("（本地处理）。" if schedule_local else "。")
            ),
            type="knowledge",
            target_route="Knowledge",
            target_id=str(document_id),
        )

        # 补全 build_time 必填参数
        return KnowledgeBuildResponse(
            success=True,
            document_id=document_id,
            message="已提交重建任务，请等待 Worker 处理完成",
            build_time=0.0,
        )

    except (AppError, NotFoundError, ValidationError, AuthorizationError, ConflictError):
        raise
    except Exception as e:
        logger.error(f"重建知识库失败: {e}")
        raise AppError(f"重建知识库失败: {str(e)}")


@router.get(
    "/jobs",
    response_model=dict,
    dependencies=[
        Depends(require_scope("knowledge:read")),
        Depends(permission_required([PermissionType.VIEW_KNOWLEDGE_BASE])),
    ],
)
async def list_knowledge_jobs(
    status: str | None = None,
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    conditions = []
    if not is_platform_admin_unbound(current_user):
        # 权限与资源共用有效组织；无有效组织仍按旧契约恒空，未绑定超管保持全局。
        effective_org_id = get_user_org_id(current_user)
        conditions.append(
            KnowledgeProcessingJob.organization_id
            == (effective_org_id if effective_org_id is not None else -1)
        )

    if status:
        try:
            conditions.append(KnowledgeProcessingJob.status == KnowledgeJobStatus(status))
        except Exception:
            raise ValidationError("无效的任务状态")

    total_result = await db.execute(
        select(func.count(KnowledgeProcessingJob.id)).where(*conditions)
    )
    total = total_result.scalar() or 0

    query = (
        select(KnowledgeProcessingJob)
        .where(*conditions)
        .order_by(desc(KnowledgeProcessingJob.created_at))
        .offset((page - 1) * page_size)
        .limit(page_size)
    )
    result = await db.execute(query)
    jobs = result.scalars().all()

    data = []
    for job in jobs:
        data.append(
            {
                "id": job.id,
                "document_id": job.document_id,
                "organization_id": job.organization_id,
                "trigger_type": job.trigger_type,
                "status": job.status.value if hasattr(job.status, "value") else str(job.status),
                "retry_count": job.retry_count,
                "error_message": job.error_message,
                "index_pipeline": pipeline_payload(job),
                "started_at": job.started_at.isoformat() if job.started_at else None,
                "finished_at": job.finished_at.isoformat() if job.finished_at else None,
                "created_at": job.created_at.isoformat() if job.created_at else None,
            }
        )

    return {
        "success": True,
        "message": "获取处理任务成功",
        "data": {
            "data": data,
            "total": total,
            "page": page,
            "page_size": page_size,
        },
    }


@router.get(
    "/{document_id}/events",
    response_model=dict,
    dependencies=[
        Depends(require_scope("knowledge:read")),
        Depends(permission_required([PermissionType.VIEW_KNOWLEDGE_BASE])),
    ],
)
async def get_document_job_events(
    document_id: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    conditions = [KnowledgeProcessingJob.document_id == document_id]
    if not is_platform_admin_unbound(current_user):
        # S3 安全加固：无组织用户直接 403，不再兜底到 1 号组织
        conditions.append(
            KnowledgeProcessingJob.organization_id == await require_organization(current_user, db)
        )
    result = await db.execute(
        select(KnowledgeProcessingJob)
        .where(*conditions)
        .order_by(desc(KnowledgeProcessingJob.created_at))
    )
    jobs = result.scalars().all()

    return {
        "success": True,
        "message": "获取文档处理事件成功",
        "data": [
            {
                "id": job.id,
                "trigger_type": job.trigger_type,
                "status": job.status.value if hasattr(job.status, "value") else str(job.status),
                "retry_count": job.retry_count,
                "error_message": job.error_message,
                "index_pipeline": pipeline_payload(job),
                "started_at": job.started_at.isoformat() if job.started_at else None,
                "finished_at": job.finished_at.isoformat() if job.finished_at else None,
                "created_at": job.created_at.isoformat() if job.created_at else None,
            }
            for job in jobs
        ],
    }


@router.delete(
    "/document/{document_id}",
    response_model=dict,
    dependencies=[Depends(permission_required([PermissionType.DOCUMENT_DELETE]))],
)
async def delete_knowledge_document(
    document_id: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """
    删除知识库文档（彻底删除）
    """
    try:
        doc = await get_document_for_user(db, current_user, document_id)

        # 3. 调用 service 彻底删除。
        # service 成功返回 DeleteOutcome / 抛带原始原因的 AppError（issue #174）——
        # 失败原因经由下面的 AppError 放行分支原样到 500 响应体，不再被吞成
        # 笼统的「删除失败」。文档不存在在 get_document_for_user 处已 404。
        outcome = await knowledge_service.delete_knowledge(document_id, doc.organization_id)
        success = bool(outcome)
        if not success:
            # service 当前只会返回成功 outcome 或抛错；保留兜底，避免将来出现
            # 失败返回值时端点谎报成功。
            raise ServiceUnavailableError("文档删除未完成，请重试")
        cleanup_pending = bool(getattr(outcome, "file_cleanup_pending", False))

        detail = f"删除知识库文档: {doc.filename}"
        if cleanup_pending:
            # P2-3：DB/ES 已删但物理对象残留时如实留痕，不声称全部清理完成。
            detail += "（文件清理待重试 file_cleanup_pending）"
        await audit_service.log_activity(
            user_id=current_user.id,
            action="delete_document",
            target_type="document",
            target_id=str(document_id),
            detail=detail,
            db=db,
        )

        if cleanup_pending:
            return {
                "success": True,
                "message": "删除成功，文件清理待重试",
                "file_cleanup_pending": True,
            }
        return {"success": True, "message": "删除成功"}

    except (AppError, NotFoundError, ValidationError, AuthorizationError, ConflictError):
        raise
    except Exception as e:
        raise AppError(f"删除失败: {str(e)}")


@router.post(
    "/batch-delete",
    response_model=dict,
    dependencies=[Depends(permission_required([PermissionType.DOCUMENT_DELETE]))],
)
async def batch_delete_documents(
    request: BatchDeleteRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """
    批量删除知识库文档
    """
    try:
        # S3 安全加固：无组织用户直接 403（AuthorizationError 会被下面的
        # except 元组原样抛出），不再兜底到 1 号组织
        effective_org_id = await require_organization(current_user, db)
        if (
            not is_platform_admin_unbound(current_user)
            and request.organization_id != effective_org_id
        ):
            raise AuthorizationError("无权删除该组织的文档")

        # 文档级 ACL：批量删除必须逐文档校验私有可见性（否则同组织用户
        # 可借 id 枚举删除他人私有文档，且从结果差异探测存在性）。
        if not is_platform_admin_unbound(current_user):
            from app.core.security import get_document_for_user

            for doc_id in request.document_ids:
                try:
                    await get_document_for_user(db, current_user, doc_id)
                except Exception as exc:
                    raise AuthorizationError(f"无权删除文档 {doc_id}") from exc

        results = await knowledge_service.batch_delete_knowledge(
            request.document_ids, effective_org_id
        )

        failed_ids = {error["document_id"] for error in results.get("errors", [])}
        deleted_ids = [
            document_id for document_id in request.document_ids if document_id not in failed_ids
        ]
        if deleted_ids:
            detail = f"批量成功删除 {len(deleted_ids)} 个知识库文档"
            pending_ids = results.get("file_cleanup_pending_ids") or []
            if pending_ids:
                # P2-3：批量里个别文件清理未完成时必须如实留痕。
                detail += f"（{len(pending_ids)} 个文档的文件清理待重试 file_cleanup_pending）"
            await audit_service.log_activity(
                user_id=current_user.id,
                action="delete_document",
                target_type="document",
                target_id=",".join(deleted_ids),
                detail=detail,
                db=db,
            )

        return results

    except (AppError, NotFoundError, ValidationError, AuthorizationError, ConflictError):
        raise
    except Exception as e:
        raise AppError(f"批量删除失败: {str(e)}")


@router.post(
    "/similarity",
    response_model=SimilarityResponse,
    dependencies=[Depends(permission_required([PermissionType.USE_EMBEDDING_SERVICE]))],
)
async def calculate_text_similarity(
    text1: str = Query(..., description="文本1"),
    text2: str = Query(..., description="文本2"),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """
    计算两个文本的相似度（用于测试和调试）

    - **text1**: 文本1
    - **text2**: 文本2
    """
    try:
        # 创建两个文本的向量嵌入
        embeddings = await embedding_service.get_embeddings([text1, text2])

        if len(embeddings) < 2:
            raise AppError("创建向量嵌入失败")

        # 计算余弦相似度
        import numpy as np

        vec1 = np.array(embeddings[0])
        vec2 = np.array(embeddings[1])

        # 余弦相似度计算
        cosine_similarity = np.dot(vec1, vec2) / (np.linalg.norm(vec1) * np.linalg.norm(vec2))

        return {
            "text1": text1,
            "text2": text2,
            "similarity": float(cosine_similarity),
            "similarity_percentage": float(cosine_similarity * 100),
        }

    except (AppError, NotFoundError, ValidationError, AuthorizationError, ConflictError):
        # issue #98：控制流异常自带状态码，先放行，避免被下面的 except Exception 降级为 500。
        raise
    except Exception as e:
        raise AppError(f"计算文本相似度失败: {str(e)}")


@router.get(
    "/health",
    response_model=dict,
    dependencies=[
        Depends(require_scope("knowledge:read")),
        Depends(permission_required([PermissionType.VIEW_SYSTEM_HEALTH])),
    ],
)
async def check_knowledge_base_health(
    current_user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)
):
    """
    检查知识库健康状态
    """
    try:
        # 检查 Elasticsearch 连接
        es = await get_elasticsearch()
        es_health = await es.ping()
        # 检查是否可以创建简单的向量嵌入
        test_embeddings = await embedding_service.get_embeddings(["测试文本"])
        embedding_health = len(test_embeddings) > 0

        return {
            "status": "healthy" if es_health and embedding_health else "unhealthy",
            "elasticsearch_connected": es_health,
            "embedding_service_available": embedding_health,
            "timestamp": datetime.now().isoformat(),
        }

    except Exception as e:
        return {"status": "unhealthy", "error": str(e), "timestamp": datetime.now().isoformat()}


@router.get(
    "/rag-stats",
    response_model=dict,
    summary="获取RAG检索统计",
    dependencies=[Depends(require_scope("knowledge:read"))],
)
async def get_rag_stats(
    db: AsyncSession = Depends(get_db), current_user: User = Depends(get_current_user)
):
    """获取 RAG 命中率等检索效果统计 - 基于真实指标"""
    try:
        from app.services.rag_service import rag_service

        # 从 rag_service 获取真实指标
        # 事件保留期与 8×3h 趋势都是 24h；字段名 *_7d 为兼容保留，实际窗口统一 24h，
        # 避免「总量含 24h-7d 前事件、趋势只覆盖 24h」的自相矛盾。
        metrics = rag_service.get_metrics(window_seconds=24 * 3600)

        retrieval_total = metrics.get("retrieval_total", 0)
        retrieval_hit = metrics.get("retrieval_hit", 0)
        grounded_total = metrics.get("grounded_total", 0)
        grounded_hit = metrics.get("grounded_hit", 0)

        # 命中率：有召回文档的查询比例
        hit_rate = round((retrieval_hit / retrieval_total * 100), 1) if retrieval_total > 0 else 0

        # Grounded 率：回答中有引用的比例
        grounded_rate = round((grounded_hit / grounded_total * 100), 1) if grounded_total > 0 else 0

        # 平均延迟（键名与 metrics.py 快照一致：avg_latency_ms）
        avg_latency = round(metrics.get("avg_latency_ms", 0), 1)

        # 修复：趋势基于真实事件数据（事件保留 24h，按 3 小时聚合成 8 个真实采样点，
        # 覆盖最近 24 小时）；不再重复同一窗口 7 次，不再返回硬编码兜底数组。
        import time as _time

        _metrics_obj = getattr(rag_service, "_pipeline", None)
        _metrics_obj = getattr(_metrics_obj, "metrics", None) if _metrics_obj else None
        trend = []
        if _metrics_obj is not None and hasattr(_metrics_obj, "_events"):
            now = _time.time()
            evs = sorted(_metrics_obj._events.get("retrieval", []), key=lambda e: e[0])
            hit_evs = _metrics_obj._events.get("retrieval_hit", [])
            for bucket in range(8):
                start = now - (8 - bucket) * 3 * 3600
                end = start + 3 * 3600
                bucket_total = sum(1 for ts, _ in evs if start <= ts < end)
                bucket_hit = sum(1 for ts, _ in hit_evs if start <= ts < end)
                trend.append(round(bucket_hit / bucket_total * 100, 1) if bucket_total > 0 else 0)

        return {
            "total_queries_7d": retrieval_total,
            "hits_with_documents": retrieval_hit,
            "hit_rate": hit_rate,
            "grounded_rate": grounded_rate,
            "avg_latency_ms": avg_latency,
            "avg_documents_retrieved": round(metrics.get("avg_docs_per_query", 0), 2),
            "top_keywords": [],  # 需要单独追踪
            "hit_rate_trend_7d": trend,
        }
    except Exception as e:
        logger.error(f"Failed to get RAG stats: {e}")
        # issue #301（批 C）：异常不再伪装成「命中率全零」的成功响应。
        # 带身份的降级形态（消费方 dashboard/admin.vue 与 dashboard/user.vue
        # 均只读既有键，加字段不破坏契约）：
        # - 趋势桶数与成功路径对齐为 8（此前兜底 7 桶 vs 成功 8 桶，图表形状漂移）；
        # - degraded/reason 供消费方区分「查不了」与「真的没有查询」。
        return {
            "total_queries_7d": 0,
            "hits_with_documents": 0,
            "hit_rate": 0,
            "grounded_rate": 0,
            "avg_latency_ms": 0,
            "avg_documents_retrieved": 0,
            "top_keywords": [],
            "hit_rate_trend_7d": [0] * 8,
            "degraded": True,
            "reason": "RAG 统计查询失败，数据暂不可用",
        }


@router.get(
    "/graph",
    response_model=dict,
    dependencies=[
        Depends(require_scope("knowledge:read")),
        Depends(permission_required([PermissionType.VIEW_KNOWLEDGE_BASE])),
    ],
)
async def get_knowledge_graph(
    query: str | None = None,
    max_nodes: int = Query(default=50, ge=5, le=200),
    organization_id: int | None = None,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """获取知识图谱数据（DB 真源），query 时附检索路径/证据解释。"""
    from app.services.document_acl import get_blocked_document_ids
    from app.services.graph_rag_service import graph_rag_service

    # S3 安全加固：无组织用户直接 403，不再兜底到 1 号组织
    effective_org = await require_organization(current_user, db)

    try:
        # 安全加固：非未绑定超管强制使用自己的组织，忽略客户端传入的 organization_id
        if not is_platform_admin_unbound(current_user) and organization_id != effective_org:
            organization_id = effective_org

        # viewer ACL 在节点/边/证据任何展示之前应用（批次五十四）。
        blocked_ids = await get_blocked_document_ids(db, effective_org, current_user.id)
        snapshot = await graph_rag_service.get_graph_snapshot(
            effective_org,
            query=query,
            max_nodes=max_nodes,
            blocked_document_ids=blocked_ids,
        )
        payload = {
            "nodes": snapshot["nodes"],
            "edges": snapshot["edges"],
            "analytics": snapshot["analytics"],
        }
        if query:
            payload["retrieval_path"] = await graph_rag_service.explain_retrieval_path(
                query,
                effective_org,
                blocked_document_ids=blocked_ids,
                max_hops=2,
            )
        return payload
    except Exception as e:
        # issue #301（批 C）：图谱加载/分析失败不再回落空图谱 200 ——
        # 「页面空白」此前与「知识库确实没有实体」不可区分（假空图谱）。
        # 图谱数据是本端点的全部交付物，无降级语义：显式 503（「查不了」），
        # 前端 graph.vue 的 catch 之外还会收到全局错误提示，不再静默空白。
        logger.error(f"Failed to get knowledge graph: {e}")
        raise ServiceUnavailableError("知识图谱数据暂时不可用，请稍后重试")


# ── 检索评测测试集（竞品对标 P2）─────────────────────────────────────────
# 产品化闭环：保存用例（query → 期望文档 id）→ 运行评测 → 看文档级 recall@k /
# MRR。运行默认只读用例、不写库；判定纯函数在 retrieval_eval_service，检索
# 通过现有知识库检索链路注入（与搜索端点同一组织边界与 ACL 口径）。


async def _retrieval_eval_org_id(current_user: User, db: AsyncSession) -> int:
    """评测用例的组织归属：一律取调用者有效组织（超管也不接受客户端指定）。"""
    return await require_organization(current_user, db)


def _eval_audit_detail(organization_id: int, user_id: int, **extra: Any) -> str:
    """评测审计 detail：只含 org/user/条数与字段名，绝不记 query 或用例名。"""
    return json.dumps(
        {"organization_id": organization_id, "user_id": user_id, **extra},
        ensure_ascii=False,
        sort_keys=True,
    )


def _make_retrieve_fn(organization_id: int, viewer_user_id: int):
    """把知识库检索封装成 evals.harness 的 ``RetrieveFn``（每条用例一次检索）。"""

    async def _retrieve(query: str, top_k: int) -> RetrievalObservation:
        results, _ = await knowledge_service.search_knowledge_with_meta(
            query=query,
            organization_id=organization_id,
            top_k=top_k,
            viewer_user_id=viewer_user_id,
            # 评测必须区分「检索失败」与「零召回」；strict 仅此路径开启，
            # 其它端点仍走原有 best-effort 降级语义。
            strict=True,
        )
        return RetrievalObservation(results=list(results or []))

    return _retrieve


async def _create_eval_case_shared(
    *,
    request: Request,
    current_user: User,
    db: AsyncSession,
    name: str,
    query: str,
    expected_document_ids: list[str],
    tags: list[str],
    audit_action: str,
    failure_label: str,
    failure_message: str,
) -> dict:
    """创建/捕获共用实现：唯一的 create_case 调用点 + 同一套审计与响应形状。

    两个入口（``POST /eval/cases`` 与 ``POST /eval/cases/capture``）只差在
    ``name`` 缺省与审计 action，其余组织隔离、viewer ACL、去重与错误语义
    全部走同一条路径——这里不复制任何校验逻辑。
    """
    try:
        org_id = await _retrieval_eval_org_id(current_user, db)
        result = await retrieval_eval_service.create_case(
            db,
            organization_id=org_id,
            created_by=current_user.id,
            name=name,
            query=query,
            expected_document_ids=expected_document_ids,
            tags=tags,
            viewer_user_id=current_user.id,
        )
        case = result.case
        await audit_service.log_activity(
            user_id=current_user.id,
            action=audit_action,
            target_type="retrieval_eval_case",
            target_id=case.id,
            # 审计只记组织/用户/条数与是否新建；query、用例名与金标 id 不落审计。
            detail=_eval_audit_detail(
                org_id,
                current_user.id,
                expected_count=len(case.expected_document_ids),
                created=result.created,
            ),
            request=request,
            db=db,
        )
        return {
            "success": True,
            "created": result.created,
            "data": retrieval_eval_service.case_to_dict(case),
        }
    except (AppError, NotFoundError, ValidationError, AuthorizationError):
        raise
    except Exception as e:
        logger.error("%s failed: %s", failure_label, type(e).__name__)
        raise AppError(failure_message) from e


@router.post(
    "/eval/cases",
    response_model=dict,
    dependencies=[
        Depends(require_scope("knowledge:write")),
        Depends(permission_required([PermissionType.SEARCH_KNOWLEDGE_BASE])),
    ],
)
async def create_retrieval_eval_case(
    body: RetrievalEvalCaseCreate,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """保存一条检索评测用例；期望文档必须全部属于调用者组织。

    ``created=false``（同组织已存在相同 query + 金标集合）是幂等命中：返回既有
    用例而不是重复建行——「保存为评测用例」按钮被连点/多人同时保存时不产生
    重复样本。前端据 ``created`` 给出「已保存」与「该用例已存在」两种反馈。
    """
    return await _create_eval_case_shared(
        request=request,
        current_user=current_user,
        db=db,
        name=body.name,
        query=body.query,
        expected_document_ids=body.expected_document_ids,
        tags=body.tags,
        audit_action="create_retrieval_eval_case",
        failure_label="Create retrieval eval case",
        failure_message="创建检索评测用例失败",
    )


@router.post(
    "/eval/cases/capture",
    response_model=dict,
    dependencies=[
        Depends(require_scope("knowledge:write")),
        Depends(permission_required([PermissionType.SEARCH_KNOWLEDGE_BASE])),
    ],
)
async def capture_retrieval_eval_case(
    body: RetrievalEvalCaseCapture,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """bad-case 捕获：把一次不理想的检索（query + 期望文档）存为评测用例。

    窄入口，不另起创建逻辑：``name`` 可缺省（取 query 前 100 字符），其余字段
    与 ``POST /eval/cases`` 同约束；组织隔离、viewer ACL 金标校验、去重与审计
    全部由 ``retrieval_eval_service.create_case`` 单点承担。同组织重复内容
    返回既有用例（``created=false``），绝不重复建行。
    """
    return await _create_eval_case_shared(
        request=request,
        current_user=current_user,
        db=db,
        name=body.name or body.query[:100],
        query=body.query,
        expected_document_ids=body.expected_document_ids,
        tags=body.tags,
        audit_action="capture_retrieval_eval_case",
        failure_label="Capture retrieval eval case",
        failure_message="保存检索评测用例失败",
    )


@router.get(
    "/eval/cases",
    response_model=dict,
    dependencies=[
        Depends(require_scope("knowledge:read")),
        Depends(permission_required([PermissionType.SEARCH_KNOWLEDGE_BASE])),
    ],
)
async def list_retrieval_eval_cases(
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=200),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """列出本组织的评测用例（创建时间倒序）。"""
    try:
        org_id = await _retrieval_eval_org_id(current_user, db)
        data = await retrieval_eval_service.list_cases(
            db, organization_id=org_id, page=page, page_size=page_size
        )
        return {"success": True, "data": data}
    except (AppError, NotFoundError, ValidationError, AuthorizationError):
        raise
    except Exception as e:
        logger.error("List retrieval eval cases failed: %s", type(e).__name__)
        raise AppError("获取检索评测用例失败") from e


@router.get(
    "/eval/cases/{case_id}",
    response_model=dict,
    dependencies=[
        Depends(require_scope("knowledge:read")),
        Depends(permission_required([PermissionType.SEARCH_KNOWLEDGE_BASE])),
    ],
)
async def get_retrieval_eval_case(
    case_id: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """读取本组织单条评测用例；跨组织一律 404。"""
    try:
        org_id = await _retrieval_eval_org_id(current_user, db)
        case = await retrieval_eval_service.get_case(db, organization_id=org_id, case_id=case_id)
        return {"success": True, "data": retrieval_eval_service.case_to_dict(case)}
    except (AppError, NotFoundError, ValidationError, AuthorizationError):
        raise
    except Exception as e:
        logger.error(f"Get retrieval eval case failed: {type(e).__name__}")
        raise AppError("获取检索评测用例失败") from e


@router.put(
    "/eval/cases/{case_id}",
    response_model=dict,
    dependencies=[
        Depends(require_scope("knowledge:write")),
        Depends(permission_required([PermissionType.SEARCH_KNOWLEDGE_BASE])),
    ],
)
async def update_retrieval_eval_case(
    case_id: str,
    body: RetrievalEvalCaseUpdate,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """更新本组织用例；金标变更同样校验组织归属与 viewer 的 ACL。"""
    try:
        org_id = await _retrieval_eval_org_id(current_user, db)
        changes = body.model_dump(exclude_unset=True, exclude_none=False)
        case = await retrieval_eval_service.update_case(
            db,
            organization_id=org_id,
            case_id=case_id,
            viewer_user_id=current_user.id,
            changes=changes,
        )
        await audit_service.log_activity(
            user_id=current_user.id,
            action="update_retrieval_eval_case",
            target_type="retrieval_eval_case",
            target_id=case.id,
            # 只记被改字段名，不记 query / 用例名 / 金标 id。
            detail=_eval_audit_detail(org_id, current_user.id, fields=sorted(changes)),
            request=request,
            db=db,
        )
        return {"success": True, "data": retrieval_eval_service.case_to_dict(case)}
    except (AppError, NotFoundError, ValidationError, AuthorizationError):
        raise
    except Exception as e:
        logger.error(f"Update retrieval eval case failed: {type(e).__name__}")
        raise AppError("更新检索评测用例失败") from e


@router.delete(
    "/eval/cases/{case_id}",
    response_model=dict,
    dependencies=[
        Depends(require_scope("knowledge:write")),
        Depends(permission_required([PermissionType.SEARCH_KNOWLEDGE_BASE])),
    ],
)
async def delete_retrieval_eval_case(
    case_id: str,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """删除本组织的一条评测用例；跨组织一律 404（不回显存在性）。"""
    try:
        org_id = await _retrieval_eval_org_id(current_user, db)
        await retrieval_eval_service.delete_case(db, organization_id=org_id, case_id=case_id)
        await audit_service.log_activity(
            user_id=current_user.id,
            action="delete_retrieval_eval_case",
            target_type="retrieval_eval_case",
            target_id=case_id,
            detail=_eval_audit_detail(org_id, current_user.id),
            request=request,
            db=db,
        )
        return {"success": True, "data": {"id": case_id}}
    except (AppError, NotFoundError, ValidationError, AuthorizationError):
        raise
    except Exception as e:
        logger.error("Delete retrieval eval case failed: %s", type(e).__name__)
        raise AppError("删除检索评测用例失败") from e


async def _execute_retrieval_eval(
    body: RetrievalEvalRunRequest,
    request: Request,
    current_user: User,
    db: AsyncSession,
    *,
    force_persist: bool = False,
):
    """运行评测的共用实现；默认不写库，仅显式 persist/专用端点才固化运行。"""
    org_id = await _retrieval_eval_org_id(current_user, db)
    # 批次六十一：评测每条用例都会走检索（含 LLM 查询改写）——开跑前闸门。
    await organization_settings_service.ensure_monthly_quota(db, org_id, user=current_user)
    cases = await retrieval_eval_service.load_cases(
        db, organization_id=org_id, case_ids=body.case_ids
    )
    # 运行开始时取一次可检索性快照（含 viewer ACL），与检索路径同一口径。
    searchable = await retrieval_eval_service.load_searchable_docs(
        db, organization_id=org_id, viewer_user_id=current_user.id
    )
    report = await retrieval_eval_service.run_eval(
        cases,
        _make_retrieve_fn(org_id, current_user.id),
        body.top_k,
        searchable=searchable,
    )
    persist = force_persist or body.persist
    if persist:
        run = await retrieval_eval_service.persist_run(
            db,
            report=report,
            cases=cases,
            organization_id=org_id,
            created_by=current_user.id,
            case_scope="subset" if body.case_ids is not None else "all",
        )
        report["run_id"] = run.id
    report["persisted"] = persist
    await audit_service.log_activity(
        user_id=current_user.id,
        action="run_retrieval_eval",
        target_type="retrieval_eval_run",
        target_id=report.get("run_id"),
        # 只记条数/top_k/错误数与是否持久化，不记 query、用例名或金标 id。
        detail=_eval_audit_detail(
            org_id,
            current_user.id,
            cases=len(cases),
            top_k=body.top_k,
            errors=report["counts"]["errors"],
            persisted=persist,
        ),
        request=request,
        db=db,
    )
    return {"success": True, "data": report}


@router.post(
    "/eval/run",
    response_model=dict,
    dependencies=[
        Depends(require_scope("knowledge:read")),
        Depends(permission_required([PermissionType.SEARCH_KNOWLEDGE_BASE])),
    ],
)
async def run_retrieval_eval(
    body: RetrievalEvalRunRequest,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """运行本组织保存的评测集：返回逐条结果与文档级 recall@k / MRR（默认不写库）。

    空测试集安全返回（全零计数 + 指标 null），不是错误；单条检索失败如实记为
    ``status=error`` 并单独计数，不进任何比例的分母。金标在运行时失效（文档
    被删/停用/未索引、或 viewer 私有权限被撤销）同样记 error + 机器码，
    绝不报成 recall=0。

    ``persist=true`` 为显式 opt-in：结果写入评测运行历史并返回 ``run_id``；
    缺省严格保持原只读契约（``persisted=false``，不产生任何评测运行记录）。
    """
    try:
        return await _execute_retrieval_eval(body, request, current_user, db)
    except (AppError, NotFoundError, ValidationError, AuthorizationError):
        raise
    except Exception as e:
        logger.error("Run retrieval eval failed: %s", type(e).__name__)
        raise AppError("运行检索评测失败") from e


@router.post(
    "/eval/runs",
    response_model=dict,
    dependencies=[
        Depends(require_scope("knowledge:read")),
        Depends(permission_required([PermissionType.SEARCH_KNOWLEDGE_BASE])),
    ],
)
async def run_and_persist_retrieval_eval(
    body: RetrievalEvalRunRequest,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """专用持久化入口：语义等价于 ``/eval/run`` + ``persist=true``。"""
    try:
        return await _execute_retrieval_eval(body, request, current_user, db, force_persist=True)
    except (AppError, NotFoundError, ValidationError, AuthorizationError):
        raise
    except Exception as e:
        logger.error("Run and persist retrieval eval failed: %s", type(e).__name__)
        raise AppError("保存检索评测运行失败") from e


@router.get(
    "/eval/runs",
    response_model=dict,
    dependencies=[
        Depends(require_scope("knowledge:read")),
        Depends(permission_required([PermissionType.SEARCH_KNOWLEDGE_BASE])),
    ],
)
async def list_retrieval_eval_runs(
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=200),
    case_set_hash: str | None = Query(None, max_length=64),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """列出本组织评测运行（可按用例集哈希过滤），跨组织记录绝不返回。"""
    try:
        org_id = await _retrieval_eval_org_id(current_user, db)
        data = await retrieval_eval_service.list_runs(
            db,
            organization_id=org_id,
            page=page,
            page_size=page_size,
            case_set_hash=case_set_hash,
        )
        return {"success": True, "data": data}
    except (AppError, NotFoundError, ValidationError, AuthorizationError):
        raise
    except Exception as e:
        logger.error("List retrieval eval runs failed: %s", type(e).__name__)
        raise AppError("获取检索评测运行历史失败") from e


@router.get(
    "/eval/runs/trend",
    response_model=dict,
    dependencies=[
        Depends(require_scope("knowledge:read")),
        Depends(permission_required([PermissionType.SEARCH_KNOWLEDGE_BASE])),
    ],
)
async def get_retrieval_eval_trend(
    case_set_hash: str | None = Query(None, max_length=64),
    limit: int = Query(30, ge=1, le=200),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """最近 N 次运行的时间趋势与均值（组织隔离；失败运行不计入指标均值）。"""
    try:
        org_id = await _retrieval_eval_org_id(current_user, db)
        data = await retrieval_eval_service.trend_summary(
            db, organization_id=org_id, case_set_hash=case_set_hash, limit=limit
        )
        return {"success": True, "data": data}
    except (AppError, NotFoundError, ValidationError, AuthorizationError):
        raise
    except Exception as e:
        logger.error("Get retrieval eval trend failed: %s", type(e).__name__)
        raise AppError("获取检索评测趋势失败") from e


@router.get(
    "/eval/runs/{run_id}",
    response_model=dict,
    dependencies=[
        Depends(require_scope("knowledge:read")),
        Depends(permission_required([PermissionType.SEARCH_KNOWLEDGE_BASE])),
    ],
)
async def get_retrieval_eval_run(
    run_id: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """读取本组织单次运行（含逐条结果）；跨组织一律 404。"""
    try:
        org_id = await _retrieval_eval_org_id(current_user, db)
        run = await retrieval_eval_service.get_run(db, organization_id=org_id, run_id=run_id)
        return {"success": True, "data": retrieval_eval_service.run_detail_dict(run)}
    except (AppError, NotFoundError, ValidationError, AuthorizationError):
        raise
    except Exception as e:
        logger.error("Get retrieval eval run failed: %s", type(e).__name__)
        raise AppError("获取检索评测运行详情失败") from e


@router.get(
    "/eval/runs/{run_id}/export",
    response_class=Response,
    dependencies=[
        Depends(require_scope("knowledge:read")),
        Depends(permission_required([PermissionType.SEARCH_KNOWLEDGE_BASE])),
    ],
)
async def export_retrieval_eval_run(
    run_id: str,
    request: Request,
    format: str = Query("json", pattern="^(json|csv)$"),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """导出单次运行（JSON/CSV 同源同哈希）；跨组织一律 404。

    审计只记导出的 run_id 与格式，不记 query、用例名或逐条结果正文。
    """
    try:
        org_id = await _retrieval_eval_org_id(current_user, db)
        run = await retrieval_eval_service.get_run(db, organization_id=org_id, run_id=run_id)
        if format == "csv":
            content = retrieval_eval_service.run_export_csv(run)
            media_type = "text/csv; charset=utf-8"
            suffix = "csv"
        else:
            content = json.dumps(
                retrieval_eval_service.run_export_dict(run),
                ensure_ascii=False,
                sort_keys=True,
            )
            media_type = "application/json"
            suffix = "json"
        await audit_service.log_activity(
            user_id=current_user.id,
            action="export_retrieval_eval_run",
            target_type="retrieval_eval_run",
            target_id=run_id,
            detail=_eval_audit_detail(org_id, current_user.id, format=format),
            request=request,
            db=db,
        )
        return Response(
            content=content,
            media_type=media_type,
            headers={"Content-Disposition": f'attachment; filename="eval-run-{run_id}.{suffix}"'},
        )
    except (AppError, NotFoundError, ValidationError, AuthorizationError):
        raise
    except Exception as e:
        logger.error("Export retrieval eval run failed: %s", type(e).__name__)
        raise AppError("导出检索评测运行失败") from e

"""GraphRAG retrieval arm（批次五十四）。

链路：查询实体链接 → 1–2 跳 BFS（有界）→ mention.chunk_id → **先 ACL/org
过滤** → 取真实 chunk 内容 → 作为 keyword/vector 之外的第三路 RRF 候选。

不变量：
- 图谱候选必须能回到真实 ``document_chunks`` 行；JOIN 失败/正文为空一律
  丢弃（严格 provenance）。
- viewer ACL 与组织隔离在取 chunk 内容**之前**应用；跨组织查询返回空。
- 任何失败/超时降级为空结果，只记指标与 debug；绝不进入 pipeline 的
  ``degraded`` 列表（可选臂不得把正常 hybrid 检索拖成故障态）。
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.config import settings
from app.core.database import AsyncSessionLocal
from app.core.prometheus import (
    GRAPH_RAG_CANDIDATES,
    GRAPH_RAG_RETRIEVAL_LATENCY,
    GRAPH_RAG_RETRIEVAL_TOTAL,
)
from app.models.document import (
    Document,
    DocumentChunk,
    DocumentChunkOverride,
    DocumentStatus,
)
from app.models.graph import GraphEntity, GraphEntityMention, GraphRelation
from app.rag.graph_chunk_policy import (
    chunk_enabled_condition,
    chunk_original_text,
    effective_chunk_text,
)
from app.rag.graph_linking import build_adjacency, link_entities
from app.rag.graph_visibility import document_visibility_condition, visible_entity_ids
from app.rag.source_provenance import LEGACY_UNVERIFIED, PARSER_ORIGINAL

logger = logging.getLogger(__name__)


@dataclass
class GraphArmResult:
    """图谱臂结果；``degraded`` 只用于观测/debug，不上抛为检索故障。"""

    hits: list[dict[str, Any]] = field(default_factory=list)
    seeds: list[dict[str, Any]] = field(default_factory=list)
    degraded: str | None = None
    elapsed_ms: float = 0.0
    candidates: int = 0
    enabled: bool = True


def _session_factory(factory: Any = None) -> async_sessionmaker[AsyncSession]:
    return factory or AsyncSessionLocal


def _chunk_provenance(
    chunk: DocumentChunk, override: DocumentChunkOverride | None
) -> tuple[str, str | None, str | None]:
    """返回（检索正文, original_text, retrieval_text_provenance）。

    检索正文遵循 chunk override（人工文本仅在 apply_to_retrieval=true 生效）；
    parser 原文只在 provenance 标记证实时返回。
    """
    content, retrieval_provenance = effective_chunk_text(chunk, override)
    return content, chunk_original_text(chunk), retrieval_provenance


class GraphRetriever:
    """DB 真源上的图谱检索臂（可注入 session factory 便于离线评测）。"""

    def __init__(self, session_factory: Any = None) -> None:
        self._session_factory = _session_factory(session_factory)

    async def retrieve(
        self,
        query: str,
        organization_id: int,
        *,
        blocked_document_ids: list[str] | None = None,
        document_ids: list[str] | None = None,
        max_candidates: int | None = None,
        knowledge_base_id: str | None = None,
        viewer_user_id: int | None = None,
    ) -> GraphArmResult:
        started = time.perf_counter()
        if not settings.GRAPH_RAG_ENABLED:
            GRAPH_RAG_RETRIEVAL_TOTAL.labels(outcome="disabled").inc()
            return GraphArmResult(enabled=False)
        if not query or not query.strip():
            GRAPH_RAG_RETRIEVAL_TOTAL.labels(outcome="empty").inc()
            return GraphArmResult()
        try:
            result = await asyncio.wait_for(
                self._retrieve_impl(
                    query,
                    int(organization_id),
                    blocked_document_ids=blocked_document_ids,
                    document_ids=document_ids,
                    max_candidates=max_candidates,
                    knowledge_base_id=knowledge_base_id,
                    viewer_user_id=viewer_user_id,
                ),
                timeout=max(0.05, float(settings.GRAPH_RAG_TIMEOUT_SECONDS)),
            )
            outcome = "ok" if result.hits else "empty"
        except TimeoutError:
            logger.warning("GraphRAG retrieval arm timed out; degrading to empty")
            GRAPH_RAG_RETRIEVAL_TOTAL.labels(outcome="timeout").inc()
            result = GraphArmResult(degraded="graph_arm_timeout")
            outcome = None
        except Exception as exc:  # noqa: BLE001 — 可选臂失败必须降级而非上抛
            logger.warning(
                "GraphRAG retrieval arm failed; degrading to empty: %s", type(exc).__name__
            )
            GRAPH_RAG_RETRIEVAL_TOTAL.labels(outcome="error").inc()
            result = GraphArmResult(degraded=f"graph_arm_error:{type(exc).__name__}")
            outcome = None
        elapsed = time.perf_counter() - started
        result.elapsed_ms = round(elapsed * 1000, 2)
        result.candidates = len(result.hits)
        GRAPH_RAG_RETRIEVAL_LATENCY.observe(elapsed)
        GRAPH_RAG_CANDIDATES.observe(len(result.hits))
        if outcome is not None:
            GRAPH_RAG_RETRIEVAL_TOTAL.labels(outcome=outcome).inc()
        return result

    async def _load_entities(
        self, session: AsyncSession, organization_id: int
    ) -> list[dict[str, Any]]:
        rows = (
            await session.execute(
                select(GraphEntity).where(GraphEntity.organization_id == organization_id)
            )
        ).scalars()
        return [
            {
                "id": row.id,
                "canonical_name": row.canonical_name,
                "normalized_name": row.normalized_name,
                "entity_type": row.entity_type,
                "aliases": row.aliases if isinstance(row.aliases, list) else [],
            }
            for row in rows
        ]

    async def _expand(
        self,
        session: AsyncSession,
        organization_id: int,
        seed_ids: list[int],
        *,
        blocked_document_ids: list[str] | None = None,
        document_ids: list[str] | None = None,
        knowledge_base_id: str | None = None,
        viewer_user_id: int | None = None,
    ) -> dict[int, dict[str, Any]]:
        """迭代式有界 BFS：每跳一次 SQL，每实体最多展开 max_neighbors 条边。

        关系边同样按证据 mention 的文档可见性过滤：viewer 无权的私有文档不能
        通过边类型/路径把图结构泄露给检索上下文。
        """
        max_hops = max(1, min(2, int(settings.GRAPH_RAG_MAX_HOPS)))
        neighbor_limit = max(1, int(settings.GRAPH_RAG_MAX_NEIGHBORS))
        max_visited = max(
            len(seed_ids) + 1,
            max(1, int(settings.GRAPH_RAG_MAX_SEEDS)) * neighbor_limit * max_hops,
        )
        blocked = [str(doc_id) for doc_id in (blocked_document_ids or []) if doc_id]
        scoped_documents = [str(doc_id) for doc_id in (document_ids or []) if doc_id]
        paths: dict[int, dict[str, Any]] = {
            seed_id: {"hops": 0, "path_ids": [seed_id], "relations": []} for seed_id in seed_ids
        }
        frontier = list(seed_ids)
        for hop in range(1, max_hops + 1):
            if not frontier or len(paths) >= max_visited:
                break
            stmt = (
                select(GraphRelation)
                .join(
                    GraphEntityMention,
                    GraphEntityMention.id == GraphRelation.evidence_mention_id,
                )
                .join(Document, Document.id == GraphEntityMention.document_id)
                .join(DocumentChunk, DocumentChunk.id == GraphEntityMention.chunk_id)
                .outerjoin(
                    DocumentChunkOverride,
                    DocumentChunkOverride.document_chunk_id == DocumentChunk.id,
                )
                .where(
                    GraphRelation.organization_id == organization_id,
                    (GraphRelation.source_entity_id.in_(frontier))
                    | (GraphRelation.target_entity_id.in_(frontier)),
                    Document.organization_id == organization_id,
                    Document.is_enabled.is_(True),
                    Document.status == DocumentStatus.INDEXED,
                    chunk_enabled_condition(),
                )
                .order_by(GraphRelation.weight.desc(), GraphRelation.id.asc())
                .limit(max(1, len(frontier) * neighbor_limit * 2))
            )
            if blocked:
                stmt = stmt.where(Document.id.notin_(blocked))
            if scoped_documents:
                stmt = stmt.where(Document.id.in_(scoped_documents))
            if knowledge_base_id:
                stmt = stmt.where(Document.knowledge_base_id == str(knowledge_base_id))
            if viewer_user_id is not None:
                stmt = stmt.where(document_visibility_condition(viewer_user_id))
            rows = (await session.execute(stmt)).scalars()
            adjacency = build_adjacency(
                [
                    {
                        "source_entity_id": row.source_entity_id,
                        "target_entity_id": row.target_entity_id,
                        "relation_type": row.relation_type,
                        "weight": row.weight,
                    }
                    for row in rows
                ]
            )
            next_frontier: list[int] = []
            for entity_id in frontier:
                origin = paths[entity_id]
                for edge in adjacency.get(entity_id, [])[:neighbor_limit]:
                    neighbor = edge["neighbor"]
                    if neighbor in paths:
                        continue
                    if len(paths) >= max_visited:
                        break
                    paths[neighbor] = {
                        "hops": hop,
                        "path_ids": [*origin["path_ids"], neighbor],
                        "relations": [*origin["relations"], edge["relation"]],
                    }
                    next_frontier.append(neighbor)
            frontier = next_frontier
        return paths

    async def _retrieve_impl(
        self,
        query: str,
        organization_id: int,
        *,
        blocked_document_ids: list[str] | None,
        document_ids: list[str] | None,
        max_candidates: int | None,
        knowledge_base_id: str | None = None,
        viewer_user_id: int | None = None,
    ) -> GraphArmResult:
        blocked = [str(doc_id) for doc_id in (blocked_document_ids or []) if doc_id]
        scoped_documents = [str(doc_id) for doc_id in (document_ids or []) if doc_id]
        candidate_limit = max(
            1,
            min(
                100,
                int(
                    max_candidates
                    if max_candidates is not None
                    else settings.GRAPH_RAG_MAX_CANDIDATES
                ),
            ),
        )
        factory = self._session_factory
        async with factory() as session:
            # viewer ACL 在链接/调试输出之前收窄：私有文档独有的实体不得
            # 出现在 seeds/debug 里（即使最终命中已被过滤）。
            allowed_entity_ids = await visible_entity_ids(
                session,
                organization_id,
                blocked,
                knowledge_base_id=knowledge_base_id,
                viewer_user_id=viewer_user_id,
            )
            entities = [
                entity
                for entity in await self._load_entities(session, organization_id)
                if int(entity["id"]) in allowed_entity_ids
            ]
            seeds = link_entities(
                query,
                entities,
                max_seeds=settings.GRAPH_RAG_MAX_SEEDS,
            )
            if not seeds:
                return GraphArmResult()
            entity_by_id = {int(entity["id"]): entity for entity in entities}
            paths = await self._expand(
                session,
                organization_id,
                [seed["entity_id"] for seed in seeds],
                blocked_document_ids=blocked,
                document_ids=scoped_documents,
                knowledge_base_id=knowledge_base_id,
                viewer_user_id=viewer_user_id,
            )
            entity_ids = list(paths)

            # ACL/org/文档范围/分块启停在取 chunk 之前收口（JOIN 真实 DocumentChunk）。
            stmt = (
                select(GraphEntityMention, DocumentChunk, Document, DocumentChunkOverride)
                .join(
                    DocumentChunk,
                    (DocumentChunk.id == GraphEntityMention.chunk_id)
                    & (DocumentChunk.document_id == GraphEntityMention.document_id),
                )
                .join(Document, Document.id == GraphEntityMention.document_id)
                .outerjoin(
                    DocumentChunkOverride,
                    DocumentChunkOverride.document_chunk_id == DocumentChunk.id,
                )
                .where(
                    GraphEntityMention.organization_id == organization_id,
                    GraphEntityMention.entity_id.in_(entity_ids),
                    GraphEntityMention.confidence >= float(settings.GRAPH_RAG_MIN_CONFIDENCE),
                    Document.organization_id == organization_id,
                    Document.is_enabled.is_(True),
                    Document.status == DocumentStatus.INDEXED,
                    chunk_enabled_condition(),
                )
            )
            if blocked:
                stmt = stmt.where(Document.id.notin_(blocked))
            if scoped_documents:
                stmt = stmt.where(Document.id.in_(scoped_documents))
            if knowledge_base_id:
                stmt = stmt.where(Document.knowledge_base_id == str(knowledge_base_id))
            if viewer_user_id is not None:
                stmt = stmt.where(document_visibility_condition(viewer_user_id))
            rows = (
                await session.execute(
                    stmt.order_by(GraphEntityMention.confidence.desc()).limit(candidate_limit * 4)
                )
            ).all()

            grouped: dict[str, dict[str, Any]] = {}
            for mention, chunk, document, override in rows:
                content, original_text, retrieval_provenance = _chunk_provenance(chunk, override)
                if not content.strip():
                    # 严格 provenance：不能回原文的 chunk 不进入候选。
                    continue
                path = paths.get(mention.entity_id) or {}
                entity = entity_by_id.get(mention.entity_id, {})
                grouped.setdefault(
                    chunk.id,
                    {
                        "chunk": chunk,
                        "document": document,
                        "content": content,
                        "original_text": original_text,
                        "retrieval_text_provenance": retrieval_provenance,
                        "evidence": [],
                        "hops": path.get("hops", 0),
                        "confidence": 0.0,
                        "bridging_evidence": 0,
                    },
                )
                candidate = grouped[chunk.id]
                candidate["hops"] = min(candidate["hops"], path.get("hops", 0))
                candidate["confidence"] = max(candidate["confidence"], float(mention.confidence))
                if path.get("hops", 0) > 0:
                    # 图谱臂只贡献**跨实体桥接**证据：仅命中 seed 本身的 chunk
                    # 已由 keyword/vector 覆盖，重复注入只会放大噪声。
                    candidate["bridging_evidence"] += 1
                if len(candidate["evidence"]) < 5:
                    candidate["evidence"].append(
                        {
                            "entity": entity.get("canonical_name", ""),
                            "entity_type": entity.get("entity_type", "UNKNOWN"),
                            "chunk_id": mention.chunk_id,
                            "document_id": mention.document_id,
                            "filename": document.filename,
                            "quote": mention.quote,
                            "confidence": round(float(mention.confidence), 4),
                            "hops": path.get("hops", 0),
                            "path": [
                                entity_by_id[path_id].get("canonical_name", "")
                                for path_id in path.get("path_ids", [])
                                if path_id in entity_by_id
                            ],
                            "relations": path.get("relations", []),
                        }
                    )

            ordered = sorted(
                (item for item in grouped.values() if item["bridging_evidence"] > 0),
                key=lambda item: (
                    int(item["hops"]),
                    -int(item["bridging_evidence"]),
                    -len(item["evidence"]),
                    -float(item["confidence"]),
                    str(item["chunk"].id),
                ),
            )[:candidate_limit]

            hits: list[dict[str, Any]] = []
            for item in ordered:
                chunk: DocumentChunk = item["chunk"]
                document: Document = item["document"]
                source: dict[str, Any] = {
                    "content": item["content"],
                    "chunk_text": item["content"],
                    "filename": document.filename,
                    "organization_id": str(organization_id),
                    "document_id": document.id,
                    "is_enabled": True,
                    "upload_time": (
                        document.created_at.isoformat() if document.created_at else None
                    ),
                    "chunk_id": chunk.id,
                    "chunk_index": chunk.chunk_index,
                    "section_title": chunk.section_title,
                    "page_number": chunk.page_number,
                    "text_provenance": (
                        PARSER_ORIGINAL if item["original_text"] else LEGACY_UNVERIFIED
                    ),
                    "retrieval_text_provenance": item["retrieval_text_provenance"],
                }
                if item["original_text"]:
                    source["original_text"] = item["original_text"]
                hops = int(item["hops"])
                confidence = float(item["confidence"])
                hits.append(
                    {
                        # 与 ES 索引身份一致（doc_processor: f"{doc_id}_{chunk_id}"），
                        # RRF/去重/证据合并才能把同一物理 chunk 收敛为一行。
                        "_id": f"{document.id}_{chunk.id}",
                        "_source": source,
                        "_score": round(1.0 / (1.0 + hops) + confidence * 0.1, 4),
                        "has_graph": True,
                        "graph_score": round(confidence, 4),
                        "graph_evidence": item["evidence"],
                    }
                )
            return GraphArmResult(hits=hits, seeds=seeds)

    async def explain(
        self,
        query: str,
        organization_id: int,
        *,
        blocked_document_ids: list[str] | None = None,
        max_evidence: int = 20,
    ) -> dict[str, Any]:
        """只读解释：seeds / hops / 证据 chunk（供 API 面板；不进入上下文）。"""
        from app.services.graph_rag_service import graph_rag_service

        return await graph_rag_service.explain_retrieval_path(
            query,
            organization_id,
            blocked_document_ids=blocked_document_ids,
            max_evidence=max_evidence,
            session_factory=self._session_factory,
        )

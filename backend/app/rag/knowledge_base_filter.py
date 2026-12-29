"""把可选的知识库过滤收口为 DB 预筛的 document_id 集合。

设计纪律（与 ``metadata_filter`` 同构）：
- 只做收窄，绝不放宽：先确认知识库属于当前组织，再在该组织内取库内文档；
- 空命中必须返回空集合，由调用方转成早退空结果，**绝不**退回全组织检索；
- DB 异常 fail-closed（检索不可用），不把过滤故障变成越权召回；
- 不碰 ACL：私有文档的 blocked_ids 始终由 document_acl 单独计算并合并。
"""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.document import Document
from app.models.knowledge_base import KnowledgeBase

# 与 metadata_filter 的有界扫描一致：超限时拒绝，不返回「部分匹配」放大范围。
MAX_KB_FILTER_SCAN = 10_000


async def resolve_knowledge_base_document_ids(
    db: AsyncSession, organization_id: int, knowledge_base_id: str | None
) -> list[str] | None:
    """解析知识库内的文档 id；未给出 kb_id 时返回 None（旧行为逐字不变）。

    跨组织 / 不存在的知识库返回空列表；调用方以 ``_NO_MATCH`` 早退空结果，
    不会退回组织级全量检索。
    """
    if not knowledge_base_id:
        return None
    try:
        kb = (
            await db.execute(
                select(KnowledgeBase.id).where(
                    KnowledgeBase.id == knowledge_base_id,
                    KnowledgeBase.organization_id == organization_id,
                )
            )
        ).scalar_one_or_none()
        if kb is None:
            return []
        rows = (
            (
                await db.execute(
                    select(Document.id)
                    .where(
                        Document.organization_id == organization_id,
                        Document.knowledge_base_id == knowledge_base_id,
                    )
                    .limit(MAX_KB_FILTER_SCAN + 1)
                )
            )
            .scalars()
            .all()
        )
    except Exception as exc:  # noqa: BLE001 — fail closed，过滤故障不得变成越权检索
        from app.rag.errors import RetrievalUnavailableError

        raise RetrievalUnavailableError("知识库过滤查询失败，检索已拒绝") from exc

    if len(rows) > MAX_KB_FILTER_SCAN:
        from app.rag.errors import RetrievalUnavailableError

        raise RetrievalUnavailableError(
            f"知识库内文档超过 {MAX_KB_FILTER_SCAN} 篇，检索已拒绝；请缩小范围"
        )
    return [str(doc_id) for doc_id in rows]


async def verify_knowledge_base_exists(
    db: AsyncSession, organization_id: int, knowledge_base_id: str
) -> bool:
    """Confirm ``knowledge_base_id`` exists within ``organization_id`` (fail-closed on DB errors)."""
    try:
        kb = (
            await db.execute(
                select(KnowledgeBase.id).where(
                    KnowledgeBase.id == knowledge_base_id,
                    KnowledgeBase.organization_id == organization_id,
                )
            )
        ).scalar_one_or_none()
        return kb is not None
    except Exception as exc:  # noqa: BLE001 — fail closed，过滤故障不得变成越权检索
        from app.rag.errors import RetrievalUnavailableError

        raise RetrievalUnavailableError("知识库归属校验失败，检索已拒绝") from exc


async def sync_kb_deleted_in_es(
    organization_id: int,
    knowledge_base_id: str,
    *,
    strict: bool = False,
) -> bool:
    """Clear ``knowledge_base_id`` on ES chunks when a knowledge base is deleted."""
    import logging

    from app.core.elasticsearch import ElasticsearchTools, es_client
    from app.exceptions import AppError
    from app.services.document_status import require_update_by_query_response

    if not strict and not bool(es_client):
        return False
    try:
        response = await ElasticsearchTools.update_documents_by_query(
            query={
                "bool": {
                    "filter": [
                        {"term": {"organization_id": str(organization_id)}},
                        {"term": {"knowledge_base_id": str(knowledge_base_id)}},
                    ]
                }
            },
            script={"source": "ctx._source.knowledge_base_id = null"},
            conflicts="abort" if strict else "proceed",
        )
        require_update_by_query_response(
            response,
            context=f"ES KB delete sync for kb {knowledge_base_id}",
            allow_conflicts=not strict,
        )
        return True
    except Exception as exc:
        if strict:
            raise AppError("同步知识库删除至检索索引失败，请稍后重试") from exc
        logging.getLogger(__name__).warning("同步知识库删除至检索索引失败（非严格模式忽略）")
        return False

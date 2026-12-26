"""文档级 ACL 的查询收口：从 DB 推导「当前用户不可见的文档 ID」。

设计取舍：不在 ES 索引 permitted_user_ids（避免重索引与 mapping 漂移）。
私有文档的授权关系在 DB；**精确缓存未命中时**读一次，把不可见文档 ID 作为
``must_not terms document_id`` 交给各检索臂，授权撤销后下一次检索立即生效。

批次四十九的缓存契约：面向用户的检索使用 viewer 维度精确缓存，键包含
viewer ACL 指纹（角色/超管标记 + 排序后的 grant 集合摘要 + 组织
``acl_generation``）。文档创建/删除/重建、ACL 授予/撤销、知识库可见性变化
都会 bump 组织代次；旧代次的缓存键立即不可达，命中路径无需再做 ACL 扫描。
指纹计算失败时本次请求禁用 viewer 缓存（fail-closed）。

无 viewer（内部系统检索）时返回空列表：保持既有组织级行为，不改变
后台任务/对账脚本的语义。所有面向用户的路径都必须传 viewer_user_id。
"""

from __future__ import annotations

import json
import logging
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)


async def get_blocked_document_ids(
    db: AsyncSession,
    organization_id: int,
    viewer_user_id: int | None,
) -> list[str]:
    """返回 organization_id 下 viewer 无权查看的私有文档 ID。

    - viewer_user_id 为 None（内部系统检索）→ []（组织级行为不变）
    - 组织可见（visibility=organization 或旧库无该字段）→ 不屏蔽
    - 私有：上传者本人或 document_acl 中有授权 → 不屏蔽；其余屏蔽
    - DB 异常（如表未迁移）→ fail closed：把该组织的私有文档全部屏蔽，
      宁可少召回，不把私有文档泄漏给无权限者。
    """
    if viewer_user_id is None:
        return []

    try:
        from app.models.document import Document, DocumentAcl, DocumentVisibility

        private_docs = (
            await db.execute(
                select(Document.id, Document.uploaded_by).where(
                    Document.organization_id == organization_id,
                    Document.visibility == DocumentVisibility.PRIVATE,
                )
            )
        ).all()
        if not private_docs:
            return []

        doc_ids = [row.id for row in private_docs]
        granted = set(
            (
                await db.execute(
                    select(DocumentAcl.document_id).where(
                        DocumentAcl.document_id.in_(doc_ids),
                        DocumentAcl.subject_type == "user",
                        DocumentAcl.subject_id == viewer_user_id,
                    )
                )
            )
            .scalars()
            .all()
        )
        return [
            row.id
            for row in private_docs
            if row.uploaded_by != viewer_user_id and row.id not in granted
        ]
    except Exception as exc:  # noqa: BLE001 — fail closed，不把 ACL 故障变成越权
        # 静态日志：任何来自请求路径的值（含异常类型回显）都可能被 CodeQL
        # 判为日志注入/明文敏感数据；这里只留固定文案，诊断走指标与告警。
        logger.warning("文档 ACL 查询失败，按 fail-closed 屏蔽私有文档")
        try:
            from app.models.document import Document

            return list(
                (
                    await db.execute(
                        select(Document.id).where(
                            Document.organization_id == organization_id,
                            Document.visibility == "private",
                        )
                    )
                )
                .scalars()
                .all()
            )
        except Exception:
            # 二次失败（DB 断连/迁移缺列）：不能放行私有文档。抛检索不可用，
            # 让上层以「服务不可用」诚实失败，而非静默返回组织级全量结果。
            from app.rag.errors import RetrievalUnavailableError

            raise RetrievalUnavailableError("文档 ACL 查询失败，检索已拒绝") from exc


def with_chunk_enabled_filter(filters: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """追加分块级启停过滤，供主检索与 Agent 直读 ES 路径共用。

    ``bool.must_not`` 对「旧索引缺 ``is_chunk_enabled`` 字段」的文档是匹配的，
    因此迁移 036 之前写入的 chunk 仍照旧召回；新写入的 disabled chunk 立即
    退出召回。任何自建 ES 查询（摘要/分析/跨文档分析）都必须经过这里，
    否则分块级禁用只影响 hybrid 检索、Agent 仍能直读到已禁用正文。
    """
    return [
        *filters,
        {"bool": {"must_not": [{"term": {"is_chunk_enabled": False}}]}},
    ]


def with_acl_filter(filters: list[dict[str, Any]], blocked_ids: list[str]) -> list[dict[str, Any]]:
    """把不可见文档追加为 ``must_not terms``（空列表时原样返回）。"""
    if not blocked_ids:
        return filters
    return [*filters, {"bool": {"must_not": [{"terms": {"document_id": blocked_ids}}]}}]


def acl_org_principal(organization_id: int | str) -> str:
    return f"org:{organization_id}"


def acl_user_principal(user_id: int | str) -> str:
    return f"user:{user_id}"


def viewer_acl_principals(organization_id: int | str, viewer_user_id: int | str) -> list[str]:
    return [acl_org_principal(organization_id), acl_user_principal(viewer_user_id)]


def build_document_acl_principals(
    organization_id: int | str,
    visibility: Any,
    uploaded_by: int | str | None,
    authorized_user_ids: Any = (),
) -> list[str]:
    """Compute canonical ES ``acl_principals`` for a document.

    - Non-private (organization/None): ``["org:<org_id>"]``.
    - Private: sorted unique ``user:<id>`` for owner + explicitly granted users (NO ``org:<id>``).
    """
    vis_value = visibility.value if hasattr(visibility, "value") else str(visibility or "")
    if vis_value.lower() != "private":
        return [acl_org_principal(organization_id)]
    principals: set[str] = set()
    if uploaded_by is not None and str(uploaded_by) != "":
        principals.add(acl_user_principal(uploaded_by))
    for uid in authorized_user_ids or ():
        if uid is not None and str(uid) != "":
            principals.add(acl_user_principal(uid))
    return sorted(principals)


def with_in_place_acl_filter(
    filters: list[dict[str, Any]],
    organization_id: int | str,
    viewer_user_id: int | str | None,
) -> list[dict[str, Any]]:
    """Append positive in-place ``acl_principals`` filter when viewer is specified."""
    if viewer_user_id is None:
        return filters
    return [
        *filters,
        {"terms": {"acl_principals": viewer_acl_principals(organization_id, viewer_user_id)}},
    ]


async def sync_document_acl_in_es(
    document_id: str,
    acl_principals: list[str],
    *,
    strict: bool = False,
    skip_if_uninitialized: bool = True,
    require_no_conflicts: bool | None = None,
) -> bool:
    """Sync ``acl_principals`` onto all ES chunks of a document.

    When ``strict=True`` (in-place ACL filtering enabled), any sync failure,
    shard failure, timeout, or version conflict raises ``AppError`` so DB commit
    cannot diverge from ES visibility. When ``strict=False``, missing ES client
    (unless ``skip_if_uninitialized=False``) or sync errors log a warning and
    return ``False``. Setting ``require_no_conflicts=True`` enforces
    ``conflicts="abort"`` and rejects ``version_conflicts > 0`` even when
    ``strict=False`` (used by compensating rollbacks).
    """
    from app.core.elasticsearch import ElasticsearchTools, es_client
    from app.exceptions import AppError
    from app.services.document_status import require_update_by_query_response

    if not strict and skip_if_uninitialized and not bool(es_client):
        return False
    enforce_no_conflicts = strict if require_no_conflicts is None else bool(require_no_conflicts)
    try:
        response = await ElasticsearchTools.update_documents_by_query(
            query={"term": {"document_id": document_id}},
            script={
                "source": "ctx._source.acl_principals = params.acl_principals",
                "params": {"acl_principals": list(acl_principals)},
            },
            conflicts="abort" if enforce_no_conflicts else "proceed",
        )
        require_update_by_query_response(
            response,
            context=f"ES ACL sync for document {document_id}",
            allow_conflicts=not enforce_no_conflicts,
        )
        return True
    except Exception as exc:
        if strict:
            raise AppError("同步文档权限索引失败，请稍后重试") from exc
        logger.warning("同步文档权限索引失败（非严格模式忽略）")
        return False


async def viewer_acl_fingerprint(
    db: AsyncSession,
    organization_id: int,
    viewer_user_id: int,
    acl_generation: int,
) -> str:
    """计算 viewer 维度的 ACL 指纹（供 viewer-scoped 检索缓存键）。

    单次查询读取：账号角色/超管标记 + 该 viewer 的完整 document_acl 授权集合
    （对排序后的 ``(document_id, created_at)`` 行做摘要，能捕获同数量/同时间戳
    的授权替换）。可见知识库/文档集合的组织级变化由 ``acl_generation``（文档/
    授权/知识库变更时 bump）覆盖；这里再捕获角色变化与绕过 API 的直接授权行变更。
    返回值是不可逆摘要，调用方只把它放进缓存键的哈希载荷。
    """
    from app.core.config import settings
    from app.models.document import DocumentAcl
    from app.models.user import User
    from app.rag import cache as cache_module
    from app.rag.cache import build_viewer_acl_fingerprint

    # 指纹 memo：键含组织/用户/代次的不透明令牌，代次 bump 后旧键不可达；
    # 仅用于消除热路径上的 DB 查询，绝不跨 viewer/组织共享。0 = 关闭 memo。
    memo_ttl = int(getattr(settings, "RAG_CACHE_ACL_FP_TTL_SECONDS", 10) or 0)
    memo_key = (
        f"rag:acl_fp:{cache_module._org_cache_token(organization_id)}:"
        f"{cache_module._opaque_token(f'viewer:{viewer_user_id}', 16)}:{int(acl_generation)}"
    )
    redis = None
    if memo_ttl > 0:
        try:
            redis = cache_module._get_redis()
            if redis is not None:
                cached = await redis.get(memo_key)
                if cached:
                    return str(cached)
        except Exception:  # noqa: BLE001 — memo 故障退化为直接查 DB
            redis = None

    grant_conditions = (
        DocumentAcl.subject_type == "user",
        DocumentAcl.subject_id == viewer_user_id,
    )
    user_row = (
        await db.execute(
            select(User.role, User.is_superuser).where(
                User.id == viewer_user_id,
                User.organization_id == organization_id,
            )
        )
    ).first()
    if user_row is None:
        role, is_superuser = None, False
    else:
        role, is_superuser = user_row

    # 授权摘要必须是集合指纹：count+max(created_at) 无法区分「撤 A 同时授 B」。
    grant_rows = (
        await db.execute(
            select(DocumentAcl.document_id, DocumentAcl.created_at).where(*grant_conditions)
        )
    ).all()
    grant_items: list[list[str]] = []
    for document_id, created_at in grant_rows:
        stamp = (
            created_at.isoformat()
            if hasattr(created_at, "isoformat")
            else (str(created_at) if created_at else "")
        )
        grant_items.append([str(document_id), stamp])
    grant_items.sort()
    grant_digest = cache_module._opaque_token(
        json.dumps(grant_items, ensure_ascii=False, separators=(",", ":")), 32
    )

    fingerprint = build_viewer_acl_fingerprint(
        organization_id=organization_id,
        viewer_user_id=viewer_user_id,
        role=role,
        is_superuser=bool(is_superuser),
        acl_generation=acl_generation,
        grant_count=len(grant_items),
        grant_digest=grant_digest,
    )
    if memo_ttl > 0 and redis is not None:
        try:
            await redis.setex(memo_key, memo_ttl, fingerprint)
        except Exception:  # noqa: BLE001 — 写入 memo 失败不影响本次结果
            pass
    return fingerprint

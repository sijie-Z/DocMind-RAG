"""URL/Sitemap/GitHub/Notion/S3 连接器 API（批次二十 MVP；批次二十三 sitemap；
批次二十八 GitHub；批次二十九 Notion；批次三十 S3/MinIO）。

数据源类型：
- ``url``：用户配置 URL 列表，逐条增量抓取；
- ``sitemap``：只有一个 sitemap 入口，同步时先发现再增量抓取全站页面；
- ``github``：按仓库 + 分支递归发现 Markdown/文本文件并按 blob SHA 增量抓取；
- ``notion``：从一个或多个根页面 BFS 发现页面树（含容器块内子页面），按
  ``last_edited_time`` 增量抓取；
- ``s3``：从 S3/MinIO bucket + prefix 发现文本对象，按对象 ETag 增量抓取；
  endpoint 由用户提供，服务层做 SSRF 校验（默认仅公网地址）。

权限/租户：
- 读：``knowledge:read`` + ``knowledge_base:read``；
- 写/删除/run-now：``knowledge:write`` + ``knowledge_base:manage`` + 组织管理员；
- 所有查询按 ``require_organization`` 解析的有效组织过滤，跨组织 id 一律 404；
- 目标知识库必须属于同一组织（服务层校验）。

功能门控：``CONNECTOR_ENABLED=false``（默认）时本路由一律 404。
审计：create/update/delete/run-now、失败项重试与每次同步结果（计数/状态）均落
审计；不记录 URL 与正文。
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Query, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.database import get_db
from app.core.security import (
    get_current_user,
    permission_required,
    require_org_admin,
    require_organization,
    require_scope,
)
from app.exceptions import ConflictError, NotFoundError
from app.models.knowledge_source import ITEM_ERROR, KnowledgeSource
from app.models.rbac import PermissionType
from app.models.user import User
from app.schemas.knowledge_source import (
    KnowledgeSourceCreate,
    KnowledgeSourceItemResponse,
    KnowledgeSourceListResponse,
    KnowledgeSourceResponse,
    KnowledgeSourceRetryFailedResponse,
    KnowledgeSourceRunListResponse,
    KnowledgeSourceRunNowResponse,
    KnowledgeSourceRunResponse,
    KnowledgeSourceUpdate,
)
from app.services.audit_service import audit_service
from app.services.connector_service import connector_service

router = APIRouter()


async def require_connector_enabled() -> None:
    if not settings.CONNECTOR_ENABLED:
        raise NotFoundError("数据源功能未启用")


def _to_response(
    source: KnowledgeSource, *, include_items: bool = False
) -> KnowledgeSourceResponse:
    items = list(source.items or [])
    return KnowledgeSourceResponse(
        id=source.id,
        organization_id=source.organization_id,
        knowledge_base_id=source.knowledge_base_id,
        name=source.name,
        source_type=source.source_type or "url",
        sitemap_url=source.sitemap_url,
        github_repo=source.github_repo,
        github_branch=source.github_branch,
        github_paths=list(source.github_paths or []),
        # 只暴露存在性：密文与明文都绝不出现在响应/日志/审计中。
        has_github_token=bool(source.github_token_ciphertext),
        notion_page_ids=list(source.notion_page_ids or []),
        has_notion_token=bool(source.notion_token_ciphertext),
        s3_endpoint=source.s3_endpoint,
        s3_bucket=source.s3_bucket,
        s3_prefix=source.s3_prefix,
        s3_region=source.s3_region,
        # 只暴露存在性：S3 凭据的明文与密文都绝不出现在响应/日志/审计中。
        has_s3_credentials=bool(
            source.s3_access_key_ciphertext and source.s3_secret_key_ciphertext
        ),
        urls=list(source.urls or []),
        interval_minutes=source.interval_minutes,
        enabled=source.enabled,
        alert_on_failure=bool(source.alert_on_failure),
        created_by=source.created_by,
        next_sync_at=source.next_sync_at,
        last_synced_at=source.last_synced_at,
        last_status=source.last_status,
        last_error=source.last_error,
        created_at=source.created_at,
        updated_at=source.updated_at,
        item_count=len(items),
        # 只有 error 才算异常；not_found（含 not_in_sitemap 下线）不是错误，
        # 否则 sitemap 裁剪会让列表长期显示「N 个异常」。
        error_count=sum(1 for item in items if item.status == ITEM_ERROR),
        items=(
            [KnowledgeSourceItemResponse.model_validate(item) for item in items]
            if include_items
            else []
        ),
    )


@router.get(
    "/",
    response_model=KnowledgeSourceListResponse,
    dependencies=[
        Depends(require_connector_enabled),
        Depends(require_scope("knowledge:read")),
        Depends(permission_required([PermissionType.VIEW_KNOWLEDGE_BASE])),
    ],
)
async def list_knowledge_sources(
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    search: str | None = Query(None, max_length=200),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    org_id = await require_organization(current_user, db)
    items, total = await connector_service.list_sources(
        db, org_id, page=page, page_size=page_size, search=search
    )
    return KnowledgeSourceListResponse(
        data=[_to_response(item, include_items=True) for item in items],
        total=total,
        page=page,
        page_size=page_size,
    )


@router.post(
    "/",
    response_model=KnowledgeSourceResponse,
    status_code=status.HTTP_201_CREATED,
    description=(
        "创建数据源。source_type=url 时使用 urls 列表；source_type=sitemap 时 "
        "urls 必须为空并提供 sitemap_url（同步时自动发现全站页面）；"
        "source_type=github 时提供 github_repo（可选 branch/paths/token）；"
        "source_type=notion 时提供 notion_page_ids 与 notion_token；"
        "source_type=s3 时提供 s3_endpoint/s3_bucket/s3_access_key/s3_secret_key"
        "（可选 s3_prefix/s3_region）。"
    ),
    dependencies=[
        Depends(require_connector_enabled),
        Depends(require_scope("knowledge:write")),
        Depends(permission_required([PermissionType.MANAGE_KNOWLEDGE_BASE])),
    ],
)
async def create_knowledge_source(
    payload: KnowledgeSourceCreate,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    org_id = await require_organization(current_user, db)
    await require_org_admin(db, current_user, org_id)
    source = await connector_service.create_source(
        db,
        org_id,
        name=payload.name,
        knowledge_base_id=payload.knowledge_base_id,
        urls=payload.urls,
        interval_minutes=payload.interval_minutes,
        enabled=payload.enabled,
        created_by=current_user.id,
        source_type=payload.source_type,
        sitemap_url=payload.sitemap_url,
        github_repo=payload.github_repo,
        github_branch=payload.github_branch,
        github_paths=payload.github_paths,
        github_token=payload.github_token,
        notion_page_ids=payload.notion_page_ids,
        notion_token=payload.notion_token,
        s3_endpoint=payload.s3_endpoint,
        s3_bucket=payload.s3_bucket,
        s3_prefix=payload.s3_prefix,
        s3_region=payload.s3_region,
        s3_access_key=payload.s3_access_key,
        s3_secret_key=payload.s3_secret_key,
        alert_on_failure=payload.alert_on_failure,
    )
    await audit_service.log_activity(
        user_id=current_user.id,
        action="create_knowledge_source",
        target_type="knowledge_source",
        target_id=source.id,
        detail=(
            f"创建数据源: {source.name}（sitemap）"
            if source.source_type == "sitemap"
            else (
                f"创建数据源: {source.name}（GitHub {source.github_repo}）"
                if source.source_type == "github"
                else (
                    f"创建数据源: {source.name}（Notion {len(source.notion_page_ids or [])} 个根页面）"
                    if source.source_type == "notion"
                    else (
                        f"创建数据源: {source.name}（S3 {source.s3_bucket}）"
                        if source.source_type == "s3"
                        else f"创建数据源: {source.name}（{len(source.urls)} 个 URL）"
                    )
                )
            )
        ),
        db=db,
    )
    return _to_response(source, include_items=True)


@router.get(
    "/{source_id}",
    response_model=KnowledgeSourceResponse,
    dependencies=[
        Depends(require_connector_enabled),
        Depends(require_scope("knowledge:read")),
        Depends(permission_required([PermissionType.VIEW_KNOWLEDGE_BASE])),
    ],
)
async def get_knowledge_source(
    source_id: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    org_id = await require_organization(current_user, db)
    source = await connector_service.get_source(db, org_id, source_id)
    return _to_response(source, include_items=True)


@router.get(
    "/{source_id}/runs",
    response_model=KnowledgeSourceRunListResponse,
    description=(
        "数据源同步运行历史（批次二十四）：按 started_at DESC, id DESC 分页。"
        "先按组织校验数据源，跨组织/不存在统一 404；只读，不含 URL/正文。"
    ),
    dependencies=[
        Depends(require_connector_enabled),
        Depends(require_scope("knowledge:read")),
        Depends(permission_required([PermissionType.VIEW_KNOWLEDGE_BASE])),
    ],
)
async def list_knowledge_source_runs(
    source_id: str,
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    org_id = await require_organization(current_user, db)
    runs, total = await connector_service.list_runs(
        db, org_id, source_id, page=page, page_size=page_size
    )
    return KnowledgeSourceRunListResponse(
        data=[KnowledgeSourceRunResponse.model_validate(run) for run in runs],
        total=total,
        page=page,
        page_size=page_size,
    )


@router.put(
    "/{source_id}",
    response_model=KnowledgeSourceResponse,
    description=(
        "更新数据源。source_type 创建后不可变（传不同类型返回 422）；"
        "sitemap 源可修改 sitemap_url，但不接受非空 urls；url/github/notion/s3 源"
        "不接受 sitemap_url；各类型专属字段互斥。s3 源留空凭据=保留，"
        "clear_s3_credentials=true 显式清除。"
    ),
    dependencies=[
        Depends(require_connector_enabled),
        Depends(require_scope("knowledge:write")),
        Depends(permission_required([PermissionType.MANAGE_KNOWLEDGE_BASE])),
    ],
)
async def update_knowledge_source(
    source_id: str,
    payload: KnowledgeSourceUpdate,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    org_id = await require_organization(current_user, db)
    await require_org_admin(db, current_user, org_id)
    update_kwargs = {
        "name": payload.name,
        "knowledge_base_id": payload.knowledge_base_id,
        "urls": payload.urls,
        "interval_minutes": payload.interval_minutes,
        "enabled": payload.enabled,
        "source_type": payload.source_type,
        "alert_on_failure": payload.alert_on_failure,
    }
    if "sitemap_url" in payload.model_fields_set:
        # 显式给出（含 null）才交给服务层判定；未提供时保持原入口不变。
        update_kwargs["sitemap_url"] = payload.sitemap_url
    # GitHub 字段同样区分「未提供」与「显式给出」：branch/paths 未提供时保持
    # 原值；token 只有非空才写入（留空=保留），清除走显式 clear_github_token。
    update_kwargs["github_repo"] = payload.github_repo
    update_kwargs["github_token"] = payload.github_token
    update_kwargs["clear_github_token"] = payload.clear_github_token
    update_kwargs["notion_page_ids"] = payload.notion_page_ids
    update_kwargs["notion_token"] = payload.notion_token
    update_kwargs["clear_notion_token"] = payload.clear_notion_token
    # S3 字段同样区分「未提供」与「显式给出」：endpoint/bucket/凭据省略保持原值，
    # prefix/region 显式 null 表示清除；凭据留空=保留，清除走显式开关。
    update_kwargs["s3_endpoint"] = payload.s3_endpoint
    update_kwargs["s3_bucket"] = payload.s3_bucket
    update_kwargs["s3_access_key"] = payload.s3_access_key
    update_kwargs["s3_secret_key"] = payload.s3_secret_key
    update_kwargs["clear_s3_credentials"] = payload.clear_s3_credentials
    if "s3_prefix" in payload.model_fields_set:
        update_kwargs["s3_prefix"] = payload.s3_prefix
    if "s3_region" in payload.model_fields_set:
        update_kwargs["s3_region"] = payload.s3_region
    if "github_branch" in payload.model_fields_set:
        update_kwargs["github_branch"] = payload.github_branch
    if "github_paths" in payload.model_fields_set:
        update_kwargs["github_paths"] = payload.github_paths
    source = await connector_service.update_source(
        db,
        org_id,
        source_id,
        **update_kwargs,
    )
    await audit_service.log_activity(
        user_id=current_user.id,
        action="update_knowledge_source",
        target_type="knowledge_source",
        target_id=source.id,
        detail=f"更新数据源: {source.name}（启用={source.enabled}）",
        db=db,
    )
    return _to_response(source, include_items=True)


@router.delete(
    "/{source_id}",
    response_model=dict,
    dependencies=[
        Depends(require_connector_enabled),
        Depends(require_scope("knowledge:write")),
        Depends(permission_required([PermissionType.MANAGE_KNOWLEDGE_BASE])),
    ],
)
async def delete_knowledge_source(
    source_id: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    org_id = await require_organization(current_user, db)
    await require_org_admin(db, current_user, org_id)
    source = await connector_service.get_source(db, org_id, source_id)
    name = source.name
    await connector_service.delete_source(db, org_id, source_id)
    await audit_service.log_activity(
        user_id=current_user.id,
        action="delete_knowledge_source",
        target_type="knowledge_source",
        target_id=source_id,
        detail=f"删除数据源: {name}（已生成文档保留）",
        db=db,
    )
    return {"success": True, "message": "数据源已删除；已生成的文档保留"}


@router.post(
    "/{source_id}/run-now",
    response_model=KnowledgeSourceRunNowResponse,
    status_code=status.HTTP_202_ACCEPTED,
    dependencies=[
        Depends(require_connector_enabled),
        Depends(require_scope("knowledge:write")),
        Depends(permission_required([PermissionType.MANAGE_KNOWLEDGE_BASE])),
    ],
)
async def run_knowledge_source_now(
    source_id: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    org_id = await require_organization(current_user, db)
    await require_org_admin(db, current_user, org_id)
    source = await connector_service.queue_manual_sync(db, org_id, source_id)
    await audit_service.log_activity(
        user_id=current_user.id,
        action="run_knowledge_source",
        target_type="knowledge_source",
        target_id=source.id,
        detail=f"手动触发数据源同步: {source.name}",
        db=db,
    )
    return KnowledgeSourceRunNowResponse(accepted=True, source_id=source.id, status="running")


@router.post(
    "/{source_id}/retry-failed",
    response_model=KnowledgeSourceRetryFailedResponse,
    status_code=status.HTTP_200_OK,
    description=(
        "批次三十八：把该数据源所有 status=error 的条目批量重置为 active 并清零"
        "重试计数，然后复用 run-now 的手动同步排队。单次最多重置 500 项"
        "（重复调用可分批处理）；只重置 error，active/not_found 与增量游标"
        "（document_id/ETag/Last-Modified/content_sha256）保持不变。"
        "组织隔离/不存在统一 404。先重置后排队：若数据源已暂停、创建者停用或"
        "已有同步进行中，重置仍保留，响应以 queued=false 如实表达未排队；"
        "审计 connector_failed_items_retry 只记录组织/数据源/操作者/重置数量。"
    ),
    dependencies=[
        Depends(require_connector_enabled),
        Depends(require_scope("knowledge:write")),
        Depends(permission_required([PermissionType.MANAGE_KNOWLEDGE_BASE])),
    ],
)
async def retry_knowledge_source_failed_items(
    source_id: str,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    org_id = await require_organization(current_user, db)
    await require_org_admin(db, current_user, org_id)
    reset_count = await connector_service.retry_failed_items(db, org_id, source_id, current_user.id)
    queued = False
    if reset_count > 0:
        # 先重置再排队（已提交）：排队冲突不撤销重置，也不谎报已排队。
        try:
            await connector_service.queue_manual_sync(db, org_id, source_id)
            queued = True
        except ConflictError:
            queued = False
    return KnowledgeSourceRetryFailedResponse(reset_count=reset_count, queued=queued)

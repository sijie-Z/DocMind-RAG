"""组织级出站 Webhook 端点（批次四十）。

路径：``/api/v1/organizations/{organization_id}/outbound-webhooks[/{id}]``
（由 ``organization_settings`` 主 router 以 ``/{organization_id}`` 前缀挂载）。

门控：``OUTBOUND_WEBHOOKS_ENABLED=false``（默认）→ 整个子路由 404，且**先于
请求体校验**（router 级依赖；与 SCIM 令牌管理同口径）。鉴权：组织管理员 +
VIEW/UPDATE_ORGANIZATION；跨组织非成员 404（不泄露组织存在性）。响应/审计
不含 secret；secret 只在创建/轮换响应出现一次。
"""

from __future__ import annotations

import json

from fastapi import APIRouter, Depends, Request
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.database import get_db
from app.core.security import (
    get_bound_api_key_org_id,
    get_current_user,
    is_org_admin,
    is_platform_admin,
    require_scope,
)
from app.exceptions import (
    AuthorizationError,
    ConflictError,
    NotFoundError,
    ServiceUnavailableError,
    UnprocessableEntityError,
)
from app.models.organization import Organization, user_organization
from app.models.rbac import PermissionType
from app.models.user import User
from app.schemas.outbound_webhook import (
    OutboundWebhookCreate,
    OutboundWebhookCreated,
    OutboundWebhookDeliveryItem,
    OutboundWebhookDeliveryList,
    OutboundWebhookItem,
    OutboundWebhookList,
    OutboundWebhookRedeliverResult,
    OutboundWebhookRotated,
    OutboundWebhookTestResult,
    OutboundWebhookUpdate,
)
from app.services import outbound_webhook_service as outbound
from app.services.audit_service import audit_service
from app.services.permission_service import permission_service
from app.services.webhook_service import WebhookEncryptionError

OUTBOUND_WEBHOOK_AUDIT_TARGET = "outbound_webhook"
OUTBOUND_WEBHOOK_CREATE_ACTION = "outbound_webhook_create"
OUTBOUND_WEBHOOK_UPDATE_ACTION = "outbound_webhook_update"
OUTBOUND_WEBHOOK_DELETE_ACTION = "outbound_webhook_delete"
OUTBOUND_WEBHOOK_ROTATE_ACTION = "outbound_webhook_rotate_secret"
OUTBOUND_WEBHOOK_TEST_ACTION = "outbound_webhook_test"
OUTBOUND_WEBHOOK_REDELIVER_ACTION = "outbound_webhook_redeliver"

# ── 出站 Webhook（批次四十）───────────────────────────────────────────
# 路径：/api/v1/organizations/{organization_id}/outbound-webhooks[/{id}]
# 门控：OUTBOUND_WEBHOOKS_ENABLED=false（默认）→ 整个子路由 404（含请求体
# 非法时也先 404）。鉴权：组织管理员 + VIEW/UPDATE_ORGANIZATION；跨组织非成员
# 404（不泄露组织存在性）。响应/审计不含 secret；secret 只在创建/轮换出现一次。


def _outbound_webhooks_enabled() -> bool:
    return bool(getattr(settings, "OUTBOUND_WEBHOOKS_ENABLED", False))


def _require_outbound_webhooks_enabled() -> None:
    """全局关闭时按 404 处理（与 SCIM 令牌管理同口径）。"""
    if not _outbound_webhooks_enabled():
        raise NotFoundError("出站 Webhook 未启用")


async def _require_outbound_webhooks_enabled_dep() -> None:
    _require_outbound_webhooks_enabled()


async def _ensure_outbound_admin(
    db: AsyncSession,
    current_user: User,
    organization_id: int,
    *,
    permission: PermissionType,
) -> None:
    """组织管理员 + 指定组织权限；跨组织非成员 404，成员非管理员 403。"""
    _require_outbound_webhooks_enabled()
    org = await db.get(Organization, organization_id)
    if org is None:
        raise NotFoundError("组织不存在")
    # 批次八十 H02：绑定 key 的租户边界先于超管旁路。
    bound_key_org_id = get_bound_api_key_org_id(current_user)
    if bound_key_org_id is not None and organization_id != bound_key_org_id:
        raise NotFoundError("组织不存在")
    if is_platform_admin(current_user):
        return
    is_member = current_user.organization_id == organization_id
    if not is_member:
        membership = await db.execute(
            select(user_organization.c.user_id).where(
                user_organization.c.user_id == current_user.id,
                user_organization.c.organization_id == organization_id,
            )
        )
        is_member = membership.scalar_one_or_none() is not None
    if not is_member:
        raise NotFoundError("组织不存在")
    if not await is_org_admin(db, current_user, organization_id):
        raise AuthorizationError("需要组织管理员权限")
    permissions = await permission_service.get_user_permissions(db, current_user, organization_id)
    if permission.value not in permissions:
        raise AuthorizationError("缺少组织权限")


def _outbound_item(
    endpoint,
    latest: dict[int, tuple[str, object]],
) -> OutboundWebhookItem:
    """端点行 → 列表/创建响应项（永不含 secret/密文）。"""
    status, created_at = latest.get(int(endpoint.id), (None, None))
    return OutboundWebhookItem(
        id=endpoint.id,
        organization_id=endpoint.org_id,
        name=endpoint.name,
        url=endpoint.url,
        events=outbound.parse_events(endpoint.events),
        enabled=bool(endpoint.enabled),
        created_by=endpoint.created_by,
        created_at=endpoint.created_at,
        updated_at=endpoint.updated_at,
        last_delivery_status=status,
        last_delivery_at=created_at,
    )


def _raise_outbound_error(exc: outbound.OutboundWebhookError) -> None:
    if isinstance(exc, outbound.OutboundWebhookNotFoundError):
        raise NotFoundError("出站 Webhook 不存在") from exc
    if isinstance(exc, outbound.OutboundWebhookConflictError):
        raise ConflictError(str(exc), detail=exc.code) from exc
    raise UnprocessableEntityError("出站 Webhook 配置非法", detail=exc.code) from exc


def _delivery_item(delivery) -> OutboundWebhookDeliveryItem:
    """投递行 → 安全摘要（payload/secret/URL 不在响应模型内）。"""
    return OutboundWebhookDeliveryItem(
        id=delivery.id,
        event_type=delivery.event_type,
        status=delivery.status,
        attempts=int(delivery.attempts or 0),
        last_response_code=delivery.last_response_code,
        last_error=outbound.safe_delivery_error(delivery.last_error),
        created_at=delivery.created_at,
        next_attempt_at=delivery.next_attempt_at,
        completed_at=outbound.delivery_completed_at(delivery),
    )


router = APIRouter(
    dependencies=[
        Depends(_require_outbound_webhooks_enabled_dep),
        # 批次六十四 / H-01：出站 Webhook 端点持有一次性 secret，属凭证铸造面。
        Depends(require_scope("credentials:manage")),
    ]
)


@router.get(
    "/outbound-webhooks",
    response_model=OutboundWebhookList,
    summary="列出组织出站 Webhook（管理员；不含 secret）",
)
async def list_outbound_webhooks(
    organization_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    await _ensure_outbound_admin(
        db, current_user, organization_id, permission=PermissionType.VIEW_ORGANIZATION
    )
    endpoints = await outbound.list_endpoints(db, organization_id)
    latest = await outbound.latest_delivery_map(db, [endpoint.id for endpoint in endpoints])
    return OutboundWebhookList(items=[_outbound_item(endpoint, latest) for endpoint in endpoints])


@router.post(
    "/outbound-webhooks",
    response_model=OutboundWebhookCreated,
    status_code=201,
    summary="创建组织出站 Webhook（管理员；secret 只返回一次）",
)
async def create_outbound_webhook(
    organization_id: int,
    payload: OutboundWebhookCreate,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    await _ensure_outbound_admin(
        db, current_user, organization_id, permission=PermissionType.UPDATE_ORGANIZATION
    )
    try:
        endpoint, secret = await outbound.create_endpoint(
            db,
            organization_id,
            name=payload.name,
            url=payload.url,
            events=payload.events,
            enabled=payload.enabled,
            created_by=current_user.id,
        )
    except WebhookEncryptionError as exc:
        raise ServiceUnavailableError(
            "出站 Webhook 加密密钥未配置", error_code="OUTBOUND_WEBHOOK_MISCONFIGURED"
        ) from exc
    except outbound.OutboundWebhookError as exc:
        _raise_outbound_error(exc)
    detail = {
        "organization_id": organization_id,
        "name": endpoint.name,
        "events": outbound.parse_events(endpoint.events),
        "enabled": bool(endpoint.enabled),
    }
    await audit_service.log_activity(
        user_id=current_user.id,
        action=OUTBOUND_WEBHOOK_CREATE_ACTION,
        target_type=OUTBOUND_WEBHOOK_AUDIT_TARGET,
        target_id=str(endpoint.id),
        detail=json.dumps(detail, ensure_ascii=False),
        request=request,
        db=db,
    )
    item = _outbound_item(endpoint, {})
    return OutboundWebhookCreated(**item.model_dump(), secret=secret)


@router.patch(
    "/outbound-webhooks/{endpoint_id}",
    response_model=OutboundWebhookItem,
    summary="更新组织出站 Webhook（管理员，审计）",
)
async def update_outbound_webhook(
    organization_id: int,
    endpoint_id: int,
    payload: OutboundWebhookUpdate,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    await _ensure_outbound_admin(
        db, current_user, organization_id, permission=PermissionType.UPDATE_ORGANIZATION
    )
    updates = payload.model_dump(exclude_unset=True)
    try:
        endpoint = await outbound.update_endpoint(
            db,
            organization_id,
            endpoint_id,
            name=updates.get("name"),
            url=updates.get("url"),
            events=updates.get("events"),
            enabled=updates.get("enabled"),
        )
    except WebhookEncryptionError as exc:
        raise ServiceUnavailableError(
            "出站 Webhook 加密密钥未配置", error_code="OUTBOUND_WEBHOOK_MISCONFIGURED"
        ) from exc
    except outbound.OutboundWebhookError as exc:
        _raise_outbound_error(exc)
    latest = await outbound.latest_delivery_map(db, [endpoint.id])
    await audit_service.log_activity(
        user_id=current_user.id,
        action=OUTBOUND_WEBHOOK_UPDATE_ACTION,
        target_type=OUTBOUND_WEBHOOK_AUDIT_TARGET,
        target_id=str(endpoint.id),
        detail=json.dumps(
            {"organization_id": organization_id, "updated_fields": sorted(updates)},
            ensure_ascii=False,
        ),
        request=request,
        db=db,
    )
    return _outbound_item(endpoint, latest)


@router.delete(
    "/outbound-webhooks/{endpoint_id}",
    response_model=dict,
    summary="删除组织出站 Webhook（管理员，审计）",
)
async def delete_outbound_webhook(
    organization_id: int,
    endpoint_id: int,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    await _ensure_outbound_admin(
        db, current_user, organization_id, permission=PermissionType.UPDATE_ORGANIZATION
    )
    try:
        endpoint = await outbound.get_endpoint_or_404(db, organization_id, endpoint_id)
        name = endpoint.name
        endpoint_id_value = endpoint.id
        await outbound.delete_endpoint(db, organization_id, endpoint_id)
    except outbound.OutboundWebhookError as exc:
        _raise_outbound_error(exc)
    await audit_service.log_activity(
        user_id=current_user.id,
        action=OUTBOUND_WEBHOOK_DELETE_ACTION,
        target_type=OUTBOUND_WEBHOOK_AUDIT_TARGET,
        target_id=str(endpoint_id_value),
        detail=json.dumps({"organization_id": organization_id, "name": name}, ensure_ascii=False),
        request=request,
        db=db,
    )
    return {"success": True, "message": "出站 Webhook 已删除"}


@router.post(
    "/outbound-webhooks/{endpoint_id}/rotate-secret",
    response_model=OutboundWebhookRotated,
    summary="轮换出站 Webhook secret（管理员；新 secret 只返回一次）",
)
async def rotate_outbound_webhook_secret(
    organization_id: int,
    endpoint_id: int,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    await _ensure_outbound_admin(
        db, current_user, organization_id, permission=PermissionType.UPDATE_ORGANIZATION
    )
    try:
        endpoint, secret = await outbound.rotate_endpoint_secret(db, organization_id, endpoint_id)
    except WebhookEncryptionError as exc:
        raise ServiceUnavailableError(
            "出站 Webhook 加密密钥未配置", error_code="OUTBOUND_WEBHOOK_MISCONFIGURED"
        ) from exc
    except outbound.OutboundWebhookError as exc:
        _raise_outbound_error(exc)
    await audit_service.log_activity(
        user_id=current_user.id,
        action=OUTBOUND_WEBHOOK_ROTATE_ACTION,
        target_type=OUTBOUND_WEBHOOK_AUDIT_TARGET,
        target_id=str(endpoint.id),
        detail=json.dumps(
            {"organization_id": organization_id, "name": endpoint.name}, ensure_ascii=False
        ),
        request=request,
        db=db,
    )
    return OutboundWebhookRotated(
        id=endpoint.id,
        organization_id=endpoint.org_id,
        name=endpoint.name,
        secret=secret,
    )


@router.post(
    "/outbound-webhooks/{endpoint_id}/test",
    response_model=OutboundWebhookTestResult,
    summary="同步测试发送（管理员；完整 SSRF 校验，不入重试队列）",
)
async def test_outbound_webhook(
    organization_id: int,
    endpoint_id: int,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    await _ensure_outbound_admin(
        db, current_user, organization_id, permission=PermissionType.UPDATE_ORGANIZATION
    )
    try:
        outcome = await outbound.test_endpoint_delivery(db, organization_id, endpoint_id)
    except WebhookEncryptionError as exc:
        raise ServiceUnavailableError(
            "出站 Webhook 加密密钥未配置", error_code="OUTBOUND_WEBHOOK_MISCONFIGURED"
        ) from exc
    except outbound.OutboundWebhookError as exc:
        _raise_outbound_error(exc)
    if outcome.error in {"invalid_url", "invalid_scheme", "url_too_long", "blocked_url"}:
        # 安全校验失败：明确 422，绝不对被拒目标发起请求。
        raise UnprocessableEntityError("URL 未通过安全校验", detail=outcome.error)
    await audit_service.log_activity(
        user_id=current_user.id,
        action=OUTBOUND_WEBHOOK_TEST_ACTION,
        target_type=OUTBOUND_WEBHOOK_AUDIT_TARGET,
        target_id=str(endpoint_id),
        detail=json.dumps(
            {
                "organization_id": organization_id,
                "success": outcome.success,
                "status_code": outcome.status_code,
                "latency_ms": outcome.latency_ms,
            },
            ensure_ascii=False,
        ),
        request=request,
        db=db,
    )
    return OutboundWebhookTestResult(
        success=outcome.success,
        status_code=outcome.status_code,
        latency_ms=outcome.latency_ms,
        error=outcome.error,
    )


@router.get(
    "/outbound-webhooks/{endpoint_id}/deliveries",
    response_model=OutboundWebhookDeliveryList,
    summary="列出端点最近投递（管理员；不含 payload/secret/URL）",
)
async def list_outbound_webhook_deliveries(
    organization_id: int,
    endpoint_id: int,
    limit: int = outbound.DEFAULT_DELIVERY_LIST_LIMIT,
    status: str | None = None,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    await _ensure_outbound_admin(
        db, current_user, organization_id, permission=PermissionType.VIEW_ORGANIZATION
    )
    try:
        deliveries = await outbound.list_deliveries(
            db, organization_id, endpoint_id, limit=limit, status=status
        )
    except outbound.OutboundWebhookError as exc:
        _raise_outbound_error(exc)
    return OutboundWebhookDeliveryList(items=[_delivery_item(delivery) for delivery in deliveries])


@router.post(
    "/outbound-webhooks/{endpoint_id}/deliveries/{delivery_id}/redeliver",
    response_model=OutboundWebhookRedeliverResult,
    summary="手动重发失败/终止投递（管理员，审计；原记录不变）",
)
async def redeliver_outbound_webhook_delivery(
    organization_id: int,
    endpoint_id: int,
    delivery_id: int,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    await _ensure_outbound_admin(
        db, current_user, organization_id, permission=PermissionType.UPDATE_ORGANIZATION
    )
    try:
        clone = await outbound.redeliver_delivery(db, organization_id, endpoint_id, delivery_id)
    except outbound.OutboundWebhookError as exc:
        _raise_outbound_error(exc)
    await audit_service.log_activity(
        user_id=current_user.id,
        action=OUTBOUND_WEBHOOK_REDELIVER_ACTION,
        target_type=OUTBOUND_WEBHOOK_AUDIT_TARGET,
        target_id=str(endpoint_id),
        detail=json.dumps(
            {
                "organization_id": organization_id,
                "endpoint_id": endpoint_id,
                "delivery_id": delivery_id,
                "new_delivery_id": clone.id,
                "event_type": clone.event_type,
            },
            ensure_ascii=False,
        ),
        request=request,
        db=db,
    )
    return OutboundWebhookRedeliverResult(id=clone.id, status=clone.status)

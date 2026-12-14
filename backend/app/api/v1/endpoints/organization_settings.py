"""组织设置（B4 / D5）：生效值查询、管理端更新与审计读取。

鉴权口径（W0-1 / ADR-001 D3）：
- GET（生效值）：组织成员即可读——普通成员的聊天隐私开关需要知道组织策略；
- PUT / 审计读取：仅**本组织**管理员（``user_organization_role_association``
  中的 OrgAdmin 角色）或平台超管（显式 ``is_superuser``）；
- 非超管一律要求目标组织 = 当前组织或 ``user_organization`` 成员关系，
  跨组织 403（不泄露存在性之外的信息）；
- 所有写入都通过 ``audit_service`` 落 ``user_activity_logs``（action =
  update_organization_settings，target_type = organization_settings）。
- 批次二十五：``/{organization_id}/scim/tokens`` 组织管理员令牌管理；
  ``SCIM_ENABLED=false`` 时整个子路由 404，列表/创建/撤销绝不返回明文或哈希。
"""

import json

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel, EmailStr, Field, field_validator
from sqlalchemy import desc, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1.endpoints.outbound_webhooks import router as outbound_webhooks_router
from app.core.config import settings
from app.core.database import get_db
from app.core.security import (
    get_bound_api_key_org_id,
    get_current_user,
    is_org_admin,
    is_platform_admin,
    require_org_admin,
    require_scope,
)
from app.core.time_utils import utcnow
from app.exceptions import (
    AuthorizationError,
    NotFoundError,
    ServiceUnavailableError,
    UnprocessableEntityError,
    ValidationError,
)
from app.models.budget_alert import BudgetAlert
from app.models.notification_outbox import NotificationOutbox
from app.models.organization import Organization, user_organization
from app.models.rbac import PermissionType
from app.models.sso import OrganizationSsoDomain
from app.models.user import User
from app.models.user_audit import UserActivityLog
from app.schemas.organization_settings import (
    BudgetAlertItem,
    BudgetAlertListResponse,
    OrganizationSettingsAuditItem,
    OrganizationSettingsAuditResponse,
    OrganizationSettingsResponse,
    OrganizationSettingsUpdate,
)
from app.schemas.scim import (
    ScimSettingsResponse,
    ScimSettingsUpdate,
    ScimTokenCreate,
    ScimTokenCreated,
    ScimTokenItem,
    ScimTokenList,
    ScimTokenRevoked,
)
from app.schemas.sso import SsoConfigResponse, SsoConfigUpdate, SsoDomainRequest
from app.services import (
    email_service,
    scim_service,
    scim_settings_service,
    sso_service,
    workspace_service,
)
from app.services.audit_service import audit_service
from app.services.organization_settings_service import (
    organization_settings_service,
)
from app.services.permission_service import permission_service

router = APIRouter()

AUDIT_ACTION = "update_organization_settings"
AUDIT_TARGET_TYPE = "organization_settings"


async def _ensure_membership(db: AsyncSession, current_user: User, organization_id: int) -> None:
    """超管旁路；其余用户必须是该组织成员（当前组织或成员关系）。

    批次八十 H02：绑定 API Key 的租户边界先于超管旁路——即使 owner 是平台
    超管，绑定 A 的 key 也不能管理 B 的 SSO/SMTP/SCIM 设置。
    """
    bound_key_org_id = get_bound_api_key_org_id(current_user)
    if bound_key_org_id is not None and organization_id != bound_key_org_id:
        raise AuthorizationError("无权访问该组织的设置")
    if getattr(current_user, "is_superuser", False):
        return
    # 与 core.security 共用严格 bound-key 识别，MagicMock 不得触发硬绑定；
    # JWT/unbound key 继续走原多组织成员语义。
    if current_user.organization_id == organization_id:
        return
    membership = await db.execute(
        select(user_organization.c.user_id).where(
            user_organization.c.user_id == current_user.id,
            user_organization.c.organization_id == organization_id,
        )
    )
    if membership.scalar_one_or_none() is None:
        raise AuthorizationError("无权访问该组织的设置")


async def _ensure_org_admin(db: AsyncSession, current_user: User, organization_id: int) -> None:
    """要求调用者是**该组织**的管理员（超管旁路）；users.role 不参与判定。"""
    await require_org_admin(db, current_user, organization_id)


async def _ensure_membership_or_404(
    db: AsyncSession, current_user: User, organization_id: int
) -> None:
    """批次六十一：跨组织访问按「组织不存在」处理（404），不做组织枚举 oracle。

    与 ``_ensure_membership``（403）分开：审计/告警历史等跨租户读路径使用
    404 语义；成员但非管理员仍由后续 ``_ensure_org_admin`` 返回 403。
    """
    bound_key_org_id = get_bound_api_key_org_id(current_user)
    if bound_key_org_id is not None and organization_id != bound_key_org_id:
        raise NotFoundError("组织不存在")
    if getattr(current_user, "is_superuser", False):
        return
    if current_user.organization_id == organization_id:
        return
    membership = await db.execute(
        select(user_organization.c.user_id).where(
            user_organization.c.user_id == current_user.id,
            user_organization.c.organization_id == organization_id,
        )
    )
    if membership.scalar_one_or_none() is None:
        raise NotFoundError("组织不存在")


async def _org_or_404(db: AsyncSession, organization_id: int) -> Organization:
    org = await db.get(Organization, organization_id)
    if org is None:
        raise NotFoundError("组织不存在")
    return org


async def _build_response(db: AsyncSession, organization_id: int) -> OrganizationSettingsResponse:
    settings_map = await organization_settings_service.get_effective_settings(db, organization_id)
    summary = await organization_settings_service.get_monthly_usage_summary(db, organization_id)
    token_quota = settings_map["monthly_token_quota"]["value"]
    cost_quota = settings_map["monthly_cost_quota_usd"]["value"]
    workspace_usage = (await workspace_service.get_usage(db, organization_id=organization_id))[
        "organization"
    ]
    return OrganizationSettingsResponse(
        organization_id=organization_id,
        settings=settings_map,
        usage={
            "month_tokens": summary.tokens,
            "monthly_token_quota": token_quota,
            "month_cost_usd": float(summary.cost_usd),
            "monthly_cost_quota_usd": cost_quota,
            "token_usage_percent": organization_settings_service.usage_percent(
                summary.tokens, token_quota
            ),
            "cost_usage_percent": organization_settings_service.usage_percent(
                summary.cost_usd, cost_quota
            ),
            "budget_warning_thresholds": settings_map["budget_warning_thresholds"]["value"],
            "budget_alert_enabled": bool(
                settings_map["budget_alert_enabled"]["value"] is not False
            ),
            "workspace": workspace_usage,
        },
    )


@router.get(
    "/{organization_id}/settings",
    response_model=OrganizationSettingsResponse,
    summary="获取组织生效设置（成员可读）",
)
async def get_organization_settings(
    organization_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    await _ensure_membership(db, current_user, organization_id)
    await _org_or_404(db, organization_id)
    return await _build_response(db, organization_id)


@router.put(
    "/{organization_id}/settings",
    response_model=OrganizationSettingsResponse,
    summary="更新组织设置（管理员，审计）",
)
async def update_organization_settings(
    organization_id: int,
    payload: OrganizationSettingsUpdate,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    await _ensure_org_admin(db, current_user, organization_id)
    await _ensure_membership(db, current_user, organization_id)
    await _org_or_404(db, organization_id)

    updates = payload.model_dump(exclude_unset=True)
    _, changes = await organization_settings_service.update_settings(db, organization_id, updates)

    if changes:
        await audit_service.log_activity(
            user_id=current_user.id,
            action=AUDIT_ACTION,
            target_type=AUDIT_TARGET_TYPE,
            target_id=str(organization_id),
            detail=json.dumps(changes, ensure_ascii=False, default=str),
            request=request,
            db=db,
        )

    return await _build_response(db, organization_id)


@router.get(
    "/{organization_id}/settings/audit",
    response_model=OrganizationSettingsAuditResponse,
    summary="组织设置变更审计（管理员）",
)
async def get_organization_settings_audit(
    organization_id: int,
    limit: int = 50,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    await _ensure_org_admin(db, current_user, organization_id)
    await _ensure_membership(db, current_user, organization_id)
    await _org_or_404(db, organization_id)

    stmt = (
        select(UserActivityLog, User.username)
        .outerjoin(User, User.id == UserActivityLog.user_id)
        .where(
            UserActivityLog.action == AUDIT_ACTION,
            UserActivityLog.target_type == AUDIT_TARGET_TYPE,
            UserActivityLog.target_id == str(organization_id),
        )
        .order_by(desc(UserActivityLog.id))
        .limit(max(1, min(int(limit), 200)))
    )
    rows = (await db.execute(stmt)).all()
    items = [
        OrganizationSettingsAuditItem(
            id=log.id,
            user_id=log.user_id,
            username=username,
            action=log.action,
            target_type=log.target_type,
            target_id=log.target_id,
            detail=log.detail,
            created_at=log.created_at,
        )
        for log, username in rows
    ]
    return OrganizationSettingsAuditResponse(items=items)


@router.get(
    "/{organization_id}/settings/budget-alerts",
    response_model=BudgetAlertListResponse,
    summary="组织预算告警历史（管理员；只含聚合值）",
)
async def get_organization_budget_alerts(
    organization_id: int,
    period: str | None = Query(None, pattern=r"^\d{4}-(0[1-9]|1[0-2])$"),
    limit: int = 50,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """按周期/阈值去重的告警历史；响应绝不含 prompt、内容或明细。"""
    # 批次六十一：跨组织读按 404（非成员不得探测组织存在性）；成员非管理员 403。
    await _ensure_membership_or_404(db, current_user, organization_id)
    await _ensure_org_admin(db, current_user, organization_id)
    await _org_or_404(db, organization_id)

    stmt = select(BudgetAlert).where(BudgetAlert.organization_id == organization_id)
    if period is not None:
        stmt = stmt.where(BudgetAlert.period == period)
    stmt = stmt.order_by(desc(BudgetAlert.id)).limit(max(1, min(int(limit), 200)))
    rows = (await db.execute(stmt)).scalars().all()
    return BudgetAlertListResponse(
        items=[
            BudgetAlertItem(
                id=row.id,
                period=row.period,
                threshold=row.threshold,
                kind=row.kind,
                status=row.status,
                used_value=(float(row.used_value) if row.used_value is not None else None),
                quota_value=(float(row.quota_value) if row.quota_value is not None else None),
                created_at=row.created_at,
            )
            for row in rows
        ]
    )


# ── 企业 SSO（批次十九）：管理 CRUD + 域名 ────────────────────────────
# 路径：/api/v1/organizations/{organization_id}/sso[/domains]
# 鉴权：仅本组织管理员或平台超管；secret 写-only（响应只有 client_secret_set）。
# 审计：所有写入落 user_activity_logs；detail 绝不包含 secret/密文。

SSO_AUDIT_TARGET = "organization_sso"
SSO_CONFIG_AUDIT_ACTION = "update_organization_sso"
SSO_DELETE_AUDIT_ACTION = "delete_organization_sso"
SSO_DOMAIN_AUDIT_ACTION = "update_organization_sso_domains"


def _require_sso_enabled() -> None:
    """全局关闭时管理面 503（公开面 404），绝不接受 secret 写入。"""
    if not sso_service.is_enabled():
        raise ServiceUnavailableError(
            "企业 SSO 未启用",
            error_code="SSO_DISABLED",
        )


def _raise_sso_error(exc: sso_service.SsoError) -> None:
    """把 SSO 领域错误映射为统一错误信封（secret/外部响应不进入 detail）。"""
    if isinstance(exc, (sso_service.SsoNotFoundError, sso_service.NotFoundDomainError)):
        raise NotFoundError("SSO 配置不存在") from exc
    if isinstance(exc, sso_service.SsoValidationError):
        raise ValidationError("SSO 配置非法", detail=exc.code) from exc
    if isinstance(exc, sso_service.SsoConfigError):
        raise ServiceUnavailableError(
            "企业 SSO 未正确配置",
            error_code="SSO_MISCONFIGURED",
            detail=exc.code,
        ) from exc
    raise ServiceUnavailableError(
        "企业 SSO 暂不可用", error_code="SSO_UNAVAILABLE", detail=exc.code
    ) from exc


async def _sso_response(db: AsyncSession, organization_id: int) -> SsoConfigResponse:
    config = await sso_service.get_config_optional(db, organization_id)
    if config is None:
        return SsoConfigResponse(organization_id=organization_id, configured=False)
    # 重新加载关联，避免同事务内新增域名后 relationship 仍是旧快照。
    await db.refresh(config, attribute_names=["domains"])
    return SsoConfigResponse(
        organization_id=organization_id,
        configured=True,
        issuer=config.issuer,
        client_id=config.client_id,
        client_secret_set=bool(config.secret_ciphertext),
        enabled=bool(config.enabled),
        domains=sorted(domain.domain for domain in config.domains),
        role_claim=config.role_claim or "groups",
        group_role_mapping=sso_service.parse_group_role_mapping(config.group_role_mapping),
        logout_enabled=bool(config.logout_enabled),
        updated_at=config.updated_at,
    )


async def _replace_domains(db: AsyncSession, config, domains: list[str]) -> list[str]:
    """全量替换域名；跨配置冲突即 400（全局唯一）。"""
    desired: list[str] = []
    for raw in domains:
        normalized = sso_service.normalize_domain(raw)
        if normalized not in desired:
            desired.append(normalized)

    current_rows = (
        (
            await db.execute(
                select(OrganizationSsoDomain).where(OrganizationSsoDomain.config_id == config.id)
            )
        )
        .scalars()
        .all()
    )
    current = {row.domain: row for row in current_rows}
    for domain, row in current.items():
        if domain not in desired:
            await db.delete(row)
    for domain in desired:
        if domain in current:
            continue
        elsewhere = (
            await db.execute(
                select(OrganizationSsoDomain.id).where(
                    OrganizationSsoDomain.domain == domain,
                    OrganizationSsoDomain.config_id != config.id,
                )
            )
        ).scalar_one_or_none()
        if elsewhere is not None:
            raise sso_service.SsoValidationError("domain_conflict")
        db.add(OrganizationSsoDomain(config_id=config.id, domain=domain))
    try:
        await db.flush()
    except IntegrityError as exc:
        # 并发/竞态下的唯一约束冲突：统一映射 400，不冒泡成 500。
        raise sso_service.SsoValidationError("domain_conflict") from exc
    return desired


@router.get(
    "/{organization_id}/sso",
    response_model=SsoConfigResponse,
    summary="获取组织 SSO 配置（管理员；secret 掩码）",
)
async def get_organization_sso(
    organization_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    # 先做 RBAC/成员/组织存在性校验（全局关闭也不得向非管理员泄露配置态）。
    await _ensure_org_admin(db, current_user, organization_id)
    await _ensure_membership(db, current_user, organization_id)
    await _org_or_404(db, organization_id)
    # 全局关闭时读取返回禁用态（200），不回显任何已存配置；写操作仍 503。
    if not sso_service.is_enabled():
        return SsoConfigResponse(organization_id=organization_id, available=False, configured=False)
    return await _sso_response(db, organization_id)


@router.put(
    "/{organization_id}/sso",
    response_model=SsoConfigResponse,
    summary="创建/更新组织 SSO 配置（管理员，审计）",
    dependencies=[Depends(require_scope("credentials:manage"))],
)
async def update_organization_sso(
    organization_id: int,
    payload: SsoConfigUpdate,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    _require_sso_enabled()
    await _ensure_org_admin(db, current_user, organization_id)
    await _ensure_membership(db, current_user, organization_id)
    await _org_or_404(db, organization_id)

    try:
        config = await sso_service.upsert_config(
            db,
            organization_id,
            issuer=payload.issuer,
            client_id=payload.client_id,
            client_secret=payload.client_secret,
            enabled=payload.enabled,
            role_claim=payload.role_claim,
            group_role_mapping=payload.group_role_mapping,
            logout_enabled=payload.logout_enabled,
        )
        domains = None
        if payload.domains is not None:
            domains = await _replace_domains(db, config, payload.domains)
    except sso_service.SsoError as exc:
        await db.rollback()
        _raise_sso_error(exc)

    # commit 后 ORM 属性会过期（async 下再访问需 await refresh），先固化审计 detail。
    detail = {
        "issuer": config.issuer,
        "client_id": config.client_id,
        "enabled": bool(config.enabled),
        "secret_set": bool(config.secret_ciphertext),
        "domains": domains,
        "role_claim": config.role_claim or "groups",
        "group_role_mapping": sso_service.parse_group_role_mapping(config.group_role_mapping),
        "logout_enabled": bool(config.logout_enabled),
    }
    await db.commit()
    await audit_service.log_activity(
        user_id=current_user.id,
        action=SSO_CONFIG_AUDIT_ACTION,
        target_type=SSO_AUDIT_TARGET,
        target_id=str(organization_id),
        detail=json.dumps(detail, ensure_ascii=False),
        request=request,
        db=db,
    )
    return await _sso_response(db, organization_id)


@router.delete(
    "/{organization_id}/sso",
    response_model=dict,
    summary="删除组织 SSO 配置（管理员，审计）",
    dependencies=[Depends(require_scope("credentials:manage"))],
)
async def delete_organization_sso(
    organization_id: int,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    _require_sso_enabled()
    await _ensure_org_admin(db, current_user, organization_id)
    await _ensure_membership(db, current_user, organization_id)
    await _org_or_404(db, organization_id)

    config = await sso_service.get_config_optional(db, organization_id)
    if config is None:
        raise NotFoundError("SSO 配置不存在")
    await db.delete(config)
    await db.commit()
    await audit_service.log_activity(
        user_id=current_user.id,
        action=SSO_DELETE_AUDIT_ACTION,
        target_type=SSO_AUDIT_TARGET,
        target_id=str(organization_id),
        detail="删除组织 SSO 配置（域名与身份绑定级联清理）",
        request=request,
        db=db,
    )
    return {"success": True, "message": "SSO 配置已删除"}


@router.post(
    "/{organization_id}/sso/domains",
    response_model=SsoConfigResponse,
    summary="新增 JIT 允许域名（管理员，审计）",
    dependencies=[Depends(require_scope("credentials:manage"))],
)
async def add_organization_sso_domain(
    organization_id: int,
    payload: SsoDomainRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    _require_sso_enabled()
    await _ensure_org_admin(db, current_user, organization_id)
    await _ensure_membership(db, current_user, organization_id)
    await _org_or_404(db, organization_id)

    try:
        config = await sso_service.get_config_optional(db, organization_id)
        if config is None:
            raise sso_service.SsoNotFoundError()
        domain = await sso_service.add_domain(db, config, payload.domain)
    except sso_service.SsoError as exc:
        await db.rollback()
        _raise_sso_error(exc)
    await db.commit()
    await audit_service.log_activity(
        user_id=current_user.id,
        action=SSO_DOMAIN_AUDIT_ACTION,
        target_type=SSO_AUDIT_TARGET,
        target_id=str(organization_id),
        detail=json.dumps({"added": domain}, ensure_ascii=False),
        request=request,
        db=db,
    )
    return await _sso_response(db, organization_id)


@router.delete(
    "/{organization_id}/sso/domains/{domain}",
    response_model=SsoConfigResponse,
    summary="删除 JIT 允许域名（管理员，审计）",
    dependencies=[Depends(require_scope("credentials:manage"))],
)
async def remove_organization_sso_domain(
    organization_id: int,
    domain: str,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    _require_sso_enabled()
    await _ensure_org_admin(db, current_user, organization_id)
    await _ensure_membership(db, current_user, organization_id)
    await _org_or_404(db, organization_id)

    try:
        config = await sso_service.get_config_optional(db, organization_id)
        if config is None:
            raise sso_service.SsoNotFoundError()
        await sso_service.remove_domain(db, config, domain)
    except sso_service.SsoError as exc:
        await db.rollback()
        _raise_sso_error(exc)
    await db.commit()
    await audit_service.log_activity(
        user_id=current_user.id,
        action=SSO_DOMAIN_AUDIT_ACTION,
        target_type=SSO_AUDIT_TARGET,
        target_id=str(organization_id),
        detail=json.dumps({"removed": domain}, ensure_ascii=False),
        request=request,
        db=db,
    )
    return await _sso_response(db, organization_id)


# ── SCIM 2.0 组织令牌管理（批次二十五）────────────────────────────────
# 路径：/api/v1/organizations/{organization_id}/scim/tokens[/{token_id}]
# 门控：SCIM_ENABLED=false → 整个子路由 404（含请求体非法时也先 404）。
# 鉴权：本组织管理员 + UPDATE_ORGANIZATION；非成员跨组织一律 404（不泄露组织
# 存在性）。响应/审计不含明文令牌、哈希或 Authorization。

SCIM_TOKEN_AUDIT_TARGET = "scim_token"
SCIM_TOKEN_CREATE_ACTION = "scim_token_create"
SCIM_TOKEN_REVOKE_ACTION = "scim_token_revoke"


def _scim_enabled() -> bool:
    return bool(getattr(settings, "SCIM_ENABLED", False))


def _require_scim_enabled() -> None:
    """全局关闭时 SCIM 令牌管理按 404 处理（与 /scim/v2/* 同口径）。"""
    if not _scim_enabled():
        raise NotFoundError("SCIM 未启用")


async def _require_scim_enabled_dep() -> None:
    _require_scim_enabled()


async def _ensure_scim_admin(db: AsyncSession, current_user: User, organization_id: int) -> None:
    """组织管理员 + UPDATE_ORGANIZATION；跨组织非成员 404，成员非管理员 403。

    批次八十复审：bound-key 组织校验先于超管旁路（平台超管用绑定 A 的 key
    也不能管理 B 的 SCIM 令牌）。
    """
    _require_scim_enabled()
    org = await db.get(Organization, organization_id)
    if org is None:
        raise NotFoundError("组织不存在")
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
        # 跨组织：按「组织不存在」处理，避免成为组织枚举 oracle。
        raise NotFoundError("组织不存在")
    if not await is_org_admin(db, current_user, organization_id):
        raise AuthorizationError("需要组织管理员权限")
    permissions = await permission_service.get_user_permissions(db, current_user, organization_id)
    if PermissionType.UPDATE_ORGANIZATION.value not in permissions:
        raise AuthorizationError("缺少更新组织权限")


def _scim_token_item(token) -> ScimTokenItem:
    """令牌行 → 列表/创建响应项（永不含 token_hash / 明文）。"""
    return ScimTokenItem(
        id=token.id,
        name=token.name,
        token_prefix=token.token_prefix,
        created_at=token.created_at,
        last_used_at=token.last_used_at,
        revoked_at=token.revoked_at,
        created_by=token.created_by,
    )


scim_tokens_router = APIRouter(
    dependencies=[
        Depends(_require_scim_enabled_dep),
        Depends(require_scope("credentials:manage")),
    ]
)


@scim_tokens_router.get(
    "/tokens",
    response_model=ScimTokenList,
    summary="列出组织 SCIM 令牌（管理员；不含明文/哈希）",
)
async def list_scim_tokens(
    organization_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    await _ensure_scim_admin(db, current_user, organization_id)
    tokens = await scim_service.scim_token_service.list_tokens(db, organization_id)
    return ScimTokenList(items=[_scim_token_item(token) for token in tokens])


@scim_tokens_router.post(
    "/tokens",
    response_model=ScimTokenCreated,
    status_code=201,
    summary="创建组织 SCIM 令牌（管理员；明文只返回一次）",
)
async def create_scim_token(
    organization_id: int,
    payload: ScimTokenCreate,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    await _ensure_scim_admin(db, current_user, organization_id)
    try:
        token, plaintext = await scim_service.scim_token_service.create_token(
            db,
            organization_id=organization_id,
            created_by=current_user.id,
            name=payload.name,
        )
    except scim_service.ScimTokenValidationError as exc:
        await db.rollback()
        raise ValidationError(str(exc)) from exc
    await db.commit()
    await audit_service.log_activity(
        user_id=current_user.id,
        action=SCIM_TOKEN_CREATE_ACTION,
        target_type=SCIM_TOKEN_AUDIT_TARGET,
        target_id=str(token.id),
        detail=json.dumps(
            {"name": token.name, "organization_id": organization_id}, ensure_ascii=False
        ),
        request=request,
        db=db,
    )
    return ScimTokenCreated(token=plaintext, **_scim_token_item(token).model_dump())


@scim_tokens_router.delete(
    "/tokens/{token_id}",
    response_model=ScimTokenRevoked,
    summary="撤销组织 SCIM 令牌（管理员；立即失效）",
)
async def revoke_scim_token(
    organization_id: int,
    token_id: int,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    await _ensure_scim_admin(db, current_user, organization_id)
    token = await scim_service.scim_token_service.revoke_token(db, organization_id, token_id)
    if token is None:
        raise NotFoundError("SCIM 令牌不存在")
    await db.commit()
    await audit_service.log_activity(
        user_id=current_user.id,
        action=SCIM_TOKEN_REVOKE_ACTION,
        target_type=SCIM_TOKEN_AUDIT_TARGET,
        target_id=str(token.id),
        detail=json.dumps(
            {"name": token.name, "organization_id": organization_id}, ensure_ascii=False
        ),
        request=request,
        db=db,
    )
    return ScimTokenRevoked(success=True, message="令牌已撤销")


organization_settings_router = router
organization_settings_router.include_router(scim_tokens_router, prefix="/{organization_id}/scim")


# ── SCIM 2.0 组织设置：组→角色映射（批次三十七）──────────────────────
# 路径：/api/v1/organizations/{organization_id}/scim/settings
# 门控：SCIM_ENABLED=false → 404（中间件先拦，路由依赖再兜底）。
# 鉴权：组织管理员 + UPDATE_ORGANIZATION；跨组织非成员 404（不泄露存在性）。
# 语义：SCIM 映射非空时优先于 SSO 映射；空对象/None → 清空 SCIM 映射并回退
# SSO 映射；两者都空 → 只同步成员、不改角色。响应/审计不含映射内容。

SCIM_SETTINGS_AUDIT_TARGET = "scim_settings"
SCIM_SETTINGS_UPDATE_ACTION = "scim_settings_update"


def _scim_settings_response(organization_id: int, row) -> ScimSettingsResponse:
    raw = row.group_role_mapping if row is not None else None
    mapping = sso_service.parse_group_role_mapping(raw)
    return ScimSettingsResponse(
        organization_id=organization_id,
        group_role_mapping=mapping or None,
        updated_at=row.updated_at if row is not None else None,
        updated_by=row.updated_by if row is not None else None,
    )


scim_settings_router = APIRouter(dependencies=[Depends(_require_scim_enabled_dep)])


@scim_settings_router.get(
    "/settings",
    response_model=ScimSettingsResponse,
    summary="获取组织 SCIM 组→角色映射（管理员）",
)
async def get_scim_settings(
    organization_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    await _ensure_scim_admin(db, current_user, organization_id)
    row = await scim_settings_service.get_settings(db, organization_id)
    return _scim_settings_response(organization_id, row)


@scim_settings_router.put(
    "/settings",
    response_model=ScimSettingsResponse,
    summary="更新组织 SCIM 组→角色映射（管理员，审计）",
    dependencies=[Depends(require_scope("credentials:manage"))],
)
async def update_scim_settings(
    organization_id: int,
    payload: ScimSettingsUpdate,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    await _ensure_scim_admin(db, current_user, organization_id)
    try:
        row = await scim_settings_service.upsert_settings(
            db,
            organization_id,
            payload.group_role_mapping,
            updated_by=current_user.id,
        )
    except sso_service.SsoValidationError as exc:
        await db.rollback()
        raise UnprocessableEntityError("SCIM 组映射非法", detail=exc.code) from exc

    # commit 前固化响应与审计计数（映射内容不进审计，只记键数量）。
    response = _scim_settings_response(organization_id, row)
    key_count = len(response.group_role_mapping or {})
    await db.commit()
    await audit_service.log_activity(
        user_id=current_user.id,
        action=SCIM_SETTINGS_UPDATE_ACTION,
        target_type=SCIM_SETTINGS_AUDIT_TARGET,
        target_id=str(organization_id),
        detail=json.dumps(
            {
                "organization_id": organization_id,
                "operator_id": current_user.id,
                "mapping_key_count": key_count,
            },
            ensure_ascii=False,
        ),
        request=request,
        db=db,
    )
    return response


organization_settings_router.include_router(scim_settings_router, prefix="/{organization_id}/scim")


organization_settings_router.include_router(outbound_webhooks_router, prefix="/{organization_id}")


# ── 批次六十八：组织 SMTP / 邮件 outbox（管理员）────────────────────────


SMTP_AUDIT_ACTION = "update_smtp_settings"
SMTP_AUDIT_TARGET = "organization_smtp"


class SmtpSettingsUpdate(BaseModel):
    host: str = Field(min_length=1, max_length=255)
    port: int = Field(default=587, ge=1, le=65535)
    username: str | None = Field(default=None, max_length=255)
    # None = 保留既有密码；空字符串 = 清除密码（无认证中继）。
    password: str | None = Field(default=None, max_length=512)
    from_email: EmailStr
    from_name: str | None = Field(default=None, max_length=100)
    use_tls: bool = True

    @field_validator("from_email")
    @classmethod
    def validate_from_email_length(cls, v: EmailStr) -> EmailStr:
        if len(str(v)) > 255:
            raise ValueError("发件邮箱长度不能超过255位")
        return v

    @field_validator("host")
    @classmethod
    def validate_host(cls, v: str) -> str:
        value = v.strip()
        if any(ch in value for ch in "\r\n\t ") or not value:
            raise ValueError("SMTP 主机格式不正确")
        return value


class SmtpTestRequest(BaseModel):
    recipient: EmailStr | None = None

    @field_validator("recipient")
    @classmethod
    def validate_recipient_length(cls, v: EmailStr | None) -> EmailStr | None:
        if v is not None and len(str(v)) > 320:
            raise ValueError("收件邮箱长度不能超过320位")
        return v


def _smtp_view(org_id: int, config) -> dict:
    if config is None:
        return {
            "organization_id": org_id,
            "configured": False,
            "source": None,
            "host": "",
            "port": 587,
            "username": "",
            "from_email": "",
            "from_name": "",
            "use_tls": True,
            "password": "",
        }
    view = config.masked()
    view["organization_id"] = org_id
    return view


@router.get(
    "/{organization_id}/smtp",
    response_model=dict,
    summary="获取组织 SMTP 配置（管理员；密码仅掩码）",
)
async def get_organization_smtp(
    organization_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    await _ensure_org_admin(db, current_user, organization_id)
    await _ensure_membership(db, current_user, organization_id)
    await _org_or_404(db, organization_id)
    config = await email_service.resolve_smtp_config(db, organization_id, validate_host=False)
    return {"success": True, "data": _smtp_view(organization_id, config)}


@router.put(
    "/{organization_id}/smtp",
    response_model=dict,
    summary="保存组织 SMTP 配置（管理员，密码加密存储、审计不含密钥）",
    dependencies=[Depends(require_scope("credentials:manage"))],
)
async def update_organization_smtp(
    organization_id: int,
    payload: SmtpSettingsUpdate,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    await _ensure_org_admin(db, current_user, organization_id)
    await _ensure_membership(db, current_user, organization_id)
    await _org_or_404(db, organization_id)
    await email_service.save_smtp_config(
        db,
        organization_id,
        host=payload.host,
        port=payload.port,
        username=payload.username,
        password=payload.password,
        from_email=str(payload.from_email),
        from_name=payload.from_name,
        use_tls=payload.use_tls,
    )
    await db.commit()
    await audit_service.log_activity(
        user_id=current_user.id,
        action=SMTP_AUDIT_ACTION,
        target_type=SMTP_AUDIT_TARGET,
        target_id=str(organization_id),
        detail=json.dumps(
            {
                "host": payload.host,
                "port": payload.port,
                "from_email": str(payload.from_email),
                "use_tls": payload.use_tls,
                "password_changed": payload.password is not None,
            },
            ensure_ascii=False,
        ),
        request=request,
        db=db,
    )
    config = await email_service.resolve_smtp_config(db, organization_id, validate_host=False)
    return {
        "success": True,
        "message": "SMTP 配置已保存",
        "data": _smtp_view(organization_id, config),
    }


@router.post(
    "/{organization_id}/smtp/test",
    response_model=dict,
    summary="发送 SMTP 测试邮件（管理员；失败如实返回）",
    dependencies=[Depends(require_scope("credentials:manage"))],
)
async def test_organization_smtp(
    organization_id: int,
    request: Request,
    payload: SmtpTestRequest | None = None,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    await _ensure_org_admin(db, current_user, organization_id)
    await _ensure_membership(db, current_user, organization_id)
    await _org_or_404(db, organization_id)
    recipient = (
        str(payload.recipient) if payload is not None and payload.recipient else current_user.email
    )
    if not recipient:
        raise ValidationError("缺少测试收件邮箱")
    await email_service.send_test_email(db, organization_id, recipient)
    await audit_service.log_activity(
        user_id=current_user.id,
        action="smtp_test_sent",
        target_type=SMTP_AUDIT_TARGET,
        target_id=str(organization_id),
        detail="SMTP 测试邮件发送成功（不记录收件人正文）",
        request=request,
        db=db,
    )
    return {"success": True, "message": "测试邮件已发送"}


def _outbox_item(row) -> dict:
    payload = row.payload if isinstance(row.payload, dict) else {}
    return {
        "id": row.id,
        "recipient": row.recipient,
        "template": payload.get("template"),
        "locale": payload.get("locale"),
        "status": row.status,
        "attempts": row.attempts,
        "next_retry_at": row.next_retry_at.isoformat() if row.next_retry_at else None,
        "last_error": row.last_error,
        "created_at": row.created_at.isoformat() if row.created_at else None,
        "sent_at": row.sent_at.isoformat() if row.sent_at else None,
    }


@router.get(
    "/{organization_id}/notification-outbox",
    response_model=dict,
    summary="邮件 outbox 列表（管理员；仅状态元数据）",
)
async def list_notification_outbox(
    organization_id: int,
    status: str | None = Query(default=None, max_length=20),
    limit: int = Query(default=50, ge=1, le=200),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    await _ensure_org_admin(db, current_user, organization_id)
    await _ensure_membership(db, current_user, organization_id)
    await _org_or_404(db, organization_id)
    stmt = select(NotificationOutbox).where(NotificationOutbox.organization_id == organization_id)
    if status:
        stmt = stmt.where(NotificationOutbox.status == status)
    rows = (
        (
            await db.execute(
                stmt.order_by(desc(NotificationOutbox.id)).limit(max(1, min(int(limit), 200)))
            )
        )
        .scalars()
        .all()
    )
    return {"success": True, "data": {"items": [_outbox_item(row) for row in rows]}}


@router.post(
    "/{organization_id}/notification-outbox/retry",
    response_model=dict,
    summary="重试组织邮件 outbox（管理员；failed 行重置后立即重试）",
    dependencies=[Depends(require_scope("credentials:manage"))],
)
async def retry_notification_outbox(
    organization_id: int,
    limit: int = Query(default=20, ge=1, le=100),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    await _ensure_org_admin(db, current_user, organization_id)
    await _ensure_membership(db, current_user, organization_id)
    await _org_or_404(db, organization_id)
    from sqlalchemy import update as sa_update

    await db.execute(
        sa_update(NotificationOutbox)
        .where(
            NotificationOutbox.organization_id == organization_id,
            NotificationOutbox.status == "failed",
        )
        .values(status="pending", attempts=0, next_retry_at=utcnow(), claimed_until=None)
    )
    await db.commit()
    attempted = await email_service.process_due_outbox(
        db, limit=limit, organization_id=organization_id
    )
    return {"success": True, "message": "已触发重试", "data": {"attempted": attempted}}

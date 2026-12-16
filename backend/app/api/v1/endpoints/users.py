"""
DocMind 文档问答与合同核验平台 - 用户管理端点
"""

import csv
import io
import json
import logging
import secrets
from datetime import datetime, timedelta
from typing import Any

from fastapi import APIRouter, Depends, Query, Request

logger = logging.getLogger(__name__)
from fastapi.responses import StreamingResponse
from pydantic import BaseModel
from sqlalchemy import Date, cast, func, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1.endpoints.notifications import create_notification
from app.core.config import settings
from app.core.database import get_db
from app.core.security import (
    get_bound_api_key_org_id,
    get_current_user,
    get_user_org_id,
    is_org_admin,
    is_platform_admin_unbound,
    permission_required,
    require_organization,
    require_scope,
)
from app.core.time_utils import utcnow
from app.exceptions import (
    AppError,
    AuthorizationError,
    ConflictError,
    NotFoundError,
    ValidationError,
)
from app.models.chat import ChatMessage, ChatSession
from app.models.document import Document, DocumentStatus
from app.models.organization import Organization, user_organization
from app.models.rbac import PermissionType
from app.models.user import User
from app.models.user_audit import UserActivityLog, UserLoginSession
from app.schemas.user import (
    UserAuditLogResponse,
    UserInfoResponse,
    UserSessionResponse,
    UserStatsResponse,
    UserUpdatePassword,
    UserUpdateProfile,
)
from app.scim import groups as scim_groups
from app.services.auth_service import auth_service
from app.services.mfa_service import mfa_service
from app.services.organization_service import organization_service
from app.services.password_reset_service import password_reset_service
from app.services.permission_service import permission_service
from app.services.session_service import revoke_session_shares
from app.services.workflow_trigger_service import disable_triggers_for_creator

router = APIRouter()


def _visible_audit_org_id(current_user: User) -> int:
    """非超管审计日志的组织过滤值（fail-closed，不是 fail-open 兜底）。

    无组织用户没有可见的审计范围：用不存在的 -1 作为过滤值使查询恒空
    （与导出接口一致）。显式条件表达式而非 ``organization_id or -1``——
    后者会被 org-defaults 门禁视为运行时组织兜底（W0-6），而这里的语义是
    「无组织 → 拒绝任何组织数据」，不是「无组织 → 借用某个组织」。
    """
    organization_id = get_user_org_id(current_user)
    if organization_id is None:
        return -1
    return organization_id


def _mask_api_key(api_key: str | None) -> str | None:
    """安全加固：API Key 只返回掩码（sk-****abcd），完整值仅生成时返回一次。"""
    if not api_key:
        return None
    if len(api_key) <= 8:
        return "****"
    return f"{api_key[:3]}****{api_key[-4:]}"


class ActivityResponse(BaseModel):
    id: str
    type: str
    content: str
    time: str


class UserCreateAdmin(BaseModel):
    username: str
    email: str
    password: str
    nickname: str = ""
    phone: str | None = None
    role: str = "user"
    status: str = "active"
    organization_ids: list[int] = []
    remark: str | None = None


class UserUpdateAdmin(BaseModel):
    email: str | None = None
    nickname: str | None = None
    phone: str | None = None
    role: str | None = None
    status: str | None = None
    organization_ids: list[int] | None = None
    remark: str | None = None


class UserResetPasswordAdmin(BaseModel):
    new_password: str


class AdminMfaResetRequest(BaseModel):
    """管理员重置他人 MFA 的可选 step-up 凭据（批次七十八）。

    ``MFA_ADMIN_RESET_STEP_UP_REQUIRED=false``（默认）时两者都可省略；
    开启后必须提供其一：管理员当前密码，或管理员自己的 TOTP 验证码。
    提供了错误凭据时一律拒绝。
    """

    password: str | None = None
    totp_code: str | None = None


def _client_ip(request: Request) -> str | None:
    # 安全加固：与 audit_service 统一，不信任客户端可伪造的 X-Forwarded-For
    from app.services.audit_service import extract_client_ip

    return extract_client_ip(request)


async def _log_user_activity(
    db: AsyncSession,
    user_id: int,
    action: str,
    request: Request | None = None,
    target_type: str | None = None,
    target_id: str | None = None,
    detail: str | None = None,
):
    log = UserActivityLog(
        user_id=user_id,
        action=action,
        target_type=target_type,
        target_id=target_id,
        detail=detail,
        ip_address=_client_ip(request) if request else None,
        user_agent=request.headers.get("user-agent") if request else None,
    )
    db.add(log)


@router.post(
    "/",
    response_model=dict,
    summary="创建用户",
    # 批次六十四 / H-01：凭证铸造端点。JWT 或 credentials:manage key 方可调用；
    # 默认签发集合不含该 scope，泄露的 chat/knowledge key 无法借此铸造管理员。
    dependencies=[
        Depends(permission_required([PermissionType.MANAGE_USER_ROLES])),
        Depends(require_scope("credentials:manage")),
    ],
)
async def create_user_admin(
    body: UserCreateAdmin,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    try:
        existing = await db.execute(
            select(User).where(or_(User.username == body.username, User.email == body.email))
        )
        if existing.scalar_one_or_none():
            raise ConflictError("用户名或邮箱已存在")

        # T8：单组织数据模型（User.organization_id 单外键）下的显式拒收——
        # 旧行为对多值静默取首个（"后端只取首个"复核点），前端已改单选；
        # 外部调用方传多值时会拿到 400 而非被悄悄截断。
        if len(body.organization_ids) > 1:
            raise ValidationError("仅支持分配单一组织")
        org_id = body.organization_ids[0] if body.organization_ids else None
        effective_org_id = get_user_org_id(current_user)
        # V4-H3：组织绑定超管 Key 只在绑定组织内生效；跨组织创建一律 403。
        if org_id is not None and not is_platform_admin_unbound(current_user):
            # S3 安全加固：无组织用户不再兜底到 1 号组织，直接 403
            if org_id != await require_organization(current_user, db):
                raise AuthorizationError("无权在指定组织创建用户")

        user = await auth_service.create_user(
            db,
            body.username,
            body.email,
            body.password,
            full_name=body.nickname,
            organization_id=org_id or effective_org_id,
            role="admin" if body.role == "admin" else "user",
        )
        user.is_active = body.status != "inactive"
        if body.remark:
            user.preferences = json.dumps({"remark": body.remark}, ensure_ascii=False)

        # W0-1：组织管理员权限落到 per-org 角色关联（唯一权威）；users.role
        # 仅作为展示标签保留。
        if body.role == "admin" and user.organization_id is not None:
            await permission_service.set_org_admin(db, user.id, user.organization_id, True)

        await _log_user_activity(
            db,
            current_user.id,
            action="create_user",
            target_type="user",
            detail=f"创建用户 {body.username}",
        )
        await db.commit()
        return {"message": "用户创建成功", "user_id": user.id}
    except (AppError, NotFoundError, ValidationError, AuthorizationError, ConflictError):
        raise
    except Exception as e:
        raise AppError(f"创建用户失败: {str(e)}")


@router.put(
    "/{user_id:int}",
    response_model=dict,
    summary="更新用户",
    dependencies=[
        Depends(permission_required([PermissionType.MANAGE_USER_ROLES])),
        Depends(require_scope("credentials:manage")),
    ],
)
async def update_user_admin(
    user_id: int,
    body: UserUpdateAdmin,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    try:
        user = (await db.execute(select(User).where(User.id == user_id))).scalar_one_or_none()
        if not user:
            raise NotFoundError("用户不存在")
        # 安全加固：非超管仅能修改同组织成员；无组织用户一律拒绝（fail closed）。
        # 权限与资源归属共用有效组织，避免 key.org 与 raw primary 分裂。
        # V4-H3：绑定组织超管 Key 同样受绑定组织边界约束。
        current_org_id = get_user_org_id(current_user)
        if not is_platform_admin_unbound(current_user) and (
            current_org_id is None or user.organization_id != current_org_id
        ):
            raise AuthorizationError("无权修改该用户")
        # W0-1：非未绑定平台管理员不得操作平台超管账号（状态/资料/密码/角色），
        # 否则同组织 OrgAdmin / 组织绑定超管 Key 可停用超管或接管其账号（提权链）。
        if user.is_superuser and not is_platform_admin_unbound(current_user):
            raise AuthorizationError("无权修改该用户")

        # 批次二十六锁序：角色关联写入必须先于任何用户行赋值；否则 SQLAlchemy
        # autoflush 会在 set_org_admin 的查询前先发 UPDATE users，与组同步/
        # 组织转移的 成员→关联→用户 顺序相反。先做只读校验与关联变更，
        # 所有 users 列赋值统一放到关联变更之后。
        if body.email is not None and body.email != user.email:
            duplicate = await db.execute(
                select(User).where(User.email == body.email, User.id != user_id)
            )
            if duplicate.scalar_one_or_none():
                raise ConflictError("邮箱已存在")
        if body.organization_ids and len(body.organization_ids) > 1:
            # T8：同创建路径——多值显式 400，不再静默取首。
            raise ValidationError("仅支持分配单一组织")
        old_org_id = user.organization_id
        target_org_id = old_org_id
        org_changed = False
        if body.organization_ids:
            org_id = body.organization_ids[0]
            # S3 安全加固：无组织用户不再兜底到 1 号组织，直接 403
            if not is_platform_admin_unbound(current_user) and org_id != await require_organization(
                current_user, db
            ):
                raise AuthorizationError("无权将用户移动到该组织")
            target_org_id = org_id
            org_changed = old_org_id is not None and old_org_id != org_id
            if org_changed:
                # SCIM 成员行 → 旧组织角色关联，均先于用户行。
                await scim_groups.remove_user_from_org_groups(db, old_org_id, user_id)
                await permission_service.set_org_admin(db, user_id, old_org_id, False)
        new_role: str | None = None
        if body.role is not None:
            new_role = "admin" if body.role == "admin" else "user"
            # W0-1：组织管理员权限落到 per-org 角色关联（唯一权威）；
            # users.role 仅作为展示标签保留。
            if target_org_id is not None:
                await permission_service.set_org_admin(
                    db, user_id, target_org_id, new_role == "admin"
                )

        # 关联变更完成后才写 users 行（autoflush 只会落在关联之后）。
        if body.email is not None and body.email != user.email:
            user.email = body.email
        if body.nickname is not None:
            user.full_name = body.nickname
        if body.phone is not None:
            user.phone = body.phone
        if body.status is not None:
            user.is_active = body.status != "inactive"
        if body.organization_ids:
            user.organization_id = target_org_id
            # W0-1：调离组织时 users.role 展示标签同步降级。
            if org_changed:
                user.role = "user"
        if new_role is not None:
            user.role = new_role
        if body.remark is not None:
            try:
                pref = json.loads(user.preferences) if user.preferences else {}
            except (json.JSONDecodeError, TypeError):
                pref = {}
            pref["remark"] = body.remark
            user.preferences = json.dumps(pref, ensure_ascii=False)

        # 批次七十五 H-06/M-12：调离组织或停用账号时，立即撤销旧组织会话的
        # 公开分享链接，并停用其创建的触发器（不等调度器对账）。停用是
        # 全局语义：该用户所有组织的分享/触发器都不应继续以旧身份运行。
        revoked_share_links = 0
        disabled_triggers = 0
        if body.organization_ids and org_changed and old_org_id is not None:
            revoked_share_links += await revoke_session_shares(
                db, user_id=user_id, organization_id=old_org_id
            )
            disabled_triggers += await disable_triggers_for_creator(
                db,
                user_id,
                organization_id=old_org_id,
                reason="user_moved_organization",
            )
        if body.status is not None and not user.is_active:
            revoked_share_links += await revoke_session_shares(db, user_id=user_id)
            disabled_triggers += await disable_triggers_for_creator(
                db, user_id, reason="user_deactivated"
            )

        await _log_user_activity(
            db,
            current_user.id,
            action="update_user",
            target_type="user",
            target_id=str(user_id),
            detail=f"更新用户 {user.username}",
        )
        # 安全加固：角色/组织/状态变更立即对后续请求生效
        # （身份由每次请求回源 DB 决定，不再需要让任何缓存失效）
        await db.commit()
        return {
            "message": "用户更新成功",
            "user_id": user_id,
            "revoked_share_links": revoked_share_links,
            "disabled_triggers": disabled_triggers,
        }
    except (AppError, NotFoundError, ValidationError, AuthorizationError, ConflictError):
        raise
    except Exception as e:
        raise AppError(f"更新用户失败: {str(e)}")


@router.put(
    "/{user_id:int}/password",
    response_model=dict,
    summary="重置用户密码",
    dependencies=[
        Depends(permission_required([PermissionType.MANAGE_USER_ROLES])),
        Depends(require_scope("credentials:manage")),
    ],
)
async def reset_user_password_admin(
    user_id: int,
    body: UserResetPasswordAdmin,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    try:
        user = (await db.execute(select(User).where(User.id == user_id))).scalar_one_or_none()
        if not user:
            raise NotFoundError("用户不存在")
        # 安全加固：非超管仅能重置同组织成员密码；无组织用户一律拒绝（fail closed）。
        # 先做归属校验，避免跨组织目标暴露「是否平台超管」的枚举 oracle。
        # 权限依赖和资源检查必须使用同一有效组织，尤其是 org-bound API Key。
        # V4-H3：绑定组织超管 Key 同样受绑定组织边界约束。
        current_org_id = get_user_org_id(current_user)
        if not is_platform_admin_unbound(current_user) and (
            current_org_id is None or user.organization_id != current_org_id
        ):
            raise AuthorizationError("无权重置该用户密码")
        # W0-1：非未绑定平台管理员不得重置平台超管密码（防同组织 OrgAdmin
        # 或组织绑定超管 Key 接管超管）。
        if user.is_superuser and not is_platform_admin_unbound(current_user):
            raise AuthorizationError("无权重置该用户密码")
        if not is_platform_admin_unbound(current_user):
            # 密码是全局凭据，primary 同组织并不足够：primary、实际 membership
            # 与任一组织角色关联只要越出当前管理组织，就必须拒绝且不改密码。
            affiliation_ids = await organization_service.resolve_visible_organization_ids(db, user)
            if affiliation_ids is None or affiliation_ids.difference({current_org_id}):
                raise AuthorizationError("无权重置该用户密码")

        user.hashed_password = auth_service.hash_password(body.new_password)
        user.password_changed_at = utcnow()
        # 批次六十八：管理员重置后撤销该用户全部登录会话（refresh token
        # 绑定的 session 立即失效），避免旧会话继续续期。
        # 批次七十五 M-07：同时作废该用户未使用的密码重置令牌。
        invalidated_resets = await password_reset_service.invalidate_tokens(db, user_id)
        revoked_sessions = 0
        for session_row in (
            (
                await db.execute(
                    select(UserLoginSession).where(
                        UserLoginSession.user_id == user_id,
                        UserLoginSession.is_active.is_(True),
                    )
                )
            )
            .scalars()
            .all()
        ):
            session_row.is_active = False
            revoked_sessions += 1
        await _log_user_activity(
            db,
            current_user.id,
            action="reset_password",
            target_type="user",
            target_id=str(user_id),
            detail=f"重置用户 {user.username} 的密码（撤销 {revoked_sessions} 个登录会话）",
        )
        await db.commit()
        return {
            "message": "密码重置成功",
            "user_id": user_id,
            "revoked_sessions": revoked_sessions,
            "invalidated_reset_tokens": invalidated_resets,
        }
    except (AppError, NotFoundError, ValidationError, AuthorizationError, ConflictError):
        raise
    except Exception as e:
        raise AppError(f"重置密码失败: {str(e)}")


@router.post(
    "/{user_id:int}/mfa/reset",
    response_model=dict,
    summary="管理员重置他人 MFA（丢失设备；审计 + 可选 step-up）",
    dependencies=[
        # 与管理员重置密码同口径：需要 MANAGE_USER_ROLES（OrgAdmin 默认具备），
        # 防止同组织普通成员重置他人 MFA（F1）。JWT 会话下 require_scope 为
        # 兼容性 no-op，不能把它当作权限检查。
        Depends(permission_required([PermissionType.MANAGE_USER_ROLES])),
        Depends(require_scope("credentials:manage")),
    ],
)
async def admin_reset_user_mfa(
    user_id: int,
    body: AdminMfaResetRequest | None = None,
    request: Request = None,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """清除目标用户的 TOTP secret 与恢复码，并撤销其全部登录会话。

    - 组织管理员只能重置**本组织**成员；跨组织/无组织目标一律 403。
    - 非平台超管不得重置平台超管（防同组织 OrgAdmin 接管超管）。
    - 目标下次登录重新 enroll；组织 require_mfa 时受限会话会引导绑定。
    - 审计记录操作者与目标（不含任何 secret/恢复码）。
    """
    try:
        target = (
            await db.execute(select(User).where(User.id == int(user_id)))
        ).scalar_one_or_none()
        if target is None:
            raise NotFoundError("用户不存在")

        # 归属校验与管理员重置密码同口径：先判归属，再判超管，避免跨组织
        # 目标暴露「是否平台超管」的枚举 oracle。
        # V4-H3：绑定组织超管 Key 同样只能在绑定组织内重置 MFA。
        current_org_id = get_user_org_id(current_user)
        if not is_platform_admin_unbound(current_user):
            if current_org_id is None or target.organization_id != current_org_id:
                raise AuthorizationError("无权重置该用户的 MFA")
            if target.is_superuser:
                raise AuthorizationError("无权重置平台超管的 MFA")
            affiliation_ids = await organization_service.resolve_visible_organization_ids(
                db, target
            )
            if affiliation_ids is None or affiliation_ids.difference({current_org_id}):
                raise AuthorizationError("无权重置该用户的 MFA")

        # 可选 step-up：配置要求时必须提供密码或管理员自己的 TOTP；提供错误
        # 凭据一律拒绝（不会因为「提供了但错了」而降级放行）。
        step_up_required = bool(getattr(settings, "MFA_ADMIN_RESET_STEP_UP_REQUIRED", False))
        password = (body.password if body is not None else None) or ""
        totp_code = (body.totp_code if body is not None else None) or ""
        if step_up_required and not password and not totp_code:
            raise ValidationError("该操作需要 step-up 验证：请提供当前密码或验证码")
        if password:
            if not auth_service.verify_password(password, current_user.hashed_password):
                raise ValidationError("管理员密码错误")
        if totp_code:
            if not await mfa_service.verify_login_code(db, current_user.id, totp_code):
                raise ValidationError("管理员验证码无效或已被使用")

        had_mfa = await mfa_service.admin_reset(db, target.id)
        # 丢失设备的会话必须立即失效：否则旧 access token 在有效期内仍可用，
        # 重置 MFA 就只是「下次登录」才生效。
        revoked_sessions = await password_reset_service.revoke_sessions(db, target.id)
        enrollment_required = await mfa_service.is_enrollment_required(db, target)
        await _log_user_activity(
            db,
            current_user.id,
            action="mfa_admin_reset",
            target_type="user",
            target_id=str(target.id),
            detail=(
                f"重置用户 {target.username} 的 MFA（had_mfa={had_mfa}，"
                f"撤销 {revoked_sessions} 个登录会话）"
            ),
            request=request,
        )
        await db.commit()
        return {
            "success": True,
            "message": "MFA 已重置，目标用户下次登录需重新绑定",
            "data": {
                "user_id": target.id,
                "had_mfa": had_mfa,
                "revoked_sessions": revoked_sessions,
                "mfa_enrollment_required": enrollment_required,
            },
        }
    except (AppError, NotFoundError, ValidationError, AuthorizationError, ConflictError):
        raise
    except Exception as e:
        raise AppError(f"重置 MFA 失败: {str(e)}")


# --- Endpoints ---


@router.get(
    "/audit-logs",
    response_model=dict[str, Any],
    dependencies=[Depends(permission_required([PermissionType.VIEW_SYSTEM_HEALTH]))],
)
async def get_audit_logs(
    skip: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=200),
    user_id: int | None = None,
    action: str | None = None,
    search: str | None = None,
    start_date: str | None = None,
    end_date: str | None = None,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """
    获取审计日志列表（仅管理员）- 支持组织隔离
    """
    try:
        stmt = select(UserActivityLog)

        # 组织隔离：非超管只能查看同组织的日志；
        # 安全加固（S2）：无组织用户用不存在的组织 ID（-1）兜底，
        # 防止其看到一个包含所有组织日志的列表（与导出接口保持一致）
        if not is_platform_admin_unbound(current_user):
            stmt = stmt.join(User).where(
                User.organization_id == _visible_audit_org_id(current_user)
            )

        if user_id:
            stmt = stmt.where(UserActivityLog.user_id == user_id)
        if action:
            stmt = stmt.where(UserActivityLog.action == action)
        if search:
            stmt = stmt.where(
                or_(
                    UserActivityLog.action.ilike(f"%{search}%"),
                    UserActivityLog.detail.ilike(f"%{search}%"),
                )
            )
        if start_date:
            stmt = stmt.where(UserActivityLog.created_at >= datetime.fromisoformat(start_date))
        if end_date:
            stmt = stmt.where(UserActivityLog.created_at <= datetime.fromisoformat(end_date))

        # 统计总数
        count_stmt = select(func.count()).select_from(stmt.subquery())
        total = (await db.execute(count_stmt)).scalar() or 0

        # 排序和分页
        stmt = stmt.order_by(UserActivityLog.created_at.desc()).offset(skip).limit(limit)
        result = await db.execute(stmt)
        logs = result.scalars().all()

        return {
            "success": True,
            "data": {
                "items": [
                    {
                        "id": log.id,
                        "user_id": log.user_id,
                        "username": log.user.username if log.user else "未知",
                        "action": log.action,
                        "target_type": log.target_type,
                        "target_id": log.target_id,
                        "detail": log.detail,
                        "ip_address": log.ip_address,
                        "created_at": log.created_at.isoformat(),
                    }
                    for log in logs
                ],
                "total": total,
            },
        }
    except Exception as e:
        return {"success": False, "message": f"获取失败: {str(e)}"}


@router.get(
    "/audit-logs/actions",
    response_model=dict[str, Any],
    dependencies=[Depends(permission_required([PermissionType.VIEW_SYSTEM_HEALTH]))],
)
async def get_audit_log_actions(
    current_user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)
):
    """
    审计日志「操作类型」分布（筛选下拉数据源）。

    T8 复核根因：前端下拉此前为 5 项硬编码，部分选项值（如 'delete'）与库内
    真实动作串（'delete_document'）不一致，且库中不存在的动作照样展示——选中
    即恒空。改为按真实数据出选项：只返回当前可见范围内确实存在的 action
    （组织隔离口径与列表接口一致，非超管按同组织过滤）。
    """
    try:
        count_expr = func.count()
        stmt = select(UserActivityLog.action, count_expr).group_by(UserActivityLog.action)
        if not is_platform_admin_unbound(current_user):
            stmt = stmt.join(User).where(
                User.organization_id == _visible_audit_org_id(current_user)
            )
        stmt = stmt.order_by(count_expr.desc(), UserActivityLog.action.asc())
        rows = (await db.execute(stmt)).all()
        return {
            "success": True,
            "data": [{"action": action, "count": count} for action, count in rows],
        }
    except Exception as e:
        return {"success": False, "message": f"获取失败: {str(e)}"}


@router.get(
    "/audit-logs/export",
    dependencies=[Depends(permission_required([PermissionType.VIEW_SYSTEM_HEALTH]))],
)
async def export_audit_logs(
    user_id: int | None = None,
    action: str | None = None,
    start_date: str | None = None,
    end_date: str | None = None,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """导出审计日志为 CSV 文件"""
    try:
        # 批次四十九：只取导出需要的列 + 一次 JOIN 取用户名，避免 1 万条
        # ORM 实体水合（以及 user 关系的 selectin 二次加载）。
        stmt = select(
            UserActivityLog.created_at,
            UserActivityLog.user_id,
            User.username,
            UserActivityLog.action,
            UserActivityLog.target_type,
            UserActivityLog.target_id,
            UserActivityLog.detail,
            UserActivityLog.ip_address,
        ).join(User)

        # 安全加固：与 get_audit_logs 列表接口一致，非超管只能导出自己组织的日志
        if not is_platform_admin_unbound(current_user):
            stmt = stmt.where(User.organization_id == _visible_audit_org_id(current_user))

        if user_id:
            stmt = stmt.where(UserActivityLog.user_id == user_id)
        if action:
            stmt = stmt.where(UserActivityLog.action == action)
        if start_date:
            stmt = stmt.where(UserActivityLog.created_at >= datetime.fromisoformat(start_date))
        if end_date:
            stmt = stmt.where(UserActivityLog.created_at <= datetime.fromisoformat(end_date))

        stmt = stmt.order_by(UserActivityLog.created_at.desc()).limit(10000)
        rows = (await db.execute(stmt)).all()

        output = io.StringIO()
        writer = csv.writer(output)
        writer.writerow(
            [
                "Time",
                "User ID",
                "Username",
                "Action",
                "Target Type",
                "Target ID",
                "Detail",
                "IP Address",
            ]
        )

        for (
            created_at,
            log_user_id,
            username,
            action_value,
            target_type,
            target_id,
            detail,
            ip_address,
        ) in rows:
            writer.writerow(
                [
                    created_at.isoformat() if created_at else "",
                    log_user_id,
                    username or "Unknown",
                    action_value or "",
                    target_type or "",
                    target_id or "",
                    detail or "",
                    ip_address or "",
                ]
            )

        output.seek(0)
        filename = f"audit_logs_{datetime.now().strftime('%Y%m%d_%H%M%S')}.csv"

        return StreamingResponse(
            iter([output.getvalue()]),
            media_type="text/csv",
            headers={"Content-Disposition": f"attachment; filename={filename}"},
        )
    except Exception as e:
        raise AppError(f"Export failed: {str(e)}")


@router.get("/me", response_model=dict[str, Any], summary="获取当前用户信息")
async def get_user_profile(
    current_user: User = Depends(auth_service.get_current_user), db: AsyncSession = Depends(get_db)
):
    """获取当前登录用户信息"""
    try:
        # 1. 重新绑定用户到当前 Session
        current_user = await db.get(User, current_user.id)

        if not current_user:
            raise NotFoundError("User not found")

        # 2. 安全解析 preferences
        bio = None
        if current_user.preferences:
            try:
                pref_str = current_user.preferences.strip()
                if pref_str.startswith("{") or pref_str.startswith("["):
                    pref_json = json.loads(pref_str)
                    if isinstance(pref_json, dict):
                        bio = pref_json.get("bio", "")
                else:
                    bio = pref_str
            except Exception:
                bio = current_user.preferences

        # 3. 构造返回 (确保所有字段都存在)
        return {
            "id": current_user.id,
            "username": current_user.username,
            "email": current_user.email,
            "full_name": current_user.full_name,
            "nickname": current_user.full_name or current_user.username,
            "phone": current_user.phone,
            "avatar_url": current_user.avatar_url,
            "bio": bio,
            "organization_id": current_user.organization_id,
            "role": current_user.role,
            # W0-1：平台管理员只认显式 is_superuser（users.role 不再参与鉴权）；
            # 前端 isAdmin 组合判定依赖此字段，缺失会让超管失去管理入口。
            "is_superuser": bool(current_user.is_superuser),
            # W0-1：当前组织的 OrgAdmin 角色（per-org），用于区分组织管理页。
            "is_org_admin": await is_org_admin(db, current_user, current_user.organization_id),
            "is_active": current_user.is_active,
            "created_at": current_user.created_at,
            "last_login_at": current_user.last_login_at,
            "preferences": current_user.preferences,
            # 批次七十八：组织强制 MFA 且尚未绑定（前端跳强制绑定页）。
            "mfa_enrollment_required": await mfa_service.is_enrollment_required(db, current_user),
            # 前端按 RBAC 显隐入口（如知识库「重新解析」）：登录态即知的权限集，
            # 缺权限按钮时前端隐藏（诚实降级：字段缺失 = 前端保持可见）。
            "permissions": sorted(
                await permission_service.get_user_permissions(
                    db, current_user, current_user.organization_id
                )
            ),
            # 安全加固：只返回掩码，不泄露完整 API Key
            "api_key": _mask_api_key(current_user.api_key),
        }
    except (AppError, NotFoundError, ValidationError, AuthorizationError, ConflictError):
        # issue #98：NotFoundError 自带 404，先放行，避免被下面的 except Exception 降级为 500。
        raise
    except Exception as e:
        logger.exception(f"Error in GET /me: {str(e)}")
        raise AppError(f"Get user profile failed: {str(e)}")


def _organization_public_dict(organization: Organization) -> dict[str, Any]:
    """组织在切换器里的最小公开形状（不含 owner/成员等敏感字段）。"""
    return {
        "id": organization.id,
        "name": organization.name,
        "description": organization.description,
        "color": organization.color,
        "is_private": bool(organization.is_private),
    }


@router.get("/me/organizations", response_model=dict[str, Any], summary="获取当前用户所属组织")
async def get_my_organizations(
    current_user: User = Depends(auth_service.get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """当前用户可切换的组织列表 + 当前组织。

    普通用户只看到 `user_organization` 成员关系内的组织；主组织即使缺成员行
    （历史用户）也一并返回，避免"当前组织不在列表里"。超级管理员保留全局
    视角（与既有 god-mode 鉴权同口径）。未加入的组织绝不出现在响应里。
    """
    try:
        bound_org_id = get_bound_api_key_org_id(current_user)
        if bound_org_id is not None:
            # V4-H3：组织绑定 Key 只返回绑定组织（含超管 Key），不泄露全平台组织列表。
            bound_org = await db.get(Organization, bound_org_id)
            organizations = [bound_org] if bound_org is not None else []
        elif current_user.is_superuser:
            result = await db.execute(select(Organization).order_by(Organization.id))
            organizations = list(result.scalars().all())
        else:
            # 成员关系是唯一授权来源；查询失败直接报错，不静默返回空列表。
            result = await db.execute(
                select(Organization)
                .join(
                    user_organization,
                    user_organization.c.organization_id == Organization.id,
                )
                .where(user_organization.c.user_id == current_user.id)
                .order_by(Organization.id)
            )
            organizations = list(result.scalars().all())

        payload = [_organization_public_dict(org) for org in organizations]
        current_org_id = bound_org_id
        if current_org_id is None:
            current_org_id = current_user.organization_id
        if current_org_id is not None and all(org["id"] != current_org_id for org in payload):
            primary_org = await db.get(Organization, current_org_id)
            if primary_org is not None:
                payload.insert(0, _organization_public_dict(primary_org))

        return {
            "success": True,
            "data": {
                "organizations": payload,
                "current_organization_id": current_org_id,
            },
        }
    except (AppError, NotFoundError, ValidationError, AuthorizationError, ConflictError):
        raise
    except Exception as e:
        logger.exception(f"Error in GET /me/organizations: {str(e)}")
        raise AppError(f"Get my organizations failed: {str(e)}")


@router.post(
    "/me/organizations/{organization_id:int}/switch",
    response_model=dict[str, Any],
    summary="切换当前组织",
)
async def switch_my_organization(
    organization_id: int,
    request: Request,
    current_user: User = Depends(auth_service.get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """切换当前组织；多租户 fail-closed —— 非成员一律 403。

    组织上下文以 `users.organization_id`（当前组织）为准：知识库列表、
    会话列表等既有端点均直接读该字段，因此落库成功后全站数据上下文随新组织
    生效。超级管理员保留全局切换能力（既有 god-mode 语义）。
    """
    try:
        user = await db.get(User, current_user.id)
        if user is None:
            raise NotFoundError("User not found")

        organization = await db.get(Organization, organization_id)
        if organization is None:
            raise NotFoundError("组织不存在")

        # V4-H3：绑定组织 Key 先校验绑定组织；即使 owner 是超管也不能用
        # 绑定 A 的 key 把主组织切换到 B。
        bound_org_id = get_bound_api_key_org_id(current_user)
        if bound_org_id is not None and bound_org_id != organization_id:
            raise AuthorizationError("API Key 绑定组织与目标组织不一致")
        # fail-closed：只有成员关系（或超管）允许切换。当前组织本身允许
        # 幂等重选（历史用户可能没有 user_organization 行）。
        if not user.is_superuser and user.organization_id != organization_id:
            membership = await db.execute(
                select(user_organization.c.user_id).where(
                    user_organization.c.user_id == user.id,
                    user_organization.c.organization_id == organization_id,
                )
            )
            if membership.first() is None:
                raise AuthorizationError("您不是该组织的成员，无权切换到该组织")

        previous_org_id = user.organization_id
        organization_payload = _organization_public_dict(organization)
        # 批次二十六：个人切换主组织同样要清理旧组织的 SCIM 组成员行（先成员后用户行）。
        if previous_org_id is not None and previous_org_id != organization_id:
            await scim_groups.remove_user_from_org_groups(db, previous_org_id, user.id)
            # 批次七十五 H-06：切换主组织后旧组织会话已不在可见作用域内，
            # 其公开分享链接必须同步失效（否则旧匿名链接继续提供组织内容）。
            await revoke_session_shares(db, user_id=user.id, organization_id=previous_org_id)
        user.organization_id = organization_id
        # W0-1：切换后前端需要立即知道目标组织的 per-org 管理身份，
        # 否则组织管理菜单要等下一次 /users/me 才刷新。
        is_org_admin_for_target = await is_org_admin(db, user, organization_id)
        # W0-1 同模式：目标组织的权限集随切换即时下发——权限是 per-org 的，
        # 沿用旧组织的会让显隐判断双向错（有权被误藏 / 无权仍可见）。
        permissions_for_target = sorted(
            await permission_service.get_user_permissions(db, user, organization_id)
        )
        await _log_user_activity(
            db,
            user.id,
            "switch_organization",
            request=request,
            target_type="organization",
            target_id=str(organization_id),
            detail=f"organization {previous_org_id} -> {organization_id}",
        )
        await db.commit()

        return {
            "success": True,
            "message": "组织已切换",
            "data": {
                "organization_id": organization_id,
                "organization": organization_payload,
                "is_org_admin": is_org_admin_for_target,
                "permissions": permissions_for_target,
            },
        }
    except (AppError, NotFoundError, ValidationError, AuthorizationError, ConflictError):
        raise
    except Exception as e:
        await db.rollback()
        logger.exception(f"Error in POST /me/organizations/{organization_id}/switch: {str(e)}")
        raise AppError(f"Switch organization failed: {str(e)}")


@router.get(
    "/me/sessions", response_model=list[UserSessionResponse], summary="获取当前用户登录设备"
)
async def get_my_sessions(
    request: Request,
    current_user: User = Depends(auth_service.get_current_user),
    db: AsyncSession = Depends(get_db),
):
    result = await db.execute(
        select(UserLoginSession)
        .where(UserLoginSession.user_id == current_user.id)
        .order_by(UserLoginSession.last_seen_at.desc())
        .limit(50)
    )
    sessions = result.scalars().all()

    data = [
        {
            "id": s.id,
            "device_name": s.device_name,
            "ip_address": s.ip_address,
            "user_agent": s.user_agent,
            "is_active": s.is_active,
            "last_seen_at": s.last_seen_at,
            "created_at": s.created_at,
        }
        for s in sessions
    ]

    if not data:
        data.append(
            {
                "id": 0,
                "device_name": request.headers.get("sec-ch-ua-platform") or "当前设备",
                "ip_address": (
                    request.headers.get("x-forwarded-for")
                    or (request.client.host if request.client else None)
                ),
                "user_agent": request.headers.get("user-agent"),
                "is_active": True,
                "last_seen_at": current_user.last_login_at,
                "created_at": current_user.last_login_at,
            }
        )

    return data


@router.delete("/me/sessions/{session_id}", response_model=dict, summary="下线指定设备")
async def revoke_my_session(
    session_id: int,
    request: Request,
    current_user: User = Depends(auth_service.get_current_user),
    db: AsyncSession = Depends(get_db),
):
    result = await db.execute(
        select(UserLoginSession).where(
            UserLoginSession.id == session_id,
            UserLoginSession.user_id == current_user.id,
        )
    )
    session = result.scalar_one_or_none()
    if not session:
        raise NotFoundError("会话不存在")

    session_obj: Any = session
    session_obj.is_active = False
    session_obj.revoked_at = utcnow()

    await _log_user_activity(
        db,
        current_user.id,
        action="session_revoked",
        request=request,
        target_type="session",
        target_id=str(session_id),
        detail="用户主动下线设备",
    )

    await db.commit()
    return {"message": "设备已下线"}


@router.get(
    "/me/activity-logs", response_model=list[UserAuditLogResponse], summary="获取用户操作审计日志"
)
async def get_my_activity_logs(
    current_user: User = Depends(auth_service.get_current_user),
    db: AsyncSession = Depends(get_db),
):
    result = await db.execute(
        select(UserActivityLog)
        .where(UserActivityLog.user_id == current_user.id)
        .order_by(UserActivityLog.created_at.desc())
        .limit(100)
    )
    logs = result.scalars().all()
    return [
        {
            "id": l.id,
            "action": l.action,
            "target_type": l.target_type,
            "target_id": l.target_id,
            "detail": l.detail,
            "ip_address": l.ip_address,
            "created_at": l.created_at,
        }
        for l in logs
    ]


@router.get("/activities", response_model=list[ActivityResponse], summary="获取用户最近动态")
async def get_user_activities(
    current_user: User = Depends(auth_service.get_current_user), db: AsyncSession = Depends(get_db)
):
    """获取用户最近动态（聚合）"""
    activities = []

    # 1. 登录活动
    if current_user.last_login_at:
        activities.append(
            {
                "id": "login_1",
                "type": "login",
                "content": "登录系统",
                "time": current_user.last_login_at,
                "timestamp": current_user.last_login_at.timestamp(),
            }
        )

    # 2. 文档上传活动
    doc_query = (
        select(Document)
        .where(Document.uploaded_by == current_user.id)
        .order_by(Document.created_at.desc())
        .limit(5)
    )
    doc_result = await db.execute(doc_query)
    docs = doc_result.scalars().all()

    for doc in docs:
        activities.append(
            {
                "id": f"doc_{doc.id}",
                "type": "upload",
                "content": f'上传了文档 "{doc.filename}"',
                "time": doc.created_at,
                "timestamp": doc.created_at.timestamp(),
            }
        )

    # 3. 聊天活动
    chat_query = (
        select(ChatSession)
        .where(ChatSession.user_id == current_user.id)
        .order_by(ChatSession.created_at.desc())
        .limit(5)
    )
    chat_result = await db.execute(chat_query)
    chats = chat_result.scalars().all()

    for chat in chats:
        activities.append(
            {
                "id": f"chat_{chat.id}",
                "type": "chat",
                "content": f'创建了新的对话 "{chat.title[:20]}"',
                "time": chat.created_at,
                "timestamp": chat.created_at.timestamp(),
            }
        )

    # 排序并取前10
    activities.sort(key=lambda x: x["timestamp"], reverse=True)
    activities = activities[:10]

    return [
        {
            "id": item["id"],
            "type": item["type"],
            "content": item["content"],
            "time": item["time"].isoformat()
            if isinstance(item["time"], datetime)
            else str(item["time"]),
        }
        for item in activities
    ]


@router.get(
    "/db-health",
    response_model=dict,
    summary="用户相关数据库健康自检",
    dependencies=[Depends(permission_required([PermissionType.VIEW_SYSTEM_HEALTH]))],
)
async def user_db_health_check(
    current_user: User = Depends(auth_service.get_current_user), db: AsyncSession = Depends(get_db)
):
    """检查用户模块关键表与字段是否可用，便于排查头像/会话/审计问题。"""
    checks = {
        "users_table": False,
        "users_avatar_url_column": False,
        "user_login_sessions_table": False,
        "user_activity_logs_table": False,
    }

    try:
        await db.execute(text("SELECT 1 FROM users LIMIT 1"))
        checks["users_table"] = True
    except Exception:
        pass

    try:
        await db.execute(text("SELECT avatar_url FROM users LIMIT 1"))
        checks["users_avatar_url_column"] = True
    except Exception:
        pass

    try:
        await db.execute(text("SELECT 1 FROM user_login_sessions LIMIT 1"))
        checks["user_login_sessions_table"] = True
    except Exception:
        pass

    try:
        await db.execute(text("SELECT 1 FROM user_activity_logs LIMIT 1"))
        checks["user_activity_logs_table"] = True
    except Exception:
        pass

    return {
        "ok": all(checks.values()),
        "checks": checks,
        "current_user_id": current_user.id,
    }


@router.get("/stats", response_model=UserStatsResponse, summary="获取用户统计信息")
async def get_user_stats(
    current_user: User = Depends(auth_service.get_current_user), db: AsyncSession = Depends(get_db)
):
    """获取用户统计数据 (✅ 已修复知识库状态为 INDEXED 和消息总数统计)"""
    try:
        # 1. 会话数量
        conv_query = select(func.count(ChatSession.id)).where(
            ChatSession.user_id == current_user.id
        )
        conv_result = await db.execute(conv_query)
        conversation_count = conv_result.scalar() or 0

        # 2. 消息总数 (✅ 修复：通过关联 ChatMessage 直接统计真实消息数)
        msg_query = (
            select(func.count(ChatMessage.id))
            .join(ChatSession)
            .where(ChatSession.user_id == current_user.id)
        )
        msg_result = await db.execute(msg_query)
        message_count = msg_result.scalar() or 0

        # 3. 文件数量
        file_query = select(func.count(Document.id)).where(Document.uploaded_by == current_user.id)
        file_result = await db.execute(file_query)
        file_count = file_result.scalar() or 0

        # 4. 知识库数量 (✅ 修复：状态由 COMPLETED 改为 INDEXED)
        kb_query = select(func.count(Document.id)).where(
            Document.uploaded_by == current_user.id, Document.status == DocumentStatus.INDEXED
        )
        kb_result = await db.execute(kb_query)
        knowledge_count = kb_result.scalar() or 0

        # 5. 存储使用量 (Bytes)
        storage_query = select(func.sum(Document.file_size)).where(
            Document.uploaded_by == current_user.id
        )
        storage_result = await db.execute(storage_query)
        storage_used = storage_result.scalar() or 0

        # 6. 获取最近7天的活动趋势 (保持不变)
        seven_days_ago = utcnow() - timedelta(days=7)

        doc_trend_query = (
            select(
                cast(Document.created_at, Date).label("date"),
                func.count(Document.id).label("total"),
            )
            .where(Document.uploaded_by == current_user.id, Document.created_at >= seven_days_ago)
            .group_by(cast(Document.created_at, Date))
        )
        doc_trend_result = await db.execute(doc_trend_query)
        doc_counts = {row.date: int(row.total) for row in doc_trend_result}

        chat_trend_query = (
            select(
                cast(ChatSession.created_at, Date).label("date"),
                func.count(ChatSession.id).label("total"),
            )
            .where(ChatSession.user_id == current_user.id, ChatSession.created_at >= seven_days_ago)
            .group_by(cast(ChatSession.created_at, Date))
        )
        chat_trend_result = await db.execute(chat_trend_query)
        chat_counts = {row.date: int(row.total) for row in chat_trend_result}

        activity_trend = []
        for i in range(6, -1, -1):
            day = (utcnow() - timedelta(days=i)).date()
            count = doc_counts.get(day, 0) + chat_counts.get(day, 0)
            activity_trend.append(count)

        return {
            "conversation_count": conversation_count,
            "message_count": int(message_count),
            "file_count": file_count,
            "knowledge_count": knowledge_count,
            "storage_used": int(storage_used),
            "storage_limit": int(settings.USER_STORAGE_LIMIT_BYTES),
            "activity_trend": activity_trend,
        }
    except Exception as e:
        logger.exception(f"Error in get_user_stats: {str(e)}")
        # issue #301（批 C）：查询失败不再伪装成「面板全零」的成功响应。
        # 带身份的降级形态：既有键全部保持（dashboard/user.vue 与
        # profile 页只读各自字段，加字段不破坏契约）；degraded/reason
        # 供消费方区分「查不了」与「新用户真的都是 0」。
        return {
            "conversation_count": 0,
            "message_count": 0,
            "file_count": 0,
            "knowledge_count": 0,
            "storage_used": 0,
            "storage_limit": int(settings.USER_STORAGE_LIMIT_BYTES),
            "activity_trend": [0] * 7,
            "degraded": True,
            "reason": "个人统计查询失败，数据暂不可用",
        }


@router.get("/", response_model=dict, summary="获取用户列表")
async def get_users(
    skip: int = Query(0, ge=0),
    limit: int = Query(100, ge=1, le=200),
    current_user: User = Depends(get_current_user),
    has_permission: bool = Depends(permission_required([PermissionType.VIEW_USER_DETAIL])),
    db: AsyncSession = Depends(get_db),
):
    """获取用户列表（管理员功能）- 仅显示当前组织下的用户"""
    try:
        # 组织隔离：只返回同一组织的用户；A4 生命周期：已停用（软删）用户
        # 不再出现在列表（其 is_active=False，由 delete_user / update_user_admin
        # 置位），避免删除后仍以「活跃成员」身份被展示与分配。
        conditions = [User.is_active.is_(True)]
        effective_org_id = get_user_org_id(current_user)
        if effective_org_id is not None:
            conditions.append(User.organization_id == effective_org_id)
        else:
            conditions.append(User.id == current_user.id)

        total_result = await db.execute(select(func.count(User.id)).where(*conditions))
        total = total_result.scalar()

        result = await db.execute(
            select(User)
            .where(*conditions)
            .offset(skip)
            .limit(limit)
            .order_by(User.created_at.desc())
        )
        users = result.scalars().all()

        user_list = []
        for user in users:
            user_list.append(
                {
                    "id": user.id,
                    "username": user.username,
                    "email": user.email,
                    "full_name": user.full_name,
                    "organization_id": user.organization_id,
                    "role": user.role,
                    "is_active": user.is_active,
                    "created_at": user.created_at.isoformat() if user.created_at else None,
                    "last_login_at": user.last_login_at.isoformat() if user.last_login_at else None,
                }
            )

        return {"total": total, "skip": skip, "limit": limit, "users": user_list}

    except Exception as e:
        raise AppError(f"获取用户列表失败: {str(e)}")


@router.get("/{user_id}", response_model=dict, summary="获取用户信息")
async def get_user(
    user_id: int,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    has_permission: bool = Depends(permission_required([PermissionType.VIEW_USER_DETAIL])),
):
    """获取用户信息 - 仅允许查看同组织用户"""
    result = await db.execute(select(User).where(User.id == user_id))
    user = result.scalar_one_or_none()

    if not user:
        raise NotFoundError("用户不存在")

    # 组织隔离：不允许查看其他组织的用户（超级管理员除外）；
    # 安全加固：无组织用户一律拒绝（fail closed），不再绕过隔离。
    # V4-H3：绑定组织超管 Key 只在绑定组织内生效。
    current_org_id = get_user_org_id(current_user)
    if not is_platform_admin_unbound(current_user):
        if current_org_id is None or user.organization_id != current_org_id:
            raise AuthorizationError("无权查看该用户信息")

    # 安全解析 bio
    bio_val = ""
    if user.preferences:
        try:
            pref = json.loads(user.preferences)
            bio_val = pref.get("bio", "") if isinstance(pref, dict) else ""
        except (json.JSONDecodeError, TypeError):
            bio_val = ""

    return {
        "id": user.id,
        "username": user.username,
        "email": user.email,
        "full_name": user.full_name,
        "nickname": user.full_name or user.username,
        "phone": user.phone,
        "avatar_url": user.avatar_url,
        "bio": bio_val,
        "organization_id": user.organization_id,
        "role": user.role,
        "is_active": user.is_active,
        "created_at": user.created_at,
        "last_login_at": user.last_login_at,
        "preferences": user.preferences,
    }


@router.put(
    "/{user_id}/role",
    response_model=dict,
    summary="修改用户角色",
    dependencies=[Depends(require_scope("credentials:manage"))],
)
async def update_user_role(
    user_id: int,
    role: str,
    current_user: User = Depends(get_current_user),
    has_permission: bool = Depends(permission_required([PermissionType.MANAGE_USER_ROLES])),
    db: AsyncSession = Depends(get_db),
):
    """修改用户角色（管理员功能）"""
    try:
        result = await db.execute(select(User).where(User.id == user_id))
        user = result.scalar_one_or_none()

        if not user:
            raise NotFoundError("用户不存在")

        if role not in ["user", "admin"]:
            raise ValidationError("无效的角色")

        if user.id == current_user.id:
            raise ValidationError("不能修改自己的角色")

        # 安全加固：非超管仅能修改同组织成员的角色，禁止跨组织提权。
        # 先做归属校验，避免跨组织目标暴露「是否平台超管」的枚举 oracle。
        current_org_id = get_user_org_id(current_user)
        if not is_platform_admin_unbound(current_user) and (
            user.organization_id != current_org_id or current_org_id is None
        ):
            raise AuthorizationError("无权修改该用户的角色")

        # W0-1：非未绑定平台管理员不得改动平台超管的角色标签/组织角色关联。
        if user.is_superuser and not is_platform_admin_unbound(current_user):
            raise AuthorizationError("无权修改该用户的角色")

        # 安全加固：角色变更立即对后续请求生效（身份由每次请求回源 DB 决定）。
        # W0-1：组织管理员权限写入 per-org 角色关联（唯一权威）；users.role
        # 仅作为展示标签保留，任何鉴权路径都不读取。
        old_role = user.role
        if user.organization_id is not None:
            await permission_service.set_org_admin(
                db, user_id, user.organization_id, role == "admin"
            )
        user_obj: Any = user
        user_obj.role = role
        await _log_user_activity(
            db,
            current_user.id,
            action="update_role",
            target_type="user",
            target_id=str(user_id),
            detail=f"将用户 {user.username} 的角色从 {old_role} 改为 {role}",
        )
        await db.commit()
        return {"message": "用户角色修改成功", "user_id": user_id, "new_role": role}
    except (AppError, NotFoundError, ValidationError, AuthorizationError, ConflictError):
        raise
    except Exception as e:
        raise AppError(f"修改用户角色失败: {str(e)}")


@router.delete(
    "/{user_id}",
    response_model=dict,
    summary="删除用户",
    dependencies=[Depends(require_scope("credentials:manage"))],
)
async def delete_user(
    user_id: int,
    current_user: User = Depends(get_current_user),
    has_permission: bool = Depends(permission_required([PermissionType.DELETE_USER])),
    db: AsyncSession = Depends(get_db),
):
    """删除用户（管理员功能）"""
    try:
        result = await db.execute(select(User).where(User.id == user_id))
        user = result.scalar_one_or_none()

        if not user:
            raise NotFoundError("用户不存在")
        # 安全加固（S2）：与 update_user_role 一致 —— 非超管（或无组织用户）
        # 不得删除别的组织（或其他租户）的用户。
        # V4-H3：绑定组织超管 Key 只在绑定组织内生效。
        current_org_id = get_user_org_id(current_user)
        if not is_platform_admin_unbound(current_user) and (
            current_org_id is None or user.organization_id != current_org_id
        ):
            raise AuthorizationError("无权删除该用户")
        if user.id == current_user.id:
            raise ValidationError("不能删除自己的账户")
        if user.is_superuser:
            raise AuthorizationError("不能删除超级管理员账户")

        user_to_deactivate: Any = user
        user_to_deactivate.is_active = False
        # 批次七十五 H-06/M-12：彻底停用 = 撤销全部会话分享 + 停用其触发器。
        revoked_share_links = await revoke_session_shares(db, user_id=user_id)
        disabled_triggers = await disable_triggers_for_creator(db, user_id, reason="user_deleted")
        await _log_user_activity(
            db,
            current_user.id,
            action="delete_user",
            target_type="user",
            target_id=str(user_id),
            detail=f"删除用户 {user.username}",
        )
        await db.commit()
        return {
            "message": "用户删除成功",
            "user_id": user_id,
            "username": user.username,
            "revoked_share_links": revoked_share_links,
            "disabled_triggers": disabled_triggers,
        }
    except (AppError, NotFoundError, ValidationError, AuthorizationError, ConflictError):
        raise
    except Exception as e:
        raise AppError(f"删除用户失败: {str(e)}")


@router.put("/me", response_model=UserInfoResponse, summary="更新个人信息")
async def update_user_profile(
    user_in: UserUpdateProfile,
    request: Request,
    current_user: User = Depends(auth_service.get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """更新当前登录用户信息 (✅ 修复了页面刷新导致无限发送通知的Bug)"""
    try:
        current_user = await db.merge(current_user)
        has_changed = False  # 标志位：是否真正发生了数据变更

        # 对比字段变化
        current_user_obj: Any = current_user

        if user_in.full_name is not None and current_user_obj.full_name != user_in.full_name:
            current_user_obj.full_name = user_in.full_name
            has_changed = True

        # 邮箱不允许修改，避免重复问题
        # if user_in.email is not None and current_user.email != user_in.email:
        #     result = await db.execute(select(User).where(User.email == user_in.email))
        #     if result.scalar_one_or_none():
        #          raise ValidationError("Email already registered")
        #     current_user_obj.email = user_in.email
        #     has_changed = True

        if user_in.phone is not None and current_user.phone != user_in.phone:
            current_user_obj.phone = user_in.phone
            has_changed = True

        if user_in.avatar_url is not None and current_user.avatar_url != user_in.avatar_url:
            current_user_obj.avatar_url = user_in.avatar_url
            has_changed = True

        # 处理 preferences (包含 bio)
        current_pref_str = current_user.preferences
        pref_dict = {}
        try:
            if current_pref_str and (
                current_pref_str.strip().startswith("{") or current_pref_str.strip().startswith("[")
            ):
                pref_dict = json.loads(current_pref_str)
                if not isinstance(pref_dict, dict):
                    pref_dict = {"bio": current_pref_str}
            elif current_pref_str:
                pref_dict = {"bio": current_pref_str}
        except (json.JSONDecodeError, TypeError):
            pref_dict = {"bio": current_pref_str} if current_pref_str else {}

        # 检查 bio 或 preferences 是否真的变化了
        if user_in.bio is not None and pref_dict.get("bio") != user_in.bio:
            pref_dict["bio"] = user_in.bio
            has_changed = True

        if user_in.preferences is not None:
            # 简单校验是否有新键值对（排除主题变更，主题变更不触发通知）
            for k, v in user_in.preferences.items():
                if k == "theme":
                    # 主题变更只更新，不计入 has_changed
                    pref_dict[k] = v
                elif pref_dict.get(k) != v:
                    pref_dict[k] = v
                    has_changed = True

        if has_changed:
            current_user_obj.preferences = json.dumps(pref_dict, ensure_ascii=False)
            await create_notification(
                db,
                user_id=current_user.id,
                title="个人资料已更新",
                content="您的个人资料信息已成功更新。",
                type="account",
                target_route="Profile",
                target_id=str(current_user.id),
            )
            await _log_user_activity(
                db,
                current_user.id,
                action="profile_updated",
                request=request,
                target_type="user",
                target_id=str(current_user.id),
                detail="更新个人资料",
            )

        await db.commit()
        await db.refresh(current_user)

        bio_response = pref_dict.get("bio", "")

        return {
            "id": current_user.id,
            "username": current_user.username,
            "email": current_user.email,
            "full_name": current_user.full_name,
            "phone": current_user.phone,
            "avatar_url": current_user.avatar_url,
            "bio": bio_response,
            "organization_id": current_user.organization_id,
            "role": current_user.role,
            "is_active": current_user.is_active,
            "created_at": current_user.created_at,
            "last_login_at": current_user.last_login_at,
            "preferences": current_user.preferences,
            # 安全加固：只返回掩码，不泄露完整 API Key
            "api_key": _mask_api_key(current_user.api_key),
        }
    except (AppError, NotFoundError, ValidationError, AuthorizationError, ConflictError):
        raise
    except Exception as e:
        raise AppError(f"更新个人信息失败: {str(e)}")


@router.put("/password", response_model=dict, summary="修改密码")
async def update_password(
    password_in: UserUpdatePassword,
    request: Request,
    current_user: User = Depends(auth_service.get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """修改当前用户密码"""
    try:
        # 安全加固：从 DB 重新加载用户校验旧密码（Redis 缓存不含 hashed_password）
        db_user = await db.get(User, current_user.id)
        if db_user is None:
            raise ValidationError("用户不存在")
        if not auth_service.verify_password(password_in.old_password, db_user.hashed_password):
            raise ValidationError("旧密码错误")

        # 批次七十五 H-02：走统一改密服务（写 password_changed_at），并撤销
        # 全部登录会话/刷新令牌 + 作废未使用的重置令牌。此前这里直接改 hash，
        # 旧 access token 还能用满 24h、旧 refresh token 还能无限续期。
        await auth_service.update_user_password(db, current_user.id, password_in.new_password)
        revoked_sessions = await password_reset_service.revoke_sessions(db, current_user.id)
        invalidated_resets = await password_reset_service.invalidate_tokens(db, current_user.id)

        await create_notification(
            db,
            user_id=current_user.id,
            title="安全提醒：密码已修改",
            content="您的账户密码刚刚已修改成功。如果不是您本人操作，请立即联系管理员。",
            type="security",
            target_route="Profile",
            target_id=str(current_user.id),
        )
        await _log_user_activity(
            db,
            current_user.id,
            action="password_changed",
            request=request,
            target_type="user",
            target_id=str(current_user.id),
            detail=f"修改账户密码（撤销 {revoked_sessions} 个登录会话）",
        )

        await db.commit()
        return {
            "message": "密码修改成功",
            "revoked_sessions": revoked_sessions,
            "invalidated_reset_tokens": invalidated_resets,
        }
    except (AppError, NotFoundError, ValidationError, AuthorizationError, ConflictError):
        raise
    except Exception as e:
        raise AppError(f"修改密码失败: {str(e)}")


@router.post(
    "/api-key",
    response_model=dict,
    summary="生成新的 API Key（已弃用）",
    deprecated=True,
    dependencies=[Depends(require_scope("credentials:manage"))],
)
async def generate_api_key(
    request: Request,
    current_user: User = Depends(auth_service.get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """为当前用户生成新的 API Key (如果已存在则覆盖)。

    DEPRECATED（B3 死设定清理）：个人 API Key 无任何消费方，Profile UI 入口
    已移除。端点保留一个 minor 供既有集成迁移，随后删除；请勿新增调用方。
    """
    try:
        new_key = f"sk-{secrets.token_urlsafe(32)}"
        current_user_obj: Any = current_user
        current_user_obj.api_key = new_key

        await create_notification(
            db,
            user_id=current_user.id,
            title="API Key 已更新",
            content="您刚刚生成了新的 API Key，旧的 Key 已失效。",
            type="security",
            target_route="Profile",
            target_id=str(current_user.id),
        )
        await _log_user_activity(
            db,
            current_user.id,
            action="api_key_generated",
            request=request,
            target_type="api_key",
            target_id=str(current_user.id),
            detail="生成新的 API Key",
        )

        await db.commit()
        return {"api_key": new_key}
    except Exception as e:
        await db.rollback()
        raise AppError(f"生成 API Key 失败: {str(e)}")


@router.delete(
    "/api-key",
    response_model=dict,
    summary="撤销 API Key（已弃用）",
    deprecated=True,
    dependencies=[Depends(require_scope("credentials:manage"))],
)
async def revoke_api_key(
    request: Request,
    current_user: User = Depends(auth_service.get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """撤销当前用户的 API Key。

    DEPRECATED（B3 死设定清理）：个人 API Key 无任何消费方，Profile UI 入口
    已移除。端点保留一个 minor 供既有集成迁移，随后删除；请勿新增调用方。
    """
    try:
        current_user_obj: Any = current_user
        current_user_obj.api_key = None
        await _log_user_activity(
            db,
            current_user.id,
            action="api_key_revoked",
            request=request,
            target_type="api_key",
            target_id=str(current_user.id),
            detail="撤销 API Key",
        )
        await db.commit()
        return {"message": "API Key 已成功撤销"}
    except Exception as e:
        await db.rollback()
        raise AppError(f"撤销 API Key 失败: {str(e)}")

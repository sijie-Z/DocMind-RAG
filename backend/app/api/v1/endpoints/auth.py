"""
DocMind 文档问答与合同核验平台 - 认证端点
"""

import asyncio
import hashlib
import json
import logging
import secrets
import time as time_module
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote, urlencode

from fastapi import APIRouter, Depends, Form, HTTPException, Request, Response
from fastapi.encoders import jsonable_encoder
from fastapi.responses import RedirectResponse
from fastapi.security import OAuth2PasswordBearer, OAuth2PasswordRequestForm
from pydantic import BaseModel, EmailStr, Field, field_validator
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.database import get_db
from app.core.security import get_current_user, is_org_admin
from app.core.time_utils import utcnow
from app.exceptions import (
    AppError,
    AuthenticationError,
    ConflictError,
    MFARequiredError,
    NotFoundError,
    RateLimitError,
    ServiceUnavailableError,
    ValidationError,
)
from app.models.organization import Organization
from app.models.user import User
from app.models.user_audit import UserLoginSession
from app.schemas.auth import ChangePasswordRequest, UpdateProfileRequest
from app.services import email_service, identity_rate_limit, sso_service
from app.services.audit_service import audit_service
from app.services.auth_service import _auth_failed, auth_service, token_predates_password_change
from app.services.invitation_service import invitation_service
from app.services.mfa_service import mfa_service
from app.services.password_reset_service import password_reset_service
from app.services.permission_service import permission_service

logger = logging.getLogger(__name__)

router = APIRouter()

# OAuth2配置
oauth2_scheme = OAuth2PasswordBearer(tokenUrl="/api/v1/auth/login")


# 请求模型
class LoginRequest(BaseModel):
    username: str
    password: str
    # 批次六十八：启用 MFA 的账号需要第二步验证码（TOTP 或一次性恢复码）。
    # 二者都缺省 → 返回 ``MFA_REQUIRED`` 挑战，客户端展示输入框后重试。
    totp_code: str | None = Field(default=None, max_length=32)
    recovery_code: str | None = Field(default=None, max_length=64)


class RegisterRequest(BaseModel):
    # 与 users 表列宽对齐（username VARCHAR(50) / email VARCHAR(100) / full_name VARCHAR(100)）：
    # 超长输入在 schema 层直接 422，不再落到数据库触发 DataError → 500（并避免 SQL 细节外泄）。
    username: str = Field(min_length=3, max_length=50)
    email: EmailStr
    password: str
    full_name: str | None = Field(default=None, max_length=100)

    @field_validator("email")
    @classmethod
    def validate_email_length(cls, v: EmailStr) -> EmailStr:
        if len(str(v)) > 100:
            raise ValueError("邮箱长度不能超过100位")
        return v

    # 安全加固：禁止注册时自选组织（防越权加入任意组织读取文档）。
    # 注册成功后由服务端自动创建个人组织（owner=本人，见 /register 端点），
    # 不并入任何既有组织。

    @field_validator("password")
    @classmethod
    def validate_password(cls, v: str) -> str:
        if len(v) < 8:
            raise ValueError("密码长度不能少于8位")
        if len(v) > 128:
            raise ValueError("密码长度不能超过128位")
        return v


class RefreshRequest(BaseModel):
    refresh_token: str


class TokenData(BaseModel):
    access_token: str
    token_type: str = "bearer"
    expires_in: int
    refresh_token: str | None = None
    user_info: dict


class TokenResponse(BaseModel):
    success: bool = True
    message: str = "操作成功"
    data: TokenData


from app.schemas.user import UserInfoResponse


@router.get("/ensure-demo", response_model=dict)
async def ensure_demo():
    """创建或重置演示账号（仅开发模式开启）"""
    if not settings.ENABLE_ENSURE_DEMO_ENDPOINT:
        raise NotFoundError()
    from app.core.ensure_demo_user import ensure_demo_user

    await ensure_demo_user()
    return {"success": True, "message": "演示账号已就绪"}


async def _issue_login_tokens(
    db: AsyncSession,
    user: User,
    request: Request,
    *,
    enrollment_required: bool = False,
) -> dict[str, Any]:
    """签发登录令牌 + 登录会话 + user_info（密码登录与 SSO 共用）。

    事务由调用方管理：本函数只 flush，不 commit；调用方在审计/一次性 code
    落库后统一提交。登录会话创建失败与既有行为一致：非致命、回滚后继续签发
    token（refresh token 将不带 session_id）。

    批次七十八：``enrollment_required=True`` 时 access/refresh token 都带
    ``mfa_enrollment_required`` claim，``get_current_user`` 据此只放行 MFA
    绑定端点；完成绑定后该限制按 DB 实时状态自动解除（见 auth_service）。
    """
    session_id = None
    login_session = None
    try:
        # 批次七十五 H-02：先落登录会话拿到 id，再用它签发 access token。
        # token_hash 暂用随机占位值（列非空唯一），拿到真实 token 后回填。
        login_session = UserLoginSession(
            user_id=user.id,
            token_hash=hashlib.sha256(secrets.token_hex(16).encode("utf-8")).hexdigest(),
            device_name=request.headers.get("sec-ch-ua-platform") or "Web",
            ip_address=(
                request.headers.get("x-forwarded-for")
                or (request.client.host if request.client else None)
            ),
            user_agent=request.headers.get("user-agent"),
            is_active=True,
        )
        db.add(login_session)
        await db.flush()
        session_id = login_session.id
    except Exception as db_err:
        logger.warning(f"Failed to record login session (non-critical): {db_err}")
        await db.rollback()

    token_data: dict[str, Any] = {
        "sub": user.username,
        "user_id": user.id,
        "role": getattr(user, "role", None) or "user",
        "organization_id": getattr(user, "organization_id", None),
    }
    if session_id is not None:
        # access token 绑定登录会话：会话被「下线设备」/改密撤销后，
        # get_current_user 立即拒绝，不再等 access token 自然过期。
        token_data["session_id"] = session_id
    if enrollment_required:
        token_data["mfa_enrollment_required"] = True
    access_token = auth_service.create_access_token(data=token_data)
    if login_session is not None and session_id is not None:
        login_session.token_hash = hashlib.sha256(access_token.encode("utf-8")).hexdigest()

    refresh_data: dict[str, Any] = {"sub": user.username, "user_id": user.id}
    if session_id is not None:
        refresh_data["session_id"] = session_id
    if enrollment_required:
        refresh_data["mfa_enrollment_required"] = True
    refresh_token = auth_service.create_refresh_token(data=refresh_data)

    user_info = {
        "id": user.id,
        "username": user.username,
        "email": user.email or "",
        "full_name": getattr(user, "full_name", None) or None,
        "organization_id": getattr(user, "organization_id", None),
        "role": user.role or "user",
        # W0-1：平台管理员只认显式 is_superuser（users.role 不再参与鉴权）
        "is_superuser": bool(getattr(user, "is_superuser", False)),
        "is_org_admin": await is_org_admin(db, user, user.organization_id),
        # 批次七十八：组织强制 MFA 时的受限会话标记（前端跳转强制绑定页）。
        "mfa_enrollment_required": bool(enrollment_required),
        # 前端按 RBAC 显隐入口：登录即下发权限集（见 GET /users/me 同字段）
        "permissions": sorted(
            await permission_service.get_user_permissions(db, user, user.organization_id)
        ),
        "preferences": getattr(user, "preferences", None),
    }
    # 响应体防御：存在不可序列化字段时退回简化结构（与既有密码登录一致）。
    try:
        json.dumps(jsonable_encoder(user_info))
    except Exception as ser_err:
        logger.warning(f"user_info 序列化失败，使用简化结构: {ser_err}")
        user_info = {
            k: v
            for k, v in user_info.items()
            if v is not None or k in ("id", "username", "email", "role")
        }
        user_info.setdefault("full_name", None)
        user_info.setdefault("organization_id", None)
        user_info.setdefault("preferences", None)
        json.dumps(user_info)

    return {
        "access_token": access_token,
        "token_type": "bearer",
        "expires_in": settings.ACCESS_TOKEN_EXPIRE_MINUTES * 60,
        "refresh_token": refresh_token,
        "user_info": user_info,
    }


@dataclass(frozen=True)
class _MfaChallengeResult:
    """MFA 第二步结果（审计写入由调用方在事务提交后执行）。

    批次八十 HIGH：登录事务在 ``authenticate_user`` 写 ``last_login_at`` 时
    已对 ``users`` 行持有 InnoDB X 锁；审计写独立 session 的 FK 校验需要该行
    S 锁，若在提交前写会等待 ``innodb_lock_wait_timeout``（实测 50s）并丢行。
    ``recovery_used`` 非 None 表示本次使用了第二因子、需要在提交后补写
    ``mfa_login`` 审计。
    """

    enrollment_required: bool
    recovery_used: bool | None = None


async def _enforce_mfa_challenge(
    request: Request,
    db: AsyncSession,
    user: User,
    *,
    totp_code: str | None,
    recovery_code: str | None,
) -> _MfaChallengeResult:
    """密码正确后的第二步验证（批次六十八；批次七十八补组织强制）。

    返回 ``_MfaChallengeResult``：``enrollment_required`` 为 True 时本次登录
    只能拿到**受限会话**（仅 MFA 绑定端点可用），调用方据此给 token 加 claim；
    ``recovery_used`` 非 None 时调用方必须在事务提交后写 ``mfa_login`` 审计。
    审计刻意不在本函数内写成功行：提交前的独立 session 会与登录事务的
    users 行 X 锁发生 FK 等待（批次八十 HIGH）。

    - 全局功能关闭 → 放行（平台 kill switch 优先）；
    - 已启用 MFA 但未提供任何验证码 → ``MFA_REQUIRED`` 挑战（401，客户端
      据此展示输入框；不签发任何 token）；
    - 验证码错误 → 记一次登录失败（沿用账号锁定）+ 统一认证失败；
    - TOTP 重放（步进 <= last_used_step）→ 拒绝；
    - 恢复码一次性消费；
    - 未启用 MFA 且组织 ``require_mfa`` → 返回 enrollment_required=True
      （受限会话，前端跳强制绑定引导）。

    任何分支都**不**记录 secret/恢复码原文。
    """
    if not mfa_service.feature_enabled():
        # 密码是唯一因子：auth_service.authenticate_user 已清除失败计数。
        return _MfaChallengeResult(False)
    row = await mfa_service.get_enabled_row(db, user.id)
    if row is None:
        # 组织强制 MFA：该账号尚未绑定 → 受限会话（不是 401 挑战，因为
        # 用户此时没有可输入的验证码，必须先完成绑定）。
        return _MfaChallengeResult(await mfa_service.is_enrollment_required(db, user))
    if not totp_code and not recovery_code:
        raise MFARequiredError(detail={"mfa_required": True})

    await identity_rate_limit.enforce(
        "mfa_login",
        str(user.id),
        limit=int(getattr(settings, "MFA_VERIFY_MAX_PER_MINUTE", 10)),
        window_seconds=60,
    )
    verified = False
    used_recovery = False
    if recovery_code:
        verified = await mfa_service.consume_recovery_code(db, user.id, recovery_code)
        used_recovery = verified
    if not verified and totp_code:
        verified = await mfa_service.verify_login_code(db, user.id, totp_code)

    if not verified:
        # 失败审计必须持久化，但提交前的 FK 会等待 users 行 X 锁。先回滚
        # 释放登录事务（也丢弃尚未成功的 last_login_at），再独立写审计。
        user_id = int(user.id)
        username = user.username
        await auth_service.record_login_failure(username)
        await db.rollback()
        await audit_service.log_activity(
            user_id=user_id,
            action="mfa_login_failed",
            target_type="auth",
            target_id=str(user_id),
            detail="两步验证失败",
            request=request,
        )
        logger.warning("mfa_login_failed user_id=%s", user_id)
        raise AuthenticationError("两步验证码无效")

    # 密码步已清过一次；MFA 步也成功才算完整登录，再清一次防止上一步的
    # 失败计数残留（例如先输错一次 TOTP 再输对）。
    await auth_service.clear_login_failures(user.username)
    return _MfaChallengeResult(False, used_recovery)


async def _audit_mfa_login_after_commit(
    request: Request,
    user_id: int,
    recovery_used: bool | None,
) -> None:
    """在登录事务提交后写 mfa_login 审计（独立 session，无 FK 锁等待）。"""
    if recovery_used is None:
        return
    await audit_service.log_activity(
        user_id=user_id,
        action="mfa_login",
        target_type="auth",
        target_id=str(user_id),
        detail='{"recovery_code": true}' if recovery_used else '{"recovery_code": false}',
        request=request,
    )


@router.post("/login", response_model=TokenResponse)
async def login(
    request: Request,
    form_data: OAuth2PasswordRequestForm = Depends(),
    totp_code: str | None = Form(default=None),
    recovery_code: str | None = Form(default=None),
    db: AsyncSession = Depends(get_db),
):
    """用户登录 (form-data)"""
    try:
        logger.info(
            f"Login attempt - username: {form_data.username!r}, ip: {request.client.host if request.client else 'unknown'}"
        )
        user = await auth_service.authenticate_user(db, form_data.username, form_data.password)

        if not user:
            raise AuthenticationError("用户名或密码错误")

        mfa_result = await _enforce_mfa_challenge(
            request,
            db,
            user,
            totp_code=totp_code,
            recovery_code=recovery_code,
        )

        logger.info("Authentication successful. Proceeding to token generation.")
        data = await _issue_login_tokens(
            db, user, request, enrollment_required=mfa_result.enrollment_required
        )

        # 先提交登录事务（释放 users 行 X 锁），再写审计独立 session。
        # 批次八十 HIGH：提交前写审计会因 user_activity_logs.user_id 外键
        # 等待 users 行锁，50s 超时后审计行丢失。
        try:
            await db.commit()
        except Exception as db_err:
            logger.warning(f"Failed to commit login session (non-critical): {db_err}")
            await db.rollback()
        await _audit_mfa_login_after_commit(request, int(user.id), mfa_result.recovery_used)
        await audit_service.log_activity(
            user_id=user.id,
            action="login",
            target_type="auth",
            target_id=str(user.id),
            detail="用户登录成功",
            request=request,
        )

        logger.info("Preparing final successful login response.")
        return {"success": True, "message": "登录成功", "data": data}

    except (AuthenticationError, RateLimitError, ServiceUnavailableError):
        raise
    except Exception as e:
        logger.exception("登录过程异常")
        raise AppError("登录失败", detail=str(e) if settings.EXPOSE_EXCEPTION_DETAIL else None)


from app.models.notification import Notification


@router.post("/login/json", response_model=TokenResponse)
async def login_json(
    request: Request,
    body: LoginRequest,
    db: AsyncSession = Depends(get_db),
):
    """Login with JSON body."""
    try:
        logger.info(f"Login (JSON) attempt - username: {body.username!r}")
        user = await auth_service.authenticate_user(db, body.username, body.password)
        if not user:
            raise AuthenticationError("用户名或密码错误")
        mfa_result = await _enforce_mfa_challenge(
            request,
            db,
            user,
            totp_code=body.totp_code,
            recovery_code=body.recovery_code,
        )
        data = await _issue_login_tokens(
            db, user, request, enrollment_required=mfa_result.enrollment_required
        )
        # 提交登录会话：refresh token 绑定了 session_id，会话行必须在返回前落库——
        # 否则 get_db 关闭时未提交事务被回滚，/auth/refresh 会对刚签发的 token 恒定 401。
        try:
            await db.commit()
        except Exception as db_err:
            logger.warning(f"Failed to commit login session (non-critical): {db_err}")
            await db.rollback()
        # 提交后再写 MFA 审计（独立 session，避免 users 行 FK 锁等待）。
        await _audit_mfa_login_after_commit(request, int(user.id), mfa_result.recovery_used)
        return {"success": True, "message": "登录成功", "data": data}
    except (AuthenticationError, RateLimitError, ServiceUnavailableError):
        raise
    except Exception as e:
        logger.exception("login_json 异常")
        raise AppError("登录失败", detail=str(e) if settings.EXPOSE_EXCEPTION_DETAIL else None)


@router.post("/register", response_model=TokenResponse)
async def register(register_data: RegisterRequest, db: AsyncSession = Depends(get_db)):
    """用户注册"""
    try:
        # 检查用户名是否已存在
        existing_user = await auth_service.get_user_by_username(db, register_data.username)

        if existing_user:
            raise ConflictError("用户名已存在")

        # 检查邮箱是否已存在
        existing_email = await auth_service.get_user_by_email(db, register_data.email)

        if existing_email:
            raise ConflictError("邮箱已被使用")

        # 创建新用户 + 个人组织 + 欢迎通知
        # 使用 savepoint 是因为前面的查询已开启隐式事务
        async with db.begin_nested():
            user = await auth_service.create_user(
                db,
                username=register_data.username,
                email=register_data.email,
                password=register_data.password,
                full_name=register_data.full_name,
                organization_id=None,  # 先置空，个人组织建好后回填（同 ensure_demo_user 的自举顺序）
            )

            # issue #242 收尾（用户面洞口）：开放注册却无任何组织 → 所有组织域功能一律
            # 403，新用户注册即死路（实测：连 Agent 问答都进不去）。安全加固的本意是
            # "不自动并入既有组织"（防跨租户数据泄漏），保持不变；改为注册时自动创建
            # **个人组织**（owner=本人，服务层自动加成员），注册即可用、隔离仍成立。
            from app.services.organization_service import organization_service

            org_name = f"{user.username} 的空间"
            if await organization_service.get_organization_by_name(db, org_name):
                # 同名兜底——该分支真实可达，勿按"不可达"删除：持有建组织权限者
                # 可先预建同名组织；MySQL utf8mb4_unicode_ci 下名称比较不区分
                # 大小写/重音，近名也会命中；用户行被 DB 层删除后用户名可复用。
                org_name = f"{user.username}-{user.id} 的空间"
                if await organization_service.get_organization_by_name(db, org_name):
                    # 二级兜底名再被占（同样需预构造该前置条件）时追加随机后缀：
                    # 组织名有 UNIQUE 约束，绝不因重名抛 IntegrityError → 注册 500
                    # （issue #254 第 3 条）
                    org_name = f"{user.username}-{user.id}-{secrets.token_hex(4)} 的空间"
            org = await organization_service.create_organization(
                db,
                {"name": org_name, "description": "注册时自动创建的个人空间", "is_private": True},
                owner_id=user.id,
            )
            user.organization_id = org.id

            welcome_notification = Notification(
                user_id=user.id,
                title="欢迎加入 DocMind",
                content=f"亲爱的 {user.full_name or user.username}，欢迎使用 DocMind。上传制度、模板或合同后即可提问，答案会带上出处；合同版本比对在「合同核验」里做。",
                is_read=False,
            )
            db.add(welcome_notification)

        await db.commit()

        # 生成访问令牌 - 包含完整的用户信息和组织标签
        access_token = auth_service.create_access_token(
            data={
                "sub": user.username,
                "user_id": user.id,
                "role": user.role,
                "organization_id": user.organization_id,
                "username": user.username,
                "email": user.email,
            }
        )

        # 生成刷新令牌
        refresh_token = auth_service.create_refresh_token(
            data={
                "sub": user.username,
                "user_id": user.id,
                "role": user.role,
                "organization_id": user.organization_id,
            }
        )

        return {
            "success": True,
            "message": "注册成功",
            "data": {
                "access_token": access_token,
                "token_type": "bearer",
                "expires_in": settings.ACCESS_TOKEN_EXPIRE_MINUTES * 60,
                "refresh_token": refresh_token,
                "user_info": {
                    "id": user.id,
                    "username": user.username,
                    "email": user.email,
                    "full_name": user.full_name,
                    "organization_id": user.organization_id,
                    "role": user.role,
                },
            },
        }

    except ConflictError:
        raise
    except Exception as e:
        logger.error(f"注册失败: {e}", exc_info=True)
        raise AppError("注册失败", detail=str(e) if settings.EXPOSE_EXCEPTION_DETAIL else None)


@router.post("/refresh", response_model=TokenResponse)
async def refresh_token(body: RefreshRequest, db: AsyncSession = Depends(get_db)):
    """刷新访问令牌（含轮换与吊销校验）"""
    try:
        # 验证刷新令牌
        payload = auth_service.verify_token(body.refresh_token)

        if not payload or payload.get("type") != "refresh":
            raise AuthenticationError("无效的刷新令牌")

        # 安全加固：已被吊销的 refresh token 不得续期
        if await auth_service.is_token_blacklisted(body.refresh_token):
            raise AuthenticationError("刷新令牌已失效，请重新登录")

        # 安全加固：refresh token 绑定登录会话——"下线设备"后该会话被置失效，
        # 对应 refresh token 的续期必须被拒绝。
        session_id = payload.get("session_id")
        if session_id is not None:
            sess_result = await db.execute(
                select(UserLoginSession).where(UserLoginSession.id == int(session_id))
            )
            login_session = sess_result.scalar_one_or_none()
            if not login_session or not login_session.is_active:
                raise AuthenticationError("登录会话已失效，请重新登录")

        username = payload.get("sub")
        user_id = int(payload.get("user_id", 0))

        # 获取用户信息
        user = await auth_service.get_user_by_id(db, user_id)

        if not user or user.username != username:
            # 与其他认证失败共用同一响应：不得暴露账户是否存在（否则与下面的
            # 「账号已被禁用」构成用户枚举 oracle，见 issue #82）
            logger.warning(f"user_not_found: 刷新令牌指向的用户 {user_id} 不存在")
            raise _auth_failed()

        # 安全加固：被禁用用户不得刷新
        if not user.is_active:
            logger.warning(f"user_inactive: 用户 {user_id} 已被禁用，拒绝刷新")
            raise _auth_failed()

        # 批次六十八：密码变更后，签发时间早于变更时刻的 refresh token 一律拒绝。
        # 覆盖没有 session_id 的 refresh token（注册/历史签发），与密码重置的
        # 「撤销全部登录会话」共同构成完整吊销面（批次七十五统一走同一判定）。
        if token_predates_password_change(payload, user):
            logger.warning("refresh_rejected_after_password_change user_id=%s", user_id)
            raise AuthenticationError("密码已变更，请重新登录")

        # 生成新的访问令牌（与登录 token 的 claims 保持一致）
        # 批次七十八/八十：受限会话按 **DB 实时策略** 重新判定，而不是复制
        # 旧 token 的 claim。策略上线前签发、无 claim 的 refresh token 在
        # 组织已开启 require_mfa 时也会得到受限标记；完成绑定/关闭策略后
        # 立即解除。
        enrollment_required = await mfa_service.is_enrollment_required(db, user)
        access_data: dict[str, Any] = {
            "sub": username,
            "user_id": user_id,
            "role": user.role,
            "organization_id": user.organization_id,
        }
        if session_id is not None:
            # 轮换后的 access token 继续绑定同一登录会话（H-02）。
            access_data["session_id"] = session_id
        if enrollment_required:
            access_data["mfa_enrollment_required"] = True
        new_access_token = auth_service.create_access_token(data=access_data)
        # 安全加固：refresh token 轮换——旧 refresh 立即吊销，签发新 refresh（保留 session_id）
        await auth_service.blacklist_token(body.refresh_token)
        new_refresh_data: dict[str, Any] = {"sub": username, "user_id": user_id}
        if session_id is not None:
            new_refresh_data["session_id"] = session_id
        if enrollment_required:
            new_refresh_data["mfa_enrollment_required"] = True
        new_refresh_token = auth_service.create_refresh_token(data=new_refresh_data)

        return {
            "success": True,
            "message": "刷新成功",
            "data": {
                "access_token": new_access_token,
                "token_type": "bearer",
                "expires_in": settings.ACCESS_TOKEN_EXPIRE_MINUTES * 60,
                "refresh_token": new_refresh_token,
                "user_info": {
                    "id": user.id,
                    "username": user.username,
                    "email": user.email,
                    "full_name": user.full_name,
                    "organization_id": user.organization_id,
                    "role": user.role,
                    "mfa_enrollment_required": bool(enrollment_required),
                },
            },
        }

    except AuthenticationError:
        raise
    except AppError:
        # 吊销链 fail-closed（issue #291）：`is_token_blacklisted` / `blacklist_token`
        # 在 Redis 不可用时抛 `ServiceUnavailableError`（自带 503），不得被下面的
        # `except Exception` 重包成 500。放行其余 AppError 亦符合本仓库「控制流异常
        # 不被兜底改写」的既有方向（issue #85 / #90 / #98）。
        raise
    except HTTPException:
        # 认证决策（_auth_failed()）必须直接成为响应，不能被下面的
        # `except Exception` 吞成 AppError → 500。
        # 与 `auth_service.get_current_user` 的缓存路径是同一类缺陷（issue #85）。
        raise
    except Exception as e:
        raise AppError("刷新令牌失败", detail=str(e) if settings.EXPOSE_EXCEPTION_DETAIL else None)


class LogoutRequest(BaseModel):
    refresh_token: str | None = None


@router.post("/logout", response_model=dict)
async def logout(
    body: LogoutRequest | None = None,
    token: str = Depends(oauth2_scheme),
):
    """用户登出：吊销 access token，若携带 refresh_token 一并吊销（防止登出后继续续期）

    响应语义（issue #291）：**只有 200 才代表服务端吊销已完成**（含「token
    已过期/无效、无需吊销」的 no-op）。Redis 写失败时 `blacklist_token` 抛
    `ServiceUnavailableError` → 503「服务端令牌吊销失败」——此前异常被服务层
    吞掉，本端点恒 200「登出成功」而 token 实际未进黑名单，仍可继续使用。
    客户端收到 5xx 时应清除本地凭证；稍后重试登出即可（吊销幂等）。
    """
    await auth_service.blacklist_token(token)
    if body is not None and body.refresh_token:
        await auth_service.blacklist_token(body.refresh_token)
    return {"message": "登出成功"}


class UserInfoWrapper(BaseModel):
    success: bool = True
    message: str = "获取成功"
    data: UserInfoResponse


@router.get("/me", response_model=UserInfoWrapper)
async def get_current_user_info(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """获取当前用户信息"""
    user_info = UserInfoResponse(
        id=current_user.id,
        username=current_user.username,
        email=current_user.email,
        full_name=current_user.full_name,
        organization_id=current_user.organization_id,
        role=current_user.role,
        is_superuser=current_user.is_superuser,
        is_org_admin=await is_org_admin(db, current_user, current_user.organization_id),
        is_active=current_user.is_active,
        created_at=current_user.created_at,
        preferences=current_user.preferences,
        # 批次七十八：受限会话标记（组织强制 MFA 未绑定）。
        mfa_enrollment_required=await mfa_service.is_enrollment_required(db, current_user),
    )
    return UserInfoWrapper(data=user_info)


@router.put("/me", response_model=UserInfoWrapper)
async def update_current_user(
    body: UpdateProfileRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """更新当前用户信息"""
    try:
        updated_user = await auth_service.update_user(
            db, current_user.id, full_name=body.full_name, email=body.email
        )
        await db.commit()

        user_info = UserInfoResponse.model_validate(updated_user)
        return UserInfoWrapper(data=user_info)

    except Exception as e:
        logger.error(f"更新用户信息失败: {e}", exc_info=True)
        raise AppError(
            "更新用户信息失败", detail=str(e) if settings.EXPOSE_EXCEPTION_DETAIL else None
        )


@router.post("/change-password", response_model=dict)
async def change_password(
    body: ChangePasswordRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """修改密码"""
    try:
        # 安全加固：从 DB 重新加载用户校验旧密码（Redis 缓存不含 hashed_password，
        # 用缓存对象校验必然失败）
        db_user = await db.get(User, current_user.id)
        if db_user is None:
            raise ValidationError("用户不存在")
        if not auth_service.verify_password(body.old_password, db_user.hashed_password):
            raise ValidationError("旧密码错误")

        # 更新密码
        await auth_service.update_user_password(db, current_user.id, body.new_password)
        # 批次七十五 H-02/M-07：改密即撤销全部登录会话（refresh token 绑定
        # 的 session 立即失效；access token 由 password_changed_at 判定失效），
        # 并作废所有未使用的密码重置令牌。
        revoked = await password_reset_service.revoke_sessions(db, current_user.id)
        invalidated = await password_reset_service.invalidate_tokens(db, current_user.id)
        # 安全加固：改密后立即对后续请求生效（身份由每次请求回源 DB 决定）
        await db.commit()

        return {
            "message": "密码修改成功",
            "revoked_sessions": revoked,
            "invalidated_reset_tokens": invalidated,
        }

    except ValidationError:
        raise
    except Exception as e:
        logger.error(f"修改密码失败: {e}", exc_info=True)
        raise AppError("修改密码失败", detail=str(e) if settings.EXPOSE_EXCEPTION_DETAIL else None)


# ── 批次六十八：两步验证（TOTP）──────────────────────────────────────────


def _ensure_mfa_feature() -> None:
    if not mfa_service.feature_enabled():
        raise NotFoundError("两步验证未启用")


class MfaCodeRequest(BaseModel):
    code: str = Field(min_length=1, max_length=32)


class MfaPasswordCodeRequest(BaseModel):
    password: str = Field(min_length=1, max_length=128)
    code: str = Field(min_length=1, max_length=32)


@router.get("/mfa/status", response_model=dict, summary="两步验证状态")
async def get_mfa_status(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    _ensure_mfa_feature()
    status = await mfa_service.status(db, current_user.id)
    return {
        "success": True,
        "data": {
            "enabled": status.enabled,
            "enrolled": status.enrolled,
            "recovery_codes_remaining": status.recovery_codes_remaining,
            "enabled_at": status.enabled_at.isoformat() if status.enabled_at else None,
        },
    }


@router.post("/mfa/enroll", response_model=dict, summary="开始绑定 TOTP（返回一次性 secret/URI）")
async def mfa_enroll(
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """生成 TOTP secret 并返回 otpauth URI；secret 仅此一次返回，不写日志。"""
    _ensure_mfa_feature()
    await identity_rate_limit.enforce(
        "mfa_enroll", str(current_user.id), limit=5, window_seconds=60
    )
    secret, otpauth_uri = await mfa_service.enroll(db, current_user)
    await db.commit()
    await audit_service.log_activity(
        user_id=current_user.id,
        action="mfa_enroll_started",
        target_type="auth",
        target_id=str(current_user.id),
        detail="已生成 TOTP secret，等待验证启用",
        request=request,
    )
    return {
        "success": True,
        "message": "请使用身份验证器扫码并输入验证码完成绑定",
        "data": {"secret": secret, "otpauth_uri": otpauth_uri},
    }


@router.post("/mfa/verify", response_model=dict, summary="验证 6 位码并启用 TOTP")
async def mfa_verify(
    body: MfaCodeRequest,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    _ensure_mfa_feature()
    await identity_rate_limit.enforce(
        "mfa_verify", str(current_user.id), limit=5, window_seconds=60
    )
    recovery_codes = await mfa_service.activate(db, current_user, body.code)
    await db.commit()
    await auth_service.clear_login_failures(current_user.username)
    await audit_service.log_activity(
        user_id=current_user.id,
        action="mfa_enabled",
        target_type="auth",
        target_id=str(current_user.id),
        detail=f"两步验证已启用，生成 {len(recovery_codes)} 个恢复码",
        request=request,
    )
    return {
        "success": True,
        "message": "两步验证已启用，请妥善保存恢复码（仅显示一次）",
        "data": {"recovery_codes": recovery_codes},
    }


@router.post("/mfa/disable", response_model=dict, summary="关闭 TOTP（需密码 + 验证码）")
async def mfa_disable(
    body: MfaPasswordCodeRequest,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    _ensure_mfa_feature()
    await identity_rate_limit.enforce(
        "mfa_manage", str(current_user.id), limit=5, window_seconds=60
    )
    db_user = await db.get(User, current_user.id)
    if db_user is None:
        raise ValidationError("用户不存在")
    if not auth_service.verify_password(body.password, db_user.hashed_password):
        await auth_service.record_login_failure(db_user.username)
        raise ValidationError("密码错误")
    if not await mfa_service.verify_login_code(db, db_user.id, body.code):
        raise ValidationError("验证码无效或已被使用")
    await mfa_service.disable(db, db_user.id)
    await db.commit()
    await audit_service.log_activity(
        user_id=db_user.id,
        action="mfa_disabled",
        target_type="auth",
        target_id=str(db_user.id),
        detail="两步验证已关闭",
        request=request,
    )
    return {"success": True, "message": "两步验证已关闭"}


@router.post(
    "/mfa/recovery-codes/regenerate",
    response_model=dict,
    summary="重新生成恢复码（需密码 + 验证码；旧码立即失效）",
)
async def mfa_regenerate_recovery_codes(
    body: MfaPasswordCodeRequest,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    _ensure_mfa_feature()
    await identity_rate_limit.enforce(
        "mfa_manage", str(current_user.id), limit=5, window_seconds=60
    )
    db_user = await db.get(User, current_user.id)
    if db_user is None:
        raise ValidationError("用户不存在")
    if not auth_service.verify_password(body.password, db_user.hashed_password):
        await auth_service.record_login_failure(db_user.username)
        raise ValidationError("密码错误")
    if not await mfa_service.verify_login_code(db, db_user.id, body.code):
        raise ValidationError("验证码无效或已被使用")
    codes = await mfa_service.regenerate_recovery_codes(db, db_user.id)
    await db.commit()
    await audit_service.log_activity(
        user_id=db_user.id,
        action="mfa_recovery_codes_regenerated",
        target_type="auth",
        target_id=str(db_user.id),
        detail=f"重新生成 {len(codes)} 个恢复码",
        request=request,
    )
    return {
        "success": True,
        "message": "恢复码已重新生成，旧恢复码已全部失效（仅显示一次）",
        "data": {"recovery_codes": codes},
    }


# ── 批次六十八：自助密码重置 ─────────────────────────────────────────────


class ForgotPasswordRequest(BaseModel):
    email: EmailStr

    @field_validator("email")
    @classmethod
    def validate_email_length(cls, v: EmailStr) -> EmailStr:
        if len(str(v)) > 100:
            raise ValueError("邮箱长度不能超过100位")
        return v


class ResetPasswordRequest(BaseModel):
    token: str = Field(min_length=1, max_length=512)
    new_password: str

    @field_validator("new_password")
    @classmethod
    def validate_password(cls, v: str) -> str:
        if len(v) < 8:
            raise ValueError("密码长度不能少于8位")
        if len(v) > 128:
            raise ValueError("密码长度不能超过128位")
        return v


_GENERIC_FORGOT_RESPONSE = {
    "success": True,
    "message": "如果该邮箱已注册，我们已发送密码重置链接",
}


async def _pad_forgot_password_response(started_at: float) -> None:
    """把 `forgot-password` 响应补足到固定下限，消除账号存在性时序侧信道。

    存在账号与不存在账号执行路径不同（插入令牌/渲染邮件 vs 直接返回），
    但都在返回前补足到同一最小耗时；邮箱发送走后台任务，不把 SMTP 延迟
    计入响应时间。
    """
    floor = float(getattr(settings, "PASSWORD_RESET_MIN_RESPONSE_SECONDS", 0.05) or 0)
    remaining = floor - (time_module.monotonic() - started_at)
    if remaining > 0:
        await asyncio.sleep(remaining)


@router.post("/forgot-password", response_model=dict, summary="申请密码重置邮件")
async def forgot_password(
    body: ForgotPasswordRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    """恒定响应防枚举；SMTP 全局未配置时明确 503（绝不假装发送成功）。"""
    started_at = time_module.monotonic()
    client_ip = _sso_client_ip(request)
    normalized_email = str(body.email).strip().lower()
    await identity_rate_limit.enforce(
        "forgot_email",
        normalized_email,
        limit=int(getattr(settings, "PASSWORD_RESET_EMAIL_PER_HOUR", 3)),
        window_seconds=3600,
    )
    await identity_rate_limit.enforce(
        "forgot_ip",
        client_ip,
        limit=int(getattr(settings, "PASSWORD_RESET_IP_PER_HOUR", 10)),
        window_seconds=3600,
    )
    if not await email_service.any_smtp_configured(db):
        await _pad_forgot_password_response(started_at)
        raise ServiceUnavailableError(
            "邮件服务未配置，无法发送密码重置邮件",
            error_code="SMTP_NOT_CONFIGURED",
            detail={"smtp_configured": False},
        )

    user = (
        await db.execute(select(User).where(func.lower(User.email) == normalized_email))
    ).scalar_one_or_none()
    if user is None or not user.is_active:
        # 与命中分支完全相同的响应（含状态码/文案/结构/最小耗时）。
        await _pad_forgot_password_response(started_at)
        return _GENERIC_FORGOT_RESPONSE

    raw_token = await password_reset_service.create_token(db, user)
    await db.commit()
    locale = await email_service.user_locale(db, user.id)
    action_url = (
        f"{email_service.frontend_base_url()}/reset-password?token={quote(raw_token, safe='')}"
    )
    # 只落库，不等待 SMTP：响应时间不得随投递耗时变化（防时序枚举）。
    try:
        outbox = await email_service.queue_email(
            db,
            organization_id=user.organization_id,
            recipient=user.email,
            template="password_reset",
            locale=locale,
            context={
                "user_name": user.full_name or user.username,
                "action_url": action_url,
                "expires_minutes": password_reset_service.ttl_minutes(),
            },
            commit=True,
        )
        asyncio.create_task(email_service.deliver_outbox_row(outbox.id))
    except Exception as exc:  # noqa: BLE001 — 邮件是旁路
        logger.warning(
            "password_reset_email_queue_failed user_id=%s type=%s", user.id, type(exc).__name__
        )
    await audit_service.log_activity(
        user_id=user.id,
        action="password_reset_requested",
        target_type="auth",
        target_id=str(user.id),
        detail="已受理密码重置申请（未记录令牌）",
        request=request,
    )
    await _pad_forgot_password_response(started_at)
    return _GENERIC_FORGOT_RESPONSE


@router.post("/reset-password", response_model=dict, summary="使用令牌重置密码")
async def reset_password(
    body: ResetPasswordRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    client_ip = _sso_client_ip(request)
    await identity_rate_limit.enforce(
        "password_reset_submit",
        client_ip,
        limit=int(getattr(settings, "PASSWORD_RESET_SUBMIT_PER_HOUR", 10)),
        window_seconds=3600,
    )
    user = await password_reset_service.consume_token(db, body.token)
    if user is None:
        raise ValidationError("重置链接无效或已过期")
    await auth_service.update_user_password(db, user.id, body.new_password)
    revoked = await password_reset_service.revoke_sessions(db, user.id)
    # 批次七十五 M-07：除本次已消费的令牌外，该用户其余未使用重置令牌一并
    # 作废（并发/历史遗留），避免重置完成后旧链接仍可再次改密。
    invalidated = await password_reset_service.invalidate_tokens(db, user.id)
    await db.commit()
    await audit_service.log_activity(
        user_id=user.id,
        action="password_reset_completed",
        target_type="auth",
        target_id=str(user.id),
        detail=(
            f"密码已通过邮件令牌重置，撤销 {revoked} 个登录会话，"
            f"作废 {invalidated} 个未使用重置令牌"
        ),
        request=request,
    )
    return {
        "success": True,
        "message": "密码重置成功，请使用新密码登录",
        "data": {"revoked_sessions": revoked, "invalidated_reset_tokens": invalidated},
    }


# ── 批次六十八：接受组织邀请 ─────────────────────────────────────────────


class InvitationAcceptRequest(BaseModel):
    token: str = Field(min_length=1, max_length=512)


@router.post("/invitations/accept", response_model=dict, summary="接受组织邀请")
async def accept_organization_invitation(
    body: InvitationAcceptRequest,
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    invitation = await invitation_service.accept(db, body.token, current_user)
    organization = (
        await db.execute(select(Organization).where(Organization.id == invitation.organization_id))
    ).scalar_one_or_none()
    await db.commit()
    await audit_service.log_activity(
        user_id=current_user.id,
        action="org_invitation_accepted",
        target_type="organization",
        target_id=str(invitation.organization_id),
        detail=f"接受组织邀请（invitation_id={invitation.id}，role={invitation.role}）",
        request=request,
    )
    return {
        "success": True,
        "message": "已加入组织",
        "data": {
            "organization_id": invitation.organization_id,
            "organization_name": organization.name if organization is not None else None,
            "role": invitation.role,
        },
    }


# ── 企业 SSO（OIDC BFF MVP，批次十九 / 二十一）公开端点 ─────────────────
# /auth/sso/start    —— 302 到 IdP（state/nonce/PKCE；state 绑 cookie）
# /auth/sso/callback —— IdP 回跳：GETDEL state、换 token、验 ID token、JIT、
#                       可选角色映射、签发一次性前端 code 后 302 到 SPA
# /auth/sso/exchange —— SPA 用一次性 code 换 TokenResponse（token 不进 URL）
# /auth/sso/logout   —— 本地 token 撤销后尽力返回 IdP end_session URL（批次二十一）


class SsoExchangeRequest(BaseModel):
    code: str = Field(min_length=1, max_length=512)
    # 批次七十五 H-01：启用 TOTP 的用户必须补第二因子；缺失时返回
    # MFA_REQUIRED 挑战（一次性 code 保持未消费，客户端可带验证码重试）。
    totp_code: str | None = Field(default=None, max_length=32)
    recovery_code: str | None = Field(default=None, max_length=64)


class SsoLogoutRequest(BaseModel):
    # 与 /auth/logout 同语义：携带 refresh_token 一并吊销，防止登出后继续续期。
    refresh_token: str | None = Field(default=None, max_length=4096)
    # 可选组织：仅当用户属于该组织时生效；否则只做本地登出。
    organization_id: int | None = None
    # 兼容 start 端点的 `org` 命名（body 别名）。
    org: int | None = None


class SsoLogoutResponse(BaseModel):
    message: str = "登出成功"
    logout_url: str | None = None


def _sso_client_ip(request: Request) -> str:
    client = request.client
    return client.host if client is not None and client.host else "unknown"


def _sso_error_redirect(code: str) -> RedirectResponse:
    """回调失败统一跳前端错误页；固定错误码，绝不带 token/code。"""
    try:
        target = sso_service.frontend_callback_url(error=code)
    except sso_service.SsoConfigError as exc:
        # FRONTEND_URL 缺失（仅关闭态/未配置态可能出现）：按功能不存在处理。
        raise NotFoundError("企业 SSO 未启用") from exc
    response = RedirectResponse(target, status_code=302)
    response.delete_cookie(
        sso_service.STATE_COOKIE_NAME,
        path=sso_service.STATE_COOKIE_PATH,
    )
    return response


def _public_start_error(exc: sso_service.SsoError) -> str:
    """start 对外错误码：固定枚举，内部细节（如 idp_redirect_rejected）不外泄。"""
    if isinstance(exc, sso_service.SsoNotFoundError):
        return "sso_not_configured"
    if isinstance(exc, sso_service.SsoValidationError):
        return "sso_invalid_request"
    if isinstance(exc, sso_service.SsoConfigError):
        return exc.code if exc.code.startswith("issuer_") else "sso_misconfigured"
    return "sso_unavailable"


def _sso_start_error_redirect(code: str) -> RedirectResponse:
    """start 是浏览器导航端点：失败也 302 回登录页，绝不把 JSON 错误页留给用户。"""
    try:
        target = sso_service.frontend_url("/login")
    except sso_service.SsoConfigError as exc:
        raise NotFoundError("企业 SSO 未启用") from exc
    separator = "&" if "?" in target else "?"
    return RedirectResponse(f"{target}{separator}{urlencode({'sso_error': code})}", status_code=302)


@router.get("/sso/start", summary="发起企业 SSO 登录（OIDC BFF）")
async def sso_start(
    request: Request,
    org: str | None = None,
    return_to: str | None = None,
    db: AsyncSession = Depends(get_db),
):
    """生成 state/nonce/PKCE，302 到 IdP authorization endpoint。"""
    if not sso_service.is_enabled():
        # 关闭时回登录页展示禁用提示，不向页面导出一段 JSON。
        return _sso_start_error_redirect("sso_disabled")

    try:
        await sso_service.enforce_rate_limit("start", _sso_client_ip(request))
    except RateLimitError:
        return _sso_start_error_redirect("sso_rate_limited")

    if not org:
        return _sso_start_error_redirect("sso_invalid_request")
    try:
        org_id = int(org)
        if org_id <= 0:
            raise ValueError
    except ValueError:
        return _sso_start_error_redirect("sso_invalid_request")

    try:
        config = await sso_service.get_config_by_org(db, org_id)
        sanitized_return_to = sso_service.sanitize_return_to(return_to)
        discovery = await sso_service.discover(config.issuer)
    except sso_service.SsoError as exc:
        sso_service.log_failure(exc.code, org_id=org_id)
        return _sso_start_error_redirect(_public_start_error(exc))

    verifier, challenge = sso_service.make_pkce_pair()
    state_token = sso_service.new_state_token()
    nonce = sso_service.new_nonce()
    try:
        await sso_service.store_state(
            sso_service.SsoState(
                org_id=config.organization_id,
                config_id=config.id,
                nonce=nonce,
                code_verifier=verifier,
                return_to=sanitized_return_to,
            ),
            state_token,
        )
    except sso_service.SsoError as exc:
        sso_service.log_failure(exc.code, org_id=org_id, config_id=config.id)
        return _sso_start_error_redirect(_public_start_error(exc))

    authorization_url = sso_service.build_authorization_url(
        discovery,
        client_id=config.client_id,
        state=state_token,
        nonce=nonce,
        code_challenge=challenge,
    )
    response = RedirectResponse(authorization_url, status_code=302)
    response.set_cookie(
        sso_service.STATE_COOKIE_NAME,
        state_token,
        max_age=sso_service.STATE_TTL_SECONDS,
        httponly=True,
        secure=sso_service.cookie_secure(),
        samesite="lax",
        path=sso_service.STATE_COOKIE_PATH,
    )
    logger.info("sso_start org_id=%s config_id=%s", config.organization_id, config.id)
    return response


@router.get("/sso/callback", summary="企业 SSO 回调（OIDC BFF）")
async def sso_callback(
    request: Request,
    code: str | None = None,
    state: str | None = None,
    error: str | None = None,
    db: AsyncSession = Depends(get_db),
):
    """IdP 回跳：原子消费 state → 换 token → 验 ID token → JIT → 一次性 code。"""
    if not sso_service.is_enabled():
        return _sso_error_redirect("sso_disabled")

    try:
        await sso_service.enforce_rate_limit("callback", _sso_client_ip(request))
    except RateLimitError:
        return _sso_error_redirect("sso_rate_limited")

    if error:
        sso_service.log_failure("idp_error")
        return _sso_error_redirect("sso_denied")
    if not code or not state:
        sso_service.log_failure("missing_parameters")
        return _sso_error_redirect("sso_invalid_request")
    # 先做长度上限：避免攻击者用超长 state 撑大 Redis 键 / Cookie 比对开销。
    if len(state) > 512 or len(code) > 4096:
        sso_service.log_failure("parameter_too_long")
        return _sso_error_redirect("sso_invalid_request")

    cookie_state = request.cookies.get(sso_service.STATE_COOKIE_NAME)
    try:
        # 按字节比较：str 版 compare_digest 只支持 ASCII，非 ASCII state 不能 500。
        state_matches = bool(cookie_state) and secrets.compare_digest(
            cookie_state.encode("utf-8"), state.encode("utf-8")
        )
    except (UnicodeEncodeError, TypeError):
        state_matches = False
    if not state_matches:
        # cookie 与 query state 不一致 = 回调不是本浏览器发起的（登录 CSRF）。
        sso_service.log_failure("state_cookie_mismatch")
        return _sso_error_redirect("sso_state_invalid")

    state_data: sso_service.SsoState | None = None
    try:
        state_data = await sso_service.consume_state(state)
        config = await sso_service.get_config_by_id(db, state_data.config_id)
        if config.organization_id != state_data.org_id:
            raise sso_service.SsoAuthError("state_invalid")

        discovery = await sso_service.discover(config.issuer)
        token_payload = await sso_service.exchange_authorization_code(
            config=config,
            discovery=discovery,
            code=code,
            redirect_uri=sso_service.redirect_uri(),
            code_verifier=state_data.code_verifier,
        )
        id_token = token_payload.get("id_token")
        if not isinstance(id_token, str) or not id_token:
            raise sso_service.SsoAuthError("id_token_missing")
        claims = await sso_service.verify_id_token(
            id_token,
            config=config,
            nonce=state_data.nonce,
            jwks_uri=str(discovery["jwks_uri"]),
        )
        user = await sso_service.jit_resolve_user(db, config, claims)
        # 批次二十一：映射非空时按 IdP 角色 claim 调整**本组织**成员角色；
        # 失败只记录，不阻断登录（函数内部吞异常并返回 None）。
        role_outcome = await sso_service.apply_role_mapping(db, config, user, claims)
        frontend_code, exchange_binding = await sso_service.store_frontend_code(
            user.id, state_data.return_to
        )
        await db.commit()
    except RateLimitError:
        raise
    except sso_service.SsoError as exc:
        await db.rollback()
        sso_service.log_failure(
            exc.code,
            org_id=state_data.org_id if state_data else None,
            config_id=state_data.config_id if state_data else None,
        )
        return _sso_error_redirect(exc.code)
    except Exception:
        # 浏览器端点：未预期异常也必须给前端一个可读错误页，绝不 500 裸奔。
        await db.rollback()
        logger.exception("sso_callback_unexpected")
        return _sso_error_redirect("sso_failed")

    await audit_service.log_activity(
        user_id=user.id,
        action="sso_login",
        target_type="auth",
        target_id=str(user.id),
        detail=f"企业 SSO 登录成功（config_id={config.id}）",
        request=request,
        db=db,
    )
    if role_outcome is not None and role_outcome.changed:
        # 审计只含 old/new/source 与配置 id；不含 token/secret/原始 claims。
        await audit_service.log_activity(
            user_id=user.id,
            action="sso_role_mapping",
            target_type="auth",
            target_id=str(user.id),
            detail=json.dumps(
                {
                    "source": "idp",
                    "old": role_outcome.old_role,
                    "new": role_outcome.new_role,
                    "config_id": config.id,
                },
                ensure_ascii=False,
            ),
            request=request,
            db=db,
        )
    response = RedirectResponse(
        sso_service.frontend_callback_url(code=frontend_code, return_to=state_data.return_to),
        status_code=302,
    )
    response.delete_cookie(
        sso_service.STATE_COOKIE_NAME,
        path=sso_service.STATE_COOKIE_PATH,
    )
    # 把一次性 code 绑定到本浏览器：只有完成 IdP 回调的浏览器能兑换 token。
    response.set_cookie(
        sso_service.EXCHANGE_COOKIE_NAME,
        exchange_binding,
        max_age=sso_service.CODE_TTL_SECONDS,
        httponly=True,
        secure=sso_service.cookie_secure(),
        samesite="lax",
        path=sso_service.STATE_COOKIE_PATH,
    )
    return response


@router.post("/sso/exchange", response_model=TokenResponse, summary="SSO 一次性 code 换令牌")
async def sso_exchange(
    request: Request,
    body: SsoExchangeRequest,
    response: Response,
    db: AsyncSession = Depends(get_db),
):
    """前端用回调返回的一次性 code 换 TokenResponse（code 原子 GETDEL）。

    code 还与回调浏览器的 HttpOnly cookie 绑定：只拿到 URL 的第三方无法兑换
    （防 login CSRF / 账号预劫持）。
    """
    if not sso_service.is_enabled():
        raise NotFoundError("企业 SSO 未启用")

    await sso_service.enforce_rate_limit("exchange", _sso_client_ip(request))
    cookie_binding = request.cookies.get(sso_service.EXCHANGE_COOKIE_NAME)
    if not cookie_binding:
        raise AuthenticationError("SSO 登录代码无效或已过期，请重新登录")
    # 批次七十五 H-01：先非破坏性读取 code 定位用户，完成 MFA 第二步后才
    # 原子消费 code。此前 SSO 兑换直接签发 token，完全绕过 TOTP MFA。
    try:
        peeked_user_id, _return_to, peeked_binding = await sso_service.peek_frontend_code(body.code)
    except sso_service.SsoAuthError as exc:
        sso_service.log_failure(exc.code)
        raise AuthenticationError("SSO 登录代码无效或已过期，请重新登录") from exc
    except sso_service.SsoError as exc:
        sso_service.log_failure(exc.code)
        raise ServiceUnavailableError(
            "企业 SSO 暂不可用，请稍后重试", error_code="SSO_UNAVAILABLE"
        ) from exc
    if not secrets.compare_digest(cookie_binding, peeked_binding):
        sso_service.log_failure("exchange_cookie_mismatch")
        raise AuthenticationError("SSO 登录代码无效或已过期，请重新登录")

    user = await auth_service.get_user_by_id(db, peeked_user_id)
    if user is None or not user.is_active:
        sso_service.log_failure("account_disabled")
        raise AuthenticationError("账号不存在或已被禁用")

    # 与密码登录同口径：启用 MFA 的账号必须提供 TOTP/恢复码。未提供时
    # MFARequiredError(401, mfa_required=true) 先行返回，code 未被消费，
    # 客户端可带验证码重试同一 code。组织强制 MFA 时未绑定账号进入受限会话。
    mfa_result = await _enforce_mfa_challenge(
        request,
        db,
        user,
        totp_code=body.totp_code,
        recovery_code=body.recovery_code,
    )

    # MFA 已通过（或账号未启用 MFA）：现在原子消费一次性 code。
    try:
        user_id, _return_to, binding = await sso_service.consume_frontend_code(body.code)
    except sso_service.SsoAuthError as exc:
        sso_service.log_failure(exc.code)
        raise AuthenticationError("SSO 登录代码无效或已过期，请重新登录") from exc
    except sso_service.SsoError as exc:
        sso_service.log_failure(exc.code)
        raise ServiceUnavailableError(
            "企业 SSO 暂不可用，请稍后重试", error_code="SSO_UNAVAILABLE"
        ) from exc
    if user_id != peeked_user_id or not secrets.compare_digest(cookie_binding, binding):
        sso_service.log_failure("exchange_cookie_mismatch")
        raise AuthenticationError("SSO 登录代码无效或已过期，请重新登录")

    # 与密码登录同口径：成功登录写 last_login_at（管理端活跃用户真值来源）。
    user.last_login_at = utcnow()
    data = await _issue_login_tokens(
        db, user, request, enrollment_required=mfa_result.enrollment_required
    )
    try:
        await db.commit()
    except Exception as db_err:
        logger.warning(f"Failed to commit SSO login session (non-critical): {db_err}")
        await db.rollback()

    await _audit_mfa_login_after_commit(request, int(user.id), mfa_result.recovery_used)
    await audit_service.log_activity(
        user_id=user.id,
        action="sso_token_exchange",
        target_type="auth",
        target_id=str(user.id),
        detail="企业 SSO 一次性 code 换取令牌成功",
        request=request,
        db=db,
    )
    response.delete_cookie(
        sso_service.EXCHANGE_COOKIE_NAME,
        path=sso_service.STATE_COOKIE_PATH,
    )
    return {"success": True, "message": "登录成功", "data": data}


@router.post(
    "/sso/logout",
    response_model=SsoLogoutResponse,
    summary="登出并尽力返回 IdP end_session URL（RP-initiated logout）",
)
async def sso_logout(
    body: SsoLogoutRequest | None = None,
    org: int | None = None,
    organization_id: int | None = None,
    token: str = Depends(oauth2_scheme),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """先完成本地 token 撤销，再尽力生成安全的 IdP 登出 URL。

    - 本地吊销与 ``/auth/logout`` 完全同语义：Redis 故障时 503，客户端清本地；
    - ``logout_enabled=false`` / 未配置 / discovery 无 ``end_session_endpoint``
      / 端点不安全 / IdP 不可达 → ``logout_url=null``（仍返回 200，登出已完成）；
    - 显式传入非本人组织 → 只做本地登出，绝不跨租户跳转。
    """
    # 1) 本地登出是硬语义：失败如实上报（与 /auth/logout 一致）。
    await auth_service.blacklist_token(token)
    if body is not None and body.refresh_token:
        await auth_service.blacklist_token(body.refresh_token)

    # 2) RP-initiated logout 是尽力而为：任何错误都不得把已完成的本地登出变成失败。
    logout_url: str | None = None
    try:
        if sso_service.is_enabled():
            requested_org_id = None
            if body is not None:
                requested_org_id = (
                    body.organization_id if body.organization_id is not None else body.org
                )
            if requested_org_id is None:
                requested_org_id = organization_id if organization_id is not None else org
            org_id = await sso_service.resolve_logout_org_id(
                db,
                current_user,
                requested_org_id,
            )
            if org_id is not None:
                config = await sso_service.get_config_optional(db, org_id)
                if config is not None:
                    logout_url = await sso_service.build_end_session_url(config)
    except Exception as exc:  # noqa: BLE001 - 本地登出已成功，URL 只是增强
        logger.warning("sso_logout_url_skipped error=%s", type(exc).__name__)

    return {"message": "登出成功", "logout_url": logout_url}

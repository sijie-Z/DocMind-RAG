"""User response schemas — single source of truth for User serialization."""

from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict


class UserInfoResponse(BaseModel):
    """Canonical User response schema used across all endpoints."""

    id: int
    username: str
    email: str
    full_name: str | None = None
    nickname: str | None = None
    phone: str | None = None
    avatar_url: str | None = None
    bio: str | None = None
    organization_id: int | None = None
    role: str = "user"
    is_active: bool = True
    is_superuser: bool = False
    # W0-1：当前组织内的 OrgAdmin 角色（per-org）。与 is_superuser 分开下发：
    # 前端据此区分「平台管理页」与「组织管理页」；users.role 只是展示标签。
    is_org_admin: bool = False
    created_at: datetime | None = None
    updated_at: datetime | None = None
    last_login_at: datetime | None = None
    preferences: str | None = None
    # 安全加固：api_key 不进入公共响应 schema（避免明文入 Redis 缓存/列表接口）
    department: str | None = None
    position: str | None = None
    # 批次七十八：组织强制 MFA 且尚未绑定（受限会话）。前端据此跳转强制绑定页。
    mfa_enrollment_required: bool = False

    model_config = ConfigDict(from_attributes=True)


class UserStatsResponse(BaseModel):
    conversation_count: int
    message_count: int
    file_count: int
    knowledge_count: int
    storage_used: int = 0
    storage_limit: int = 0
    activity_trend: list[int] = []
    # issue #301（批 C）：统计查询失败时不再把「全零」伪装成真实数据 ——
    # 降级形态带身份（degraded=True + reason 说明）。既有键语义不变，
    # 前端（dashboard/user.vue、profile 页）可按需展示「数据暂不可用」。
    degraded: bool = False
    reason: str | None = None


class UserUpdateProfile(BaseModel):
    full_name: str | None = None
    email: str | None = None
    phone: str | None = None
    avatar_url: str | None = None
    bio: str | None = None
    preferences: dict[str, Any] | None = None
    model_config = ConfigDict(from_attributes=True)


class UserUpdatePassword(BaseModel):
    old_password: str
    new_password: str


class UserSessionResponse(BaseModel):
    id: int
    device_name: str | None = None
    ip_address: str | None = None
    user_agent: str | None = None
    is_active: bool
    last_seen_at: datetime | None = None
    created_at: datetime | None = None


class UserAuditLogResponse(BaseModel):
    id: int
    action: str
    target_type: str | None = None
    target_id: str | None = None
    details: str | None = None
    ip_address: str | None = None
    created_at: datetime | None = None

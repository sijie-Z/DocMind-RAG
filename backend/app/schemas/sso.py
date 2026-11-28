"""企业 SSO（OIDC）管理面 schema（批次十九）。

secret 只写不读：请求里可带 ``client_secret``，响应只有 ``client_secret_set``
布尔；任何序列化路径都不包含密文/明文。
"""

from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, Field, field_validator


class SsoConfigUpdate(BaseModel):
    issuer: str = Field(min_length=1, max_length=500)
    client_id: str = Field(min_length=1, max_length=255)
    # None = 保留现有 secret；空串归一为 None；新配置必须提供。
    client_secret: str | None = Field(default=None, max_length=4096)
    enabled: bool = False
    # None = 不修改域名；列表 = 全量替换（增删一次完成）。
    domains: list[str] | None = Field(default=None, max_length=100)

    @field_validator("issuer", "client_id")
    @classmethod
    def _strip_required(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("不能为空")
        return stripped

    @field_validator("client_secret")
    @classmethod
    def _empty_secret_is_none(cls, value: str | None) -> str | None:
        if value is None:
            return None
        stripped = value.strip()
        return stripped or None


class SsoConfigResponse(BaseModel):
    organization_id: int
    # False = 全局 SSO_ENABLED 关闭（管理 GET 仍 200，便于前端展示禁用态）；
    # 写操作在关闭时仍 fail-closed 503，绝不接受 secret 写入。
    available: bool = True
    configured: bool = False
    issuer: str = ""
    client_id: str = ""
    client_secret_set: bool = False
    enabled: bool = False
    domains: list[str] = Field(default_factory=list)
    updated_at: datetime | None = None


class SsoDomainRequest(BaseModel):
    domain: str = Field(min_length=1, max_length=255)

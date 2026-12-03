"""企业 SSO 管理面 schema（批次十九 / 批次二十一）。

secret 只写不读：请求里可带 ``client_secret``，响应只有 ``client_secret_set``
布尔；任何序列化路径都不包含密文/明文。

批次二十一新增配置：

- ``role_claim``：claim 名，默认 ``groups``，最长 64；
- ``group_role_mapping``：IdP group -> ``org_admin`` / ``user``；未知角色值
  schema 层直接 422（``None`` = 不修改，空对象 = 清空映射）；
- ``logout_enabled``：本地登出后是否跳转 IdP。
"""

from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, Field, field_validator

from app.models.sso import SSO_ROLE_VALUES

MAX_ROLE_MAPPING_ENTRIES = 100
MAX_GROUP_NAME_LENGTH = 128
MAX_ROLE_CLAIM_LENGTH = 64


def _has_control_chars(value: str) -> bool:
    return any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value)


def validate_group_role_mapping(value: dict[str, str] | None) -> dict[str, str] | None:
    """校验并归一化 group → 角色映射（SSO 与 SCIM 设置共用同一口径）。

    角色闭集只允许 ``org_admin``/``user``；键去空白后非空、<=128 字符、无控制
    字符；最多 100 条。``None`` 原样返回；空对象返回 ``{}``（= 不启用映射）。
    """
    if value is None:
        return None
    if len(value) > MAX_ROLE_MAPPING_ENTRIES:
        raise ValueError(f"映射条目不能超过 {MAX_ROLE_MAPPING_ENTRIES} 个")
    normalized: dict[str, str] = {}
    for raw_group, role in value.items():
        group = (raw_group or "").strip()
        if not group:
            raise ValueError("group 不能为空")
        if len(group) > MAX_GROUP_NAME_LENGTH:
            raise ValueError(f"group 长度不能超过 {MAX_GROUP_NAME_LENGTH}")
        if _has_control_chars(group):
            raise ValueError("group 含非法字符")
        if role not in SSO_ROLE_VALUES:
            raise ValueError("角色只能是 org_admin 或 user")
        normalized[group] = role
    return normalized


class SsoConfigUpdate(BaseModel):
    issuer: str = Field(min_length=1, max_length=500)
    client_id: str = Field(min_length=1, max_length=255)
    # None = 保留现有 secret；空串归一为 None；新配置必须提供。
    client_secret: str | None = Field(default=None, max_length=4096)
    enabled: bool = False
    # None = 不修改域名；列表 = 全量替换（增删一次完成）。
    domains: list[str] | None = Field(default=None, max_length=100)
    # None = 不修改；空串按默认 ``groups`` 处理。
    role_claim: str | None = Field(default=None, max_length=MAX_ROLE_CLAIM_LENGTH)
    # None = 不修改；{} = 清空映射（恢复批次十九行为）。
    group_role_mapping: dict[str, str] | None = None
    # None = 不修改。
    logout_enabled: bool | None = None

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

    @field_validator("role_claim")
    @classmethod
    def _normalize_role_claim(cls, value: str | None) -> str | None:
        if value is None:
            return None
        stripped = value.strip()
        if not stripped:
            return "groups"
        if _has_control_chars(stripped):
            raise ValueError("role_claim 含非法字符")
        return stripped

    @field_validator("group_role_mapping")
    @classmethod
    def _validate_mapping(cls, value: dict[str, str] | None) -> dict[str, str] | None:
        return validate_group_role_mapping(value)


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
    role_claim: str = "groups"
    group_role_mapping: dict[str, str] = Field(default_factory=dict)
    logout_enabled: bool = False
    updated_at: datetime | None = None


class SsoDomainRequest(BaseModel):
    domain: str = Field(min_length=1, max_length=255)

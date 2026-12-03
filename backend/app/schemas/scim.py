"""SCIM 管理面 API 的请求/响应模型（批次二十五 / 三十七）。

列表与创建响应都**不得**含明文/哈希/Authorization：创建响应里的 ``token``
是唯一一次明文展示，其余接口只有展示前缀。

批次三十七新增组织级 SCIM 设置的请求/响应：``group_role_mapping`` 与 SSO
使用同一校验口径（角色闭集 ``org_admin``/``user``、键 <=128 字符、<=100 条），
``None`` = 清除映射，空对象 = 不启用 SCIM 映射（回退 SSO 映射）。
"""

from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, Field, field_validator

from app.schemas.sso import validate_group_role_mapping


class ScimTokenCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=100)

    @field_validator("name")
    @classmethod
    def _strip_name(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("令牌名称不能为空")
        return stripped


class ScimTokenItem(BaseModel):
    id: int
    name: str
    token_prefix: str
    created_at: datetime
    last_used_at: datetime | None = None
    revoked_at: datetime | None = None
    created_by: int


class ScimTokenCreated(ScimTokenItem):
    """创建响应：``token`` 明文只返回这一次。"""

    token: str


class ScimTokenList(BaseModel):
    items: list[ScimTokenItem]


class ScimTokenRevoked(BaseModel):
    success: bool = True
    message: str = "令牌已撤销"


class ScimSettingsUpdate(BaseModel):
    """组织级 SCIM 设置 PUT 请求（全量替换映射）。

    ``group_role_mapping`` 必填：``null`` = 清除映射；``{}`` = 不启用 SCIM 映射
    （回退 SSO 映射）；对象 = 保存映射。省略字段按 422 处理，避免误清空。
    """

    group_role_mapping: dict[str, str] | None

    @field_validator("group_role_mapping")
    @classmethod
    def _validate_mapping(cls, value: dict[str, str] | None) -> dict[str, str] | None:
        return validate_group_role_mapping(value)


class ScimSettingsResponse(BaseModel):
    """组织级 SCIM 设置响应：映射对象或 null + 最后更新元数据（无秘密）。"""

    organization_id: int
    group_role_mapping: dict[str, str] | None = None
    updated_at: datetime | None = None
    updated_by: int | None = None

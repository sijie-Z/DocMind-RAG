"""SCIM 令牌管理 API 的请求/响应模型（批次二十五）。

列表与创建响应都**不得**含明文/哈希/Authorization：创建响应里的 ``token``
是唯一一次明文展示，其余接口只有展示前缀。
"""

from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, Field, field_validator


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

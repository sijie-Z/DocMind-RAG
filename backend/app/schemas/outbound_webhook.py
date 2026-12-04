"""组织级出站 Webhook API 的请求/响应模型（批次四十）。

- 创建响应里的 ``secret`` 是唯一一次明文展示；列表/更新/GET 永不返回 secret
  或密文。
- ``events`` 的闭集校验在服务层统一执行（``connector.sync_failed``、
  ``document.processing_failed``）。
- 列表项附带最近一次投递状态（只读摘要，不含 payload/错误原文）。
"""

from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, Field, field_validator, model_validator


class OutboundWebhookCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=100)
    url: str = Field(..., min_length=1, max_length=2048)
    events: list[str] | None = None
    enabled: bool = True

    @field_validator("name", "url")
    @classmethod
    def _strip(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("不能为空")
        return stripped


class OutboundWebhookUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=100)
    url: str | None = Field(default=None, min_length=1, max_length=2048)
    events: list[str] | None = None
    enabled: bool | None = None

    @field_validator("name", "url")
    @classmethod
    def _strip_optional(cls, value: str | None) -> str | None:
        if value is None:
            return None
        stripped = value.strip()
        if not stripped:
            raise ValueError("不能为空")
        return stripped

    @model_validator(mode="after")
    def _require_one_field(self) -> OutboundWebhookUpdate:
        if not self.model_fields_set:
            raise ValueError("至少提供一个待更新字段")
        return self


class OutboundWebhookItem(BaseModel):
    id: int
    organization_id: int
    name: str
    url: str
    events: list[str] = Field(default_factory=list)
    enabled: bool
    created_by: int | None = None
    created_at: datetime
    updated_at: datetime | None = None
    last_delivery_status: str | None = None
    last_delivery_at: datetime | None = None


class OutboundWebhookCreated(OutboundWebhookItem):
    """创建响应：``secret`` 明文只返回这一次。"""

    secret: str


class OutboundWebhookRotated(BaseModel):
    """轮换响应：新 ``secret`` 明文只返回这一次。"""

    id: int
    organization_id: int
    name: str
    secret: str


class OutboundWebhookList(BaseModel):
    items: list[OutboundWebhookItem]


class OutboundWebhookTestResult(BaseModel):
    success: bool
    status_code: int | None = None
    latency_ms: int
    error: str | None = None


class OutboundWebhookDeliveryItem(BaseModel):
    """投递历史安全摘要：绝不含 payload/secret/目标 URL。"""

    id: int
    event_type: str
    status: str
    attempts: int
    last_response_code: int | None = None
    last_error: str | None = None
    created_at: datetime
    next_attempt_at: datetime | None = None
    completed_at: datetime | None = None


class OutboundWebhookDeliveryList(BaseModel):
    items: list[OutboundWebhookDeliveryItem]


class OutboundWebhookRedeliverResult(BaseModel):
    """手动重发结果：返回**新建**投递的 id/status（原记录保持不变）。"""

    id: int
    status: str

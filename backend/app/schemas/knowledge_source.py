"""URL/网站连接器 Pydantic Schemas（CRUD + run-now）。

URL 的数量/语法/SSRF 语义在服务层校验（需读取动态配置与注入解析器）；
schema 只负责字段形状与间隔下限的静态闭集。
"""

from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field

# 与 settings.CONNECTOR_MIN_INTERVAL_MINUTES 的默认值一致；schema 不 import
# settings（避免模块导入即触发配置加载），服务层再按动态配置二次校验。
MIN_INTERVAL_MINUTES = 15
MAX_INTERVAL_MINUTES = 10080


class KnowledgeSourceCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=200, description="数据源名称")
    knowledge_base_id: str = Field(
        ..., min_length=1, max_length=36, description="目标知识库（必须是本组织）"
    )
    urls: list[str] = Field(..., min_length=1, description="要抓取的 URL 列表")
    interval_minutes: int = Field(
        60,
        ge=MIN_INTERVAL_MINUTES,
        le=MAX_INTERVAL_MINUTES,
        description="同步间隔（分钟，下限 15）",
    )
    enabled: bool = Field(True, description="创建后是否启用自动同步")


class KnowledgeSourceUpdate(BaseModel):
    name: str | None = Field(None, min_length=1, max_length=200)
    knowledge_base_id: str | None = Field(None, min_length=1, max_length=36)
    urls: list[str] | None = Field(None, min_length=1)
    interval_minutes: int | None = Field(None, ge=MIN_INTERVAL_MINUTES, le=MAX_INTERVAL_MINUTES)
    enabled: bool | None = None


class KnowledgeSourceItemResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    normalized_url: str
    status: str
    error: str | None = None
    retry_count: int = 0
    document_id: str | None = None
    last_fetched_at: datetime | None = None


class KnowledgeSourceResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    organization_id: int
    knowledge_base_id: str
    name: str
    urls: list[str]
    interval_minutes: int
    enabled: bool
    created_by: int
    next_sync_at: datetime | None = None
    last_synced_at: datetime | None = None
    last_status: str | None = None
    last_error: str | None = None
    created_at: datetime
    updated_at: datetime | None = None
    item_count: int = 0
    error_count: int = 0
    items: list[KnowledgeSourceItemResponse] = []


class KnowledgeSourceListResponse(BaseModel):
    data: list[KnowledgeSourceResponse]
    total: int
    page: int
    page_size: int


class KnowledgeSourceRunNowResponse(BaseModel):
    accepted: bool
    source_id: str
    status: str

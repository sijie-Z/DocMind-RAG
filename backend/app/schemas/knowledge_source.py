"""URL/网站连接器 Pydantic Schemas（CRUD + run-now）。

URL 的数量/语法/SSRF 语义在服务层校验（需读取动态配置与注入解析器）；
schema 只负责字段形状与间隔下限的静态闭集。
"""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

# 与 settings.CONNECTOR_MIN_INTERVAL_MINUTES 的默认值一致；schema 不 import
# settings（避免模块导入即触发配置加载），服务层再按动态配置二次校验。
MIN_INTERVAL_MINUTES = 15
MAX_INTERVAL_MINUTES = 10080

SourceType = Literal["url", "sitemap"]


class KnowledgeSourceCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=200, description="数据源名称")
    knowledge_base_id: str = Field(
        ..., min_length=1, max_length=36, description="目标知识库（必须是本组织）"
    )
    # sitemap 源必须为空数组；url 源至少一条（服务层校验并区分 400/422）。
    urls: list[str] = Field(
        default_factory=list, description="URL 列表（source_type=sitemap 时必须为空）"
    )
    source_type: SourceType = Field("url", description="数据源类型：url/sitemap")
    sitemap_url: str | None = Field(
        None, description="sitemap 入口 URL（source_type=sitemap 时必填）"
    )
    interval_minutes: int = Field(
        60,
        ge=MIN_INTERVAL_MINUTES,
        le=MAX_INTERVAL_MINUTES,
        description="同步间隔（分钟，下限 15）",
    )
    enabled: bool = Field(True, description="创建后是否启用自动同步")
    alert_on_failure: bool = Field(True, description="同步终态为失败时是否通知组织管理员（默认开）")


class KnowledgeSourceUpdate(BaseModel):
    name: str | None = Field(None, min_length=1, max_length=200)
    knowledge_base_id: str | None = Field(None, min_length=1, max_length=36)
    urls: list[str] | None = Field(None, description="URL 列表（sitemap 源不可更新）")
    interval_minutes: int | None = Field(None, ge=MIN_INTERVAL_MINUTES, le=MAX_INTERVAL_MINUTES)
    enabled: bool | None = None
    source_type: SourceType | None = Field(None, description="不可变：与当前类型不同则 422")
    sitemap_url: str | None = Field(None, description="sitemap 入口 URL（仅 sitemap 源）")
    alert_on_failure: bool | None = Field(
        None, description="同步失败时是否通知组织管理员（默认开）"
    )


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
    source_type: str
    sitemap_url: str | None = None
    urls: list[str]
    interval_minutes: int
    enabled: bool
    alert_on_failure: bool = True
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


class KnowledgeSourceRunResponse(BaseModel):
    """一次同步运行的历史快照（批次二十四；只读、不含 URL/正文）。"""

    model_config = ConfigDict(from_attributes=True)

    id: int
    trigger: str
    status: str
    started_at: datetime
    finished_at: datetime | None = None
    ok: int = 0
    unchanged: int = 0
    failed: int = 0
    pruned: int = 0
    error_code: str | None = None
    error_summary: str | None = None


class KnowledgeSourceRunListResponse(BaseModel):
    data: list[KnowledgeSourceRunResponse]
    total: int
    page: int
    page_size: int

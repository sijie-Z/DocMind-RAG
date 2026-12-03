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

SourceType = Literal["url", "sitemap", "github", "notion", "s3"]


class KnowledgeSourceCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=200, description="数据源名称")
    knowledge_base_id: str = Field(
        ..., min_length=1, max_length=36, description="目标知识库（必须是本组织）"
    )
    # sitemap/github/notion/s3 源必须为空数组；url 源至少一条（服务层校验并区分 400/422）。
    urls: list[str] = Field(
        default_factory=list,
        description="URL 列表（source_type=sitemap/github/notion/s3 时必须为空）",
    )
    source_type: SourceType = Field("url", description="数据源类型：url/sitemap/github/notion/s3")
    sitemap_url: str | None = Field(
        None, description="sitemap 入口 URL（source_type=sitemap 时必填）"
    )
    # GitHub 字段（仅 source_type=github）。token 只写、永不回显；长度/字符集
    # 由服务层校验（schema 不设 max_length，避免 422 回显令牌原文）。
    github_repo: str | None = Field(None, max_length=200, description="仓库 owner/name")
    github_branch: str | None = Field(None, max_length=100, description="分支/ref，默认 main")
    github_paths: list[str] | None = Field(None, description="路径前缀列表；空=全仓库")
    github_token: str | None = Field(
        None, description="GitHub PAT（只写；私有仓库需要，公开仓库可省略）"
    )
    # Notion 字段（仅 source_type=notion）。token 只写、永不回显；单页 ID 的
    # 形状/数量由服务层线性校验（避免 schema 422 回显敏感原文）。
    notion_page_ids: list[str] | None = Field(
        None, description="Notion 根页面 ID 列表（1–20 个；带/不带连字符 UUID）"
    )
    notion_token: str | None = Field(
        None, description="Notion integration token（只写；创建时必填）"
    )
    # S3/MinIO 字段（仅 source_type=s3）。access key/secret key 只写、永不回显；
    # 长度/字符集由服务层线性校验（schema 不设 max_length，避免 422 回显凭据原文）。
    # endpoint 不设 schema max_length：pydantic 的 422 会回显输入值，可能泄露
    # userinfo/password；长度与语法由服务层统一校验并返回不含原始输入的文案。
    s3_endpoint: str | None = Field(
        None, description="S3 endpoint（http/https，不含 userinfo/query）"
    )
    s3_bucket: str | None = Field(None, max_length=255, description="S3 bucket 名")
    s3_prefix: str | None = Field(
        None, max_length=500, description="对象键前缀（可空；不能以 / 开头）"
    )
    s3_region: str | None = Field(None, max_length=64, description="S3 区域（可空）")
    s3_access_key: str | None = Field(None, description="S3 access key（只写；创建时必填）")
    s3_secret_key: str | None = Field(None, description="S3 secret key（只写；创建时必填）")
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
    urls: list[str] | None = Field(
        None, description="URL 列表（sitemap/github/notion/s3 源不可更新）"
    )
    interval_minutes: int | None = Field(None, ge=MIN_INTERVAL_MINUTES, le=MAX_INTERVAL_MINUTES)
    enabled: bool | None = None
    source_type: SourceType | None = Field(None, description="不可变：与当前类型不同则 422")
    sitemap_url: str | None = Field(None, description="sitemap 入口 URL（仅 sitemap 源）")
    github_repo: str | None = Field(
        None, max_length=200, description="仓库 owner/name（仅 github 源）"
    )
    github_branch: str | None = Field(
        None, max_length=100, description="分支/ref（仅 github 源；空串/省略保持不变）"
    )
    github_paths: list[str] | None = Field(None, description="路径前缀列表（仅 github 源）")
    github_token: str | None = Field(
        None, description="新 GitHub PAT（只写；留空/省略=保留现有令牌）"
    )
    clear_github_token: bool = Field(False, description="显式清除已保存的 GitHub 令牌")
    # Notion 字段（仅 notion 源）：page_ids 变更清空受影响 item 的增量游标；
    # token 留空/省略=保留现有令牌，显式 clear_notion_token 清除。
    notion_page_ids: list[str] | None = Field(
        None, description="Notion 根页面 ID 列表（仅 notion 源；省略=保持不变）"
    )
    notion_token: str | None = Field(
        None, description="新 Notion integration token（只写；留空/省略=保留现有令牌）"
    )
    clear_notion_token: bool = Field(False, description="显式清除已保存的 Notion token")
    # S3 字段（仅 s3 源）：endpoint/bucket 省略=保持；prefix/region 显式 null=清除；
    # 凭据留空=保留，显式 clear_s3_credentials 清除（与新凭据互斥）。
    s3_endpoint: str | None = Field(
        None, description="新 S3 endpoint（省略/空=保持不变；长度/语法由服务层校验）"
    )
    s3_bucket: str | None = Field(
        None, max_length=255, description="新 S3 bucket（省略/空=保持不变）"
    )
    s3_prefix: str | None = Field(
        None, max_length=500, description="新对象键前缀（显式 null=清除）"
    )
    s3_region: str | None = Field(None, max_length=64, description="新区域（显式 null=清除）")
    s3_access_key: str | None = Field(
        None, description="新 S3 access key（只写；留空/省略=保留现有凭据）"
    )
    s3_secret_key: str | None = Field(
        None, description="新 S3 secret key（只写；留空/省略=保留现有凭据）"
    )
    clear_s3_credentials: bool = Field(False, description="显式清除已保存的 S3 凭据")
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
    # github 源（批次二十八）：repo/branch/paths 可回显；token 只写，仅暴露 bool。
    github_repo: str | None = None
    github_branch: str | None = None
    github_paths: list[str] = []
    has_github_token: bool = False
    # notion 源（批次二十九）：page ids 可回显；token 只写，仅暴露 bool。
    notion_page_ids: list[str] = []
    has_notion_token: bool = False
    # s3 源（批次三十）：endpoint/bucket/prefix/region 可回显；凭据只暴露 bool。
    s3_endpoint: str | None = None
    s3_bucket: str | None = None
    s3_prefix: str | None = None
    s3_region: str | None = None
    has_s3_credentials: bool = False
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


class KnowledgeSourceRetryFailedResponse(BaseModel):
    """批次三十八：失败项重试结果（不含 URL/错误文本）。"""

    reset_count: int
    queued: bool


class ConnectorHealthTotals(BaseModel):
    """批次三十九：组织连接器健康概览的聚合计数。"""

    sources: int = 0
    enabled: int = 0
    # failing = last_status=failed 或该源仍有 error item；不是「终态失败」的窄口径。
    failing: int = 0
    error_items: int = 0
    running: int = 0
    # next_sync_at <= now + 1h（含已过期未跑）；disabled 源的 next_sync_at 通常为 null。
    due_soon: int = 0


class ConnectorHealthSource(BaseModel):
    """批次三十九：健康概览中的单个数据源（脱敏：无 URL/token/secret/知识库 id）。"""

    id: str
    name: str
    source_type: str
    enabled: bool
    last_status: str | None = None
    # 有界（<=200 字符）；源侧 last_error 本身可能更长，由服务层截断。
    last_error: str | None = Field(None, max_length=200)
    last_synced_at: datetime | None = None
    next_sync_at: datetime | None = None
    item_count: int = 0
    error_count: int = 0
    running: bool = False


class ConnectorHealthOverviewResponse(BaseModel):
    """批次三十九：组织级连接器健康概览（只读聚合，不触发同步）。"""

    totals: ConnectorHealthTotals
    sources: list[ConnectorHealthSource] = []
    # sources 最多返回 100 条；truncated=true 表示还有更多（totals 仍覆盖全组织）。
    truncated: bool = False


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

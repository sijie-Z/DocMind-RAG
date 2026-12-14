"""
知识库相关的Pydantic模型
"""

from datetime import datetime
from enum import Enum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.services.index_progress import IndexErrorCode, IndexStage


class SearchMode(str, Enum):
    """搜索模式（本次请求强制采用的检索臂组合，issue #225）"""

    HYBRID = "hybrid"  # 混合搜索（关键词+向量两臂 + RRF 融合）
    VECTOR = "vector"  # 纯向量搜索（仅向量臂）
    KEYWORD = "keyword"  # 纯关键词搜索（仅关键词臂）


class KnowledgeSearchRequest(BaseModel):
    """知识库搜索请求"""

    query: str = Field(..., min_length=1, description="搜索查询")
    organization_id: int = Field(..., description="组织ID")
    # B4（D5）：显式值优先；缺省（None）时由端点解析「组织设置 > 平台默认
    # settings.TOP_K_RESULTS=10」。此前的 default_factory 把 10 固化成请求
    # 默认值，组织设置永远无法生效——改为 None 才能区分「用户没说」与
    # 「用户明确要 10」（不改变既有默认语义：未设置组织值时仍是 10）。
    top_k: int | None = Field(
        default=None,
        ge=1,
        le=50,
        description="返回结果数量；缺省 = 组织设置，组织未设置时为平台默认 10",
    )
    # issue #225 决策 7A：None = 自动路由（系统按查询复杂度选策略，缺省行为）；
    # 显式取值强制本次请求的检索臂组合（hybrid=两臂融合 / vector=仅向量臂 /
    # keyword=仅关键词臂）。此前默认 HYBRID 且被链路丢弃——字段存在但说了不算。
    search_mode: SearchMode | None = Field(
        None, description="搜索模式；缺省（null）= 自动路由，显式值强制本次检索臂组合"
    )
    # 检索自测：限定文档范围（检索器已有 org + document_id 双重 filter）。
    document_ids: list[str] | None = Field(
        None, max_length=50, description="限定检索的文档 id 列表；缺省 = 全组织"
    )
    # 竞品对标 P0：按标签/元数据收窄检索范围。字段名白名单 + 值校验在
    # app.rag.metadata_filter 单点收口，未知字段直接 422，不进 ES 查询。
    metadata_filters: dict[str, str | list[str]] | None = Field(
        None,
        description=(
            "可选元数据过滤：仅支持 tags / file_type；值为字符串或字符串数组（OR），"
            "多字段为 AND；无过滤时查询结构与旧实现一致"
        ),
    )
    # P2 多知识库：可选 KB id。None = 旧行为（组织内全部文档）；
    # 显式值收窄到该组织内此知识库的文档，零匹配必须返回零，不回退全组织。
    knowledge_base_id: str | None = Field(
        None,
        max_length=36,
        description="可选知识库 ID；缺省/null = 组织内全部文档（旧行为不变）",
    )
    # 检索自测：返回每臂候选/RRF/rerank/MMR 诊断（仅本次请求，不落库）。
    debug: bool = Field(False, description="是否返回检索诊断信息")

    @field_validator("metadata_filters")
    @classmethod
    def validate_metadata_filters(
        cls, value: dict[str, str | list[str]] | None
    ) -> dict[str, list[str]] | None:
        """非法字段/值在入口拒绝，不能落到 ES 或直接静默放宽成全库检索。"""
        from app.rag.metadata_filter import normalize_metadata_filters

        return normalize_metadata_filters(value)

    @field_validator("knowledge_base_id")
    @classmethod
    def validate_knowledge_base_id(cls, value: str | None) -> str | None:
        """空白 id 不得转成「不限定」全组织检索；入口即拒绝。"""
        if value is not None and not value.strip():
            raise ValueError("knowledge_base_id 不能为空字符串")
        return value.strip() if value is not None else None

    @field_validator("document_ids")
    @classmethod
    def validate_document_ids(cls, value: list[str] | None) -> list[str] | None:
        """空字符串会关闭检索器的 terms filter —— 必须在入口拒绝，不能静默全库。"""
        if value is not None and any(not item.strip() for item in value):
            raise ValueError("document_ids 不能包含空字符串")
        return value


class SearchResult(BaseModel):
    """搜索结果项"""

    id: str = Field(..., description="结果ID")
    text: str = Field(..., description="匹配文本内容（检索增强文本，可能含生成背景摘要）")
    # PR4 消费者：O 派生展示正文 + 逐条溯源。legacy 行只能展示，不能当原文证据。
    content: str | None = Field(
        None, description="展示正文（parser_original 为原文片段；legacy 为检索片段）"
    )
    text_provenance: str | None = Field(
        None, description="parser_original / legacy_unverified；仅证明 parser 原文，不证明展示正文"
    )
    # 分块人工修正标记：展示正文来自检索文本时可能为 manual_override。
    # 它与 text_provenance 严格分离——strict 原文证据只认后者。
    retrieval_text_provenance: str | None = Field(
        None, description="检索文本来源：manual_override / 缺省为 parser/legacy 原口径"
    )
    score: float = Field(..., description="相对排序分（融合阶段，仅用于排序/序位，不是相关度）")
    # issue #185：重排绝对分（local CE logit / zhipu relevance_score）；无重排分时为 null。
    relevance_score: float | None = Field(
        None, description="重排绝对分；无重排分时为 null（不得用 score 回填）"
    )
    metadata: dict[str, Any] = Field(..., description="元数据")
    source: dict[str, Any] = Field(..., description="来源信息")
    has_keyword: bool | None = Field(None, description="是否命中关键词")
    has_vector: bool | None = Field(None, description="是否命中向量")
    rewrite_hits: int | None = Field(None, description="命中改写查询次数")
    fresh_factor: float | None = Field(None, description="新鲜度提升因子")
    # issue #197：PDF 来源页码（解析期页偏移 → chunk → ES 顶层字段逐层透传）
    page_number: int | None = Field(None, description="PDF 来源页码；非 PDF/旧索引为 null")
    # 批次 66：统一引用 DTO。page 是规范字段名，page_number 保留给旧客户端。
    document_id: str | None = Field(None, description="引用文档 id")
    document_version: int | None = Field(None, description="引用文档内容版本序")
    page: int | None = Field(None, description="引用页码（与 page_number 同值）")
    start_pos: int | None = Field(None, description="分块在文档中的起始字符位置")
    end_pos: int | None = Field(None, description="分块在文档中的结束字符位置")
    quote: str = Field("", description="可核验引用原文（规范化连续片段）")
    quote_sha256: str | None = Field(None, description="quote 的 SHA-256（规范化后）")
    chunk_sha256: str | None = Field(None, description="当前分块文本的 SHA-256")
    document_process_fingerprint: str | None = Field(
        None, description="文档内容/处理契约指纹；变化即视为引用过期"
    )
    stale: bool = Field(False, description="引用是否已与当前分块/文档版本不一致")
    live_source_stale: bool = Field(False, description="实时源是否已变化（stale 的显式口径）")
    verified: bool = Field(False, description="引用是否来自 parser 原文且 quote 可定位")
    # 检索命中的分块身份（与聊天引用同源）：rank 为 1-based 检索序位。
    rank: int | None = Field(None, description="1-based 检索序位")
    chunk_id: str | None = Field(None, description="命中的分块 id；旧索引可能为 null")
    chunk_index: int | None = Field(None, description="文档内分块序号")
    section_title: str | None = Field(None, description="分块所属小节标题")
    clause_no: list[int] = Field(default_factory=list, description="条款号")
    section_no: list[str] = Field(default_factory=list, description="节号")


class KnowledgeSearchResponse(BaseModel):
    """知识库搜索响应"""

    query: str = Field(..., description="搜索查询")
    results: list[SearchResult] = Field(..., description="搜索结果列表")
    total_count: int = Field(..., description="结果总数")
    search_mode: str = Field(..., description="本次实际生效的搜索模式（显式值或自动路由结果）")
    search_time: float | None = Field(None, description="搜索耗时（秒）")
    # 空结果的原因。没有它时「没匹配到」与「索引是空的」在响应里同形（issue #182）：
    #   ok / empty_index / index_error / unknown
    index_status: str = Field(
        "ok",
        description=(
            "索引状态：ok(索引有数据) / empty_index(索引为空) / "
            "index_error(索引配置错误) / unknown(诊断本身失败)"
        ),
    )
    index_doc_count: int | None = Field(
        None,
        description=(
            "你所在组织在索引中的 chunk 数（按 organization_id 过滤，issue #257）；"
            "仅在结果为空时诊断，其余情况为 null"
        ),
    )
    # 检索自测回显：本次实际生效的 top_k / 文档范围；document_scope 仅在
    # 结果为空且请求限定文档时返回，说明所选文档自身的索引状态。
    effective_top_k: int | None = Field(None, description="本次实际生效的 top_k")
    document_ids: list[str] | None = Field(None, description="本次限定的文档 id（回显）")
    document_scope: list[dict[str, Any]] | None = Field(
        None, description="所选文档的索引状态（仅在空结果且限定文档时返回）"
    )
    debug: dict[str, Any] | None = Field(None, description="检索诊断（仅 debug=true 时返回）")
    # 批次六十九：真实重排部署状态（不依赖 debug）。provider 词汇：
    # local / zhipu / llm / degraded / none；cache_hit 时 provider=none 且
    # status=cache_hit（本次未运行重排器）。不得用「默认 local」冒充实际路径。
    rerank_provider: str = Field(
        "none",
        description="本次检索实际生效的重排 provider：local/zhipu/llm/degraded/none",
    )
    rerank_degraded: bool = Field(False, description="重排全链失败并回退原始顺序时为 true")
    rerank_status: str | None = Field(None, description="ok/degraded/disabled/empty/cache_hit")
    rerank_model: str | None = Field(None, description="实际重排模型名（degraded/none 时为 null）")


class SearchSuggestionResponse(BaseModel):
    """搜索建议响应"""

    query: str = Field(..., description="原始查询")
    suggestions: list[str] = Field(..., description="建议列表")


class KnowledgeStats(BaseModel):
    """知识库统计信息"""

    total_documents: int = Field(..., description="总文档数量")
    total_size: int = Field(..., description="总文件大小（字节）")
    total_content_length: int = Field(..., description="总文本内容长度")
    total_chunks: int = Field(..., description="总分块数量")
    status_distribution: dict[str, int] = Field(..., description="状态分布")
    type_distribution: dict[str, int] = Field(..., description="文件类型分布")
    average_file_size: float = Field(..., description="平均文件大小")
    average_content_length: float = Field(..., description="平均内容长度")


class KnowledgeStatsResponse(BaseModel):
    """知识库统计响应"""

    organization_id: int = Field(..., description="组织ID")
    stats: KnowledgeStats = Field(..., description="统计信息")
    updated_at: datetime = Field(..., description="更新时间")


class KnowledgeBuildResponse(BaseModel):
    """知识库构建响应"""

    success: bool = Field(..., description="是否构建成功")
    document_id: str = Field(..., description="文档ID")
    message: str = Field(..., description="提示信息")
    build_time: float | None = Field(None, description="构建耗时（秒）")


class BatchDeleteRequest(BaseModel):
    """批量删除请求"""

    document_ids: list[str] = Field(..., min_length=1, description="文档ID列表")
    organization_id: int | None = Field(None, description="组织ID")


class IndexPipelineStatus(BaseModel):
    """结构化索引阶段/错误（闭集；与 status/parse_error 语义并行）。

    ``index_status``（检索空结果诊断）与本结构完全独立：前者描述「索引里有没有
    数据」，本结构描述「某文档的 parse→chunk→embed→index 流水线走到哪一步、
    为什么失败」。
    """

    model_config = ConfigDict(extra="forbid", use_enum_values=True)

    stage: IndexStage | None = Field(None, description="处理阶段闭集")
    progress: int = Field(0, ge=0, le=100, description="阶段边界进度 0-100")
    error_code: IndexErrorCode | None = Field(
        None,
        description=(
            "稳定错误码闭集：PARSE_PROFILE_INVALID / PARSE_UNSUPPORTED_FORMAT / "
            "PARSE_FAILED / CHUNK_EMPTY / CHUNK_FAILED / "
            "EMBED_COUNT_MISMATCH / EMBED_FAILED / INDEX_WRITE_FAILED / "
            "INDEX_VERIFICATION_FAILED / INDEX_FAILED / DOCUMENT_NOT_FOUND / "
            "JOB_SCHEDULE_FAILED / UNEXPECTED"
        ),
    )
    error_detail: str | None = Field(
        None, max_length=256, description="脱敏且有界的运维提示（不含异常原文/正文/查询）"
    )


class KnowledgeJobInfo(BaseModel):
    """处理任务条目（既有 jobs / events 字段 + 结构化索引进度）。"""

    model_config = ConfigDict(extra="forbid")

    id: int
    document_id: str | None = None
    organization_id: int | None = None
    trigger_type: str
    status: str
    retry_count: int
    error_message: str | None = None
    index_pipeline: IndexPipelineStatus
    started_at: str | None = None
    finished_at: str | None = None
    created_at: str | None = None


class DocumentChunkInfo(BaseModel):
    """文档分块信息"""

    id: str = Field(..., description="分块ID")
    chunk_index: int = Field(..., description="分块序号")
    chunk_text: str = Field(..., description="分块文本内容")
    chunk_length: int = Field(..., description="分块长度")
    page_number: int | None = Field(None, description="页码")
    section_title: str | None = Field(None, description="章节标题")
    embedding_id: str | None = Field(None, description="向量嵌入ID")


class DocumentDetail(BaseModel):
    """文档详情"""

    id: str = Field(..., description="文档ID")
    filename: str = Field(..., description="文件名")
    file_size: int = Field(..., description="文件大小")
    file_type: str = Field(..., description="文件类型")
    status: str = Field(..., description="处理状态")
    content_length: int | None = Field(None, description="文本内容长度")
    chunk_count: int = Field(..., description="分块数量")
    description: str | None = Field(None, description="文件描述")
    title: str | None = Field(None, description="文档标题")
    author: str | None = Field(None, description="作者")
    created_at: datetime = Field(..., description="创建时间")
    parsed_at: datetime | None = Field(None, description="解析完成时间")
    indexed_at: datetime | None = Field(None, description="索引完成时间")
    chunks: list[DocumentChunkInfo] = Field(default_factory=list, description="分块列表")
    index_pipeline: IndexPipelineStatus | None = Field(
        None, description="结构化索引阶段/错误（旧文档可能为 null）"
    )


class DocumentDownloadUrl(BaseModel):
    """已授权文档的短期预签名下载地址。"""

    model_config = ConfigDict(populate_by_name=True)

    download_url: str = Field(..., alias="downloadUrl", description="短期预签名下载 URL")
    filename: str = Field(..., description="原始下载文件名")
    expires_in: int = Field(..., alias="expiresIn", gt=0, description="URL 有效期（秒）")


class DocumentDownloadUrlResponse(BaseModel):
    """统一下载地址响应信封。"""

    success: bool = True
    data: DocumentDownloadUrl


class SimilarityResponse(BaseModel):
    """文本相似度计算响应"""

    text1: str = Field(..., description="文本1")
    text2: str = Field(..., description="文本2")
    similarity: float = Field(..., description="相似度得分（-1到1）")
    similarity_percentage: float = Field(..., description="相似度百分比（0到100）")

"""知识库实体（多库）的 API 请求/响应模型。"""

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

ChunkStrategy = Literal["fixed", "clause", "lexical_hash", "qa", "parent_child"]


class KnowledgeBaseCreate(BaseModel):
    name: str = Field(..., min_length=1, max_length=200, description="知识库名称")
    description: str | None = Field(None, description="知识库描述")
    # 批次八十四：per-KB 切块配置（省略/None 时使用与旧行为一致的默认值）。
    chunk_strategy: ChunkStrategy | None = Field(
        None, description="切块策略: fixed/clause/lexical_hash/qa/parent_child"
    )
    chunk_size: int | None = Field(None, ge=100, le=4000, description="块目标字符数")
    chunk_overlap: int | None = Field(
        None, ge=0, le=3999, description="相邻块重叠字符数（必须小于 chunk_size）"
    )
    parent_chunk_size: int | None = Field(
        None, ge=200, le=8000, description="parent_child 父块目标字符数"
    )


class KnowledgeBaseUpdate(BaseModel):
    name: str | None = Field(None, min_length=1, max_length=200, description="知识库名称")
    description: str | None = Field(None, description="知识库描述")
    chunk_strategy: ChunkStrategy | None = Field(
        None, description="切块策略: fixed/clause/lexical_hash/qa/parent_child"
    )
    chunk_size: int | None = Field(None, ge=100, le=4000, description="块目标字符数")
    chunk_overlap: int | None = Field(
        None, ge=0, le=3999, description="相邻块重叠字符数（必须小于 chunk_size）"
    )
    parent_chunk_size: int | None = Field(
        None, ge=200, le=8000, description="parent_child 父块目标字符数"
    )


class KnowledgeBaseResponse(BaseModel):
    id: str
    organization_id: int
    name: str
    description: str | None
    chunk_strategy: str
    chunk_size: int
    chunk_overlap: int
    parent_chunk_size: int
    created_by: int | None
    created_at: datetime
    updated_at: datetime | None

    model_config = ConfigDict(from_attributes=True)


class KnowledgeBaseListResponse(BaseModel):
    success: bool = True
    data: list[KnowledgeBaseResponse]
    total: int
    page: int
    page_size: int

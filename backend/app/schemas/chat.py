"""
聊天相关的Pydantic模型
"""

from datetime import datetime
from enum import Enum
from typing import Any

from pydantic import BaseModel, Field


class ChatType(str, Enum):
    """聊天类型"""

    KNOWLEDGE = "knowledge"  # 知识问答
    TEXT2SQL = "text2sql"  # TextToSQL
    GENERAL = "general"  # 通用对话


class MessageType(str, Enum):
    """消息类型"""

    USER = "user"
    ASSISTANT = "assistant"
    SYSTEM = "system"


class ChatSessionSettings(BaseModel):
    """会话设置模型"""

    bound_document_ids: list[str] | None = Field(None, description="绑定的文档ID列表")


class ChatRequest(BaseModel):
    """聊天请求"""

    message: str = Field(..., min_length=1, description="用户消息")
    session_id: str | None = Field(None, description="会话ID（用于多轮对话）")
    organization_id: str | None = Field(None, description="组织ID（用于知识库问答）")
    chat_type: ChatType = Field(ChatType.GENERAL, description="对话类型")
    context: dict[str, Any] | None = Field(None, description="额外上下文信息")
    file_ids: list[str] | None = Field(None, description="本次提问关联的文件ID")


class ChatResponse(BaseModel):
    """聊天响应"""

    message: str = Field(..., description="AI回答")
    session_id: str | None = Field(None, description="会话ID")
    chat_type: str = Field(..., description="对话类型")
    timestamp: float = Field(..., description="时间戳")


class ChatSessionCreate(BaseModel):
    """创建聊天会话请求"""

    title: str | None = Field(None, description="会话标题")
    organization_id: str | None = Field(None, description="组织ID")


class ChatShareCreate(BaseModel):
    """创建/轮换会话分享链接请求（批次十二）。

    ``expires_in_days`` 缺省或显式 null 都表示永不过期：旧客户端不传 body
    时行为与批次十一完全一致，不强制过期。
    """

    expires_in_days: int | None = Field(
        None,
        ge=1,
        le=90,
        description="过期天数（1-90）；缺省/null 表示永不过期",
    )


class ChatSessionResponse(BaseModel):
    """聊天会话响应"""

    session_id: str = Field(..., description="会话ID")
    title: str | None = Field(None, description="会话标题")
    user_id: str = Field(..., description="用户ID")
    organization_id: str | None = Field(None, description="组织ID")
    status: str = Field(..., description="会话状态")
    message_count: int = Field(0, description="消息数量")
    last_message_at: datetime | None = Field(None, description="最后消息时间")
    created_at: datetime = Field(..., description="创建时间")
    settings: ChatSessionSettings | None = Field(None, description="会话设置")


class ChatMessageResponse(BaseModel):
    """聊天消息响应"""

    id: str = Field(..., description="消息ID")
    session_id: str = Field(..., description="会话ID")
    content: str = Field(..., description="消息内容")
    message_type: str = Field(..., description="消息类型")
    metadata: dict[str, Any] | None = Field(None, description="元数据")
    created_at: datetime = Field(..., description="创建时间")


class ChatHistoryResponse(BaseModel):
    """聊天历史响应"""

    session_id: str = Field(..., description="会话ID")
    messages: list[ChatMessageResponse] = Field(..., description="消息列表")
    total_count: int = Field(..., description="消息总数")


class ChatStreamChunk(BaseModel):
    """聊天流式数据块"""

    type: str = Field(..., description="数据类型：chunk, end, error")
    content: str = Field(..., description="内容")
    timestamp: float = Field(..., description="时间戳")


class ChatStreamRequest(BaseModel):
    """SSE 流式聊天请求"""

    content: str = Field(..., min_length=1, description="用户消息")
    conversationId: str | None = Field(None, description="会话 ID")
    fileIds: list[str] | None = Field(None, description="关联文件 ID 列表")
    payload: dict | None = Field(
        None,
        description=(
            "额外参数（strict/privacy/sse/stream 等布尔开关）。"
            "历史字段 systemPrompt 已弃用（deprecated）：后端从未读取，继续忽略"
        ),
    )
    useAgent: bool = Field(False, description="使用 PER Agent 模式（替代默认 RAG 管线）")
    debug: bool = Field(False, description="启用检索调试模式（返回中间检索结果）")
    knowledgeBaseId: str | None = Field(
        default=None, max_length=64, description="可选知识库 ID（仅检索指定知识库文档）"
    )


class FeedbackRequest(BaseModel):
    """消息反馈请求"""

    feedback: int = Field(..., ge=-1, le=1, description="反馈值：1=点赞, 0=取消, -1=点踩")
    note: str | None = Field(None, max_length=500, description="反馈备注")

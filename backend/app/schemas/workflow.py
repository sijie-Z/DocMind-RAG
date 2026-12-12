"""
Agent 工作流 Pydantic Schemas
"""

from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator


# --- 工作流节点定义 ---
class WorkflowNode(BaseModel):
    """工作流节点"""

    id: str = Field(..., description="节点唯一ID")
    type: str = Field(
        ...,
        description=(
            "节点类型: llm_openai, llm_deepseek, llm_qwen, input, output, condition, "
            "router, loop, approval, subworkflow, tool_tts, tool_search, memory, code, "
            "api_call, transform"
        ),
    )
    position: dict[str, float] = Field(
        default_factory=lambda: {"x": 0, "y": 0}, description="节点位置"
    )
    data: dict[str, Any] = Field(default_factory=dict, description="节点配置数据")

    model_config = ConfigDict(extra="allow")


# 边类型（批次七十一）：
# - normal：普通顺序边；普通节点多于一条 normal 出边 = 并行 fan-out；
# - condition：条件/路由/循环节点的分支边（多出边 + 至多一条 default）；
# - parallel：显式并行边（语义同 normal，但声明意图更清楚）；
# - error：源节点失败且策略为 continue 时激活的错误分支。
# 未显式声明时按源节点类型推导：condition/router/loop 源 => condition，其余 => normal。
WORKFLOW_EDGE_TYPES = frozenset({"normal", "condition", "parallel", "error"})


class WorkflowEdge(BaseModel):
    """工作流边（连接线）"""

    id: str = Field(..., description="边唯一ID")
    source: str = Field(..., description="源节点ID")
    target: str = Field(..., description="目标节点ID")
    sourceHandle: str | None = Field(None, description="源节点输出端口")
    targetHandle: str | None = Field(None, description="目标节点输入端口")
    label: str | None = Field(None, description="边标签（条件分支时使用）")
    edgeType: str | None = Field(
        None,
        description="显式边类型: normal / condition / parallel / error；缺省按源节点推导",
    )

    @field_validator("edgeType")
    @classmethod
    def _validate_edge_type(cls, value: str | None) -> str | None:
        if value is None:
            return None
        normalized = value.strip().lower()
        if normalized not in WORKFLOW_EDGE_TYPES:
            raise ValueError(
                f"不支持的边类型 {value!r}，允许: {', '.join(sorted(WORKFLOW_EDGE_TYPES))}"
            )
        return normalized


class WorkflowConfig(BaseModel):
    """完整工作流配置

    工具白名单与运行预算均为可选：缺省时引擎沿用旧行为，存量 flow_data 无需迁移。
    批次七十一新增的 failure_strategy / max_concurrency / timeout_seconds 同样可选：
    缺省继续（continue）并采用服务端上限，存量工作流行为不变。
    """

    nodes: list[WorkflowNode] = Field(default_factory=list, description="节点列表")
    edges: list[WorkflowEdge] = Field(default_factory=list, description="边列表")
    # None = 不限制；空列表 = 不允许任何工具节点（两种语义必须区分）
    allowed_tools: list[str] | None = Field(
        None, description="允许执行的工具节点类型；None 表示不限制"
    )
    max_cost_usd: float | None = Field(None, ge=0, description="单次运行最大美元成本；None 不限")
    max_tokens: int | None = Field(None, ge=0, description="单次运行最大 token 数；None 不限")
    # 并行分支失败策略：continue（记录失败并继续其它分支，默认，兼容旧行为）/
    # fail_fast（任一分支失败立即中止整次运行）。
    failure_strategy: str = Field("continue", description="失败策略: continue / fail_fast")
    max_concurrency: int | None = Field(
        None, ge=1, description="并行分支并发上限；None 用服务端上限，只能收紧"
    )
    timeout_seconds: int | None = Field(
        None, ge=1, description="单次运行总时长上限（秒）；None 用服务端默认，只能收紧"
    )

    @field_validator("allowed_tools")
    @classmethod
    def _validate_allowed_tools(cls, value: list[str] | None) -> list[str] | None:
        if value is None:
            return None
        # 去重且不接受空白项：避免 "" 造成语义歧义或凭据被塞进 allowlist
        cleaned = [tool.strip() for tool in value if isinstance(tool, str) and tool.strip()]
        return list(dict.fromkeys(cleaned))

    @field_validator("failure_strategy")
    @classmethod
    def _validate_failure_strategy(cls, value: str) -> str:
        normalized = (value or "continue").strip().lower()
        if normalized not in {"continue", "fail_fast"}:
            raise ValueError("failure_strategy 仅支持 continue / fail_fast")
        return normalized


# --- API 请求/响应 ---
class WorkflowCreate(BaseModel):
    """创建工作流"""

    name: str = Field(..., min_length=1, max_length=100)
    description: str | None = None
    flow_data: WorkflowConfig | None = None


class WorkflowUpdate(BaseModel):
    """更新工作流"""

    name: str | None = Field(None, min_length=1, max_length=100)
    description: str | None = None
    flow_data: WorkflowConfig | None = None
    is_active: bool | None = None


class WorkflowResponse(BaseModel):
    """工作流响应"""

    id: int
    name: str
    description: str | None
    flow_data: dict[str, Any] | None
    is_active: bool
    created_by: int | None
    created_at: datetime
    updated_at: datetime

    model_config = ConfigDict(from_attributes=True)


class WorkflowExecuteRequest(BaseModel):
    """执行工作流请求"""

    workflow_id: int
    input_data: dict[str, Any] | None = None
    stream: bool = Field(default=True, description="是否流式输出")


class WorkflowVersionAction(BaseModel):
    """发布 / 回滚目标版本（批次五十一）。

    版本号在工作流内从 1 递增；归属校验（版本必须属于该 workflow）由端点完成，
    跨 workflow 的版本号一律 404。
    """

    version_number: int = Field(..., ge=1, description="目标版本号（工作流内递增）")


class NodeResult(BaseModel):
    """节点执行结果"""

    node_id: str
    node_type: str
    status: str  # pending, running, completed, failed
    input: dict[str, Any] | None = None
    output: dict[str, Any] | None = None
    error: str | None = None
    started_at: datetime | None = None
    completed_at: datetime | None = None
    # 节点耗时（毫秒）。引擎在完成/失败时写入（workflow_engine.py node_func），
    # 未完成或历史记录为 None；前端按 `${duration}ms` 渲染。
    duration: int | None = None
    # 节点观测（竞品对标 P0）：只记录调用方实际给出的元数据；拿不到一律 None，
    # 不用字符数估算 token、不猜价格。字段随 NodeResult.model_dump(mode="json")
    # 自动进入实时 SSE / 结束回放 / 执行历史 JSON 列。
    tokens_in: int | None = None
    tokens_out: int | None = None
    cost_usd: float | None = None
    model: str | None = None
    # 批次七十一：同一节点在循环/恢复场景下的执行次数（从 1 开始）。
    attempt: int = Field(1, ge=1, description="节点尝试序号（循环/恢复时递增）")


class ExecutionResumeRequest(BaseModel):
    """恢复暂停的执行（审批通过 / 拒绝）。

    ``resume_token`` 是暂停时生成的一次性令牌：与执行记录上的令牌比对，
    防止过期页面/并发请求误恢复；缺失或不匹配一律拒绝。
    """

    decision: str = Field("approve", description="approve（继续）/ reject（拒绝）")
    comment: str | None = Field(None, max_length=2000, description="审批意见")
    resume_token: str = Field(..., min_length=1, max_length=128, description="暂停令牌")

    @field_validator("decision")
    @classmethod
    def _validate_decision(cls, value: str) -> str:
        normalized = (value or "approve").strip().lower()
        if normalized not in {"approve", "reject"}:
            raise ValueError("decision 仅支持 approve / reject")
        return normalized


class ExecutionRejectRequest(BaseModel):
    """拒绝暂停的审批执行（等价于 resume decision=reject 的便捷入口）。"""

    reason: str | None = Field(None, max_length=2000, description="拒绝原因")
    resume_token: str = Field(..., min_length=1, max_length=128, description="暂停令牌")


class ExecutionResponse(BaseModel):
    """执行响应"""

    execution_id: int
    workflow_id: int
    status: str
    input_data: dict[str, Any] | None
    output_data: dict[str, Any] | None
    node_results: list[NodeResult] | None
    error_message: str | None
    started_at: datetime | None
    completed_at: datetime | None
    created_at: datetime

    model_config = ConfigDict(from_attributes=True)


class NodeDefinitionResponse(BaseModel):
    """节点定义响应"""

    id: int
    node_type: str
    name: str
    category: str
    description: str | None
    default_config: dict[str, Any] | None
    input_schema: dict[str, Any] | None
    output_schema: dict[str, Any] | None
    icon: str | None
    is_active: bool

    model_config = ConfigDict(from_attributes=True)

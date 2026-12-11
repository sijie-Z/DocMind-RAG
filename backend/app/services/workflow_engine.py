"""
Agent 工作流引擎
基于 LangGraph 实现的状态图工作流引擎
支持：多LLM、工具调用、条件分支、循环、记忆系统、错误重试
"""

import asyncio
import hashlib
import logging
import math
import re
import traceback
from collections.abc import Callable
from datetime import date, datetime
from enum import Enum
from typing import Any, TypedDict

from langchain_core.messages import AIMessage, HumanMessage, SystemMessage
from langchain_openai import ChatOpenAI
from langgraph.graph import END, StateGraph

from app.agent.tools.docker_sandbox import _docker_available, run_in_docker
from app.core.config import settings
from app.exceptions import QuotaExceededError
from app.schemas.workflow import NodeResult, WorkflowConfig, WorkflowNode

logger = logging.getLogger(__name__)


class TransientNodeError(Exception):
    """瞬时故障（网络抖动、上游服务错误等）——execute_with_retry 会按退避重试。

    与确定性错误相对：守卫、配置、参数与安全校验类错误以 ValueError /
    NotImplementedError 抛出，重试结果不变，会被 execute_with_retry 直接失败
    （fail-fast，见 #277 R4）。
    """


class WorkflowToolNotAllowedError(ValueError):
    """工作流节点使用了 allowlist 未授权的工具（fail-closed，不调用工具）。"""


class WorkflowBudgetExceededError(ValueError):
    """工作流单次运行的 token/成本预算已耗尽（fail-closed，中断后续节点）。"""


class ExecutionStatus(str, Enum):
    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"


class WorkflowState(TypedDict):
    """工作流状态 - 完整版"""

    input: dict[str, Any]  # 用户输入
    messages: list[Any]  # 对话消息历史
    current_node: str | None  # 当前执行节点
    node_outputs: dict[str, Any]  # 各节点输出结果
    context: dict[str, Any]  # 共享上下文（用于节点间传递数据）
    errors: list[str]  # 错误列表
    memory: dict[str, Any]  # Agent 短期记忆
    iteration_count: int  # 迭代计数（用于循环控制）
    tool_results: list[dict]  # 工具调用结果历史


def merge_dicts(left: dict, right: dict) -> dict:
    """合并字典的 reducer 函数"""
    return {**left, **right}


def _clamp_node_max_tokens(value: Any, default: int = 2048) -> int:
    """节点级 max_tokens 服务端上限（M-11）；非法值回落到默认。"""
    try:
        tokens = int(value)
    except (TypeError, ValueError, OverflowError):
        tokens = default
    return max(1, min(tokens, max(1, int(settings.WORKFLOW_MAX_NODE_TOKENS))))


def _bounded_run_budget(
    value: Any,
    *,
    default: int | float,
    hard_max: int | float,
    integer: bool,
) -> int | float:
    """把作者配置的单次运行预算收敛到服务端区间（M-11）。

    - ``None`` → 服务端默认值（作者不能通过省略字段关闭预算）；
    - 显式值 → clamp 到 ``[0, hard_max]``（只能收紧，不能放宽到无限）；
    - 非法/非有限数（NaN/Inf）→ 默认值，绝不把预算悄悄变成无限制。
    """

    def _coerce(raw: Any, fallback: int | float) -> int | float:
        try:
            number = int(raw) if integer else float(raw)
        except (TypeError, ValueError, OverflowError):
            return fallback
        if not integer and not math.isfinite(number):
            return fallback
        return number

    hard = max(_coerce(hard_max, 1 if integer else 0.0), 0)
    default_value = min(max(_coerce(default, hard), 0), hard)
    if value is None:
        return default_value
    return min(max(_coerce(value, default_value), 0), hard)


def merge_lists(left: list, right: list) -> list:
    """合并列表的 reducer 函数"""
    return left + right


def resolve_conditional_target(
    targets: list[dict], state: WorkflowState, source_node_type: str | None = None
) -> str:
    """决定多目标条件分支的下一节点（fail-closed，不静默走第一条边）。

    ``route_result`` 只属于 RouterNodeExecutor，且会残留在共享 context 中：
    下游 ConditionNodeExecutor 必须只看本次 ``condition_result``，否则
    Router 未命中时的 ``route_result="default"`` 会抢走 Condition 的分支。
    因此只有 source_node_type="router" 时才考虑 route_result。

    匹配优先级：
    1. router 节点：route_result 按 edge.target / edge.label 命中；
    2. condition 节点：condition_result 按 edge.label 命中；
    3. 存在 ``label="default"`` 的边时走默认分支；
    4. 都不匹配 → 抛错（执行记录标失败），不再静默选第一条边。

    label 为 None 的边只参与 target 精确匹配，绝不调用 ``.lower()``。
    """
    context = state.get("context", {}) or {}
    values: list[str] = []
    if source_node_type == "router":
        route = context.get("route_result")
        # Router 未命中关键词时的 "default" 哨兵不等于任何显式分支标签
        if route and str(route) != "default":
            values.append(str(route))
    else:
        condition = context.get("condition_result")
        if condition:
            values.append(str(condition))

    for value in values:
        for edge in targets:
            if str(value).lower() == str(edge.get("target") or "").lower():
                return edge["target"]
        for edge in targets:
            label = edge.get("label")
            if isinstance(label, str) and label.lower() == value.lower():
                return edge["target"]

    for edge in targets:
        label = edge.get("label")
        if isinstance(label, str) and label.lower() == "default":
            return edge["target"]

    raise ValueError("条件分支无匹配目标：请为分支连线设置 label 或 default 边")


def _to_jsonable(value: Any) -> Any:
    """把值递归规整为可 JSON 化形态（issue #281）。

    背景：`build_graph.node_func` 发 `node_complete` 事件时携带 executor 原始返回
    （input 节点必含 `messages: [HumanMessage]`，LLM 节点含 AIMessage）；流式端点
    事件泵对该载荷直接 `json.dumps`，抛
    `TypeError: Object of type HumanMessage is not JSON serializable` → SSE 只到
    error、执行记录永卡 running（评审 #280 §7 实测复现）。

    在引擎出口统一规整（源头治理——事件载荷、NodeResult 落库、execute 返回值
    三处同口径）：

    - str/int/float/bool/None 原样返回；
    - dict/list/tuple/set 递归（dict 键统一为 str，JSON 对象的键必须为字符串）；
    - date/datetime → isoformat（与引擎既有 timestamp 写法一致）；
    - 有 model_dump 的对象（pydantic 模型、LangChain 消息）→ `model_dump(mode="json")`
      ——与端点 `NodeResult.model_dump(mode="json")` 的落库形态实测逐字段一致；
    - 其余对象降级为 `str(value)`：宁可丢类型，也不让事件泵抛异常。
    """
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, dict):
        return {str(k): _to_jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_to_jsonable(v) for v in value]
    if isinstance(value, date):
        return value.isoformat()
    model_dump = getattr(value, "model_dump", None)
    if callable(model_dump):
        try:
            return _to_jsonable(model_dump(mode="json"))
        except Exception:
            return str(value)
    return str(value)


# 节点输入观测：只保留结构形状与长度。键名同样可能携带用户 query 或密钥
# （例如 {"SENTINEL-E2E-QUERY-...": "..."}），因此只允许一小组已知结构键以
# 原文出现；其余键一律哈希为 key_sha256:<8>，绝不以原文进入 SSE / 落库 JSON。
_INPUT_MAX_KEYS = 32
_INPUT_MAX_ITEMS = 8
_INPUT_MAX_ENTRIES = 128
_INPUT_MAX_LEN = 4096
# 引擎 state 的固定键 + 节点 data 的常见配置键；常量表，不接受用户值。
_OBS_STRUCTURAL_KEYS = frozenset(
    {
        "input",
        "messages",
        "current_node",
        "node_outputs",
        "context",
        "errors",
        "memory",
        "iteration_count",
        "tool_results",
        "prompt",
        "systemPrompt",
        "model",
        "temperature",
        "maxTokens",
        "max_tokens",
        "topK",
        "top_k",
        "scoreThreshold",
        "score_threshold",
        "condition",
        "memoryType",
        "action",
        "agentId",
        "code",
        "language",
    }
)


# 已知节点类型（与 WorkflowEngine.get_executor 的注册表同口径）；非白名单
# 类型一律哈希，避免配置值把任意文本写进观测字段。
_OBS_NODE_TYPES = frozenset(
    {
        "input",
        "output",
        "llm_openai",
        "llm_deepseek",
        "llm_qwen",
        "tool_search",
        "tool_tts",
        "condition",
        "memory",
        "code",
        "api_call",
        "transform",
        "router",
    }
)

# 纯编排节点：无外部副作用、不消耗预算，故不纳入 allowlist 约束。
# 其余所有注册执行器（LLM、工具、memory、code、api_call，以及未来新增者）
# 默认都受 allowlist 保护——白名单按"默认拒绝"派生，不再维护第二份枚举。
_PURE_ORCHESTRATION_NODE_TYPES = frozenset({"input", "output", "condition", "transform", "router"})


def _project_key(key: Any) -> str:
    """键名安全投影：白名单保留，未知键（含敏感键）只留短哈希。"""
    name = str(key)
    if name in _OBS_STRUCTURAL_KEYS:
        return name
    digest = hashlib.sha256(name.encode("utf-8", "replace")).hexdigest()[:8]
    return f"key_sha256:{digest}"


def _project_node_type(node_type: str) -> str:
    return node_type if node_type in _OBS_NODE_TYPES else _project_key(node_type)


def _input_shape(
    value: Any, *, depth: int = 0, budget: dict[str, int] | None = None
) -> dict[str, Any]:
    """递归给出值的类型形状（投影后的键名 + 容器长度），不复制任何正文。"""
    if budget is None:
        budget = {"left": _INPUT_MAX_ENTRIES}
    if depth >= 2:
        return {"type": type(value).__name__}
    if isinstance(value, dict):
        if budget["left"] <= 0:
            return {"type": "dict", "truncated": True}
        keys = list(value)[:_INPUT_MAX_KEYS]
        budget["left"] -= len(keys)
        return {
            "type": "dict",
            "keys": [_project_key(k) for k in keys],
            "truncated": len(value) > len(keys),
        }
    if isinstance(value, (list, tuple, set)):
        if budget["left"] <= 0:
            return {"type": type(value).__name__, "truncated": True}
        items = list(value)[:_INPUT_MAX_ITEMS]
        budget["left"] -= len(items)
        return {
            "type": type(value).__name__,
            "length": len(items) if len(items) == len(value) else len(value),
            "items": [_input_shape(item, depth=depth + 1, budget=budget) for item in items],
            "truncated": len(items) < len(value),
        }
    if isinstance(value, str):
        # 仅长度与行数：足以排查“输入是否传进来/是否超长”，不含任何原文。
        return {"type": "str", "length": len(value), "lines": value.count("\n") + 1}
    return {"type": type(value).__name__}


def _node_input_summary(node: WorkflowNode, state: WorkflowState) -> dict[str, Any]:
    """节点执行前的脱敏输入快照（投影后的结构摘要 + 长度，不含正文与原始键名）。"""
    budget = {"left": _INPUT_MAX_ENTRIES}
    summary: dict[str, Any] = {
        "node_type": _project_node_type(node.type),
        "state": {
            _project_key(key): _input_shape(value, budget=budget)
            for key, value in sorted(state.items(), key=lambda kv: _project_key(kv[0]))
        },
        "config": _input_shape(node.data or {}, budget=budget),
    }
    return _to_jsonable(summary)


def _valid_token_count(value: Any) -> int | None:
    """只接受真正的非负 int：bool 是 int 子类但 1 个 True 不是 1 个 token。"""
    return value if type(value) is int and value >= 0 else None


# 价格表仅用于“由调用方返回的真实 token 数”推算成本，口径与
# api/v1/endpoints/token_usage.py::_estimate_cost 一致；刻意不导入该模块，
# 避免工作流引擎依赖数据库/认证层。新模型无法匹配时不填成本，绝不猜。
_MODEL_PRICES: tuple[tuple[str, float, float], ...] = (
    ("deepseek", 0.0005, 0.002),
    ("gpt-4o-mini", 0.00015, 0.0006),
    ("gpt-4o", 0.01, 0.03),
    ("gpt-4", 0.03, 0.06),
    ("claude", 0.008, 0.024),
    ("gemini", 0.0005, 0.0015),
)


def _estimate_node_cost(
    model: str | None, tokens_in: int | None, tokens_out: int | None
) -> float | None:
    if not model or tokens_in is None or tokens_out is None:
        return None
    name = model.lower()
    for prefix, in_rate, out_rate in _MODEL_PRICES:
        if prefix in name:
            return (tokens_in / 1000 * in_rate) + (tokens_out / 1000 * out_rate)
    return None


def _usage_token_counts(usage: Any) -> tuple[int | None, int | None]:
    """从 usage dict 提取 (input, output)；兼容 OpenAI 与 DashScope 两种键名。"""
    if not isinstance(usage, dict):
        return None, None
    tokens_in = _valid_token_count(usage.get("input_tokens"))
    if tokens_in is None:
        tokens_in = _valid_token_count(usage.get("prompt_tokens"))
    tokens_out = _valid_token_count(usage.get("output_tokens"))
    if tokens_out is None:
        tokens_out = _valid_token_count(usage.get("completion_tokens"))
    return tokens_in, tokens_out


def _llm_call_metadata(
    result: dict[str, Any],
) -> tuple[int | None, int | None, str | None, float | None]:
    """从 LLM 节点真实返回的 AIMessage 提取 usage/model；无 usage 则全 None。

    F1：``langchain_community`` 的 ChatTongyi（DashScope）不填
    ``AIMessage.usage_metadata``，而是把 usage 放进
    ``response_metadata["token_usage"]``（input_tokens/output_tokens）。两条路径
    都要读，否则 Qwen 节点的 token 永远为 None，默认成本预算会把合法运行误杀。
    """
    messages = result.get("messages") or []
    response = next((msg for msg in reversed(list(messages)) if isinstance(msg, AIMessage)), None)
    if response is None:
        return None, None, None, None

    tokens_in, tokens_out = _usage_token_counts(response.usage_metadata or {})
    if tokens_in is None and tokens_out is None:
        tokens_in, tokens_out = _usage_token_counts(
            (response.response_metadata or {}).get("token_usage")
        )

    model = response.response_metadata.get("model_name") or response.response_metadata.get("model")
    if not isinstance(model, str) or not model.strip():
        model = None
    return tokens_in, tokens_out, model, _estimate_node_cost(model, tokens_in, tokens_out)


class NodeExecutor:
    """节点执行器基类"""

    def __init__(self, node: WorkflowNode, config: dict[str, Any] = None):
        self.node = node
        self.config = config or {}
        self.llm_config = self.config.get("llm", {})
        self.max_retries = self.config.get("max_retries", 3)
        self.retry_delay = self.config.get("retry_delay", 1.0)

    async def execute(self, state: WorkflowState) -> dict[str, Any]:
        """执行节点逻辑"""
        raise NotImplementedError

    async def execute_with_retry(self, state: WorkflowState) -> dict[str, Any]:
        """带重试的执行。

        确定性错误（ValueError / NotImplementedError —— 守卫、配置、参数与
        安全校验类）重试结果不变，直接失败，不做 3 次退避空转（#277 R4）；
        TransientNodeError（瞬时故障）与其它异常维持指数退避重试。
        """
        last_error = None
        for attempt in range(self.max_retries):
            try:
                return await self.execute(state)
            except (ValueError, NotImplementedError) as e:
                logger.warning(f"节点 {self.node.id} 命中确定性错误（不重试）: {str(e)}")
                raise
            except Exception as e:
                last_error = e
                logger.warning(
                    f"节点 {self.node.id} 执行失败 (尝试 {attempt + 1}/{self.max_retries}): {str(e)}"
                )
                if attempt < self.max_retries - 1:
                    await asyncio.sleep(self.retry_delay * (2**attempt))  # 指数退避

        # max_retries <= 0 时循环体一次都不执行，last_error 仍为 None；
        # 直接 raise None 会抛 TypeError: exceptions must derive from BaseException，
        # 掩盖真正的原因。这里给出明确错误。
        # （max_retries 来自工作流配置 self.config.get("max_retries", 3)，可为 0。）
        if last_error is None:
            raise RuntimeError(
                f"节点 {self.node.id} 未被执行：max_retries={self.max_retries}（须 >= 1）"
            )
        raise last_error

    def get_llm(self, model_type: str = "openai") -> ChatOpenAI:
        """获取 LLM 实例"""
        llm_settings = self.llm_config.get(model_type, {})
        node_data = self.node.data or {}

        if model_type in ["openai", "deepseek"]:
            # issue #273：环境默认 key 改直读 Settings 真字段。此前三条路径共用
            # getattr(settings, 'OPENAI_API_KEY', '')（单引号写法）兜底，因字段缺失
            # （extra="ignore" 静默吞 .env）恒为空串——工作流 LLM 节点无法经 .env 配 key。
            if model_type == "deepseek":
                # 该分支固定走 api.deepseek.com 端点，只有 DeepSeek key 有效；与仓库
                # 其它 DeepSeek 消费方同口径（DEEPSEEK_API_KEY，见 dependencies.py /
                # embedding_service.py），而非 OpenAI key。
                api_key = llm_settings.get("api_key") or settings.DEEPSEEK_API_KEY
                base_url = llm_settings.get("base_url") or "https://api.deepseek.com/v1"
                model = node_data.get("model") or llm_settings.get("model", "deepseek-v4-flash")
            else:
                api_key = llm_settings.get("api_key") or settings.OPENAI_API_KEY
                base_url = llm_settings.get("base_url")
                model = node_data.get("model") or llm_settings.get("model", "gpt-4o-mini")

            temperature = node_data.get("temperature", llm_settings.get("temperature", 0.7))
            # M-11：节点级 maxTokens 由服务端钳制——作者配置不能把单次输出
            # 设成无限/超大来一次性烧穿整次运行预算。
            max_tokens = _clamp_node_max_tokens(
                node_data.get("maxTokens", node_data.get("max_tokens", 2048))
            )

            return ChatOpenAI(
                model=model,
                temperature=temperature,
                max_tokens=max_tokens,
                api_key=api_key,
                base_url=base_url,
            )
        if model_type == "qwen":
            # 通义千问。issue #273：DASHSCOPE_API_KEY 现为 Settings 真字段，直读。
            from langchain_community.chat_models import ChatTongyi

            qwen_kwargs: dict[str, Any] = {
                "model": node_data.get("model") or llm_settings.get("model", "qwen-plus"),
                "dashscope_api_key": llm_settings.get("api_key") or settings.DASHSCOPE_API_KEY,
            }
            # 与 openai/deepseek 同一节点级上限；只在该节点显式配置时透传，
            # 避免改变未配置节点的既有调用形态。
            raw_node_tokens = node_data.get("maxTokens", node_data.get("max_tokens"))
            if raw_node_tokens is not None:
                qwen_kwargs["max_tokens"] = _clamp_node_max_tokens(raw_node_tokens)
            return ChatTongyi(**qwen_kwargs)

        return None


class InputNodeExecutor(NodeExecutor):
    """输入节点执行器"""

    async def execute(self, state: WorkflowState) -> dict[str, Any]:
        prompt_template = self.node.data.get("prompt", "")
        user_input = state.get("input", {}).get("text", "")

        # 替换模板变量
        if "{{input}}" in prompt_template:
            prompt = prompt_template.replace("{{input}}", user_input)
        else:
            prompt = (
                f"{prompt_template}\n\n用户输入: {user_input}" if prompt_template else user_input
            )

        return {
            "messages": [HumanMessage(content=prompt)],
            "context": {"input_prompt": prompt, "original_input": user_input},
        }


class LLMNodeExecutor(NodeExecutor):
    """LLM 节点执行器 - 支持流式输出"""

    async def execute(self, state: WorkflowState) -> dict[str, Any]:
        node_type = self.node.type
        model_type = node_type.replace("llm_", "")

        llm = self.get_llm(model_type)
        if not llm:
            raise ValueError(f"Unsupported LLM type: {model_type}")

        # 获取系统提示
        system_prompt = self.node.data.get("systemPrompt", "你是一个有用的AI助手。")

        # 构建消息
        messages = [SystemMessage(content=system_prompt)]

        # 添加历史消息
        history_messages = state.get("messages", [])
        for msg in history_messages[-10:]:  # 限制历史消息数量
            messages.append(msg)

        # 添加知识库上下文（如果有）
        knowledge_context = state.get("context", {}).get("knowledge_context", "")
        if knowledge_context:
            context_message = HumanMessage(content=f"参考资料：\n{knowledge_context}")
            messages.insert(1, context_message)

        # 调用 LLM
        response = await llm.ainvoke(messages)

        return {
            "messages": [response],
            "node_outputs": {self.node.id: {"content": response.content, "model": model_type}},
            "context": {"last_response": response.content},
        }


class KnowledgeSearchNodeExecutor(NodeExecutor):
    """知识库搜索节点执行器"""

    # 安全修复（R0）：检索的租户范围由 WorkflowEngine 在创建执行器时注入
    # （见 WorkflowEngine.get_executor），绝不从请求体（state["input"]）读取，
    # 防止任意用户通过 input.organization_id 跨租户读取知识库。
    organization_id: int | None = None

    async def execute(self, state: WorkflowState) -> dict[str, Any]:
        from app.core.config import settings
        from app.rag.context_compressor import get_prompt_text
        from app.rag.source_provenance import (
            PARSER_ORIGINAL,
            STRICT,
            normalize_mode,
            provenance_of,
        )
        from app.services.rag_service import rag_service

        # 获取查询
        query = state.get("input", {}).get("text", "")
        if not query:
            # 尝试从消息中获取
            messages = state.get("messages", [])
            if messages:
                last_msg = messages[-1]
                query = last_msg.content if hasattr(last_msg, "content") else str(last_msg)

        # 获取配置
        top_k = self.node.data.get("topK", self.node.data.get("top_k", 5))
        score_threshold = self.node.data.get(
            "scoreThreshold", self.node.data.get("score_threshold", 0.5)
        )

        # 搜索知识库（安全修复：检索范围取服务端注入的 organization_id，
        # 忽略输入中客户端可控的同名字段）。
        # 安全加固（issue #268）：此前 `else 1` 把缺组织的检索静默放进 1 号组织，
        # 而检索结果会随执行输出返回 → 跨租户泄漏。现在缺组织**显式失败**
        # （与子代理委派的 fail-closed 同风格）：不检索任何组织。
        organization_id = self.organization_id
        if organization_id is None:
            raise ValueError(
                "知识库检索缺少组织上下文（organization_id=None），已拒绝执行检索（issue #268）"
            )
        # 文档级 ACL：workflow 知识检索必须带发起用户，否则私有文档可被
        # 同组织任意工作流读取（与 chat/agent 检索同口径）
        viewer_id = getattr(self, "user_id", None)
        retrieval_kwargs: dict[str, object] = {}
        # None 表示受控的内部系统检索；0 是合法用户 id，文档 ACL 按 None 判定内部检索，
        # 若此处用真值判断会把 0 误当成“无 viewer”→ 私有文档 fail-open。
        if viewer_id is not None:
            retrieval_kwargs["viewer_user_id"] = viewer_id
        docs, _ = await rag_service.search_knowledge_base(
            query, organization_id=organization_id, top_k=top_k, **retrieval_kwargs
        )

        # 过滤低相关性结果
        filtered_docs = [d for d in docs if d.get("score", 0) >= score_threshold]

        # 构建上下文：只取原文 O（get_prompt_text 是提示词正文的唯一入口）。
        # 生产路径上 pipeline 的 filter_original_results 已保证 strict 只返回原文；
        # 这里再做一道防御性过滤，避免上游契约变化时 E 直接进 LLM。
        candidate_docs = filtered_docs[:3]
        if normalize_mode(settings.RAG_SOURCE_PROVENANCE_MODE) == STRICT:
            candidate_docs = [
                doc for doc in candidate_docs if provenance_of(doc) == PARSER_ORIGINAL
            ]
        context = "\n\n".join(
            text for text in (get_prompt_text(doc) for doc in candidate_docs) if text
        )

        # 构建来源信息（provenance 缺失一律按 legacy_unverified 处理）
        sources = [
            {
                "title": d.get("title", "未知"),
                "score": d.get("score", 0),
                "textProvenance": provenance_of(d),
            }
            for d in filtered_docs
        ]

        return {
            "context": {"knowledge_context": context, "knowledge_sources": sources},
            "messages": [HumanMessage(content=f"找到 {len(filtered_docs)} 条相关参考资料")],
        }


class ConditionNodeExecutor(NodeExecutor):
    """条件分支节点执行器"""

    async def execute(self, state: WorkflowState) -> dict[str, Any]:
        condition = self.node.data.get("condition", "")
        context = state.get("context", {})
        messages = state.get("messages", [])
        input_text = state.get("input", {}).get("text", "")

        # 获取最后一条消息
        last_message = ""
        for msg in reversed(messages):
            if hasattr(msg, "content"):
                last_message = msg.content
                break

        # 条件判断逻辑
        result = self._evaluate_condition(
            condition, {"text": input_text, "last_message": last_message, "context": context}
        )

        return {
            "context": {"condition_result": result},
            "node_outputs": {self.node.id: {"condition_result": result}},
        }

    def _evaluate_condition(self, condition: str, variables: dict[str, Any]) -> str:
        """评估条件表达式"""
        if not condition:
            return "default"

        text = variables.get("text", "")
        last_message = variables.get("last_message", "")
        combined_text = f"{text} {last_message}".lower()

        # 支持的条件函数
        condition.lower()

        if "翻译" in combined_text or "translate" in combined_text:
            return "translate"
        if "总结" in combined_text or "摘要" in combined_text or "summarize" in combined_text:
            return "summarize"
        if "代码" in combined_text or "编程" in combined_text or "code" in combined_text:
            return "code"
        if "分析" in combined_text or "analyze" in combined_text:
            return "analyze"
        return "default"


class OutputNodeExecutor(NodeExecutor):
    """输出节点执行器"""

    async def execute(self, state: WorkflowState) -> dict[str, Any]:
        messages = state.get("messages", [])
        context = state.get("context", {})
        output = ""

        # 优先从上下文获取最终输出
        if context.get("final_output"):
            output = context["final_output"]
        else:
            # 从消息中获取最后的 AI 回复
            for msg in reversed(messages):
                if isinstance(msg, AIMessage):
                    output = msg.content
                    break

        return {
            "node_outputs": {self.node.id: {"output": output}},
            "context": {"final_output": output},
        }


class TTSNodeExecutor(NodeExecutor):
    """TTS 语音合成节点执行器（未实现——显式 not_supported，绝不返回假 URL）"""

    async def execute(self, state: WorkflowState) -> dict[str, Any]:
        messages = state.get("messages", [])
        text = ""

        for msg in reversed(messages):
            if isinstance(msg, AIMessage):
                text = msg.content
                break

        if not text:
            text = state.get("context", {}).get("final_output", "")

        # 诚实化（第二轮 §7.2②）：此前返回指向不存在端点的假 URL
        # （/api/v1/tts/generate?text=...），前端拿到的是死链、永远无法播放。
        # 现在如实返回 audio_url=null + error="not_supported"；节点保留注册
        # （存量工作流改为如实失败/标注，而不是假装成功）。真 TTS 单独立项
        # （备选路径 edge-tts），不被本修复顺带驱动。
        return {
            "node_outputs": {
                self.node.id: {
                    "audio_url": None,
                    "text": text[:500],
                    "error": "not_supported",
                }
            }
        }


# A1（记忆节点 IDOR）：agentId 来自用户可控的节点配置，只允许作为租户内的
# 普通作用域标签；冒号是服务端命名空间分隔符（org:user:agent），一律拒绝，
# 防止配置值把节点指向他人记忆命名空间。
_MEMORY_AGENT_ID_PATTERN = re.compile(r"^[a-zA-Z0-9_-]{1,64}$")


class MemoryNodeExecutor(NodeExecutor):
    """记忆节点执行器 - 集成 Agent 记忆系统"""

    # 安全（A1）：租户上下文由引擎从认证用户推导后注入（请求体/节点配置不可控）。
    organization_id: int | None = None
    user_id: int | None = None

    async def execute(self, state: WorkflowState) -> dict[str, Any]:
        from app.services.memory_service import get_memory_system

        memory_type = self.node.data.get("memoryType", "short_term")
        action = self.node.data.get("action", "store")
        raw_agent_id = self.node.data.get("agentId", "default")

        # A1 安全修复（记忆节点 IDOR）：修前 agentId 被直接当作全局记忆字典 key，
        # 节点配置成 "1:77:victim-agent" 这类完整命名空间即可跨 org/user 读写他人
        # 长期记忆。现在：① agentId 必须是普通作用域标签（拒绝命名空间注入；
        # 空值按 memory API 同口径回退为 "default"）；② 记忆系统只能经显式
        # (org, user) 租户上下文获取，归属不匹配明确报错。
        if raw_agent_id is None:
            raw_agent_id = "default"
        if not isinstance(raw_agent_id, str):
            raise ValueError(
                f"记忆节点 agentId 不合法（{raw_agent_id!r}）：必须是字符串，已拒绝执行"
                "（防止跨租户记忆访问）"
            )
        agent_id = raw_agent_id.strip() or "default"
        if not _MEMORY_AGENT_ID_PATTERN.fullmatch(agent_id):
            raise ValueError(
                f"记忆节点 agentId 不合法（{raw_agent_id!r}）：仅允许字母、数字、下划线、"
                "连字符，长度 1-64；命名空间分隔符（冒号）仅供服务端拼装，已拒绝执行"
                "（防止跨租户记忆访问）"
            )
        if self.organization_id is None or self.user_id is None:
            raise ValueError(
                "记忆节点缺少组织/用户上下文（organization_id/user_id 未由引擎注入），"
                "已拒绝执行（防止跨租户记忆访问）"
            )

        memory_system = get_memory_system(self.organization_id, self.user_id, agent_id)
        current_memory = state.get("memory", {})

        if action == "store":
            # 存储记忆
            messages = state.get("messages", [])
            importance = self.node.data.get("importance", 0.6)

            # 提取最后的交互
            user_msg = ""
            assistant_msg = ""
            for i in range(len(messages) - 1, -1, -1):
                if isinstance(messages[i], AIMessage) and not assistant_msg:
                    assistant_msg = messages[i].content
                elif isinstance(messages[i], HumanMessage) and not user_msg:
                    user_msg = messages[i].content
                    break

            if user_msg or assistant_msg:
                if user_msg:
                    await memory_system.remember(
                        f"用户: {user_msg}", memory_type="short_term", importance=importance
                    )
                if assistant_msg:
                    await memory_system.remember(
                        f"助手: {assistant_msg}",
                        memory_type="short_term",
                        importance=importance * 0.8,
                    )

            # 更新工作记忆
            if memory_type not in current_memory:
                current_memory[memory_type] = []
            current_memory[memory_type].append(
                {
                    "user": user_msg,
                    "assistant": assistant_msg,
                    "timestamp": datetime.now().isoformat(),
                }
            )
            # 保留最近20条
            current_memory[memory_type] = current_memory[memory_type][-20:]

        elif action == "retrieve":
            # 检索记忆
            query = state.get("input", {}).get("text", "")
            top_k = self.node.data.get("topK", 5)

            memories = await memory_system.recall(
                query, memory_types=[memory_type] if memory_type != "all" else None, top_k=top_k
            )

            # 构建记忆上下文
            if memories:
                context_text = "相关历史记忆：\n" + "\n".join(
                    [f"- {m.get('content', m.get('lesson', str(m)))}" for m in memories[:5]]
                )
            else:
                context_text = ""

            return {
                "context": {"retrieved_memories": memories, "memory_context": context_text},
                "memory": current_memory,
                "node_outputs": {self.node.id: {"memories": memories, "context": context_text}},
            }

        elif action == "reflect":
            # 反思操作 - 提取洞察
            await memory_system._auto_reflect()
            insights = memory_system.reflective.get_relevant_insights(
                state.get("input", {}).get("text", ""), top_k=5
            )
            lessons = (
                memory_system.reflective.lessons[-5:] if memory_system.reflective.lessons else []
            )

            return {
                "context": {"insights": insights, "lessons": lessons},
                "memory": current_memory,
                "node_outputs": {self.node.id: {"insights": insights, "lessons": lessons}},
            }

        elif action == "clear":
            # 清空指定类型记忆
            if memory_type in current_memory:
                current_memory[memory_type] = []

        return {"memory": current_memory}


class CodeExecuteNodeExecutor(NodeExecutor):
    """代码执行节点执行器 — 始终通过 Docker 沙箱运行。"""

    # 批次五十八：引擎注入的会话工作区上下文（缺省 = 不挂载）。
    organization_id: int | None = None
    user_id: int | None = None
    session_id: str | None = None

    async def execute(self, state: WorkflowState) -> dict[str, Any]:
        code = self.node.data.get("code", "")
        language = self.node.data.get("language", "python")

        if not code:
            raise ValueError("代码执行节点需要提供代码")

        if language != "python":
            raise ValueError(f"不支持的语言: {language}，仅支持 python")

        # AST 层面禁止 import、exec、eval 等危险节点
        import ast

        try:
            tree = ast.parse(code)
        except SyntaxError as e:
            raise ValueError(f"代码语法错误: {e}")

        _FORBIDDEN_NODES = (ast.Import, ast.ImportFrom)
        _FORBIDDEN_NAMES = {
            "exec",
            "eval",
            "compile",
            "__import__",
            "open",
            "globals",
            "locals",
            "vars",
            "dir",
            "getattr",
            "setattr",
            "delattr",
            "breakpoint",
            "input",
            "exit",
            "quit",
        }
        for node in ast.walk(tree):
            if isinstance(node, _FORBIDDEN_NODES):
                raise ValueError("安全限制：不允许 import 语句")
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id in _FORBIDDEN_NAMES
            ):
                raise ValueError(f"安全限制：不允许调用 {node.func.id}()")
            if isinstance(node, ast.Attribute) and node.attr.startswith("_"):
                raise ValueError(f"安全限制：不允许访问私有属性 .{node.attr}")

        if not getattr(settings, "ENABLE_WORKFLOW_CODE_NODES", False):
            raise ValueError("代码执行节点未启用，请设置 ENABLE_WORKFLOW_CODE_NODES=true")

        mode = getattr(settings, "SANDBOX_MODE", "auto")
        use_docker = mode == "docker" or (mode == "auto" and _docker_available())
        if not use_docker:
            raise ValueError("代码执行节点需要 Docker 沙箱，当前未启用")

        import json

        context_vars = {
            "input": state.get("input", {}),
            "context": state.get("context", {}),
            "result": None,
        }
        preamble = (
            "import json\n"
            f"_ctx = json.loads({json.dumps(json.dumps(context_vars), ensure_ascii=False)})\n"
            "input = _ctx['input']\n"
            "context = _ctx['context']\n"
            "result = None\n"
        )
        docker_code = (
            preamble + code + '\nprint(result if result is not None else "执行完成，无返回结果")'
        )
        # 批次五十八：会话工作区挂载（copy-in/out）。归属/配额/路径由
        # workspace_service 校验；失败即节点失败（不静默跳过工作区）。
        workspace = None
        if self.session_id and self.organization_id is not None and self.user_id is not None:
            from app.core.database import AsyncSessionLocal
            from app.services import workspace_service

            async with AsyncSessionLocal() as db:
                workspace = await workspace_service.materialize_execution_workspace(
                    db,
                    organization_id=int(self.organization_id),
                    user_id=int(self.user_id),
                    session_id=self.session_id,
                    policy="rw",
                )
        try:
            output = await run_in_docker(
                docker_code,
                image=getattr(settings, "SANDBOX_DOCKER_IMAGE", "python:3.11-slim"),
                memory_mb=getattr(settings, "SANDBOX_DOCKER_MEMORY_MB", 256),
                network=getattr(settings, "SANDBOX_DOCKER_NETWORK", "none"),
                timeout=getattr(settings, "SANDBOX_DOCKER_TIMEOUT_SECONDS", 30),
                workspace_dir=workspace.host_dir if workspace else None,
                workspace_writable=workspace.writable if workspace else True,
            )
        finally:
            if workspace is not None:
                try:
                    await workspace.sync_back()
                except Exception:  # noqa: BLE001 — 同步失败不得掩盖节点错误
                    logger.warning("workflow workspace sync-back failed", exc_info=True)
                finally:
                    workspace.cleanup()

        return {
            "node_outputs": {
                self.node.id: {
                    "result": output,
                    "language": language,
                    "sandbox": "docker",
                }
            },
            "context": {"code_result": output},
        }


class APICallNodeExecutor(NodeExecutor):
    """API 调用节点执行器 — 复用加固出站抓取（批次六十四 / H-02）。

    旧实现用 7 个私网网段的黑名单 + ``getaddrinfo``，可被 IPv4-mapped IPv6、
    NAT64、CGNAT、``0.0.0.0`` 与 DNS rebinding 绕过。现在统一走
    ``connector_fetch.ConnectorFetcher.fetch_bytes``：全量 DNS 校验 + 连接
    固定到已校验 IP、仅 http/https 标准端口、拒绝重定向、流式大小上限、
    ``trust_env=False``。
    """

    API_CALL_MAX_BYTES = 2 * 1024 * 1024
    API_CALL_MAX_TIMEOUT_SECONDS = 60.0
    #: 这些错误重试不会改变结果：按确定性失败（ValueError）上报，不触发重试。
    _DETERMINISTIC_FETCH_CODES = frozenset(
        {
            "invalid_url",
            "invalid_scheme",
            "invalid_port",
            "invalid_method",
            "blocked_host",
            "redirect_blocked",
            "url_too_long",
            "too_large",
            "content_type",
        }
    )

    @classmethod
    def _validate_url(cls, url: str) -> str:
        """同步 URL 安全预检；不解析 DNS（DNS 校验发生在 fetch 连接前一次完成）。"""
        from urllib.parse import urlsplit

        from app.services.connector_fetch import ConnectorFetchError, parse_connector_url

        try:
            target = parse_connector_url(url)
        except ConnectorFetchError as exc:
            if exc.code == "invalid_scheme":
                scheme = (urlsplit(url).scheme or "").lower()
                raise ValueError(f"不允许的协议: {scheme}，仅支持 http/https") from exc
            raise ValueError(f"URL 安全校验失败: {exc.message}") from exc
        return target.normalized

    def _build_fetcher(self, timeout: float):
        """构造本节点专用的加固抓取器；测试可覆写以注入 resolver/transport。"""
        from app.services.connector_fetch import ConnectorFetcher

        return ConnectorFetcher(
            timeout_seconds=timeout,
            total_timeout_seconds=max(timeout, self.API_CALL_MAX_TIMEOUT_SECONDS),
            max_bytes=self.API_CALL_MAX_BYTES,
            max_redirects=0,
            user_agent="DocMind-Workflow/1.0",
        )

    async def execute(self, state: WorkflowState) -> dict[str, Any]:
        import json

        from app.services.connector_fetch import ConnectorFetchError

        url = self.node.data.get("url", "")
        method = self.node.data.get("method", "GET").upper()
        headers = self.node.data.get("headers", {})
        body_template = self.node.data.get("body", "{}")
        timeout_raw = self.node.data.get("timeout", 30)

        if not url:
            raise ValueError("API 调用节点需要提供 URL")

        context = state.get("context", {})
        input_data = state.get("input", {})

        for key, value in {**context, **input_data}.items():
            if isinstance(value, (str, int, float)):
                body_template = body_template.replace(f"{{{{{key}}}}}", str(value))
                url = url.replace(f"{{{{{key}}}}}", str(value))

        # SSRF 防护：确定性拒绝非 http/https、非标准端口、私网/元数据/保留地址。
        url = self._validate_url(url)

        # 方法校验是确定性错误，放在 try 外：不落入下面的"瞬时故障"包裹而被重试
        if method not in ("GET", "POST", "PUT", "DELETE"):
            raise ValueError(f"不支持的方法: {method}")

        try:
            timeout = float(timeout_raw)
        except (TypeError, ValueError):
            timeout = 30.0
        timeout = min(max(timeout, 1.0), self.API_CALL_MAX_TIMEOUT_SECONDS)

        if not isinstance(headers, dict):
            headers = {}
        request_headers = {str(k): str(v) for k, v in headers.items()}
        content = str(body_template).encode("utf-8") if method in ("POST", "PUT") else None

        try:
            result = await self._build_fetcher(timeout).fetch_bytes(
                url,
                method=method,
                headers=request_headers,
                content=content,
                max_bytes=self.API_CALL_MAX_BYTES,
            )
            content_type = result.content_type or ""
            if content_type.startswith("application/json"):
                parsed: Any = json.loads(result.body.decode("utf-8"))
            else:
                parsed = result.body.decode("utf-8", errors="replace")

            return {
                "node_outputs": {
                    self.node.id: {"status_code": result.status_code, "response": parsed}
                },
                "context": {"api_result": parsed},
            }
        except ConnectorFetchError as exc:
            if exc.code in self._DETERMINISTIC_FETCH_CODES:
                # 安全/配置类失败：重试结果不变，按确定性错误上抛。
                raise ValueError(f"API 调用被拒绝: {exc.message}") from exc
            # 网络/上游瞬时故障：包裹为 TransientNodeError 以保留重试（#277 R4）
            raise TransientNodeError(f"API 调用失败: {exc.message}") from exc
        except ValueError:
            raise
        except Exception as e:
            # 网络/上游瞬时故障：包裹为 TransientNodeError 以保留重试（#277 R4）
            raise TransientNodeError(f"API 调用失败: {str(e)}")


class TransformNodeExecutor(NodeExecutor):
    """数据转换节点执行器"""

    async def execute(self, state: WorkflowState) -> dict[str, Any]:
        transform_type = self.node.data.get("transformType", "json_extract")

        context = state.get("context", {})
        input_data = state.get("node_outputs", {})
        last_output = self.node.data.get("inputSource", "last")

        # 获取输入数据
        if last_output == "last":
            source_data = context.get("last_response", "")

            # JSON 提取
            if transform_type == "json_extract":
                json_path = self.node.data.get("jsonPath", "$")
                try:
                    import json

                    data = json.loads(source_data) if isinstance(source_data, str) else source_data
                    # 简单路径解析
                    for key in json_path.split(".")[1:]:
                        if key.isdigit():
                            data = data[int(key)]
                        elif key in data:
                            data = data[key]
                        else:
                            break
                    result = data
                except Exception as e:
                    result = {"error": str(e)}

            # 文本截取
            elif transform_type == "text_slice":
                start = self.node.data.get("startIndex", 0)
                end = self.node.data.get("endIndex", len(str(source_data)))
                result = str(source_data)[start:end]

            # 正则提取
            elif transform_type == "regex_extract":
                pattern = self.node.data.get("pattern", "")
                matches = re.findall(pattern, str(source_data))
                result = matches[0] if matches else ""

            else:
                result = source_data

        else:
            result = input_data.get(last_output, {})

        return {
            "context": {"transformed_data": result},
            "node_outputs": {self.node.id: {"result": result}},
        }


class RouterNodeExecutor(NodeExecutor):
    """路由节点执行器 - 根据内容智能路由"""

    async def execute(self, state: WorkflowState) -> dict[str, Any]:
        routes = self.node.data.get("routes", [])
        input_text = state.get("input", {}).get("text", "").lower()

        matched_route = "default"
        for route in routes:
            keywords = route.get("keywords", [])
            if any(kw.lower() in input_text for kw in keywords):
                matched_route = route.get("target", "default")
                break

        return {
            "context": {"route_result": matched_route},
            "node_outputs": {self.node.id: {"matched_route": matched_route}},
        }


# 节点类型 → 执行器：allowlist 保护范围与执行器注册表的唯一来源。
# 新增有副作用的 executor 时只需在此登记，默认即受 allowlist 约束。
_EXECUTOR_REGISTRY = {
    "input": InputNodeExecutor,
    "output": OutputNodeExecutor,
    "llm_openai": LLMNodeExecutor,
    "llm_deepseek": LLMNodeExecutor,
    "llm_qwen": LLMNodeExecutor,
    "tool_search": KnowledgeSearchNodeExecutor,
    "tool_tts": TTSNodeExecutor,
    "condition": ConditionNodeExecutor,
    "memory": MemoryNodeExecutor,
    "code": CodeExecuteNodeExecutor,
    "api_call": APICallNodeExecutor,
    "transform": TransformNodeExecutor,
    "router": RouterNodeExecutor,
}

# 受 allowlist / 预算约束的节点 = 所有已注册执行器 - 纯编排节点。
# 单一来源：注册表新增条目默认落在这里，不必再同步第二份硬编码集合。
_WORKFLOW_TOOL_NODE_TYPES = frozenset(_EXECUTOR_REGISTRY) - _PURE_ORCHESTRATION_NODE_TYPES


class WorkflowEngine:
    """工作流引擎 - 基于 LangGraph"""

    def __init__(
        self,
        workflow_config: WorkflowConfig,
        llm_config: dict[str, Any] = None,
        organization_id: int | None = None,
        user_id: int | None = None,
        session_id: str | None = None,
        quota_check: Callable[[], Any] | None = None,
    ):
        self.config = workflow_config
        self.llm_config = llm_config or {}
        # 安全修复（R0）：调用者所属组织，用于知识库检索的租户隔离。
        # 由 API 层从认证用户推导后注入，客户端请求体不可控。
        self.organization_id = organization_id
        # 安全修复（A1）：调用者用户 ID，用于记忆节点的租户命名空间
        # （org:user:agent），同样由 API 层从认证用户推导后注入。
        self.user_id = user_id
        # 批次五十八：可选的会话工作区（代码节点挂载用）。只接受原始会话 id；
        # 挂载前由 workspace_service 校验 org/user 归属，失败即节点失败。
        raw_session = session_id if isinstance(session_id, str) else None
        self.session_id = (
            raw_session
            if raw_session and not raw_session.startswith("session:") and len(raw_session) <= 36
            else None
        )
        self.nodes = {node.id: node for node in workflow_config.nodes}
        self.edges = workflow_config.edges
        self.node_results: dict[str, NodeResult] = {}
        self.event_callback: Callable | None = None
        # 竞品对标 P1 + 安全审计 M-11：服务端强制运行预算。作者未配置时使用
        # 服务端默认值（不可关闭），配置值只能收紧、超过 hard 上限一律钳制。
        self.allowed_tools = getattr(workflow_config, "allowed_tools", None)
        self.max_tokens = _bounded_run_budget(
            getattr(workflow_config, "max_tokens", None),
            default=settings.WORKFLOW_DEFAULT_MAX_TOKENS,
            hard_max=settings.WORKFLOW_HARD_MAX_TOKENS,
            integer=True,
        )
        self.max_cost_usd = _bounded_run_budget(
            getattr(workflow_config, "max_cost_usd", None),
            default=settings.WORKFLOW_DEFAULT_MAX_COST_USD,
            hard_max=settings.WORKFLOW_HARD_MAX_COST_USD,
            integer=False,
        )
        # M-11：每个 LLM 节点前的组织月度配额复查（API 层接线；None = 内部
        # 引擎不查，保持既有单测/嵌入调用的零依赖行为）。
        self.quota_check = quota_check
        self._tokens_used = 0
        self._cost_used = 0.0
        # token 与 cost 的可能来源不同（provider 给了 token 但模型无价格表
        # → cost 仍不可核验），必须分别记录缺失，不能用一个共享字符串覆盖。
        # 缺省不设预算时两标志虽会置位，但 _check_budget 立即返回，行为不变。
        self._tokens_data_missing = False
        self._cost_data_missing = False
        # 有 token 但模型无价格表（Qwen/未定价模型）：成本未知，不阻断运行；
        # 只用于观测，不参与 fail-closed 判定（F1）。
        self._cost_unpriced = False

    def _check_tool_allowed(self, node: WorkflowNode) -> None:
        """节点调用外部工具前校验 allowlist（None=不限制，[]=拒绝全部）。

        在进入 NodeExecutor / execute_with_retry 之前调用：拒绝时工具根本不会被
        实例化或调用；ValueError 族异常不会被重试。
        """
        if node.type not in _WORKFLOW_TOOL_NODE_TYPES:
            return
        if self.allowed_tools is None:
            return
        if node.type not in self.allowed_tools:
            raise WorkflowToolNotAllowedError(
                f"工作流不允许调用工具节点 {node.type}（节点 {node.id}）："
                f"allowed_tools={sorted(self.allowed_tools)}"
            )

    def _check_budget(self, *, before_call: bool = True) -> None:
        """检查累计预算；节点调用前与节点完成后各一次。

        实际用量来自 LLM 节点已落地的 NodeResult.tokens_in/out/cost_usd
        （provider 没给 usage 的字段为 None）；若设置了预算但拿不到可靠数据，
        在**下一次付费调用之前** fail-closed 拒绝继续（「看不到花费就当作没
        花钱」不可接受），但不追溯判定已经完成的运行失败——M-11 强制默认预算
        后，单个 provider 不返回 usage 的合法工作流仍可完成，只是不能再发起
        更多 LLM 调用。

        before_call=True：已用 >= 上限即可拒绝（没有剩余额度）；数据缺失同样
        拒绝发起新调用。
        before_call=False：只有 > 上限才拒绝（恰好等于上限不算超支）。provider
        完全没给 usage 时不回溯失败本次运行（下一次 before_call 会拦住后续付费
        调用）；有 token 但模型无价格（Qwen/未定价）不视为超支——只按 token
        上限约束，成本预算只对可定价节点的实际成本生效（F1）。
        """
        if self.max_tokens is None and self.max_cost_usd is None:
            return
        if before_call:
            # 先报成本缺失：作者显式设置了 max_cost_usd 时，旧错误文案就是
            # “成本预算无法核验”（M-11 默认 token 预算不应覆盖该语义）。
            if self.max_cost_usd is not None and self._cost_data_missing:
                raise WorkflowBudgetExceededError(
                    "工作流成本预算无法核验：上游未提供成本数据，已拒绝继续调用工具"
                    f"（上限 ${self.max_cost_usd:.6f}）"
                )
            if self.max_tokens is not None and self._tokens_data_missing:
                raise WorkflowBudgetExceededError(
                    "工作流 token 预算无法核验：上游未提供 usage 数据，已拒绝继续调用工具"
                    f"（上限 {self.max_tokens}）"
                )
        if self.max_tokens is not None:
            used, limit = self._tokens_used, self.max_tokens
            exceeded = used >= limit if before_call else used > limit
            if exceeded:
                raise WorkflowBudgetExceededError(
                    f"工作流 token 预算已耗尽：已用 {used} / 上限 {limit}"
                )
        if self.max_cost_usd is not None:
            used, limit = self._cost_used, self.max_cost_usd
            exceeded = used >= limit if before_call else used > limit
            if exceeded:
                raise WorkflowBudgetExceededError(
                    f"工作流成本预算已耗尽：已用 ${used:.6f} / 上限 ${limit:.6f}"
                )

    async def _check_org_quota_before_node(self) -> None:
        """LLM 节点前的组织月度配额复查（M-11）。

        入口检查之后，单次运行仍可能跨过配额阈值（尤其是长工作流）；每个
        付费节点前用同一评估器复查。未接线的内部引擎（``quota_check=None``）
        保持零依赖，不额外查库。
        """
        if self.quota_check is None:
            return
        try:
            await self.quota_check()
        except QuotaExceededError as exc:
            raise WorkflowBudgetExceededError(
                f"组织月度配额已用尽，工作流已中止：{exc.message}"
            ) from exc

    def _consume_budget(self, node_result: NodeResult) -> None:
        """在节点完成后以真实 usage 更新运行累计值（不做字符数估算）。

        F1：区分两种“成本不可得”：
        - provider 完全没给 usage → ``_tokens_data_missing``/``_cost_data_missing``
          置位，下一次付费调用前 fail-closed；
        - token 已知但模型不在价格表（含 Qwen 等未定价模型）→ 只记 token，
          ``_cost_unpriced`` 留痕，**不当作成本超支/不可核验**；成本预算只对
          可定价节点的实际成本生效，token 上限仍是硬约束。
        """
        tokens_in = node_result.tokens_in
        tokens_out = node_result.tokens_out
        tokens_known = tokens_in is not None and tokens_out is not None
        if tokens_known:
            self._tokens_used += tokens_in + tokens_out
        else:
            self._tokens_data_missing = True
        if node_result.cost_usd is not None:
            self._cost_used += node_result.cost_usd
        elif tokens_known:
            # 有 token、无价格：成本未知但不阻断运行（成本预算只约束可定价成本）。
            self._cost_unpriced = True
        else:
            # provider 没给任何 usage：成本同样不可核验，由下一次调用前的
            # before_call 检查 fail-closed。
            self._cost_data_missing = True

    def set_event_callback(self, callback: Callable) -> None:
        """设置事件回调函数（用于 SSE 推送）"""
        self.event_callback = callback

    async def emit_event(self, event_type: str, data: dict[str, Any]) -> None:
        """发送事件。

        #281：所有事件载荷在出口统一规整为可 JSON 化形态（_to_jsonable）——
        流式端点事件泵对载荷直接 json.dumps，任何非 JSON 对象（如 node_complete
        的 executor 原始返回里的 HumanMessage）都会炸掉整条 SSE。此出口是全部
        事件类型（workflow_start/node_start/node_complete/node_error/workflow_error/
        workflow_complete）的单一收口点，未来新增事件类型一并被覆盖。
        """
        if self.event_callback:
            await self.event_callback(event_type, _to_jsonable(data))

    def get_executor(self, node: WorkflowNode) -> NodeExecutor:
        """获取节点执行器"""
        executors = _EXECUTOR_REGISTRY
        executor_class = executors.get(node.type)
        if not executor_class:
            raise ValueError(f"Unknown node type: {node.type}")

        executor = executor_class(node, self.llm_config)
        # 安全修复（R0 + #511 P0-2）：把引擎级组织范围与发起用户注入知识库检索节点
        # （见 WorkflowEngine.get_executor），绝不从请求体（state["input"]）读取，
        # 防止任意用户通过 input.organization_id 跨租户读取知识库，或同组织内
        # 借工作流读取他人私有文档（检索侧按 viewer_user_id 做文档级 ACL）。
        if isinstance(executor, KnowledgeSearchNodeExecutor):
            executor.organization_id = self.organization_id
            executor.user_id = self.user_id
        # 安全修复（A1）：记忆节点的租户上下文由引擎注入，节点配置不可控，
        # 命名空间由 memory_service 按 (org, user, agent) 拼装。
        if isinstance(executor, MemoryNodeExecutor):
            executor.organization_id = self.organization_id
            executor.user_id = self.user_id
        # 批次五十八：代码节点的工作区挂载上下文（归属在挂载前校验）。
        if isinstance(executor, CodeExecuteNodeExecutor):
            executor.organization_id = self.organization_id
            executor.user_id = self.user_id
            executor.session_id = self.session_id
        return executor

    def build_graph(self) -> StateGraph:
        """构建 LangGraph 状态图"""
        workflow = StateGraph(WorkflowState)

        # 添加节点
        for node_id, node in self.nodes.items():

            async def node_func(state: WorkflowState, _node=node) -> dict[str, Any]:
                executor = self.get_executor(_node)

                # 记录开始
                started_at = datetime.now()
                self.node_results[_node.id] = NodeResult(
                    node_id=_node.id,
                    node_type=_node.type,
                    status="running",
                    started_at=started_at,
                    input=_node_input_summary(_node, state),
                )
                await self.emit_event(
                    "node_start",
                    {
                        "node_id": _node.id,
                        "node_type": _node.type,
                        "timestamp": started_at.isoformat(),
                    },
                )

                try:
                    # 权限/预算守卫必须发生在工具调用之前；二者都是确定性
                    # ValueError，execute_with_retry 不重试。
                    self._check_tool_allowed(_node)
                    if _node.type.startswith("llm_"):
                        # M-11：逐节点复查组织配额（入口检查后配额可能已被
                        # 其它请求消耗）；拒绝时整次运行 fail-closed。
                        await self._check_org_quota_before_node()
                    if _node.type.startswith("llm_") or _node.type in _WORKFLOW_TOOL_NODE_TYPES:
                        self._check_budget()

                    result = await executor.execute_with_retry(state)
                    completed_at = datetime.now()
                    duration = int((completed_at - started_at).total_seconds() * 1000)

                    # 更新状态
                    state_updates = {"current_node": _node.id}
                    if "messages" in result:
                        state_updates["messages"] = result["messages"]
                    if "node_outputs" in result:
                        state_updates["node_outputs"] = {
                            **state.get("node_outputs", {}),
                            **result["node_outputs"],
                        }
                    if "context" in result:
                        state_updates["context"] = {**state.get("context", {}), **result["context"]}
                    if "memory" in result:
                        state_updates["memory"] = result["memory"]
                    if "errors" in result:
                        state_updates["errors"] = result.get("errors", [])

                    # 记录完成
                    # #281：output 先规整为可 JSON 化形态再落 NodeResult —— 落库
                    # （NodeResult.model_dump(mode="json")）、非流式响应与流式事件
                    # 三处同形态，不再依赖 pydantic 对 Any 字段里 LangChain 消息的
                    # 隐式序列化。
                    jsonable_output = _to_jsonable(result)
                    node_result = self.node_results[_node.id]
                    node_result.status = "completed"
                    node_result.output = jsonable_output
                    node_result.completed_at = completed_at
                    node_result.duration = duration
                    if _node.type.startswith("llm_"):
                        (
                            node_result.tokens_in,
                            node_result.tokens_out,
                            node_result.model,
                            node_result.cost_usd,
                        ) = _llm_call_metadata(result)
                        # 只有 LLM 节点在本引擎里产出 usage；input/tool 节点
                        # 的 None 是"本来就没有"，不能据此判定预算不可核验。
                        self._consume_budget(node_result)
                        # 最后一个 LLM 节点就可能把预算耗尽；不等下一个节点
                        # 再发现，直接让本次运行失败。
                        self._check_budget(before_call=False)

                    await self.emit_event(
                        "node_complete",
                        {
                            # 新字段（input/tokens/cost/model）随 NodeResult.model_dump
                            # 自动进入 SSE，避免两处 schema 漂移；status/error 只在终态
                            # 回放出现（既有实时事件消费者依赖无 status 的旧形态），
                            # output/duration/timestamp 保留既有键与形态。
                            **{
                                k: v
                                for k, v in node_result.model_dump(mode="json").items()
                                if k not in {"output", "status", "error"}
                            },
                            "output": jsonable_output,
                            "duration": duration,
                            "timestamp": completed_at.isoformat(),
                        },
                    )

                    return state_updates

                except Exception as e:
                    completed_at = datetime.now()
                    duration = int((completed_at - started_at).total_seconds() * 1000)

                    self.node_results[_node.id].status = "failed"
                    self.node_results[_node.id].error = str(e)
                    self.node_results[_node.id].completed_at = completed_at
                    self.node_results[_node.id].duration = duration

                    await self.emit_event(
                        "node_error",
                        {
                            "node_id": _node.id,
                            "error": str(e),
                            "traceback": traceback.format_exc(),
                            "timestamp": completed_at.isoformat(),
                        },
                    )

                    # 权限/预算违规必须 fail-closed：抛出而不是返回 errors
                    # 让图继续跑下游工具节点（#301 的"节点失败但整体成功"
                    # 语义只适用于普通节点失败）。
                    if isinstance(e, (WorkflowToolNotAllowedError, WorkflowBudgetExceededError)):
                        raise

                    return {"errors": [str(e)]}

            workflow.add_node(node_id, node_func)

        # 构建边映射
        edge_map: dict[str, list[dict]] = {}
        for edge in self.edges:
            if edge.source not in edge_map:
                edge_map[edge.source] = []
            edge_map[edge.source].append(
                {"target": edge.target, "label": edge.label, "sourceHandle": edge.sourceHandle}
            )

        # 设置入口点（input 节点或第一个节点）
        entry_node = None
        for node_id, node in self.nodes.items():
            if node.type == "input":
                entry_node = node_id
                break

        if not entry_node and self.nodes:
            entry_node = list(self.nodes.keys())[0]

        if entry_node:
            workflow.set_entry_point(entry_node)

        # 添加边
        for source, targets in edge_map.items():
            if len(targets) == 1:
                # 单一目标
                workflow.add_edge(source, targets[0]["target"])
            elif len(targets) > 1:
                # 多目标：条件分支
                def make_router(src: str, tgts: list[dict]):
                    source_type = self.nodes.get(src).type if src in self.nodes else None

                    async def router(state: WorkflowState) -> str:
                        return resolve_conditional_target(tgts, state, source_type)

                    return router

                workflow.add_conditional_edges(source, make_router(source, targets))

        # 添加到 END
        for node_id, node in self.nodes.items():
            if node.type == "output":
                workflow.add_edge(node_id, END)

        return workflow

    async def execute(self, input_data: dict[str, Any] = None) -> dict[str, Any]:
        """执行工作流"""
        # 初始化状态
        initial_state: WorkflowState = {
            "input": input_data or {},
            "messages": [],
            "current_node": None,
            "node_outputs": {},
            "context": {},
            "errors": [],
            "memory": {},
            "iteration_count": 0,
            "tool_results": [],
        }

        # 构建图
        graph = self.build_graph()

        # 编译并执行
        app = graph.compile()

        await self.emit_event(
            "workflow_start",
            {
                "workflow_id": self.config.id if hasattr(self.config, "id") else None,
                "timestamp": datetime.now().isoformat(),
                "input": input_data,
            },
        )

        try:
            result = await app.ainvoke(initial_state)

            final_output = result.get("context", {}).get("final_output", "")

            # issue #301（批 A #5）：节点级失败必须上浮到本次执行的总体结果。
            # 此前 execute() 无条件 success=True——node_func 虽然把失败节点记进
            # node_results 并发 node_error 事件，但总体结果、端点写入的执行记录
            # （status=completed、error_message=null）与执行历史全说"成功"。
            failed_nodes = [r for r in self.node_results.values() if r.status == "failed"]
            success = not failed_nodes
            error_summary = None
            if failed_nodes:
                error_summary = "；".join(
                    f"节点 {r.node_id} 执行失败: {r.error}" for r in failed_nodes
                )

            await self.emit_event(
                "workflow_complete",
                {
                    "output": final_output,
                    "node_count": len(self.node_results),
                    "success_count": sum(
                        1 for r in self.node_results.values() if r.status == "completed"
                    ),
                    "success": success,
                    "failed_count": len(failed_nodes),
                    "timestamp": datetime.now().isoformat(),
                },
            )

            # #281：返回值会被端点原样 JSON 化（workflow_result 事件载荷 +
            # workflow_executions.output_data JSON 列 + 非流式响应），与事件出口
            # 同口径规整，堵住同族缺口。
            payload: dict[str, Any] = {
                "success": success,
                "output": final_output,
                "node_outputs": result.get("node_outputs", {}),
                "context": result.get("context", {}),
                "memory": result.get("memory", {}),
            }
            if not success:
                payload["error"] = error_summary
            return _to_jsonable(payload)

        except Exception as e:
            await self.emit_event(
                "workflow_error",
                {
                    "error": str(e),
                    "traceback": traceback.format_exc(),
                    "timestamp": datetime.now().isoformat(),
                },
            )

            return {"success": False, "error": str(e), "node_outputs": {}}

    def get_node_results(self) -> list[NodeResult]:
        """获取所有节点执行结果"""
        return list(self.node_results.values())

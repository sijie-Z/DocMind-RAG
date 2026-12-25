"""
Agent 工作流引擎
基于 LangGraph 实现的状态图工作流引擎
支持：多LLM、工具调用、条件分支、循环、记忆系统、错误重试
"""

import asyncio
import copy
import hashlib
import json
import logging
import math
import re
import secrets
import traceback
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from enum import Enum
from typing import Any, TypedDict

from langchain_core.messages import AIMessage, HumanMessage, SystemMessage
from langchain_openai import ChatOpenAI
from langgraph.graph import END, StateGraph

from app.agent.tools.docker_sandbox import _docker_available, run_in_docker
from app.core.config import settings
from app.core.workflow_expr import (
    extract_json_path,
    render_safe_template,
    safe_eval_expr,
    safe_regex_extract,
    strip_private_data,
)
from app.exceptions import QuotaExceededError
from app.schemas.workflow import NodeResult, WorkflowConfig, WorkflowEdge, WorkflowNode
from app.services.workflow_graph import (
    CONDITION_SOURCE_TYPES,
    GraphAnalysis,
    WorkflowGraphValidationError,
    validate_workflow_graph,
)
from app.services.workflow_provenance import (
    is_reserved_input_key,
    strip_reserved_input_keys,
)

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


class WorkflowDurationExceededError(WorkflowBudgetExceededError):
    """工作流超过服务端/作者配置的总时长上限（fail-closed，中断运行）。"""


class WorkflowCancelledError(Exception):
    """执行被用户取消（终态 cancelled，不按失败重试）。"""


class _FailFastAbort(Exception):
    """并行分支 fail-fast 策略命中：立即中止整次运行。

    与普通节点失败（收编为 node failed 后继续）不同，这是**控制流**异常，
    不写入 NodeResult，由调度器统一收口为 workflow_complete(success=False)。
    """


class _WorkflowPauseSignal(Exception):
    """审批节点就绪：调度器暂停并持久化 checkpoint（不是错误）。"""

    def __init__(self, node: WorkflowNode, reason: str, expires_at: str | None):
        self.node = node
        self.reason = reason
        self.expires_at = expires_at
        super().__init__(reason)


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
    elif source_node_type == "loop":
        # 循环节点用独立键，避免与条件节点的 condition_result 互相污染。
        decision = context.get("loop_result")
        if decision:
            values.append(str(decision))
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
            if isinstance(label, str) and label.strip().lower() == value.lower():
                return edge["target"]

    for edge in targets:
        label = edge.get("label")
        if isinstance(label, str) and label.strip().lower() == "default":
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


def _utcnow_aware() -> datetime:
    """时区感知 UTC 时间（deadline / 审批超时比较专用；DB 列仍存 naive UTC）。"""
    return datetime.now(UTC)


def _parse_datetime(value: Any) -> datetime | None:
    """宽容解析 checkpoint 里的 ISO 时间串，统一返回时区感知 UTC。

    本地墙钟（无时区）按 UTC 解释：checkpoint 由服务端写入，历史数据也是
    UTC 语义；绝不再把 naive 值当本地时间参与比较（批次七十一评审 +8h 缺口）。
    """
    parsed: datetime | None = None
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str) and value:
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    if parsed is None:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _restore_message(value: Any) -> Any:
    """把 checkpoint 中 JSON 化的对话消息还原为 LangChain 消息对象。

    LLM 执行器对历史消息直接读 ``.content``；如果恢复后仍是 dict，
    崩溃恢复路径会在 LLM 节点处 AttributeError。只还原已知三种角色，
    未知结构原样保留（不丢数据）。
    """
    if not isinstance(value, dict):
        return value
    role = str(value.get("type") or value.get("role") or "").lower()
    content = value.get("content")
    if not isinstance(content, str):
        return value
    if role in {"human", "user"}:
        return HumanMessage(content=content)
    if role in {"ai", "assistant"}:
        return AIMessage(content=content)
    if role == "system":
        return SystemMessage(content=content)
    return value


def _restore_state(raw: Any) -> WorkflowState:
    """从 checkpoint 的 JSON state 恢复可执行状态。"""
    base: WorkflowState = {
        "input": {},
        "messages": [],
        "current_node": None,
        "node_outputs": {},
        "context": {},
        "errors": [],
        "memory": {},
        "iteration_count": 0,
        "tool_results": [],
    }
    if not isinstance(raw, dict):
        return base
    for key, value in raw.items():
        if key == "messages" and isinstance(value, list):
            base["messages"] = [_restore_message(item) for item in value]
        elif key in base:
            base[key] = value  # type: ignore[literal-required]
    return base


def _merge_state_updates(state: WorkflowState, updates: dict[str, Any]) -> None:
    """把节点返回的 state_updates 合并进共享状态（与原 LangGraph reducer 同口径）。"""
    for key, value in updates.items():
        if key == "messages":
            state["messages"] = list(state.get("messages", [])) + list(value or [])
        elif key in {"node_outputs", "context", "memory"}:
            merged = dict(state.get(key) or {})
            if isinstance(value, dict):
                merged.update(value)
            state[key] = merged  # type: ignore[literal-required]
        elif key == "errors":
            state["errors"] = list(state.get("errors", [])) + list(value or [])
        else:
            state[key] = value  # type: ignore[literal-required]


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
        "loop",
        "approval",
        "subworkflow",
    }
)

# 纯编排节点：无外部副作用、不消耗预算，故不纳入 allowlist 约束。
# 其余所有注册执行器（LLM、工具、memory、code、api_call，以及未来新增者）
# 默认都受 allowlist 保护——白名单按"默认拒绝"派生，不再维护第二份枚举。
# subworkflow：子执行有自己的 allowlist/预算/权限校验；父节点本身只做编排。
_PURE_ORCHESTRATION_NODE_TYPES = frozenset(
    {
        "input",
        "output",
        "condition",
        "transform",
        "router",
        "loop",
        "approval",
        "subworkflow",
    }
)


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
            "context": {"last_response": response.content, "last_output": response.content},
        }


class KnowledgeSearchNodeExecutor(NodeExecutor):
    """知识库搜索节点执行器"""

    # 安全修复（R0）：检索的租户范围由 WorkflowEngine 在创建执行器时注入
    # （见 WorkflowEngine.get_executor），绝不从请求体（state["input"]）读取，
    # 防止任意用户通过 input.organization_id 跨租户读取知识库。
    organization_id: int | None = None
    # 批次八十 P1：独立引用核验的 DB 会话工厂（由引擎注入）。
    citation_session_factory: Any = None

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

        # 批次八十 P1：工作流知识面与 chat/search 同一独立核验。API/触发器
        # 执行构造引擎时注入短会话工厂；strict 下回读存储原文失败的来源被
        # 丢弃，compat 下显式降级 legacy。没有 DB 接缝的直接引擎构造（单测/
        # 嵌入式调用）保持既有 provenance 过滤，不伪造 "verified"。
        citation_factory = getattr(self, "citation_session_factory", None)
        if citation_factory is not None and docs:
            from app.services.citation_verification_service import verify_retrieval_results

            async with citation_factory() as citation_db:
                docs = await verify_retrieval_results(
                    list(docs),
                    query=query,
                    mode=settings.RAG_SOURCE_PROVENANCE_MODE,
                    organization_id=organization_id,
                    db=citation_db,
                    viewer_user_id=getattr(self, "user_id", None),
                    surface="workflow_knowledge",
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

    _LEGACY_KEYWORDS = frozenset({"auto", "translate", "summarize", "code", "analyze"})

    @staticmethod
    def _parse_default_branch(raw_default: Any) -> str:
        if raw_default is None:
            return "default"
        if not isinstance(raw_default, str):
            raise ValueError("条件节点 defaultBranch 必须是字符串")
        return raw_default.strip() or "default"

    async def execute(self, state: WorkflowState) -> dict[str, Any]:
        condition = self.node.data.get("condition", "")
        branches = self.node.data.get("branches")
        default_branch = self._parse_default_branch(self.node.data.get("defaultBranch"))
        context = state.get("context", {}) or {}
        node_outputs = state.get("node_outputs", {}) or {}
        messages = state.get("messages", []) or []
        input_data = state.get("input", {}) or {}
        input_text = input_data.get("text", "") if isinstance(input_data, dict) else ""

        # 获取最后一条消息
        last_message = ""
        for msg in reversed(messages):
            if hasattr(msg, "content"):
                last_message = msg.content
                break

        env = {
            "text": input_text,
            "last_message": last_message,
            "input": input_data,
            "context": context,
            "node_outputs": node_outputs,
        }

        # 结构化多分支优先：按顺序求值 branches[].expression
        if branches is not None:
            if not isinstance(branches, list):
                raise ValueError("条件节点 branches 必须是数组")
            if len(branches) > 0:
                result = self._evaluate_branches(branches, env, default_branch)
                return {
                    "context": {"condition_result": result},
                    "node_outputs": {self.node.id: {"condition_result": result}},
                }
            # branches == []：若 condition 为空或 UI 默认 'auto'，直接回退 default_branch；
            # 若作者显式写了表达式，继续对 condition 求值。
            if condition is None or (
                isinstance(condition, str) and condition.strip().lower() in ("", "auto")
            ):
                return {
                    "context": {"condition_result": default_branch},
                    "node_outputs": {self.node.id: {"condition_result": default_branch}},
                }

        # 条件判断逻辑（保留旧关键词兼容 + 安全 AST 表达式求值）
        result = self._evaluate_condition(condition, env, default_branch=default_branch)

        return {
            "context": {"condition_result": result},
            "node_outputs": {self.node.id: {"condition_result": result}},
        }

    def _evaluate_branches(
        self, branches: list[Any], env: dict[str, Any], default_branch: str
    ) -> str:
        for branch in branches:
            if not isinstance(branch, dict):
                raise ValueError("条件节点 branch 项必须是对象")
            label = branch.get("label")
            if not isinstance(label, str) or not label.strip():
                raise ValueError("条件节点 branch 必须提供非空 label")
            expression = branch.get("expression")
            if safe_eval_expr(expression, env):
                return label.strip()
        return default_branch

    def _evaluate_condition(
        self, condition: Any, variables: dict[str, Any], *, default_branch: str = "default"
    ) -> str:
        """评估条件表达式（兼容旧关键词路由，其余走安全 AST 求值）。"""
        if condition is None:
            return default_branch
        if not isinstance(condition, str):
            raise ValueError("条件表达式必须是字符串")
        stripped = condition.strip()
        if not stripped:
            return default_branch

        if stripped.lower() in self._LEGACY_KEYWORDS:
            text = str(variables.get("text", "") or "")
            last_message = str(variables.get("last_message", "") or "")
            combined_text = f"{text} {last_message}".lower()
            if "翻译" in combined_text or "translate" in combined_text:
                return "translate"
            if "总结" in combined_text or "摘要" in combined_text or "summarize" in combined_text:
                return "summarize"
            if "代码" in combined_text or "编程" in combined_text or "code" in combined_text:
                return "code"
            if "分析" in combined_text or "analyze" in combined_text:
                return "analyze"
            return default_branch

        evaluated = safe_eval_expr(stripped, variables)
        if isinstance(evaluated, bool):
            return "true" if evaluated else "false"
        if isinstance(evaluated, str):
            return evaluated.strip() or default_branch
        return "true" if evaluated else "false"


class OutputNodeExecutor(NodeExecutor):
    """输出节点执行器"""

    @staticmethod
    def _stringify_output(value: Any) -> str:
        if isinstance(value, str):
            return value
        if isinstance(value, (dict, list, tuple)):
            try:
                return json.dumps(value, ensure_ascii=False)
            except (TypeError, ValueError):
                return str(value)
        return str(value)

    async def execute(self, state: WorkflowState) -> dict[str, Any]:
        messages = state.get("messages", [])
        context = state.get("context", {}) or {}
        output = ""

        # 优先从上下文获取最终输出，其次最近节点输出/转换结果，最后回退 AI 消息
        if context.get("final_output"):
            output = context["final_output"]
        elif "last_output" in context:
            output = (
                ""
                if context["last_output"] is None
                else self._stringify_output(context["last_output"])
            )
        elif "transformed_data" in context:
            output = (
                ""
                if context["transformed_data"] is None
                else self._stringify_output(context["transformed_data"])
            )
        else:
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

    @staticmethod
    def _as_text(value: Any) -> str:
        if value is None:
            return ""
        if isinstance(value, str):
            return value
        if isinstance(value, dict):
            for key in ("result", "content", "output", "text"):
                if isinstance(value.get(key), str):
                    return value[key]
            try:
                return json.dumps(value, ensure_ascii=False)
            except (TypeError, ValueError) as exc:
                raise ValueError(f"无法将字典序列化为文本: {exc}") from exc
        if isinstance(value, (list, tuple)):
            try:
                return json.dumps(value, ensure_ascii=False)
            except (TypeError, ValueError) as exc:
                raise ValueError(f"无法将序列序列化为文本: {exc}") from exc
        return str(value)

    @staticmethod
    def _coerce_slice_index(value: Any, name: str) -> int | None:
        if value is None:
            return None
        if isinstance(value, (bool, float)):
            raise ValueError(f"{name} 必须是整数")
        if isinstance(value, int):
            return value
        if isinstance(value, str):
            stripped = value.strip()
            if not stripped:
                return None
            try:
                return int(stripped)
            except ValueError as exc:
                raise ValueError(f"{name} 必须是整数") from exc
        raise ValueError(f"{name} 必须是整数")

    @staticmethod
    def _normalize_input_source(raw_source: Any) -> str:
        if raw_source is None:
            return "last"
        if not isinstance(raw_source, str):
            raise ValueError("inputSource 必须是字符串")
        return raw_source.strip() or "last"

    async def execute(self, state: WorkflowState) -> dict[str, Any]:
        transform_type = self.node.data.get("transformType") or "json_extract"
        context = state.get("context", {}) or {}
        node_outputs = state.get("node_outputs", {}) or {}
        input_data = state.get("input", {}) or {}
        input_source = self._normalize_input_source(self.node.data.get("inputSource", "last"))

        # 统一解析数据源（last / input / 显式节点 ID），之后统一执行转换逻辑
        if input_source == "last":
            if "last_output" in context:
                source_data: Any = context["last_output"]
            elif "last_response" in context and context["last_response"] is not None:
                source_data = context["last_response"]
            elif "transformed_data" in context and context["transformed_data"] is not None:
                source_data = context["transformed_data"]
            else:
                source_data = input_data.get("text", "") if isinstance(input_data, dict) else ""
        elif input_source == "input":
            source_data = input_data
        else:
            source_data = node_outputs.get(input_source, {})

        env = {
            "source": source_data,
            "input": input_data,
            "context": context,
            "node_outputs": node_outputs,
        }

        if transform_type == "json_extract":
            json_path = self.node.data.get("jsonPath", "$")
            try:
                data = json.loads(source_data) if isinstance(source_data, str) else source_data
                found, extracted = extract_json_path(data, json_path)
                result: Any = extracted if found else None
            except Exception as e:
                result = {"error": str(e)}

        elif transform_type == "text_slice":
            text = self._as_text(source_data)
            start = self._coerce_slice_index(self.node.data.get("startIndex", 0), "startIndex")
            end = self._coerce_slice_index(self.node.data.get("endIndex", None), "endIndex")
            result = text[0 if start is None else start : end]

        elif transform_type == "regex_extract":
            pattern = self.node.data.get("pattern", "")
            text = self._as_text(source_data)
            result = await asyncio.to_thread(safe_regex_extract, pattern, text)

        elif transform_type == "template":
            template = self.node.data.get("template", "")
            result = render_safe_template(template, env)

        elif transform_type == "expression":
            expression = self.node.data.get("expression", "")
            result = safe_eval_expr(expression, env)

        else:
            result = strip_private_data(source_data)

        return {
            "context": {"transformed_data": result, "last_output": result},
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


def _clamp_loop_iterations(value: Any) -> int:
    """循环次数上限只能收紧到服务端硬上限，非法值回落到默认（批次七十一）。"""
    try:
        iterations = int(value)
    except (TypeError, ValueError, OverflowError):
        iterations = 10
    hard = max(1, int(getattr(settings, "WORKFLOW_MAX_LOOP_ITERATIONS", 100)))
    return max(1, min(iterations, hard))


class LoopNodeExecutor(NodeExecutor):
    """循环节点执行器（纯编排）。

    每经过一次循环体递增计数；未达 ``maxIterations`` 时输出 ``loop_result=
    continue``，达到后输出 ``exit``。调度器按 label/target 选择对应的环内/
    环外出口；循环计数保存在 context 中，恢复/重启后继续累加。
    """

    async def execute(self, state: WorkflowState) -> dict[str, Any]:
        limit = _clamp_loop_iterations(
            self.node.data.get("maxIterations", self.node.data.get("max_iterations", 10))
        )
        context = state.get("context", {}) or {}
        counter_key = f"loop_iteration:{self.node.id}"
        try:
            previous = int(context.get(counter_key, 0))
        except (TypeError, ValueError):
            previous = 0
        iteration = previous + 1
        decision = "continue" if iteration < limit else "exit"
        return {
            "context": {counter_key: iteration, "loop_result": decision},
            "node_outputs": {
                self.node.id: {"iteration": iteration, "limit": limit, "decision": decision}
            },
        }


class ApprovalNodeExecutor(NodeExecutor):
    """人工审批节点执行器（批次七十一）。

    正常运行中调度器在**执行前**拦截该节点并暂停（checkpoint + resume_token），
    因此本执行器只在被显式直接调用时返回等待状态；真正的通过/拒绝由恢复
    端点写入 decision。
    """

    async def execute(self, state: WorkflowState) -> dict[str, Any]:
        reason = self.node.data.get("reason") or self.node.data.get("title") or "需要人工审批"
        return {
            "node_outputs": {self.node.id: {"status": "awaiting_approval", "reason": reason}},
            "context": {"approval_reason": reason},
        }


class SubworkflowNodeExecutor(NodeExecutor):
    """子流程节点（纯编排）。

    真正的子流程加载、权限校验、子执行记录与嵌套运行由引擎
    ``_run_subworkflow`` 完成（需要 DB/权限上下文，由 API 以 runner 注入）。
    """

    async def execute(self, state: WorkflowState) -> dict[str, Any]:
        raise ValueError("子流程节点只能由工作流引擎调度，不能直接执行")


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
    "loop": LoopNodeExecutor,
    "approval": ApprovalNodeExecutor,
    "subworkflow": SubworkflowNodeExecutor,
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
        *,
        workflow_id: int | None = None,
        execution_id: int | None = None,
        resume_checkpoint: dict[str, Any] | None = None,
        completed_node_outputs: dict[str, Any] | None = None,
        approval_decision: str | None = None,
        approval_comment: str | None = None,
        subworkflow_runner: Callable[..., Any] | None = None,
        subworkflow_depth: int = 0,
        workflow_chain: list[int] | None = None,
        checkpoint_callback: Callable[[dict[str, Any]], Any] | None = None,
        node_run_callback: Callable[[dict[str, Any]], Any] | None = None,
        cancel_check: Callable[[], Any] | None = None,
        citation_session_factory: Callable[[], Any] | None = None,
        failure_strategy: str | None = None,
        max_concurrency: int | None = None,
        timeout_seconds: int | None = None,
        deadline: datetime | None = None,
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

        # ── 批次七十一：图执行深度 ─────────────────────────────────────
        self.workflow_id = workflow_id
        self.execution_id = execution_id
        self.resume_checkpoint = resume_checkpoint
        # 已完成节点结果复用（幂等副作用守卫）：node_id -> state_updates
        self._completed_node_outputs: dict[str, Any] = {
            str(key): value for key, value in (completed_node_outputs or {}).items()
        }
        self.approval_decision = approval_decision
        self.approval_comment = approval_comment
        self.subworkflow_runner = subworkflow_runner
        self.subworkflow_depth = int(subworkflow_depth)
        self.workflow_chain = list(workflow_chain or [])
        self.checkpoint_callback = checkpoint_callback
        self.node_run_callback = node_run_callback
        # 批次七十七：运行中 checkpoint 按节点数间隔持久化；暂停/终态总是
        # 立即保存完整快照。此前每个节点都重写累计 state（O(N²) 字节）。
        self._nodes_since_checkpoint = 0
        self.heartbeat_callback: Callable[[], Any] | None = None
        self.cancel_check = cancel_check
        # 批次八十 P1：知识库节点的独立引用核验会话工厂。由 API/触发器执行
        # 注入（短会话），节点执行时回读 document_chunks.original_text；None
        # 表示该引擎没有 DB 接缝（单元测试/嵌入式调用），不伪造核验结果。
        self.citation_session_factory = citation_session_factory
        strategy = failure_strategy or getattr(workflow_config, "failure_strategy", "continue")
        self.failure_strategy = "fail_fast" if str(strategy).lower() == "fail_fast" else "continue"
        # 并发上限：作者 max_concurrency 只能收紧服务端上限。
        hard_parallel = max(1, int(getattr(settings, "WORKFLOW_MAX_PARALLEL", 8)))
        requested = max_concurrency or getattr(workflow_config, "max_concurrency", None)
        try:
            requested_value = int(requested) if requested is not None else hard_parallel
        except (TypeError, ValueError):
            requested_value = hard_parallel
        self.max_concurrency = max(1, min(requested_value, hard_parallel))

        # 总时长：作者 timeout_seconds 只能收紧服务端默认；恢复执行沿用原始
        # checkpoint 的 deadline（跨重启不重置时长预算）。
        hard_duration = max(1, int(getattr(settings, "WORKFLOW_MAX_DURATION_SECONDS", 900)))
        configured = timeout_seconds or getattr(workflow_config, "timeout_seconds", None)
        try:
            duration = int(configured) if configured is not None else hard_duration
        except (TypeError, ValueError):
            duration = hard_duration
        self.timeout_seconds = max(1, min(duration, hard_duration))
        checkpoint_started = (
            _parse_datetime(self.resume_checkpoint.get("started_at"))
            if self.resume_checkpoint
            else None
        )
        if self.resume_checkpoint:
            budget_seconds = self.resume_checkpoint.get("timeout_seconds")
            try:
                if budget_seconds is not None:
                    self.timeout_seconds = min(self.timeout_seconds, int(budget_seconds))
            except (TypeError, ValueError):
                pass
        if deadline is not None:
            self.deadline = (
                deadline if deadline.tzinfo is not None else deadline.replace(tzinfo=UTC)
            )
        elif checkpoint_started is not None:
            # 恢复执行沿用原始开始时间（跨重启不重置时长预算）。
            self.deadline = checkpoint_started + timedelta(seconds=self.timeout_seconds)
        else:
            # 首跑同样必须武装 deadline；此前仅在 resume 时计算，首跑超时形同虚设。
            self.deadline = _utcnow_aware() + timedelta(seconds=self.timeout_seconds)

        self.paused = False
        self.pause_info: dict[str, Any] | None = None
        self.resume_token: str | None = None
        self.cancelled = False
        self._analysis: GraphAnalysis | None = None
        self._node_status: dict[str, str] = {}
        self._edge_status: dict[str, str] = {}
        self._attempts: dict[str, int] = {}
        self._loop_state: dict[str, Any] = {}
        self._cycle_by_node: dict[str, set[str]] = {}
        self._worker_abort: Exception | None = None
        self._last_state: WorkflowState | None = None
        self._started_at: datetime | None = None
        self._step_count = 0
        self.last_checkpoint: dict[str, Any] | None = None
        self._pending_approval_run_payload: dict[str, Any] | None = None

    # ── 批次七十一：回调/预算/图静态视图 ─────────────────────────────

    def set_checkpoint_callback(self, callback: Callable[[dict[str, Any]], Any] | None) -> None:
        self.checkpoint_callback = callback

    def set_node_run_callback(self, callback: Callable[[dict[str, Any]], Any] | None) -> None:
        self.node_run_callback = callback

    def set_heartbeat_callback(self, callback: Callable[[], Any] | None) -> None:
        """长节点执行期间的恢复租约心跳（刷新 checkpoint.saved_at）。"""
        self.heartbeat_callback = callback

    def set_subworkflow_runner(self, runner: Callable[..., Any] | None) -> None:
        self.subworkflow_runner = runner

    def set_cancel_check(self, check: Callable[[], Any] | None) -> None:
        self.cancel_check = check

    def remaining_budget(self) -> tuple[int | None, float | None]:
        """当前运行剩余预算（供子流程合并计算；已耗尽返回 0）。"""
        remaining_tokens = None
        if self.max_tokens is not None:
            remaining_tokens = max(0, int(self.max_tokens) - int(self._tokens_used))
        remaining_cost = None
        if self.max_cost_usd is not None:
            remaining_cost = max(0.0, float(self.max_cost_usd) - float(self._cost_used))
        return remaining_tokens, remaining_cost

    def _absorb_child_usage(self, tokens_used: Any, cost_used: Any) -> None:
        """子流程真实用量并入父运行累计值（预算合并计算，不是各算各的）。"""
        try:
            tokens = int(tokens_used)
        except (TypeError, ValueError, OverflowError):
            tokens = 0
        try:
            cost = float(cost_used)
        except (TypeError, ValueError, OverflowError):
            cost = 0.0
        if not math.isfinite(cost):
            cost = 0.0
        self._tokens_used += max(0, tokens)
        self._cost_used += max(0.0, cost)

    def _get_analysis(self) -> GraphAnalysis:
        if self._analysis is None:
            self._analysis = validate_workflow_graph(self.config)
        return self._analysis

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
            # 批次八十 P1：把独立核验的 DB 会话工厂下发给知识检索节点。
            executor.citation_session_factory = self.citation_session_factory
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

    async def _notify_node_run(
        self,
        *,
        node: WorkflowNode,
        attempt: int,
        status: str,
        state_updates: dict[str, Any] | None,
        error: str | None,
        started_at: datetime,
        completed_at: datetime,
        duration: int,
    ) -> None:
        """把单次节点运行（含 attempt）交给持久化回调；回调失败不影响执行。"""
        if self.node_run_callback is None:
            return
        payload = {
            "execution_id": self.execution_id,
            "workflow_id": self.workflow_id,
            "node_id": node.id,
            "node_type": node.type,
            "attempt": attempt,
            "status": status,
            "output_json": _to_jsonable(state_updates) if state_updates is not None else None,
            "state_updates_json": _to_jsonable(state_updates),
            "error_message": error,
            "started_at": started_at,
            "completed_at": completed_at,
            "duration_ms": duration,
        }
        try:
            await self.node_run_callback(payload)
        except Exception:  # noqa: BLE001 — 观测旁路，绝不改变工作流结果
            logger.warning("工作流节点运行持久化失败（不影响执行）", exc_info=True)

    async def _heartbeat_loop(self) -> None:
        interval = max(1, int(getattr(settings, "WORKFLOW_RESUME_HEARTBEAT_SECONDS", 30)))
        while True:
            await asyncio.sleep(interval)
            if self.heartbeat_callback is None:
                return
            try:
                await self.heartbeat_callback()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 — 心跳旁路，不影响节点执行
                logger.warning("工作流恢复租约心跳失败（不影响执行）", exc_info=True)

    async def _execute_with_heartbeat(
        self, node: WorkflowNode, state: WorkflowState, executor: NodeExecutor | None
    ) -> dict[str, Any]:
        heartbeat_task: asyncio.Task | None = None
        if self.heartbeat_callback is not None:
            heartbeat_task = asyncio.create_task(self._heartbeat_loop())
        try:
            if node.type == "subworkflow":
                return await self._run_subworkflow(node, state)
            assert executor is not None
            return await executor.execute_with_retry(state)
        finally:
            if heartbeat_task is not None:
                heartbeat_task.cancel()
                await asyncio.gather(heartbeat_task, return_exceptions=True)

    async def _execute_node(
        self, node: WorkflowNode, state: WorkflowState, *, attempt: int = 1
    ) -> dict[str, Any]:
        """执行单个节点（LangGraph 兼容路径与新调度器共用）。

        未知节点类型在记录 node_start 之前抛出（与旧 node_func 一致）——由
        execute() 收口为 workflow_error；普通节点失败收编为 ``errors`` 并
        继续（continue 策略），权限/预算/取消类错误 fail-closed 上抛。
        """
        executor = None if node.type == "subworkflow" else self.get_executor(node)

        started_at = datetime.now()
        self.node_results[node.id] = NodeResult(
            node_id=node.id,
            node_type=node.type,
            status="running",
            started_at=started_at,
            input=_node_input_summary(node, state),
            attempt=attempt,
        )
        await self.emit_event(
            "node_start",
            {
                "node_id": node.id,
                "node_type": node.type,
                "attempt": attempt,
                "timestamp": started_at.isoformat(),
            },
        )

        try:
            # 权限/预算守卫必须发生在工具调用之前；二者都是确定性
            # ValueError，execute_with_retry 不重试。
            self._check_tool_allowed(node)
            if node.type.startswith("llm_"):
                # M-11：逐节点复查组织配额（入口检查后配额可能已被
                # 其它请求消耗）；拒绝时整次运行 fail-closed。
                await self._check_org_quota_before_node()
            if node.type.startswith("llm_") or node.type in _WORKFLOW_TOOL_NODE_TYPES:
                self._check_budget()

            result = await self._execute_with_heartbeat(node, state, executor)
            completed_at = datetime.now()
            duration = int((completed_at - started_at).total_seconds() * 1000)

            # 更新状态（批次七十七：只保存**本节点增量**，不再把累计的
            # node_outputs/context 复制进每一行 node_run/checkpoint——
            # 200 节点工作流此前会写 O(N²) 字节）。
            state_updates = {"current_node": node.id}
            if "messages" in result:
                state_updates["messages"] = result["messages"]
            if "node_outputs" in result:
                state_updates["node_outputs"] = result["node_outputs"]
            if "context" in result:
                state_updates["context"] = result["context"]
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
            node_result = self.node_results[node.id]
            node_result.status = "completed"
            node_result.output = jsonable_output
            node_result.completed_at = completed_at
            node_result.duration = duration
            if node.type.startswith("llm_"):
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
            await self._notify_node_run(
                node=node,
                attempt=attempt,
                status="completed",
                state_updates=state_updates,
                error=None,
                started_at=started_at,
                completed_at=completed_at,
                duration=duration,
            )
            return state_updates

        except Exception as e:
            completed_at = datetime.now()
            duration = int((completed_at - started_at).total_seconds() * 1000)

            self.node_results[node.id].status = "failed"
            self.node_results[node.id].error = str(e)
            self.node_results[node.id].completed_at = completed_at
            self.node_results[node.id].duration = duration

            await self.emit_event(
                "node_error",
                {
                    "node_id": node.id,
                    "error": str(e),
                    "traceback": traceback.format_exc(),
                    "timestamp": completed_at.isoformat(),
                },
            )
            await self._notify_node_run(
                node=node,
                attempt=attempt,
                status="failed",
                state_updates={"errors": [str(e)]},
                error=str(e),
                started_at=started_at,
                completed_at=completed_at,
                duration=duration,
            )

            # 权限/预算违规/取消必须 fail-closed：抛出而不是返回 errors
            # 让图继续跑下游工具节点（#301 的"节点失败但整体成功"
            # 语义只适用于普通节点失败）。
            if isinstance(
                e,
                (
                    WorkflowToolNotAllowedError,
                    WorkflowBudgetExceededError,
                    WorkflowCancelledError,
                ),
            ):
                raise

            return {"errors": [str(e)]}

    # ── 子流程（批次七十一）─────────────────────────────────────────

    @staticmethod
    def _mapping_path(state: WorkflowState, path: str) -> Any:
        """解析 ``input.text`` / ``context.key`` / ``node_outputs.node.key`` 路径。"""
        parts = [part for part in str(path).strip().split(".") if part]
        if not parts:
            return None
        current: Any
        if parts[0] in {"input", "context", "node_outputs", "memory"}:
            current = state.get(parts[0])  # type: ignore[literal-required]
            parts = parts[1:]
        else:
            current = state.get("context", {})
        for part in parts:
            if isinstance(current, dict):
                if part not in current:
                    return None
                current = current[part]
            elif isinstance(current, (list, tuple)) and part.isdigit():
                index = int(part)
                if index >= len(current):
                    return None
                current = current[index]
            else:
                return None
        return current

    def _resolve_mapping(self, state: WorkflowState, value: Any) -> Any:
        if not isinstance(value, str):
            return value
        import re as _re

        whole = _re.fullmatch(r"\{\{\s*([^{}]+?)\s*\}\}", value)
        if whole:
            return self._mapping_path(state, whole.group(1))

        def _replace(match: Any) -> str:
            resolved = self._mapping_path(state, match.group(1))
            return "" if resolved is None else str(resolved)

        return _re.sub(r"\{\{\s*([^{}]+?)\s*\}\}", _replace, value)

    def _subworkflow_input(self, node: WorkflowNode, state: WorkflowState) -> dict[str, Any]:
        raw = node.data.get("inputMapping", node.data.get("input_mapping")) or {}
        if not isinstance(raw, dict):
            raise ValueError("子流程 inputMapping 必须是对象")
        mapped: dict[str, Any] = {}
        for key, expression in raw.items():
            # V4-H1：作者写的 inputMapping 是客户端可控输入；保留键只能由
            # 服务端 provenance 写入，绝不透传到子执行 input_data。
            if is_reserved_input_key(key) or is_reserved_input_key(str(key)):
                continue
            mapped[str(key)] = self._resolve_mapping(state, expression)
        return mapped

    def _subworkflow_output(
        self, node: WorkflowNode, result: dict[str, Any]
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        """按 outputMapping 把子流程结果映射回父上下文与节点输出。"""
        child_context = result.get("context") if isinstance(result.get("context"), dict) else {}
        child_output = result.get("output")
        node_output: dict[str, Any] = {
            "child_execution_id": result.get("execution_id"),
            "success": result.get("success") is not False,
            "output": child_output,
        }
        context_updates: dict[str, Any] = {"subworkflow_output": child_output}
        raw = node.data.get("outputMapping", node.data.get("output_mapping")) or {}
        if isinstance(raw, dict):
            for parent_key, child_path in raw.items():
                path = str(child_path)
                value: Any = None
                if path.startswith("output."):
                    value = child_output
                    for part in [p for p in path.split(".")[1:] if p]:
                        if isinstance(value, dict):
                            value = value.get(part)
                        else:
                            value = None
                            break
                elif path == "output":
                    value = child_output
                else:
                    value = self._mapping_path(
                        {
                            "input": {},
                            "context": child_context,
                            "node_outputs": result.get("node_outputs") or {},
                            "memory": {},
                        },
                        path,
                    )
                context_updates[str(parent_key)] = value
                node_output[str(parent_key)] = value
        return node_output, context_updates

    async def _run_subworkflow(self, node: WorkflowNode, state: WorkflowState) -> dict[str, Any]:
        """调度子流程：深度/环检测 → runner（权限/加载/子执行记录）→ 结果映射。"""
        raw_id = node.data.get("workflowId", node.data.get("workflow_id"))
        try:
            workflow_id = int(raw_id)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"子流程节点 {node.id} 缺少合法的 workflowId") from exc
        if workflow_id <= 0:
            raise ValueError(f"子流程节点 {node.id} 的 workflowId 必须为正整数")
        version = node.data.get("version", "latest")
        if version is None or version == "":
            version = "latest"
        elif isinstance(version, bool):
            raise ValueError(f"子流程节点 {node.id} 的 version 仅支持 latest 或版本号")
        elif isinstance(version, int):
            if version <= 0:
                raise ValueError(f"子流程节点 {node.id} 的 version 必须为正整数")
            version = str(version)
        elif isinstance(version, str):
            version = version.strip()
            if version != "latest":
                if not version.isdigit() or int(version) <= 0:
                    raise ValueError(
                        f"子流程节点 {node.id} 的 version 仅支持 latest 或正整数版本号"
                    )
                version = str(int(version))
        else:
            raise ValueError(f"子流程节点 {node.id} 的 version 仅支持 latest 或正整数版本号")

        hard_depth = max(0, int(getattr(settings, "WORKFLOW_MAX_SUBWORKFLOW_DEPTH", 5)))
        if self.subworkflow_depth >= hard_depth:
            raise ValueError(f"子流程嵌套深度超过上限 {hard_depth}（节点 {node.id}）")
        chain = list(self.workflow_chain)
        if self.workflow_id is not None and self.workflow_id not in chain:
            chain.insert(0, self.workflow_id)
        if workflow_id in chain:
            raise ValueError(
                f"子流程出现环：工作流 {workflow_id} 已在调用链 {chain} 中（节点 {node.id}）"
            )
        if self.subworkflow_runner is None:
            raise ValueError("子流程执行器未接线，已拒绝执行")

        child_input = self._subworkflow_input(node, state)
        remaining_tokens, remaining_cost = self.remaining_budget()
        try:
            result = await self.subworkflow_runner(
                workflow_id,
                version,
                child_input,
                state=state,
                depth=self.subworkflow_depth + 1,
                chain=[*chain, workflow_id],
                remaining_tokens=remaining_tokens,
                remaining_cost=remaining_cost,
                deadline=self.deadline,
                parent_execution_id=self.execution_id,
                cancel_check=self.cancel_check,
            )
        except PermissionError as exc:
            raise ValueError(f"子流程权限校验失败: {exc}") from exc
        except (ValueError, NotImplementedError):
            raise
        except WorkflowCancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 — 子流程失败确定性上抛，不盲目重试副作用
            raise ValueError(f"子流程执行失败: {exc}") from exc

        if not isinstance(result, dict):
            raise ValueError("子流程执行器返回了非法结果")
        # 预算合并计算：子流程真实用量计入父运行（不能各算各的）。
        self._absorb_child_usage(result.get("tokens_used"), result.get("cost_used"))
        if self.max_tokens is not None or self.max_cost_usd is not None:
            self._check_budget(before_call=False)
        if result.get("success") is False:
            detail = result.get("error") or "子流程执行失败"
            raise ValueError(f"{detail}（child_execution_id={result.get('execution_id')}）")
        node_output, context_updates = self._subworkflow_output(node, result)
        return {
            "node_outputs": {node.id: node_output},
            "context": context_updates,
        }

    def build_graph(self) -> StateGraph:
        """构建 LangGraph 状态图（兼容路径；新执行器走 execute() 调度器）。"""
        workflow = StateGraph(WorkflowState)

        # 添加节点
        for node_id, node in self.nodes.items():

            async def node_func(state: WorkflowState, _node=node) -> dict[str, Any]:
                return await self._execute_node(_node, state)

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

    # ── 批次七十一：图调度器（并行 / join / 循环 / 子流程 / 暂停恢复）──────

    @staticmethod
    def _initial_state(input_data: dict[str, Any] | None) -> WorkflowState:
        return {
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

    def _prepare_runtime(self, state: WorkflowState) -> WorkflowState:
        """初始化/恢复调度状态；返回实际使用的 state。"""
        analysis = self._analysis
        assert analysis is not None
        self._node_status = {node_id: "pending" for node_id in analysis.nodes}
        self._edge_status = {edge.id: "pending" for edge in self.edges}
        self._attempts = {}
        self._loop_state = {}
        # 环成员表：loop 节点首次进入时不能等待环内回边（body->loop 尚未执行），
        # 但 continue 重置后必须等待回边再次触发，避免空转。
        self._cycle_by_node = {}
        for cycle in analysis.cycles:
            members = set(cycle)
            for node_id in cycle:
                self._cycle_by_node[node_id] = members
        self._started_at = _utcnow_aware()
        self._step_count = 0
        checkpoint = self.resume_checkpoint
        if checkpoint:
            state = _restore_state(checkpoint.get("state"))
            node_status = checkpoint.get("node_status")
            if isinstance(node_status, dict):
                for node_id, status in node_status.items():
                    if node_id in self._node_status and status in {
                        "pending",
                        "completed",
                        "failed",
                        "skipped",
                        "paused",
                    }:
                        self._node_status[node_id] = status
            edge_status = checkpoint.get("edge_status")
            if isinstance(edge_status, dict):
                for edge_id, status in edge_status.items():
                    if edge_id in self._edge_status and status in {
                        "pending",
                        "fired",
                        "skipped",
                    }:
                        self._edge_status[edge_id] = status
            attempts = checkpoint.get("attempts")
            if isinstance(attempts, dict):
                self._attempts = {
                    str(key): int(value)
                    for key, value in attempts.items()
                    if str(key) in self._node_status and isinstance(value, int)
                }
            # 恢复已完成节点的运行视图（node_results 是执行历史的一部分，
            # 恢复后不需要重新执行，但结果必须继续可见）。
            restored_results = checkpoint.get("node_results")
            if isinstance(restored_results, list):
                for item in restored_results:
                    if not isinstance(item, dict):
                        continue
                    try:
                        restored = NodeResult.model_validate(item)
                    except Exception:  # noqa: BLE001 — 历史格式不阻断恢复
                        continue
                    self.node_results[restored.node_id] = restored
            for node_id, value in list(self._node_status.items()):
                if value == "running":
                    # 崩溃时正在执行的节点没有可信完成记录：重置为待执行。
                    self._node_status[node_id] = "pending"
                elif value == "paused":
                    self._node_status[node_id] = "pending"
            try:
                self._tokens_used = max(0, int(checkpoint.get("tokens_used") or 0))
                self._cost_used = max(0.0, float(checkpoint.get("cost_used") or 0.0))
            except (TypeError, ValueError):
                pass
            started = _parse_datetime(checkpoint.get("started_at"))
            if started is not None:
                self._started_at = started

        # 幂等副作用守卫：DB 中已完成节点（即使 checkpoint 略滞后）直接复用，
        # 绝不重复执行；state_updates 是节点实际返回的增量，回放结果一致。
        replays: list[str] = []
        for node_id, updates in self._completed_node_outputs.items():
            if node_id not in self._node_status or not isinstance(updates, dict):
                continue
            if self._node_status[node_id] not in {"completed", "pending"}:
                continue
            if self._node_status[node_id] == "completed":
                # checkpoint state 已经包含该节点增量；DB 记录再 merge 一次会
                # 重复 messages/context（LLM 会看到两条相同历史）。completed
                # 节点只在 checkpoint 落后（状态仍 pending）时才回放。
                continue
            normalized = dict(updates)
            if isinstance(normalized.get("messages"), list):
                normalized["messages"] = [_restore_message(item) for item in normalized["messages"]]
            _merge_state_updates(state, normalized)
            replays.append(node_id)
            self._node_status[node_id] = "completed"
        for node_id in replays:
            self._resolve_outgoing(self.nodes[node_id], "completed", state)

        # 审批恢复：approve 时合成审批节点完成结果并继续；无决策（崩溃恢复）
        # 则节点保持 pending，调度器会再次暂停并发放新令牌。
        pending_approval = checkpoint.get("pending_approval") if checkpoint else None
        if isinstance(pending_approval, dict):
            approval_id = pending_approval.get("node_id")
            if (
                approval_id in self._node_status
                and self._node_status.get(approval_id) == "pending"
                and self.approval_decision == "approved"
            ):
                self._approve_pending_node(approval_id, state)
        return state

    def _approve_pending_node(self, node_id: str, state: WorkflowState) -> None:
        """把审批通过写成审批节点的完成结果（可重复调用但只记录一次）。"""
        node = self.nodes.get(node_id)
        if node is None:
            return
        now = _utcnow_aware()
        attempt = self._attempts.get(node_id, 0) + 1
        self._attempts[node_id] = attempt
        output = {
            "decision": "approved",
            "comment": self.approval_comment or "",
            "approved_at": now.isoformat(),
        }
        self.node_results[node_id] = NodeResult(
            node_id=node_id,
            node_type=node.type,
            status="completed",
            started_at=now,
            completed_at=now,
            duration=0,
            output={"node_outputs": {node_id: output}},
            attempt=attempt,
        )
        updates = {
            "node_outputs": {node_id: output},
            "context": {
                "approval_decision": "approved",
                "approval_comment": self.approval_comment or "",
            },
        }
        _merge_state_updates(state, updates)
        self._node_status[node_id] = "completed"
        self._resolve_outgoing(node, "completed", state)
        if self.node_run_callback is not None:
            # 回调是异步的；在调度器首个循环里 await（保持 _prepare_runtime 同步）。
            self._pending_approval_run_payload = {
                "execution_id": self.execution_id,
                "workflow_id": self.workflow_id,
                "node_id": node_id,
                "node_type": node.type,
                "attempt": attempt,
                "status": "completed",
                "output_json": _to_jsonable(updates),
                "state_updates_json": _to_jsonable(updates),
                "error_message": None,
                "started_at": now,
                "completed_at": now,
                "duration_ms": 0,
            }

    def _check_step_limit(self) -> None:
        self._step_count += 1
        hard_steps = max(1, int(getattr(settings, "WORKFLOW_MAX_STEPS", 5000)))
        if self._step_count > hard_steps:
            raise RuntimeError(f"工作流执行步数超过上限 {hard_steps}（疑似死循环）")

    def _check_deadline(self) -> None:
        if self.deadline is not None and _utcnow_aware() > self.deadline:
            raise WorkflowDurationExceededError(
                f"工作流执行超过总时长上限 {self.timeout_seconds} 秒，已中止"
            )

    async def _check_cancel(self) -> None:
        if self.cancel_check is None:
            return
        try:
            decision = await self.cancel_check()
        except WorkflowCancelledError:
            self.cancelled = True
            raise
        except Exception:  # noqa: BLE001 — 取消检查旁路，DB 抖动不打断执行
            logger.warning("工作流取消检查失败（按未取消继续）", exc_info=True)
            return
        # 批次八十 P1：手动执行的 cancel_check 通过抛 WorkflowCancelledError 表达
        # 取消；触发器执行的 cancel_check 读取 workflow_executions.status 并返回
        # bool。此前这里丢弃返回值，触发器取消后引擎继续执行副作用，调度器再把
        # 迟到的 success 写回 trigger run。两种契约都必须生效。
        if decision:
            self.cancelled = True
            raise WorkflowCancelledError("工作流执行已取消")

    def _propagate_skips(self) -> None:
        """条件/失败分支未选中的边向下游传播 skip，避免 join 永等已死分支。"""
        analysis = self._analysis
        assert analysis is not None
        changed = True
        while changed:
            changed = False
            for node_id in analysis.nodes:
                if self._node_status.get(node_id) != "pending":
                    continue
                incoming = analysis.incoming.get(node_id, [])
                if not incoming:
                    continue
                if all(self._edge_status.get(edge.id) == "skipped" for edge in incoming):
                    self._node_status[node_id] = "skipped"
                    for edge in analysis.outgoing.get(node_id, []):
                        self._edge_status[edge.id] = "skipped"
                    changed = True

    def _is_ready(self, node_id: str) -> bool:
        analysis = self._analysis
        assert analysis is not None
        if self._node_status.get(node_id) != "pending":
            return False
        incoming = analysis.incoming.get(node_id, [])
        if not incoming:
            return node_id == analysis.entry_id
        # loop 节点首次进入：环内回边（body->loop）尚未执行，不能当作 join 等待；
        # 一旦已有执行历史（continue 重置），必须等环内回边再次触发。
        if self.nodes[node_id].type == "loop" and self._attempts.get(node_id, 0) == 0:
            members = self._cycle_by_node.get(node_id, set())
            outside = [edge for edge in incoming if edge.source not in members]
            if outside:
                fired = [edge for edge in outside if self._edge_status.get(edge.id) == "fired"]
                return bool(fired) and all(
                    self._edge_status.get(edge.id) in {"fired", "skipped"} for edge in outside
                )
        fired = [edge for edge in incoming if self._edge_status.get(edge.id) == "fired"]
        if not fired:
            return False
        # join 语义：所有入边都已 resolved（fired 或 skipped），即每个直接前驱
        # 都已终态；未被选中的条件分支通过 skip 传播变为 skipped，不会死等。
        return all(self._edge_status.get(edge.id) in {"fired", "skipped"} for edge in incoming)

    def _select_condition_edge(self, node: WorkflowNode, state: WorkflowState) -> WorkflowEdge:
        analysis = self._analysis
        assert analysis is not None
        targets = [
            {
                "target": edge.target,
                "label": edge.label,
                "sourceHandle": edge.sourceHandle,
                "id": edge.id,
            }
            for edge in analysis.outgoing.get(node.id, [])
        ]
        selected_target = resolve_conditional_target(targets, state, node.type)
        for edge in analysis.outgoing.get(node.id, []):
            if edge.target == selected_target:
                return edge
        raise ValueError(f"条件节点 {node.id} 的路由目标不存在: {selected_target}")

    def _cycle_members(self, loop_node: WorkflowNode, entry_target: str) -> set[str]:
        """从 continue 目标出发、且能回到 loop 节点的节点集合（环内节点）。"""
        analysis = self._analysis
        assert analysis is not None

        def reachable(start: str, edges_by_key, key: str) -> set[str]:
            seen: set[str] = set()
            stack = [start]
            while stack:
                current = stack.pop()
                if current in seen:
                    continue
                seen.add(current)
                for edge in edges_by_key.get(current, []):
                    nxt = edge.target if key == "out" else edge.source
                    if nxt not in seen:
                        stack.append(nxt)
            return seen

        forward = reachable(entry_target, analysis.outgoing, "out")
        backward = reachable(loop_node.id, analysis.incoming, "in")
        return (forward & backward) | {loop_node.id}

    def _resolve_outgoing(self, node: WorkflowNode, status: str, state: WorkflowState) -> None:
        """节点终态后解析出边：条件选一、普通 fan-out、失败走 error 边。"""
        analysis = self._analysis
        assert analysis is not None
        outgoing = analysis.outgoing.get(node.id, [])
        if not outgoing:
            return

        if status == "completed":
            if node.type in CONDITION_SOURCE_TYPES:
                selected = self._select_condition_edge(node, state)
                decision = ""
                if node.type == "loop":
                    decision = str((state.get("context") or {}).get("loop_result") or "")
                    # continue：未选中的出口保持 pending（后续轮次可能退出，
                    # 提前 skip 会永久跳过环外下游）；exit：未选中分支确定死亡，
                    # 标记 skipped 让环内未执行节点经 skip 传播收口，避免死锁。
                    for edge in outgoing:
                        if edge is selected:
                            self._edge_status[edge.id] = "fired"
                        else:
                            self._edge_status[edge.id] = (
                                "pending" if decision == "continue" else "skipped"
                            )
                else:
                    for edge in outgoing:
                        self._edge_status[edge.id] = "fired" if edge is selected else "skipped"
                if node.type == "loop":
                    if decision == "continue":
                        # 重新激活环内节点：保留外部入口边，只清环内边/状态。
                        members = self._cycle_members(node, selected.target)
                        for member in members:
                            self._node_status[member] = "pending"
                            self._completed_node_outputs.pop(member, None)
                        for edge in self.edges:
                            if edge.source in members and edge.target in members:
                                self._edge_status[edge.id] = "pending"
                        self._edge_status[selected.id] = "fired"
                return
            for edge in outgoing:
                edge_type = analysis.edge_types.get(edge.id, "normal")
                self._edge_status[edge.id] = "skipped" if edge_type == "error" else "fired"
            return

        # failed：有 error 边时只走错误分支；否则兼容旧语义（继续普通下游，
        # 让整次运行在最终汇总里如实失败）。
        error_edges = [edge for edge in outgoing if analysis.edge_types.get(edge.id) == "error"]
        use_error_edges = bool(error_edges) and self.failure_strategy == "continue"
        for edge in outgoing:
            edge_type = analysis.edge_types.get(edge.id, "normal")
            if use_error_edges:
                self._edge_status[edge.id] = "fired" if edge_type == "error" else "skipped"
            elif node.type in CONDITION_SOURCE_TYPES or edge_type == "condition":
                # 条件/路由/循环节点失败时严禁 fail-open 同时激活所有分支（C5）。
                self._edge_status[edge.id] = "skipped"
            else:
                self._edge_status[edge.id] = "skipped" if edge_type == "error" else "fired"

    def _build_checkpoint(
        self,
        *,
        status: str,
        state: WorkflowState,
        pending_approval: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        return _to_jsonable(
            {
                "version": 1,
                "status": status,
                "workflow_id": self.workflow_id,
                "execution_id": self.execution_id,
                "started_at": self._started_at.isoformat() if self._started_at else None,
                "timeout_seconds": self.timeout_seconds,
                "workflow_chain": self.workflow_chain,
                "state": state,
                "node_results": [
                    result.model_dump(mode="json") for result in self.node_results.values()
                ],
                "node_status": dict(self._node_status),
                "edge_status": dict(self._edge_status),
                "attempts": dict(self._attempts),
                "pending_approval": pending_approval,
                "tokens_used": self._tokens_used,
                "cost_used": self._cost_used,
                "saved_at": _utcnow_aware().isoformat(),
                "paused_at": _utcnow_aware().isoformat() if status == "paused" else None,
            }
        )

    async def _emit_checkpoint(self, state: WorkflowState, status: str) -> None:
        if self.checkpoint_callback is None:
            return
        checkpoint = self._build_checkpoint(status=status, state=state)
        try:
            await self.checkpoint_callback(checkpoint)
        except Exception:  # noqa: BLE001 — checkpoint 旁路，不得改变执行结果
            logger.warning("工作流 checkpoint 持久化失败（不影响执行）", exc_info=True)

    async def _run_scheduler(self, state: WorkflowState) -> WorkflowState:
        analysis = self._analysis
        assert analysis is not None
        state = self._prepare_runtime(state)
        self._last_state = state
        if self._pending_approval_run_payload is not None and self.node_run_callback is not None:
            payload, self._pending_approval_run_payload = (
                self._pending_approval_run_payload,
                None,
            )
            try:
                await self.node_run_callback(payload)
            except Exception:  # noqa: BLE001 — 观测旁路
                logger.warning("审批节点运行记录失败（不影响执行）", exc_info=True)
        order = list(self.nodes)
        while True:
            await self._check_cancel()
            self._check_deadline()
            self._check_step_limit()
            self._propagate_skips()
            self._last_state = state

            ready = [node_id for node_id in order if self._is_ready(node_id)]
            if not ready:
                pending = [
                    node_id for node_id, status in self._node_status.items() if status == "pending"
                ]
                if pending:
                    raise RuntimeError(
                        "工作流调度死锁：存在无法就绪的节点 " + ", ".join(sorted(pending)[:10])
                    )
                return state

            approval_ready = [
                node_id for node_id in ready if self.nodes[node_id].type == "approval"
            ]
            if approval_ready:
                node_id = approval_ready[0]
                node = self.nodes[node_id]
                reason = (
                    node.data.get("reason")
                    or node.data.get("title")
                    or node.data.get("description")
                    or "需要人工审批"
                )
                expires_at = self._approval_expires_at(node)
                raise _WorkflowPauseSignal(node, str(reason), expires_at)

            semaphore = asyncio.Semaphore(self.max_concurrency)

            async def run_node(node_id: str, _semaphore=semaphore):
                async with _semaphore:
                    node = self.nodes[node_id]
                    attempt = self._attempts.get(node_id, 0) + 1
                    self._attempts[node_id] = attempt
                    self._node_status[node_id] = "running"
                    snapshot = copy.deepcopy(state)
                    updates = await self._execute_node(node, snapshot, attempt=attempt)
                    return node_id, updates

            tasks = [asyncio.create_task(run_node(node_id)) for node_id in ready]
            results = await asyncio.gather(*tasks, return_exceptions=True)
            failures: list[str] = []
            for node_id, result in zip(ready, results, strict=True):
                if isinstance(result, BaseException):
                    self._node_status[node_id] = "failed"
                    raise result
                _node_id, updates = result
                _merge_state_updates(state, updates)
                if updates.get("errors"):
                    self._node_status[node_id] = "failed"
                    failures.append(f"节点 {node_id} 执行失败: {updates['errors'][-1]}")
                    self._resolve_outgoing(self.nodes[node_id], "failed", state)
                else:
                    self._node_status[node_id] = "completed"
                    self._resolve_outgoing(self.nodes[node_id], "completed", state)
                # 批次七十七：运行中 checkpoint 不再逐节点全量重写；每完成
                # N 个节点持久化一次（暂停/终态仍由 execute() 立即落完整快照）。
                self._nodes_since_checkpoint += 1
                interval = max(1, int(getattr(settings, "WORKFLOW_CHECKPOINT_INTERVAL_NODES", 10)))
                if self._nodes_since_checkpoint >= interval:
                    await self._emit_checkpoint(state, "running")
                    self._nodes_since_checkpoint = 0
            if failures and self.failure_strategy == "fail_fast":
                raise _FailFastAbort("；".join(failures))

    def _approval_expires_at(self, node: WorkflowNode) -> str | None:
        raw = node.data.get(
            "timeoutSeconds",
            node.data.get(
                "timeout_seconds",
                getattr(settings, "WORKFLOW_DEFAULT_APPROVAL_TIMEOUT_SECONDS", 86400),
            ),
        )
        try:
            seconds = int(raw)
        except (TypeError, ValueError, OverflowError):
            seconds = int(getattr(settings, "WORKFLOW_DEFAULT_APPROVAL_TIMEOUT_SECONDS", 86400))
        hard = max(1, int(getattr(settings, "WORKFLOW_HARD_APPROVAL_TIMEOUT_SECONDS", 604800)))
        seconds = max(1, min(seconds, hard))
        return (_utcnow_aware() + timedelta(seconds=seconds)).isoformat()

    def _finalize_payload(self, state: WorkflowState, status: str) -> dict[str, Any]:
        final_output = (state.get("context") or {}).get("final_output", "")
        failed_nodes = [r for r in self.node_results.values() if r.status == "failed"]
        success = status == "completed" and not failed_nodes
        error_summary = None
        if failed_nodes:
            error_summary = "；".join(f"节点 {r.node_id} 执行失败: {r.error}" for r in failed_nodes)
        payload: dict[str, Any] = {
            "success": success,
            "status": "completed" if success else "failed",
            "output": final_output,
            "node_outputs": state.get("node_outputs", {}),
            "context": state.get("context", {}),
            "memory": state.get("memory", {}),
        }
        if not success:
            payload["error"] = error_summary or "工作流执行失败"
        return _to_jsonable(payload)

    async def execute(self, input_data: dict[str, Any] = None) -> dict[str, Any]:
        """执行工作流（批次七十一：并行/join/子流程/HITL 暂停恢复调度器）。"""
        # V4-H1：保留键只由服务端 provenance 消费，绝不进入工作流状态/节点输入。
        if isinstance(input_data, dict):
            input_data = strip_reserved_input_keys(input_data)
        initial_state = self._initial_state(input_data)
        resuming = bool(self.resume_checkpoint)
        await self.emit_event(
            "workflow_resume" if resuming else "workflow_start",
            {
                "workflow_id": getattr(self.config, "id", None)
                if hasattr(self.config, "id")
                else self.workflow_id,
                "execution_id": self.execution_id,
                "timestamp": datetime.now().isoformat(),
                "input": input_data,
            },
        )

        try:
            self._analysis = validate_workflow_graph(self.config)
            state = await self._run_scheduler(initial_state)

            payload = self._finalize_payload(state, "completed")
            await self.emit_event(
                "workflow_complete",
                {
                    "output": payload.get("output"),
                    "node_count": len(self.node_results),
                    "success_count": sum(
                        1 for r in self.node_results.values() if r.status == "completed"
                    ),
                    "success": payload.get("success"),
                    "failed_count": sum(
                        1 for r in self.node_results.values() if r.status == "failed"
                    ),
                    "status": payload.get("status"),
                    "timestamp": datetime.now().isoformat(),
                },
            )
            return payload

        except _WorkflowPauseSignal as pause:
            self.paused = True
            self.resume_token = secrets.token_urlsafe(24)
            pause_info = {
                "node_id": pause.node.id,
                "node_type": pause.node.type,
                "reason": pause.reason,
                "expires_at": pause.expires_at,
                "resume_token": self.resume_token,
                "execution_id": self.execution_id,
                "workflow_id": self.workflow_id,
            }
            self.pause_info = pause_info
            state = await self._snapshot_for_pause(initial_state)
            checkpoint = self._build_checkpoint(
                status="paused", state=state, pending_approval=pause_info
            )
            self.last_checkpoint = checkpoint
            if self.checkpoint_callback is not None:
                try:
                    await self.checkpoint_callback(checkpoint)
                except Exception:  # noqa: BLE001
                    logger.warning("暂停 checkpoint 持久化失败", exc_info=True)
            await self.emit_event(
                "workflow_paused",
                {**pause_info, "timestamp": datetime.now().isoformat()},
            )
            payload = self._finalize_payload(state, "paused")
            payload["success"] = True
            payload.pop("error", None)
            payload["status"] = "paused"
            payload["paused"] = True
            payload["pause"] = pause_info
            payload["resume_token"] = self.resume_token
            return payload

        except _FailFastAbort as abort:
            state = getattr(self, "_last_state", initial_state)
            payload = self._finalize_payload(state, "failed")
            payload["error"] = str(abort)
            await self.emit_event(
                "workflow_complete",
                {
                    "output": payload.get("output"),
                    "success": False,
                    "status": "failed",
                    "error": str(abort),
                    "timestamp": datetime.now().isoformat(),
                },
            )
            return payload

        except WorkflowCancelledError as cancel:
            self.cancelled = True
            await self.emit_event(
                "workflow_cancelled",
                {"error": str(cancel) or "工作流已取消", "timestamp": datetime.now().isoformat()},
            )
            return {
                "success": False,
                "status": "cancelled",
                "cancelled": True,
                "error": str(cancel) or "工作流已取消",
                "node_outputs": {},
                "context": {},
            }

        except (WorkflowGraphValidationError, WorkflowDurationExceededError) as e:
            await self.emit_event(
                "workflow_error",
                {
                    "error": str(e),
                    "traceback": traceback.format_exc(),
                    "timestamp": datetime.now().isoformat(),
                },
            )
            return {"success": False, "status": "failed", "error": str(e), "node_outputs": {}}

        except Exception as e:
            await self.emit_event(
                "workflow_error",
                {
                    "error": str(e),
                    "traceback": traceback.format_exc(),
                    "timestamp": datetime.now().isoformat(),
                },
            )
            return {"success": False, "status": "failed", "error": str(e), "node_outputs": {}}

    async def _snapshot_for_pause(self, initial_state: WorkflowState) -> WorkflowState:
        """暂停时返回当前共享状态（调度器在每个超步前记录 _last_state）。"""
        return self._last_state if self._last_state is not None else initial_state

    def get_node_results(self) -> list[NodeResult]:
        """获取所有节点执行结果"""
        return list(self.node_results.values())

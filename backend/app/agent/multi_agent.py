"""多 Agent 编排核心（批次七十四）。

从「固定标签子代理」升级为：可定义角色、依赖 DAG、持久子任务与独立
trace/cost。本模块是编排语义的唯一判定点，入口有三处：

- LLM 工具 ``delegate_subtask`` 的扩展参数（``plan`` / ``roles``）；
- 组织级 API ``POST /organizations/{org}/agent-runs/{task_id}/subagents``；
- 崩溃恢复 ``POST .../subagents/recover``（从 ``agent_subagent_runs`` 的
  ``role_json`` / ``depends_on_json`` 快照重建）。批次八十起，启动时即把
  **完整 DAG 的所有节点**持久化为 pending 行（含 role/model/context/budget
  快照），因此恢复能重建从未被领取的节点；批次八十前创建的旧运行若缺少
  从未领取节点的行，无法事后补造该节点，恢复只覆盖已有行。

不可退让的边界：

- **工具子集**：角色声明的工具必须同时落在子代理安全 universe（search /
  analysis tag）与父运行组织白名单内；求交集，永不放大父权限；
  ``delegate_subtask`` 自身不在 universe 内（递归防护）。
- **DAG**：id 唯一、依赖存在、无环；深度 ≤4、扇出（最宽并行层）≤8、
  节点数 ≤32。
- **持久化幂等**：``(parent_run_id, child_task_id)`` 唯一的 ``completed`` 行
  在恢复/重放时直接复用结果，不再次执行（副作用边界）；``running`` 行视为
  崩溃残留，重新执行（at-least-once，与 Agent Runtime 既有边界一致）。
- **上下文**：isolated（默认，仅任务）/ summary（父上下文有界摘要）/ shared
  （只读共享；子代理没有写回父状态的通道）。
- **预算**：所有子任务共享父 run 的 token 预算；入口已超预算 → 429
  （API）/ ``budget_exceeded`` 失败（工具），执行中耗尽 → 剩余节点
  ``skipped``，不伪造完成。
- **失败/取消**：``continue`` 策略下失败分支的后继跳过、独立分支继续；
  ``fail`` 策略下停止并让父调用方看到失败。父 run 取消（cancel_check）→
  未完成子行如实 ``cancelled``，不伪装完成。
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
import uuid
from collections.abc import Awaitable, Callable, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import or_, select, update
from sqlalchemy.exc import IntegrityError, OperationalError

from app.agent.observability_masking import mask_report_field
from app.core.log_safety import log_safe

logger = logging.getLogger(__name__)

#: 子代理安全工具 universe：与既有 ``SUBAGENT_ALLOWED_TAGS`` 完全一致。
SUBAGENT_ALLOWED_TAGS = ("search", "analysis")
#: 递归防护：任何带 delegation tag 的工具永不进入子代理工具面。
DELEGATION_TAG = "delegation"

MAX_SUBAGENT_DEPTH = 4
MAX_SUBAGENT_FANOUT = 8
MAX_PLAN_NODES = 32
MAX_PARALLEL_CHILDREN = 3
#: 子任务领取租约（评审 F4）：活跃租约持有者不被并发恢复重复执行。
SUBAGENT_LEASE_TTL_SECONDS = 60
SUBAGENT_LEASE_HEARTBEAT_SECONDS = 20
MAX_ROLES = 16
MAX_ROLE_INSTRUCTIONS = 8_000
MAX_TASK_TEXT = 4_000
MAX_CONTEXT_SUMMARY = 2_000
MAX_DEP_RESULT = 1_200
MAX_RESULT_SUMMARY = 4_000

CONTEXT_ISOLATED = "isolated"
CONTEXT_SUMMARY = "summary"
CONTEXT_SHARED = "shared"
CONTEXT_MODES = (CONTEXT_ISOLATED, CONTEXT_SUMMARY, CONTEXT_SHARED)

FAILURE_CONTINUE = "continue"
FAILURE_FAIL = "fail"
FAILURE_POLICIES = (FAILURE_CONTINUE, FAILURE_FAIL)

TERMINAL_STATUSES = ("completed", "failed", "cancelled", "skipped")

_ROLE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_NODE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


# ── Errors ────────────────────────────────────────────────────────────────


class MultiAgentValidationError(ValueError):
    """角色/DAG 校验失败：携带全部问题，便于一次展示。"""

    def __init__(self, issues: Iterable[str] | str):
        if isinstance(issues, str):
            issues = [issues]
        self.issues = [str(item) for item in issues]
        super().__init__("；".join(self.issues) if self.issues else "多 Agent 计划不合法")


class MultiAgentCancelledError(Exception):
    """父 run 取消传播：未完成子任务已标记 cancelled。"""


class MultiAgentChildFailedError(Exception):
    """failure_policy=fail 且至少一个子任务失败。"""

    def __init__(self, failed: Sequence[str]):
        self.failed = list(failed)
        super().__init__(f"子任务失败（failure_policy=fail）：{', '.join(self.failed)}")


class MultiAgentBudgetExceededError(Exception):
    """共享 token 预算已耗尽（API 入口映射 429）。"""

    def __init__(self, used: int, budget: int):
        self.used = int(used)
        self.budget = int(budget)
        super().__init__(f"子任务共享预算已用尽（{self.used}/{self.budget} tokens）")


# ── Data shapes ───────────────────────────────────────────────────────────


@dataclass(frozen=True)
class SubagentRole:
    """角色定义：名字 / 指令 / 工具白名单 / 模型 / 上下文模式。"""

    name: str
    instructions: str = ""
    allowed_tools: tuple[str, ...] = ()
    model: str | None = None
    context_mode: str = CONTEXT_ISOLATED

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "instructions": self.instructions,
            "allowed_tools": list(self.allowed_tools),
            "model": self.model,
            "context_mode": self.context_mode,
        }


@dataclass(frozen=True)
class SubagentTaskNode:
    """DAG 节点：任务 + 角色 + 依赖。"""

    id: str
    task: str
    role: str | None = None
    depends_on: tuple[str, ...] = ()
    budget_tokens: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "task": self.task,
            "role": self.role,
            "depends_on": list(self.depends_on),
            "budget_tokens": self.budget_tokens,
        }


@dataclass(frozen=True)
class DagPlan:
    """校验通过的静态视图（调度直接复用）。"""

    nodes: tuple[SubagentTaskNode, ...]
    by_id: dict[str, SubagentTaskNode]
    levels: tuple[tuple[str, ...], ...]
    depth: int
    fanout: int


@dataclass
class ChildExecutionResult:
    """一次子执行的结果（runner 返回；orch 落库/记账）。"""

    summary: str = ""
    tokens_in: int = 0
    tokens_out: int = 0
    cost_usd: float = 0.0
    latency_ms: int = 0
    model: str | None = None
    error: str | None = None
    error_type: str | None = None


@dataclass(frozen=True)
class SubagentRunSpec:
    """传给 runner 的不可变执行描述（不含父上下文原文以外的状态）。"""

    parent_run_id: str
    child_task_id: str
    child_run_id: str
    organization_id: int
    user_id: int | None
    role: SubagentRole
    task: str
    context_block: str
    allowed_tools: tuple[str, ...]
    model: str | None
    session_id: str | None
    workspace_access: str
    internal_system_task: bool
    #: 批次八十：本子任务 token 预算（None = 仅受父 run 共享预算约束）。
    #: 默认 runner 会把它传给子 PER 循环的 ``max_total_tokens``；自定义
    #: runner 完成后编排器仍会复核实际用量，超预算的子任务如实标
    #: ``failed/budget_exceeded``。
    budget_tokens: int | None = None
    #: 批次七十六：父轮次委派调用受不可信内容影响时，子任务/上下文按数据下派。
    parent_untrusted: bool = False
    #: 可变用量槽：runner（含默认 runner）在异常/取消前也能把已发生用量留在这里，
    #: 编排器据此把失败/取消子任务的 tokens/cost 如实落库（评审 F3）。
    usage_sink: dict[str, Any] = field(default_factory=dict)


ChildRunner = Callable[[SubagentRunSpec], Awaitable[ChildExecutionResult]]


@dataclass
class OrchestrationResult:
    parent_run_id: str
    outcome: str  # completed / partial / failed / cancelled
    children: list[dict[str, Any]] = field(default_factory=list)
    budget_exhausted: bool = False
    depth: int = 0
    fanout: int = 0
    failures: list[str] = field(default_factory=list)

    @property
    def summaries(self) -> dict[str, str]:
        return {
            str(item.get("child_task_id")): str(item.get("summary") or "")
            for item in self.children
            if item.get("status") == "completed"
        }


# ── Parsing / validation ──────────────────────────────────────────────────


def _require_str(value: Any, label: str, *, max_len: int, allow_empty: bool = False) -> str:
    if not isinstance(value, str):
        raise MultiAgentValidationError(f"{label} 必须是字符串")
    text = value.strip()
    if not text and not allow_empty:
        raise MultiAgentValidationError(f"{label} 不能为空")
    if len(text) > max_len:
        raise MultiAgentValidationError(f"{label} 超过 {max_len} 字符上限")
    return text


def parse_role(raw: Any) -> SubagentRole:
    if not isinstance(raw, dict):
        raise MultiAgentValidationError("角色定义必须是对象")
    name = _require_str(raw.get("name"), "角色 name", max_len=64)
    if not _ROLE_NAME_RE.match(name):
        raise MultiAgentValidationError(f"角色名不合法: {name!r}")
    instructions = raw.get("instructions") or ""
    if not isinstance(instructions, str):
        raise MultiAgentValidationError(f"角色 {name} 的 instructions 必须是字符串")
    if len(instructions) > MAX_ROLE_INSTRUCTIONS:
        raise MultiAgentValidationError(f"角色 {name} 的 instructions 超过长度上限")
    raw_tools = raw.get("allowed_tools") or []
    if not isinstance(raw_tools, list) or not all(isinstance(t, str) for t in raw_tools):
        raise MultiAgentValidationError(f"角色 {name} 的 allowed_tools 必须是字符串数组")
    if len(raw_tools) > 32:
        raise MultiAgentValidationError(f"角色 {name} 的工具数超过 32 上限")
    tools = tuple(sorted({t.strip() for t in raw_tools if t.strip()}))
    model = raw.get("model")
    if model is not None:
        model = _require_str(model, f"角色 {name} 的 model", max_len=100)
    context_mode = raw.get("context_mode") or CONTEXT_ISOLATED
    if context_mode not in CONTEXT_MODES:
        raise MultiAgentValidationError(
            f"角色 {name} 的 context_mode 必须是 {'/'.join(CONTEXT_MODES)}"
        )
    return SubagentRole(
        name=name,
        instructions=instructions.strip(),
        allowed_tools=tools,
        model=model,
        context_mode=context_mode,
    )


def parse_roles(raw_roles: Any) -> tuple[SubagentRole, ...]:
    if not isinstance(raw_roles, list):
        raise MultiAgentValidationError("roles 必须是数组")
    if len(raw_roles) > MAX_ROLES:
        raise MultiAgentValidationError(f"角色数超过 {MAX_ROLES} 上限")
    roles: list[SubagentRole] = []
    seen: set[str] = set()
    for raw in raw_roles:
        role = parse_role(raw)
        if role.name in seen:
            raise MultiAgentValidationError(f"角色名重复: {role.name}")
        seen.add(role.name)
        roles.append(role)
    return tuple(roles)


def parse_task_nodes(raw_tasks: Any) -> tuple[SubagentTaskNode, ...]:
    if not isinstance(raw_tasks, list):
        raise MultiAgentValidationError("tasks 必须是数组")
    if not raw_tasks:
        raise MultiAgentValidationError("tasks 不能为空")
    if len(raw_tasks) > MAX_PLAN_NODES:
        raise MultiAgentValidationError(f"任务节点数超过 {MAX_PLAN_NODES} 上限")
    nodes: list[SubagentTaskNode] = []
    for raw in raw_tasks:
        if not isinstance(raw, dict):
            raise MultiAgentValidationError("每个任务节点必须是对象")
        node_id = _require_str(raw.get("id"), "任务 id", max_len=64)
        if not _NODE_ID_RE.match(node_id):
            raise MultiAgentValidationError(f"任务 id 不合法: {node_id!r}")
        task = _require_str(raw.get("task"), f"任务 {node_id} 的 task", max_len=MAX_TASK_TEXT)
        role = raw.get("role")
        if role is not None:
            role = _require_str(role, f"任务 {node_id} 的 role", max_len=64)
        depends_raw = raw.get("depends_on") or []
        if not isinstance(depends_raw, list) or not all(isinstance(d, str) for d in depends_raw):
            raise MultiAgentValidationError(f"任务 {node_id} 的 depends_on 必须是字符串数组")
        depends = tuple(dict.fromkeys(d.strip() for d in depends_raw if d.strip()))
        budget = raw.get("budget_tokens")
        if budget is not None:
            if isinstance(budget, bool) or not isinstance(budget, int) or budget <= 0:
                raise MultiAgentValidationError(f"任务 {node_id} 的 budget_tokens 必须是正整数")
        nodes.append(
            SubagentTaskNode(
                id=node_id,
                task=task,
                role=role,
                depends_on=depends,
                budget_tokens=budget,
            )
        )
    return tuple(nodes)


def plan_from_plain_tasks(
    tasks: Sequence[str], roles: Sequence[SubagentRole]
) -> tuple[SubagentTaskNode, ...]:
    """兼容旧 ``delegate_subtask(tasks=[str])`` + 新 ``roles`` 的简写。"""
    nodes: list[SubagentTaskNode] = []
    for index, task in enumerate(tasks):
        text = _require_str(task, f"任务 {index + 1}", max_len=MAX_TASK_TEXT)
        role_name = roles[index % len(roles)].name if roles else None
        nodes.append(SubagentTaskNode(id=f"task-{index + 1}", task=text, role=role_name))
    return tuple(nodes)


def build_plan(nodes: Sequence[SubagentTaskNode]) -> DagPlan:
    """DAG 校验 + 分层：无环、依赖存在、深度/扇出上限。"""
    if not nodes:
        raise MultiAgentValidationError("计划不能为空")
    if len(nodes) > MAX_PLAN_NODES:
        raise MultiAgentValidationError(f"任务节点数超过 {MAX_PLAN_NODES} 上限")
    by_id: dict[str, SubagentTaskNode] = {}
    issues: list[str] = []
    for node in nodes:
        if node.id in by_id:
            issues.append(f"任务 id 重复: {node.id}")
        by_id[node.id] = node
    for node in nodes:
        for dep in node.depends_on:
            if dep == node.id:
                issues.append(f"任务 {node.id} 不能依赖自身")
            elif dep not in by_id:
                issues.append(f"任务 {node.id} 依赖不存在的 {dep}")
    if issues:
        raise MultiAgentValidationError(issues)

    # Kahn 分层：level = 最长依赖链（根=0）。同时检测环。
    level: dict[str, int] = {}

    def _resolve(node_id: str, stack: frozenset[str]) -> int:
        if node_id in level:
            return level[node_id]
        if node_id in stack:
            raise MultiAgentValidationError(f"依赖存在环: {' -> '.join([*stack, node_id])}")
        node = by_id[node_id]
        if not node.depends_on:
            level[node_id] = 0
            return 0
        depth = max(_resolve(dep, stack | {node_id}) for dep in node.depends_on) + 1
        level[node_id] = depth
        return depth

    for node in nodes:
        _resolve(node.id, frozenset())

    depth = max(level.values()) + 1
    if depth > MAX_SUBAGENT_DEPTH:
        raise MultiAgentValidationError(f"依赖深度 {depth} 超过上限 {MAX_SUBAGENT_DEPTH}")
    buckets: dict[int, list[str]] = {}
    for node in nodes:
        buckets.setdefault(level[node.id], []).append(node.id)
    levels = tuple(tuple(buckets[index]) for index in sorted(buckets))
    fanout = max(len(group) for group in levels)
    if fanout > MAX_SUBAGENT_FANOUT:
        raise MultiAgentValidationError(f"并行扇出 {fanout} 超过上限 {MAX_SUBAGENT_FANOUT}")
    return DagPlan(nodes=tuple(nodes), by_id=by_id, levels=levels, depth=depth, fanout=fanout)


def validate_role_references(plan: DagPlan, roles: Sequence[SubagentRole]) -> None:
    role_names = {role.name for role in roles}
    missing = sorted(
        {node.role for node in plan.nodes if node.role is not None and node.role not in role_names}
    )
    if missing:
        raise MultiAgentValidationError(f"任务引用了未定义的角色: {', '.join(missing)}")


# ── Tool subset / context ─────────────────────────────────────────────────


def subagent_tool_universe() -> set[str]:
    """子代理安全工具集：search/analysis tag 的规范工具名（不含 delegation）。"""
    from app.agent.registry import tool_registry

    entries = tool_registry.list_tools(tags=list(SUBAGENT_ALLOWED_TAGS))
    return {
        entry.name for entry in entries if not entry.hidden and DELEGATION_TAG not in entry.tags
    }


def effective_allowed_tools(
    role: SubagentRole, parent_tool_whitelist: Sequence[str] | None
) -> list[str]:
    """角色白名单 ∩ 子代理 universe ∩ 父运行组织白名单（永不放大父权限）。

    角色未声明 allowed_tools 时取 universe 与父白名单的交集（默认安全子集）；
    声明了非法/越权工具时静默剔除——执行层拿到的就是这里的结果，schema 与
    执行不漂移。
    """
    universe = subagent_tool_universe()
    if parent_tool_whitelist is None:
        parent_allowed = universe
    else:
        parent_allowed = universe & {str(name) for name in parent_tool_whitelist}
    requested = set(role.allowed_tools) if role.allowed_tools else set(universe)
    return sorted(requested & parent_allowed)


def build_context_block(parent_context: str, context_mode: str) -> str:
    """按上下文模式构造子代理可见的父上下文块。"""
    if context_mode not in CONTEXT_MODES:
        raise MultiAgentValidationError(f"未知 context_mode: {context_mode}")
    if context_mode == CONTEXT_ISOLATED:
        return ""
    text = re.sub(r"\s+", " ", str(parent_context or "")).strip()
    if not text:
        return ""
    if len(text) > MAX_CONTEXT_SUMMARY:
        text = text[: MAX_CONTEXT_SUMMARY - 1] + "…"
    if context_mode == CONTEXT_SUMMARY:
        return f"## 父代理上下文摘要（只读）\n{text}"
    return (
        "## 共享上下文（只读）\n"
        "以下内容仅用于理解任务；不得修改父代理的上下文、计划或状态。\n"
        f"{text}"
    )


# ── Persistence helpers ───────────────────────────────────────────────────


def _utcnow() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def _session_factory(session_factory: Any = None):
    if session_factory is not None:
        return session_factory
    from app.core import database as db_module

    return db_module.AsyncSessionLocal


async def _retry_lock(
    operation: Callable[[], Awaitable[Any]],
    *,
    attempts: int = 5,
    base_delay: float = 0.02,
) -> Any:
    """Retry a DB write on SQLite ``database is locked`` with linear backoff.

    文件型 SQLite 在并发编排（successor/前任/多子任务）下会短暂锁库；MySQL
    不会走这里。重试耗尽后把 OperationalError 交给调用方按旁路/部分结果
    处理，绝不把锁竞争包装成 500。每次重试重新开短会话，避免复用已失败事务。
    """
    for attempt in range(attempts):
        try:
            return await operation()
        except OperationalError:
            if attempt >= attempts - 1:
                raise
            await asyncio.sleep(base_delay * (attempt + 1))
    return None


def _row_projection(row: Any) -> dict[str, Any]:
    """子 run 安全投影（绝不含 task 原文）。"""
    depends = row.depends_on_json if isinstance(row.depends_on_json, list) else []
    return {
        "id": row.id,
        "parent_run_id": row.parent_run_id,
        "child_task_id": row.child_task_id,
        "child_run_id": row.child_run_id,
        "role": row.role,
        "status": row.status,
        "context_mode": row.context_mode,
        "depth": row.depth,
        "depends_on": [str(dep) for dep in depends],
        "model": row.model,
        "tokens_in": row.tokens_in,
        "tokens_out": row.tokens_out,
        "total_tokens": (int(row.tokens_in or 0) + int(row.tokens_out or 0)),
        "cost_usd": row.cost_usd,
        "latency_ms": row.latency_ms,
        "error_type": row.error_type,
        "error_message": (mask_report_field(row.error_message) if row.error_message else None),
        "summary": row.result_summary,
        "started_at": row.started_at.isoformat() if row.started_at else None,
        "finished_at": row.finished_at.isoformat() if row.finished_at else None,
        "created_at": row.created_at.isoformat() if row.created_at else None,
    }


async def list_parent_subagent_rows(
    parent_run_id: str,
    *,
    organization_id: int | None = None,
    session_factory: Any = None,
) -> list[Any]:
    """读取父 run 的子任务行（org 过滤是纵深防御）。"""
    from app.models.multi_agent import AgentSubagentRun

    factory = _session_factory(session_factory)
    async with factory() as db:
        conditions = [AgentSubagentRun.parent_run_id == parent_run_id]
        if organization_id is not None:
            conditions.append(AgentSubagentRun.organization_id == organization_id)
        rows = (
            (
                await db.execute(
                    select(AgentSubagentRun)
                    .where(*conditions)
                    .order_by(AgentSubagentRun.created_at, AgentSubagentRun.id)
                )
            )
            .scalars()
            .all()
        )
        return list(rows)


def project_subagent_row(row: Any) -> dict[str, Any]:
    """单行安全投影（公共入口；与树投影同源）。"""
    return _row_projection(row)


def strip_subagent_summaries(nodes: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """递归移除结果摘要（trace/子代理列表不返回答案内容）。"""
    cleaned: list[dict[str, Any]] = []
    for node in nodes:
        item = dict(node)
        item.pop("summary", None)
        children = item.get("children")
        if isinstance(children, list):
            item["children"] = strip_subagent_summaries(children)
        cleaned.append(item)
    return cleaned


def project_subagent_tree(rows: Sequence[Any]) -> list[dict[str, Any]]:
    """按依赖关系投影成树：根节点带 children（按 depth 排序的扁平 + 嵌套）。

    前端需要「子代理树」：每个节点返回自身字段与被依赖者；同时保留扁平
    ``subagents`` 列表，便于表格/成本汇总。循环/缺失依赖被安全忽略。
    """
    projections = [_row_projection(row) for row in rows]
    by_id = {str(item["child_task_id"]): item for item in projections}
    for item in projections:
        item["children"] = []
    roots: list[dict[str, Any]] = []
    for item in projections:
        deps = [by_id[dep] for dep in item["depends_on"] if dep in by_id]
        if deps:
            deps[0]["children"].append(item)
        else:
            roots.append(item)
    return roots


# ── Orchestrator ──────────────────────────────────────────────────────────


class MultiAgentOrchestrator:
    """持久化 DAG 执行器。"""

    def __init__(
        self,
        *,
        parent_run_id: str,
        organization_id: int,
        user_id: int | None,
        client: Any = None,
        session_factory: Any = None,
        runner: ChildRunner | None = None,
        parent_tool_whitelist: Sequence[str] | None = None,
        internal_system_task: bool = False,
        session_id: str | None = None,
        workspace_access: str = "none",
        budget_tokens: int = 0,
        failure_policy: str = FAILURE_CONTINUE,
        cancel_check: Callable[[], Awaitable[bool]] | None = None,
        parent_context: str = "",
        default_model: str | None = None,
        parent_untrusted: bool = False,
        audit_enabled: bool = True,
        request_audit: Any = None,
    ):
        if not parent_run_id:
            raise MultiAgentValidationError("缺少 parent_run_id，无法持久化子任务")
        if organization_id is None:
            raise MultiAgentValidationError("缺少 organization_id，拒绝无组织派发")
        if failure_policy not in FAILURE_POLICIES:
            raise MultiAgentValidationError(f"failure_policy 必须是 {'/'.join(FAILURE_POLICIES)}")
        if budget_tokens < 0:
            raise MultiAgentValidationError("budget_tokens 不能为负")
        self.parent_run_id = parent_run_id
        self.organization_id = int(organization_id)
        self.owner_id = f"subagent:{uuid.uuid4().hex}"
        self.user_id = user_id
        self.client = client
        self._session_factory = session_factory
        self._runner = runner or self._default_runner
        self.parent_tool_whitelist = parent_tool_whitelist
        self.internal_system_task = internal_system_task
        self.session_id = session_id
        self.workspace_access = workspace_access
        self.budget_tokens = int(budget_tokens or 0)
        self.failure_policy = failure_policy
        self.cancel_check = cancel_check
        self.parent_context = parent_context or ""
        self.parent_untrusted = bool(parent_untrusted)
        self.default_model = default_model
        self.audit_enabled = audit_enabled
        self.request_audit = request_audit
        self._used_tokens = 0
        self._reserved_tokens = 0
        self._budget_lock = asyncio.Lock()
        self._running_children: set[int] = set()
        self._summaries: dict[str, str] = {}
        self._status_by_id: dict[str, str] = {}
        self._roles_by_name: dict[str, SubagentRole] = {}
        self._reused_ids: set[str] = set()
        self._depth_by_id: dict[str, int] = {}
        self._current_plan: DagPlan | None = None

    # ── public API ────────────────────────────────────────────────────

    async def run(
        self,
        plan: DagPlan,
        roles: Sequence[SubagentRole],
    ) -> OrchestrationResult:
        self._roles_by_name = {role.name: role for role in roles}
        self._current_plan = plan
        self._depth_by_id = {
            node_id: level + 1
            for level, level_ids in enumerate(plan.levels)
            for node_id in level_ids
        }
        validate_role_references(plan, roles)
        # 批次八十 P1：先把完整 DAG 的全部节点持久化为 pending 行（含
        # role/model/context/budget 快照）。此前只有被领取的节点才有行：
        # 崩溃时从未领取的节点没有快照，恢复无法重建它们，甚至会把残缺
        # DAG 报告为 completed。现在每个节点的计划快照从第一毫秒就存在。
        await self._ensure_plan_rows(plan)
        existing = await self._load_existing()
        self._index_existing(existing)
        if self.budget_tokens > 0 and self._used_tokens >= self.budget_tokens:
            await self._audit("agent_subagent_team_budget_exhausted", {"used": self._used_tokens})
            raise MultiAgentBudgetExceededError(self._used_tokens, self.budget_tokens)

        await self._audit(
            "agent_subagent_team_started",
            {
                "nodes": len(plan.nodes),
                "depth": plan.depth,
                "fanout": plan.fanout,
                "budget_tokens": self.budget_tokens,
                "failure_policy": self.failure_policy,
            },
        )
        failures: list[str] = []
        budget_exhausted = False
        cancelled = False
        try:
            for level_ids in plan.levels:
                if await self._cancelled():
                    cancelled = True
                    break
                ready: list[SubagentTaskNode] = []
                for node_id in level_ids:
                    node = plan.by_id[node_id]
                    if node_id in self._reused_ids:
                        continue
                    if self._deps_blocked(node):
                        await self._skip_node(
                            node,
                            error_type="dependency_failed",
                            error_message="依赖子任务未成功完成",
                        )
                        continue
                    ready.append(node)
                if not ready:
                    continue
                if self.budget_tokens > 0 and self._used_tokens >= self.budget_tokens:
                    budget_exhausted = True
                    for node in ready:
                        await self._skip_node(
                            node,
                            error_type="budget_exceeded",
                            error_message="子任务共享 token 预算已用尽",
                        )
                    budget_exhausted = True
                    break
                level_failures = await self._run_level(ready)
                failures.extend(level_failures)
                if level_failures and self.failure_policy == FAILURE_FAIL:
                    for node in plan.nodes:
                        if self._status_by_id.get(node.id) in ("pending", None):
                            if node.id not in self._reused_ids:
                                await self._skip_node(
                                    node,
                                    error_type="aborted",
                                    error_message="其他子任务失败，按 failure_policy=fail 停止",
                                )
                    await self._propagate_parent_failure(level_failures)
                    raise MultiAgentChildFailedError(level_failures)
                if self.budget_tokens > 0 and self._used_tokens >= self.budget_tokens:
                    budget_exhausted = True
                    remaining = [
                        node
                        for node in plan.nodes
                        if self._status_by_id.get(node.id) in ("pending", None)
                        and node.id not in self._reused_ids
                        and node.id not in {n.id for n in ready}
                    ]
                    for node in remaining:
                        await self._skip_node(
                            node,
                            error_type="budget_exceeded",
                            error_message="子任务共享 token 预算已用尽",
                        )
                    break
        except MultiAgentChildFailedError:
            cancelled = False
            await self._audit(
                "agent_subagent_team_failed",
                {"failed": failures, "used_tokens": self._used_tokens},
            )
            raise
        except MultiAgentCancelledError:
            cancelled = True
            await self._mark_running_cancelled("父 run 已取消，子任务取消传播")
            # 未开始的节点同样如实 cancelled（不留 pending 假象）。
            for node in plan.nodes:
                if node.id in self._reused_ids:
                    continue
                if self._status_by_id.get(node.id) in ("pending", None):
                    await self._cancel_unstarted_node(node, "父 run 已取消")
            await self._audit("agent_subagent_cancelled", {"used_tokens": self._used_tokens})
            raise
        except asyncio.CancelledError:
            await self._mark_running_cancelled("父请求被中断，子任务取消传播")
            await self._audit("agent_subagent_cancelled", {"used_tokens": self._used_tokens})
            raise
        except Exception as exc:  # noqa: BLE001 — 编排失败如实标记，不吞掉
            await self._mark_running_cancelled(f"编排异常: {type(exc).__name__}")
            await self._audit(
                "agent_subagent_team_failed",
                {"error_type": type(exc).__name__, "used_tokens": self._used_tokens},
            )
            raise

        if budget_exhausted:
            # 预算耗尽后所有未执行节点如实 skipped（含后续层），不伪造完成。
            for node in plan.nodes:
                if node.id in self._reused_ids:
                    continue
                if self._status_by_id.get(node.id) in ("pending", None):
                    await self._skip_node(
                        node,
                        error_type="budget_exceeded",
                        error_message="子任务共享 token 预算已用尽",
                    )
        if cancelled:
            # 未执行节点如实 cancelled，不留 pending 假象。
            for node in plan.nodes:
                if self._status_by_id.get(node.id) in ("pending", None):
                    if node.id not in self._reused_ids:
                        await self._cancel_unstarted_node(node, "父 run 已取消")
                        self._status_by_id[node.id] = "cancelled"
            await self._audit("agent_subagent_cancelled", {"used_tokens": self._used_tokens})
            raise MultiAgentCancelledError("父 run 已取消")

        rows = await self._load_existing()
        # 批次八十 P1：outcome 必须对**完整计划**求值。此前只看已存在行，
        # 从未领取（无行）的节点不影响结果，残缺 DAG 会被报告为 completed。
        terminal = frozenset(TERMINAL_STATUSES)
        incomplete = [
            node.id for node in plan.nodes if self._status_by_id.get(node.id) not in terminal
        ]
        outcome = "partial" if failures or incomplete else "completed"
        if incomplete:
            logger.warning(
                "多 Agent 计划未完整收敛（parent=%s）：未终态节点 %s",
                self.parent_run_id,
                ", ".join(sorted(incomplete)[:10]),
            )
        await self._audit(
            "agent_subagent_team_completed",
            {
                "outcome": outcome,
                "failures": failures,
                "incomplete": incomplete,
                "used_tokens": self._used_tokens,
                "budget_exhausted": budget_exhausted,
            },
        )
        return OrchestrationResult(
            parent_run_id=self.parent_run_id,
            outcome=outcome,
            children=[_row_projection(row) for row in rows],
            budget_exhausted=budget_exhausted,
            depth=plan.depth,
            fanout=plan.fanout,
            failures=failures,
        )

    async def recover(
        self,
        nodes: Sequence[SubagentTaskNode],
        roles: Sequence[SubagentRole],
    ) -> OrchestrationResult:
        """从持久行恢复：completed 复用、pending/running 重跑。

        ``nodes``/``roles`` 由持久行快照（``depends_on_json`` / ``role_json``）
        重建，因此崩溃后不需要重新向 LLM 要计划。
        """
        plan = build_plan(nodes)
        return await self.run(plan, roles)

    @staticmethod
    def roles_from_rows(rows: Sequence[Any]) -> list[SubagentRole]:
        roles: dict[str, SubagentRole] = {}
        for row in rows:
            name = row.role or "default"
            if name in roles:
                continue
            raw = row.role_json if isinstance(row.role_json, dict) else {}
            try:
                roles[name] = parse_role({**raw, "name": name})
            except MultiAgentValidationError:
                roles[name] = SubagentRole(name=name)
        return list(roles.values())

    # ── level execution ───────────────────────────────────────────────

    async def _run_level(self, nodes: Sequence[SubagentTaskNode]) -> list[str]:
        semaphore = asyncio.Semaphore(MAX_PARALLEL_CHILDREN)
        failures: list[str] = []
        # 共享可变状态（受 _budget_lock 保护）：保证同层混合 bounded + unbounded 时，
        # 无显式预算节点不会吃掉显式预算兄弟的预留池；多个 unbounded 节点公平平分剩余。
        level_state: dict[str, int] = {
            "remaining_unbounded": sum(1 for n in nodes if n.budget_tokens is None),
            "remaining_bounded_sum": sum(
                max(0, int(n.budget_tokens)) for n in nodes if n.budget_tokens is not None
            ),
        }

        async def _guarded(node: SubagentTaskNode) -> None:
            async with semaphore:
                try:
                    await self._execute_node(node, level_state=level_state)
                except _ChildNodeFailure as exc:
                    failures.append(exc.node_id)

        tasks = {asyncio.create_task(_guarded(node)) for node in nodes}
        pending = set(tasks)
        while pending:
            done, pending = await asyncio.wait(
                pending, timeout=0.25, return_when=asyncio.FIRST_COMPLETED
            )
            for task in done:
                if task.cancelled():
                    for leftover in pending:
                        leftover.cancel()
                    await asyncio.gather(*pending, return_exceptions=True)
                    raise asyncio.CancelledError()
                exc = task.exception()
                if exc is not None:
                    for leftover in pending:
                        leftover.cancel()
                    await asyncio.gather(*pending, return_exceptions=True)
                    raise exc
            if await self._cancelled():
                for leftover in pending:
                    leftover.cancel()
                await asyncio.gather(*pending, return_exceptions=True)
                raise MultiAgentCancelledError()
        return failures

    async def _try_reserve_budget(
        self,
        node: SubagentTaskNode,
        *,
        level_state: dict[str, int] | None = None,
    ) -> tuple[bool, int | None, int]:
        """原子预扣共享预算。返回 ``(allowed, effective_budget, reserved_tokens)``。"""
        async with self._budget_lock:
            if node.budget_tokens is not None and int(node.budget_tokens) <= 0:
                return False, 0, 0
            if node.budget_tokens is not None and level_state is not None:
                level_state["remaining_bounded_sum"] = max(
                    0, level_state["remaining_bounded_sum"] - max(0, int(node.budget_tokens))
                )
            slots = 1
            reserved_for_bounded = 0
            if node.budget_tokens is None and level_state is not None:
                slots = max(1, level_state["remaining_unbounded"])
                level_state["remaining_unbounded"] = max(0, level_state["remaining_unbounded"] - 1)
                reserved_for_bounded = max(0, level_state["remaining_bounded_sum"])
            if self.budget_tokens <= 0:
                cap = int(node.budget_tokens) if node.budget_tokens is not None else None
                return True, cap, 0
            available = self.budget_tokens - self._used_tokens - self._reserved_tokens
            if available <= 0:
                return False, 0, 0
            if node.budget_tokens is not None:
                cap = min(int(node.budget_tokens), available)
                if cap <= 0:
                    return False, 0, 0
            else:
                unbounded_pool = max(0, available - reserved_for_bounded)
                if unbounded_pool <= 0:
                    return False, 0, 0
                cap = min(unbounded_pool, max(1, unbounded_pool // slots))
            self._reserved_tokens += cap
            return True, cap, cap

    async def _settle_budget(self, reserved: int, actual_tokens: int) -> None:
        """原子释放预扣额度并计入实际消耗（未用完部分自动归还后续层）。"""
        async with self._budget_lock:
            self._reserved_tokens = max(0, self._reserved_tokens - max(0, reserved))
            self._used_tokens += max(0, actual_tokens)

    async def _execute_node(
        self,
        node: SubagentTaskNode,
        *,
        level_state: dict[str, int] | None = None,
    ) -> None:
        if await self._cancelled():
            await self._cancel_unstarted_node(node, "父 run 已取消")
            raise MultiAgentCancelledError()
        allowed, effective_budget, reserved = await self._try_reserve_budget(
            node, level_state=level_state
        )
        if not allowed:
            err_msg = (
                "节点 token 预算为 0，已跳过"
                if node.budget_tokens is not None and int(node.budget_tokens) <= 0
                else "子任务共享 token 预算已用尽"
            )
            await self._skip_node(
                node,
                error_type="budget_exceeded",
                error_message=err_msg,
            )
            return
        budget_settled = False
        spent_tokens = 0
        row: Any | None = None
        try:
            role = self._resolve_role(node)
            row = await self._upsert_running(node, role)
            if row is None:
                # 另一个执行者持有活跃租约：不重复执行，也不篡改其状态。
                self._status_by_id[node.id] = "running"
                logger.info("子任务 %s 由其他执行者持有活跃租约，跳过", log_safe(node.id))
                return
            self._running_children.add(int(row.id))
            self._status_by_id[node.id] = "running"
            context_block = build_context_block(self.parent_context, role.context_mode)
            dep_block = self._dependency_block(node)
            if dep_block:
                context_block = f"{context_block}\n\n{dep_block}" if context_block else dep_block
            spec = SubagentRunSpec(
                parent_run_id=self.parent_run_id,
                child_task_id=node.id,
                child_run_id=str(row.child_run_id),
                organization_id=self.organization_id,
                user_id=self.user_id,
                role=role,
                task=node.task,
                context_block=context_block,
                allowed_tools=tuple(effective_allowed_tools(role, self.parent_tool_whitelist)),
                model=role.model or self.default_model,
                session_id=self.session_id,
                workspace_access=self.workspace_access,
                internal_system_task=self.internal_system_task,
                budget_tokens=effective_budget,
                parent_untrusted=self.parent_untrusted,
                usage_sink={},
            )
            started = time.perf_counter()
            heartbeat = asyncio.create_task(self._renew_lease(int(row.id)))
            try:
                try:
                    result = await self._runner(spec)
                except asyncio.CancelledError:
                    tokens_in, tokens_out, cost, model = self._usage_from_sink(
                        spec.usage_sink, spec.model
                    )
                    spent_tokens = max(0, tokens_in) + max(0, tokens_out)
                    cost = await self._record_child_usage(
                        row,
                        model=model,
                        tokens_in=tokens_in,
                        tokens_out=tokens_out,
                        cost_usd=cost,
                    )
                    latency_ms = int((time.perf_counter() - started) * 1000)
                    await self._mark_node_terminal(
                        node,
                        status="cancelled",
                        error_type="cancelled",
                        error_message="子任务被取消",
                        tokens_in=tokens_in,
                        tokens_out=tokens_out,
                        cost_usd=cost,
                        latency_ms=latency_ms,
                        model=model,
                    )
                    await self._settle_budget(reserved, spent_tokens)
                    budget_settled = True
                    self._status_by_id[node.id] = "cancelled"
                    raise
                except Exception as exc:  # noqa: BLE001 — 子任务失败按策略处理
                    message = mask_report_field(f"{type(exc).__name__}: {exc}")
                    tokens_in, tokens_out, cost, model = self._usage_from_sink(
                        spec.usage_sink, spec.model
                    )
                    spent_tokens = max(0, tokens_in) + max(0, tokens_out)
                    cost = await self._record_child_usage(
                        row,
                        model=model,
                        tokens_in=tokens_in,
                        tokens_out=tokens_out,
                        cost_usd=cost,
                    )
                    latency_ms = int((time.perf_counter() - started) * 1000)
                    await self._mark_node_terminal(
                        node,
                        status="failed",
                        error_type="child_error",
                        error_message=message,
                        tokens_in=tokens_in,
                        tokens_out=tokens_out,
                        cost_usd=cost,
                        latency_ms=latency_ms,
                        model=model,
                    )
                    await self._settle_budget(reserved, spent_tokens)
                    budget_settled = True
                    self._status_by_id[node.id] = "failed"
                    self._running_children.discard(int(row.id))
                    logger.warning("子任务 %s 失败: %s", log_safe(node.id), message)
                    raise _ChildNodeFailure(node.id) from exc
            finally:
                heartbeat.cancel()
                await asyncio.gather(heartbeat, return_exceptions=True)
                if node.id in self._status_by_id and self._status_by_id[node.id] == "running":
                    self._running_children.discard(int(row.id))

            spent_tokens = max(0, result.tokens_in) + max(0, result.tokens_out)
            if result.error:
                message = mask_report_field(result.error)
                cost = await self._record_child_usage(
                    row,
                    model=result.model or spec.model,
                    tokens_in=result.tokens_in,
                    tokens_out=result.tokens_out,
                    cost_usd=result.cost_usd,
                )
                await self._mark_node_terminal(
                    node,
                    status="failed",
                    error_type=result.error_type or "child_error",
                    error_message=message,
                    tokens_in=result.tokens_in,
                    tokens_out=result.tokens_out,
                    cost_usd=cost,
                    latency_ms=result.latency_ms,
                    model=result.model or spec.model,
                )
                self._status_by_id[node.id] = "failed"
                await self._settle_budget(reserved, spent_tokens)
                budget_settled = True
                raise _ChildNodeFailure(node.id)
            latency_ms = result.latency_ms or int((time.perf_counter() - started) * 1000)
            summary = (result.summary or "").strip()[:MAX_RESULT_SUMMARY]
            cost = await self._record_child_usage(
                row,
                model=result.model or spec.model,
                tokens_in=result.tokens_in,
                tokens_out=result.tokens_out,
                cost_usd=result.cost_usd,
            )
            actual_tokens = spent_tokens
            if effective_budget is not None and actual_tokens > effective_budget:
                # 批次八十 P1：per-node budget_tokens 此前只落库、从不执行。
                # 默认 runner 会把预算传给子 PER 循环；自定义 runner 忽略预算时，
                # 这里复核真实用量并如实失败（不把超预算结果伪装成成功）。
                message = f"子任务 token 用量 {actual_tokens} 超过预算 {effective_budget}"
                await self._mark_node_terminal(
                    node,
                    status="failed",
                    error_type="budget_exceeded",
                    error_message=message,
                    tokens_in=result.tokens_in,
                    tokens_out=result.tokens_out,
                    cost_usd=cost,
                    latency_ms=latency_ms,
                    model=result.model or spec.model,
                )
                self._status_by_id[node.id] = "failed"
                await self._settle_budget(reserved, actual_tokens)
                budget_settled = True
                self._running_children.discard(int(row.id))
                raise _ChildNodeFailure(node.id)
            await self._mark_node_terminal(
                node,
                status="completed",
                tokens_in=result.tokens_in,
                tokens_out=result.tokens_out,
                cost_usd=cost,
                latency_ms=latency_ms,
                model=result.model or spec.model,
                summary=summary,
            )
            self._status_by_id[node.id] = "completed"
            self._summaries[node.id] = summary
            await self._settle_budget(reserved, actual_tokens)
            budget_settled = True
            self._running_children.discard(int(row.id))
        finally:
            if not budget_settled:
                await self._settle_budget(reserved, spent_tokens)

    # ── storage ───────────────────────────────────────────────────────

    async def _load_existing(self) -> list[Any]:
        return await list_parent_subagent_rows(
            self.parent_run_id,
            organization_id=self.organization_id,
            session_factory=self._session_factory,
        )

    def _index_existing(self, rows: Sequence[Any]) -> None:
        for row in rows:
            status = str(row.status)
            self._status_by_id[str(row.child_task_id)] = status
            if status == "completed":
                self._reused_ids.add(str(row.child_task_id))
                self._summaries[str(row.child_task_id)] = str(row.result_summary or "")
            self._used_tokens += int(row.tokens_in or 0) + int(row.tokens_out or 0)

    async def _ensure_plan_rows(self, plan: DagPlan) -> None:
        """把完整计划的每个节点持久化为 pending 行（幂等）。

        行内保存 role_json / model / context_mode / depends_on_json /
        budget_tokens 快照。这样崩溃恢复（甚至从未领取过的节点）可以直接从
        ``agent_subagent_runs`` 重建完整 DAG，而不是只看到执行过的行。
        """
        from app.models.multi_agent import AgentSubagentRun

        factory = _session_factory(self._session_factory)
        now = _utcnow()
        async with factory() as db:
            existing = set(
                (
                    await db.execute(
                        select(AgentSubagentRun.child_task_id).where(
                            AgentSubagentRun.parent_run_id == self.parent_run_id,
                            AgentSubagentRun.organization_id == self.organization_id,
                        )
                    )
                )
                .scalars()
                .all()
            )
            missing = [node for node in plan.nodes if node.id not in existing]
            if not missing:
                return
            for node in missing:
                role = self._resolve_role(node)
                db.add(
                    AgentSubagentRun(
                        organization_id=self.organization_id,
                        parent_run_id=self.parent_run_id,
                        child_task_id=node.id,
                        child_run_id=uuid.uuid4().hex,
                        role=node.role,
                        role_json=role.to_dict(),
                        task=node.task,
                        status="pending",
                        context_mode=role.context_mode,
                        depth=self._depth_for(node),
                        depends_on_json=list(node.depends_on),
                        model=role.model or self.default_model,
                        budget_tokens=node.budget_tokens,
                        created_at=now,
                        updated_at=now,
                    )
                )
            try:
                await db.commit()
            except IntegrityError:
                # 并发启动/恢复已为同一 (parent, child) 插入行：下一轮读取复用。
                await db.rollback()
                logger.info(
                    "多 Agent 计划行并发插入（parent=%s），按既有行继续", self.parent_run_id
                )

    def _context_mode_for(self, node: SubagentTaskNode) -> str:
        role = self._roles_by_name.get(node.role or "default")
        return role.context_mode if role is not None else CONTEXT_ISOLATED

    def _resolve_role(self, node: SubagentTaskNode) -> SubagentRole:
        if node.role is None:
            return SubagentRole(name="default")
        role = self._roles_by_name.get(node.role)
        if role is None:
            raise MultiAgentValidationError(f"任务 {node.id} 引用了未定义的角色 {node.role}")
        return role

    def _effective_child_budget(self, node: SubagentTaskNode) -> int | None:
        """本子任务实际 token 预算：节点预算与共享预算剩余量的较小值。

        剩余量为 0 时严格返回 0（不再返回 ``max(1, 0)=1`` 导致超支）。
        ``budget_tokens=None`` 在父 run 有共享预算时受剩余量上限约束。
        """
        budget = node.budget_tokens
        if self.budget_tokens > 0:
            remaining = max(0, self.budget_tokens - self._used_tokens - self._reserved_tokens)
            if budget is None:
                return remaining
            return min(int(budget), remaining)
        if budget is None:
            return None
        return int(budget)

    def _deps_blocked(self, node: SubagentTaskNode) -> bool:
        return any(self._status_by_id.get(dep) != "completed" for dep in node.depends_on)

    def _dependency_block(self, node: SubagentTaskNode) -> str:
        if not node.depends_on:
            return ""
        lines = ["## 依赖子任务结果（只读）"]
        for dep in node.depends_on:
            summary = (self._summaries.get(dep) or "").strip()
            if len(summary) > MAX_DEP_RESULT:
                summary = summary[: MAX_DEP_RESULT - 1] + "…"
            lines.append(f"### {dep}\n{summary or '（无摘要）'}")
        return "\n".join(lines)

    async def _upsert_running(self, node: SubagentTaskNode, role: SubagentRole) -> Any | None:
        """领取子任务行（SQLite 写锁重试包装，见 _retry_lock）。"""
        try:
            return await _retry_lock(lambda: self._upsert_running_once(node, role))
        except OperationalError:
            logger.warning("子任务 %s 领取重试耗尽（SQLite 写锁），按未领取处理", node.id)
            return None

    async def _upsert_running_once(self, node: SubagentTaskNode, role: SubagentRole) -> Any | None:
        """领取子任务行：插入或 CAS 抢占租约。

        返回 None = 另一个执行者持有**活跃**租约（不得重复执行）。租约为空或
        已过期（崩溃残留/历史行）→ 重新领取；completed 行不会走到这里（复用）。
        """
        from app.models.multi_agent import AgentSubagentRun

        factory = _session_factory(self._session_factory)
        for _attempt in range(2):
            now = _utcnow()
            expires = now + timedelta(seconds=SUBAGENT_LEASE_TTL_SECONDS)
            async with factory() as db:
                row = (
                    await db.execute(
                        select(AgentSubagentRun).where(
                            AgentSubagentRun.parent_run_id == self.parent_run_id,
                            AgentSubagentRun.child_task_id == node.id,
                        )
                    )
                ).scalar_one_or_none()
                if row is None:
                    row = AgentSubagentRun(
                        organization_id=self.organization_id,
                        parent_run_id=self.parent_run_id,
                        child_task_id=node.id,
                        child_run_id=uuid.uuid4().hex,
                        role=node.role,
                        role_json=role.to_dict(),
                        task=node.task,
                        status="running",
                        context_mode=role.context_mode,
                        depth=self._depth_for(node),
                        depends_on_json=list(node.depends_on),
                        model=role.model or self.default_model,
                        budget_tokens=node.budget_tokens,
                        lease_owner=self.owner_id,
                        lease_expires_at=expires,
                        started_at=now,
                        created_at=now,
                        updated_at=now,
                    )
                    db.add(row)
                    try:
                        await db.commit()
                    except IntegrityError:
                        # 并发插入了同一 (parent, child)：回滚后下一轮 CAS 抢占。
                        await db.rollback()
                        continue
                    await db.refresh(row)
                    return row
                claimed = await db.execute(
                    update(AgentSubagentRun)
                    .where(
                        AgentSubagentRun.id == row.id,
                        # completed 永不重跑（并发窗口内刚完成的行也要挡住）。
                        AgentSubagentRun.status != "completed",
                        or_(
                            AgentSubagentRun.lease_owner.is_(None),
                            AgentSubagentRun.lease_expires_at.is_(None),
                            AgentSubagentRun.lease_expires_at <= now,
                            AgentSubagentRun.lease_owner == self.owner_id,
                        ),
                    )
                    .values(
                        organization_id=self.organization_id,
                        role=node.role,
                        role_json=role.to_dict(),
                        task=node.task,
                        status="running",
                        context_mode=role.context_mode,
                        depth=self._depth_for(node),
                        depends_on_json=list(node.depends_on),
                        model=role.model or self.default_model,
                        budget_tokens=node.budget_tokens,
                        error_type=None,
                        error_message=None,
                        started_at=now,
                        finished_at=None,
                        lease_owner=self.owner_id,
                        lease_expires_at=expires,
                        updated_at=now,
                    )
                )
                await db.commit()
                if not claimed.rowcount:
                    return None
                await db.refresh(row)
                return row
        return None

    async def _renew_lease(self, row_id: int) -> None:
        """持有期间续期租约；丢失所有权（rowcount=0）即停止续期。"""
        from app.models.multi_agent import AgentSubagentRun

        factory = _session_factory(self._session_factory)
        while True:
            await asyncio.sleep(SUBAGENT_LEASE_HEARTBEAT_SECONDS)
            now = _utcnow()
            try:
                async with factory() as db:
                    renewed = await db.execute(
                        update(AgentSubagentRun)
                        .where(
                            AgentSubagentRun.id == row_id,
                            AgentSubagentRun.lease_owner == self.owner_id,
                        )
                        .values(
                            lease_expires_at=now + timedelta(seconds=SUBAGENT_LEASE_TTL_SECONDS),
                            updated_at=now,
                        )
                    )
                    await db.commit()
                    if not renewed.rowcount:
                        return
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 — 续期抖动下轮再试
                logger.warning("子任务租约续期失败（下轮重试）")

    def _usage_from_sink(
        self, sink: Any, fallback_model: str | None
    ) -> tuple[int, int, float, str | None]:
        """从 runner 的用量槽提取已发生 tokens/cost/model（异常/取消路径）。"""
        usage = sink.get("usage_by_model") if isinstance(sink, dict) else None
        tokens_in = tokens_out = 0
        cost = 0.0
        best = -1
        model = fallback_model
        if isinstance(usage, dict):
            for model_name, counts in usage.items():
                try:
                    nin, nout = int(counts[0]), int(counts[1])
                except (TypeError, ValueError, IndexError):
                    continue
                nin, nout = max(0, nin), max(0, nout)
                tokens_in += nin
                tokens_out += nout
                try:
                    from app.api.v1.endpoints.token_usage import _estimate_cost

                    cost += float(_estimate_cost(str(model_name), nin, nout))
                except Exception:  # noqa: BLE001 — 成本估算失败不伪造金额
                    pass
                if nin + nout > best:
                    best = nin + nout
                    model = str(model_name)
        return tokens_in, tokens_out, round(cost, 6), model

    def _depth_for(self, node: SubagentTaskNode) -> int:
        # 层级由 build_plan 的最长依赖链给出（根=1）；plan 已在入口校验过上界。
        return self._depth_by_id.get(node.id, 1)

    async def _mark_node_terminal(
        self,
        node: SubagentTaskNode,
        *,
        status: str,
        summary: str | None = None,
        tokens_in: int | None = None,
        tokens_out: int | None = None,
        cost_usd: float | None = None,
        latency_ms: int | None = None,
        model: str | None = None,
        error_type: str | None = None,
        error_message: str | None = None,
    ) -> None:
        """终态写入（SQLite 写锁重试包装；语义见 _mark_node_terminal_once）。"""
        try:
            await _retry_lock(
                lambda: self._mark_node_terminal_once(
                    node,
                    status=status,
                    summary=summary,
                    tokens_in=tokens_in,
                    tokens_out=tokens_out,
                    cost_usd=cost_usd,
                    latency_ms=latency_ms,
                    model=model,
                    error_type=error_type,
                    error_message=error_message,
                )
            )
        except OperationalError:
            logger.warning("子任务 %s 终态写入重试耗尽（SQLite 写锁）", node.id)

    async def _mark_node_terminal_once(
        self,
        node: SubagentTaskNode,
        *,
        status: str,
        summary: str | None = None,
        tokens_in: int | None = None,
        tokens_out: int | None = None,
        cost_usd: float | None = None,
        latency_ms: int | None = None,
        model: str | None = None,
        error_type: str | None = None,
        error_message: str | None = None,
    ) -> None:
        """写入子任务终态（批次八十：租约围栏 + 终态 CAS）。

        契约：
        - 只有当前执行者实际持有/成功领取租约时才能写终态；
          ``lease_owner=None`` 不是「无主可写」，completed 行释放租约后
          迟到写者不得覆盖；
        - 已终态行一律拒绝改写（``status NOT IN terminal`` 条件 UPDATE）；
        - 缺失的计划行以当前 owner 领取后补写，并补齐 role/model/context/
          budget/depends_on 快照（skipped 行恢复不丢工具面）。
        """
        from app.models.multi_agent import AgentSubagentRun

        factory = _session_factory(self._session_factory)
        role = self._resolve_role(node)
        now = _utcnow()
        for _attempt in range(2):
            async with factory() as db:
                row = (
                    await db.execute(
                        select(AgentSubagentRun).where(
                            AgentSubagentRun.parent_run_id == self.parent_run_id,
                            AgentSubagentRun.child_task_id == node.id,
                        )
                    )
                ).scalar_one_or_none()
                if row is None:
                    # 兼容批次八十前的旧运行：计划行不存在时以本执行者身份
                    # 插入 pending 行；唯一约束竞争由下一轮读取处理。
                    row = AgentSubagentRun(
                        organization_id=self.organization_id,
                        parent_run_id=self.parent_run_id,
                        child_task_id=node.id,
                        child_run_id=uuid.uuid4().hex,
                        role=node.role,
                        role_json=role.to_dict(),
                        task=node.task,
                        status="pending",
                        context_mode=role.context_mode,
                        depth=self._depth_for(node),
                        depends_on_json=list(node.depends_on),
                        model=role.model or self.default_model,
                        budget_tokens=node.budget_tokens,
                        lease_owner=self.owner_id,
                        lease_expires_at=now + timedelta(seconds=SUBAGENT_LEASE_TTL_SECONDS),
                        created_at=now,
                        updated_at=now,
                    )
                    db.add(row)
                    try:
                        await db.flush()
                    except IntegrityError:
                        await db.rollback()
                        continue
                current_status = str(row.status)
                if current_status in TERMINAL_STATUSES:
                    await db.rollback()
                    logger.info(
                        "子任务 %s 已终态（%s），拒绝迟到的 %s 写入",
                        node.id,
                        current_status,
                        status,
                    )
                    return
                # 批次八十复审：终态写入**只**依赖下方条件 UPDATE 的
                # ``lease_owner == self.owner_id`` 围栏。这里刻意不做「None/
                # 过期租约自动领取」：领取是恢复/跳过路径显式动作
                # （``_claim_node_row``），终态函数本身绝不把无主行写成终态。
                values: dict[str, Any] = {
                    "status": status,
                    "updated_at": now,
                    "finished_at": now if status in TERMINAL_STATUSES else None,
                    # 终态释放租约；下一轮恢复按 status/完成后复用判断。
                    "lease_owner": None,
                    "lease_expires_at": None,
                }
                # 快照补齐：旧行/跳过行不得因为缺 role_json 而在恢复时回退到
                # 默认角色（默认角色工具面可能更宽）。
                if not row.role_json:
                    values["role_json"] = role.to_dict()
                if not row.role:
                    values["role"] = node.role
                if not row.model:
                    values["model"] = role.model or self.default_model
                if row.budget_tokens is None:
                    values["budget_tokens"] = node.budget_tokens
                if not row.depends_on_json:
                    values["depends_on_json"] = list(node.depends_on)
                if not row.context_mode:
                    values["context_mode"] = role.context_mode
                if summary is not None:
                    values["result_summary"] = summary
                if tokens_in is not None:
                    values["tokens_in"] = int(tokens_in)
                if tokens_out is not None:
                    values["tokens_out"] = int(tokens_out)
                if cost_usd is not None:
                    values["cost_usd"] = round(float(cost_usd), 6)
                if latency_ms is not None:
                    values["latency_ms"] = int(latency_ms)
                if model is not None:
                    values["model"] = model
                if error_type is not None:
                    values["error_type"] = error_type
                if error_message is not None:
                    values["error_message"] = error_message[:MAX_RESULT_SUMMARY]
                written = await db.execute(
                    update(AgentSubagentRun)
                    .where(
                        AgentSubagentRun.id == row.id,
                        # 终态围栏：只允许持有具体租约的执行者写，且不得覆盖
                        # 已终态行（并发完成/取消的最后防线）。
                        AgentSubagentRun.lease_owner == self.owner_id,
                        AgentSubagentRun.status.not_in(TERMINAL_STATUSES),
                    )
                    .values(**values)
                )
                await db.commit()
                if not written.rowcount:
                    logger.info(
                        "子任务 %s 终态写入被围栏拒绝（并发完成或租约转移），丢弃 %s",
                        node.id,
                        status,
                    )
                    return
            self._status_by_id[node.id] = status
            return
        logger.warning("子任务 %s 终态写入失败（计划行竞争），保留既有状态", node.id)

    async def _claim_node_row(self, node: SubagentTaskNode) -> bool:
        """领取租约（带 SQLite 写锁重试）。

        batch74 并发用例在文件型 SQLite 上偶发 ``database is locked``：
        successor 与前任同时写同一行时，重试退避而不是把编排打成 500。
        """
        try:
            return bool(await _retry_lock(lambda: self._claim_node_row_once(node)))
        except OperationalError:
            logger.warning("子任务 %s 租约领取重试耗尽（SQLite 写锁）", node.id)
            return False

    async def _claim_node_row_once(self, node: SubagentTaskNode) -> bool:
        """为**终态写入**显式领取无主/过期租约（skip/cancel 路径专用）。

        与 ``_mark_node_terminal`` 分离：终态函数只接受已经由本执行者持有的
        具体租约；恢复/跳过未领取节点时先走这里 CAS 领取（None、过期或本
        owner 可领；其他 owner 的活跃租约不可抢），再写终态。
        """
        from app.models.multi_agent import AgentSubagentRun

        factory = _session_factory(self._session_factory)
        role = self._resolve_role(node)
        now = _utcnow()
        expires = now + timedelta(seconds=SUBAGENT_LEASE_TTL_SECONDS)
        for _attempt in range(2):
            async with factory() as db:
                row = (
                    await db.execute(
                        select(AgentSubagentRun).where(
                            AgentSubagentRun.parent_run_id == self.parent_run_id,
                            AgentSubagentRun.child_task_id == node.id,
                        )
                    )
                ).scalar_one_or_none()
                if row is None:
                    db.add(
                        AgentSubagentRun(
                            organization_id=self.organization_id,
                            parent_run_id=self.parent_run_id,
                            child_task_id=node.id,
                            child_run_id=uuid.uuid4().hex,
                            role=node.role,
                            role_json=role.to_dict(),
                            task=node.task,
                            status="pending",
                            context_mode=role.context_mode,
                            depth=self._depth_for(node),
                            depends_on_json=list(node.depends_on),
                            model=role.model or self.default_model,
                            budget_tokens=node.budget_tokens,
                            lease_owner=self.owner_id,
                            lease_expires_at=expires,
                            created_at=now,
                            updated_at=now,
                        )
                    )
                    try:
                        await db.commit()
                    except IntegrityError:
                        await db.rollback()
                        continue
                    return True
                if str(row.status) in TERMINAL_STATUSES:
                    await db.rollback()
                    return False
                claimed = await db.execute(
                    update(AgentSubagentRun)
                    .where(
                        AgentSubagentRun.id == row.id,
                        AgentSubagentRun.status.not_in(TERMINAL_STATUSES),
                        or_(
                            AgentSubagentRun.lease_owner == self.owner_id,
                            AgentSubagentRun.lease_owner.is_(None),
                            AgentSubagentRun.lease_expires_at.is_(None),
                            AgentSubagentRun.lease_expires_at <= now,
                        ),
                    )
                    .values(
                        lease_owner=self.owner_id,
                        lease_expires_at=expires,
                        updated_at=now,
                    )
                )
                await db.commit()
                return bool(claimed.rowcount)
        return False

    async def _cancel_unstarted_node(self, node: SubagentTaskNode, message: str) -> None:
        """领取并取消一个尚未执行的节点（租约被他人持有时不改写）。"""
        if not await self._claim_node_row(node):
            logger.info("子任务 %s 租约由其他执行者持有，跳过取消终态写入", node.id)
            return
        await self._mark_node_terminal(
            node,
            status="cancelled",
            error_type="cancelled",
            error_message=message,
        )

    async def _skip_node(
        self,
        node: SubagentTaskNode,
        *,
        error_type: str,
        error_message: str,
    ) -> None:
        if node.id in self._reused_ids:
            return
        if not await self._claim_node_row(node):
            logger.info("子任务 %s 租约由其他执行者持有，跳过 skipped 终态写入", node.id)
            return
        await self._mark_node_terminal(
            node,
            status="skipped",
            error_type=error_type,
            error_message=error_message,
        )

    async def _mark_running_cancelled(self, message: str) -> None:
        if not self._running_children:
            return
        from app.models.multi_agent import AgentSubagentRun

        factory = _session_factory(self._session_factory)
        now = _utcnow()
        try:
            async with factory() as db:
                rows = (
                    (
                        await db.execute(
                            select(AgentSubagentRun).where(
                                AgentSubagentRun.id.in_(list(self._running_children)),
                                AgentSubagentRun.lease_owner == self.owner_id,
                            )
                        )
                    )
                    .scalars()
                    .all()
                )
                for row in rows:
                    row.status = "cancelled"
                    row.error_type = "cancelled"
                    row.error_message = message[:200]
                    row.finished_at = now
                    row.lease_owner = None
                    row.lease_expires_at = None
                    row.updated_at = now
                    self._status_by_id[str(row.child_task_id)] = "cancelled"
                await db.commit()
        except Exception:  # noqa: BLE001 — 取消落库失败不掩盖原始取消
            logger.warning("子任务取消状态落库失败（不影响取消语义）")
        finally:
            self._running_children.clear()

    async def _record_child_usage(
        self,
        row: Any,
        *,
        model: str | None,
        tokens_in: int,
        tokens_out: int,
        cost_usd: float,
    ) -> float:
        """子任务用量记账：归到父 run（parent_run_id）+ 独立 child_run_id 维度。

        写 ``token_usage_records`` 时 ``task_id=parent_run_id``——父 run 的既有
        收尾聚合（``refresh_task_usage``）因此天然包含子任务；``request_id`` /
        ``feature`` 带 ``child_run_id``，支持逐子任务追溯。每行只写一次，
        不会与旧 ``_record_subagent_usage``（无 task_id 的父外部路径）重复。
        """
        tokens_in = max(0, int(tokens_in or 0))
        tokens_out = max(0, int(tokens_out or 0))
        estimated = max(0.0, float(cost_usd or 0.0))
        if tokens_in <= 0 and tokens_out <= 0:
            return round(estimated, 6)
        model_name = str(model or "unknown")
        if estimated <= 0:
            try:
                from app.api.v1.endpoints.token_usage import _estimate_cost

                estimated = float(_estimate_cost(model_name, tokens_in, tokens_out))
            except Exception:  # noqa: BLE001 — 成本估算失败不伪造金额
                estimated = 0.0
        child_run_id = str(getattr(row, "child_run_id", "") or "")
        if not self.user_id:
            # 无 viewer 的内部任务没有可归属用户，如实跳过（不写 user_id=0 假记录）。
            return round(estimated, 6)

        async def _write_usage_once() -> None:
            from app.models.token_usage import TokenUsageRecord

            factory = _session_factory(self._session_factory)
            async with factory() as db:
                db.add(
                    TokenUsageRecord(
                        user_id=int(self.user_id),
                        organization_id=self.organization_id,
                        model=model_name,
                        source="subagent",
                        input_tokens=tokens_in,
                        output_tokens=tokens_out,
                        cost_usd=round(estimated, 6),
                        task_id=self.parent_run_id,
                        request_id=child_run_id or None,
                        feature=(f"subagent:{child_run_id}"[:64] if child_run_id else "subagent"),
                    )
                )
                await db.commit()

        try:
            await _retry_lock(_write_usage_once)
            try:
                from app.services.organization_settings_service import apply_usage_delta

                apply_usage_delta(
                    self.organization_id,
                    tokens=tokens_in + tokens_out,
                    cost_usd=round(estimated, 6),
                )
            except Exception:  # noqa: BLE001 — 预算快照缓存更新是旁路
                pass
        except OperationalError:
            logger.warning("子任务 token 记账遇到 SQLite 写锁（重试耗尽）")
        except Exception:  # noqa: BLE001 — 记账是旁路，绝不反噬编排
            logger.warning("子任务 token 记账失败（不影响结果）")
        return round(estimated, 6)

    async def _propagate_parent_failure(self, failed_ids: Sequence[str]) -> None:
        """失败传播：父 run 行记录 subagent_failed（不改状态机状态）。

        状态机（PENDING/RUNNING/终态）由 loop/service 拥有；编排层只写可观测的
        错误归因，避免与并发取消/收尾竞争。父行不存在（裸工具调用/测试）→ no-op。
        """
        from app.models.agent_task import AgentTask

        factory = _session_factory(self._session_factory)
        try:
            async with factory() as db:
                task = (
                    await db.execute(
                        select(AgentTask).where(
                            AgentTask.id == self.parent_run_id,
                            AgentTask.organization_id == self.organization_id,
                        )
                    )
                ).scalar_one_or_none()
                if task is not None:
                    task.last_error_type = "subagent_failed"
                    task.last_error = (
                        f"子任务失败（failure_policy=fail）：{', '.join(failed_ids)}"
                    )[:200]
                    await db.commit()
        except Exception:  # noqa: BLE001 — 失败归因是旁路，不掩盖原始失败
            logger.warning("父 run 失败归因写入失败（不影响子任务失败语义）")

    async def _cancelled(self) -> bool:
        if self.cancel_check is None:
            return False
        try:
            return bool(await self.cancel_check())
        except Exception:  # noqa: BLE001 — 取消检查故障按未取消处理
            logger.warning("cancel_check 执行失败（按未取消处理）")
            return False

    async def _audit(self, action: str, detail: dict[str, Any]) -> None:
        if not self.audit_enabled or not self.user_id:
            return
        try:
            import json

            from app.services.audit_service import audit_service

            await audit_service.log_activity(
                user_id=int(self.user_id),
                action=action,
                target_type="agent_run",
                target_id=self.parent_run_id,
                detail=json.dumps(detail, ensure_ascii=False)[:2000],
            )
        except Exception:  # noqa: BLE001 — 审计旁路绝不阻断编排
            logger.warning("子代理审计写入失败（不影响编排）")

    # ── default runner ────────────────────────────────────────────────

    async def _default_runner(self, spec: SubagentRunSpec) -> ChildExecutionResult:
        if self.client is None:
            raise MultiAgentValidationError("LLM 客户端未配置，无法执行子代理")
        from app.agent.subagent import delegate_task

        usage_sink = spec.usage_sink
        parts: list[str] = []
        errors: list[str] = []
        started = time.perf_counter()
        async for event in delegate_task(
            client=self.client,
            task=spec.task,
            parent_context=spec.context_block,
            model=spec.model or self.default_model or "deepseek-v4-flash",
            organization_id=spec.organization_id,
            user_id=spec.user_id,
            internal_system_task=spec.internal_system_task,
            tool_whitelist=list(spec.allowed_tools),
            session_id=spec.session_id,
            workspace_access=spec.workspace_access,
            role_name=spec.role.name,
            role_instructions=spec.role.instructions,
            context_mode=spec.role.context_mode,
            allowed_tools=list(spec.allowed_tools),
            child_task_id=spec.child_run_id,
            record_usage=False,
            usage_sink=usage_sink,
            parent_untrusted=spec.parent_untrusted,
            max_total_tokens=spec.budget_tokens,
        ):
            if event.type == "chunk":
                parts.append(str(event.content))
            elif event.type == "error":
                # 子代理 error 事件必须让父编排看到失败，不能当普通文本吞掉。
                errors.append(str(event.content))
                parts.append(f"[Error: {event.content}]")
        latency_ms = int((time.perf_counter() - started) * 1000)
        tokens_in, tokens_out, cost, primary_model = self._usage_from_sink(
            usage_sink, spec.model or self.default_model
        )
        summary = "".join(parts).strip() or "No result."
        return ChildExecutionResult(
            summary=summary,
            tokens_in=tokens_in,
            tokens_out=tokens_out,
            cost_usd=round(cost, 6),
            latency_ms=latency_ms,
            model=primary_model,
            error="; ".join(errors)[:MAX_RESULT_SUMMARY] if errors else None,
            error_type="child_error" if errors else None,
        )


class _ChildNodeFailure(Exception):
    def __init__(self, node_id: str):
        self.node_id = node_id
        super().__init__(node_id)


def build_plan_from_rows(rows: Sequence[Any]) -> tuple[list[SubagentTaskNode], list[SubagentRole]]:
    """崩溃恢复：从持久行重建计划与角色（completed 节点同样入计划用于复用）。"""
    nodes: list[SubagentTaskNode] = []
    for row in rows:
        depends = row.depends_on_json if isinstance(row.depends_on_json, list) else []
        nodes.append(
            SubagentTaskNode(
                id=str(row.child_task_id),
                task=str(row.task or ""),
                role=row.role,
                depends_on=tuple(str(dep) for dep in depends),
                budget_tokens=row.budget_tokens,
            )
        )
    roles = MultiAgentOrchestrator.roles_from_rows(rows)
    return nodes, roles

"""Subagent delegation tool — 把 `subagent.py` 的委派能力接成 LLM 工具（issue #199）。

对接前的状态：`delegate_task` / `run_parallel_subtasks` 是**零调用者**的孤岛——
子循环、受限工具集、3 并发上限都写好了，但没有任何入口。本模块把它注册进
registry，主循环的 Executor 即可在工具列表里看到 `delegate_subtask` 并按需调用。

设计要点（对齐 #199 验收标准：真实调用 / 上下文正确 / 结果回传 / 错误传播 /
并发上限 / 可关联）：
- **递归防护**：本工具 tag 为 "delegation"；子代理工具集限定 search/analysis
  （`subagent.SUBAGENT_ALLOWED_TAGS`），因此子代理看不到本工具，不会无限套娃。
- **并发上限**：任务数 ≤3（与 `run_parallel_subtasks` 的并发上限一致）。
- **超时**：registry 层 `timeout=600s`（默认 30s 会把跑分钟级的子代理掐死）；
  每个子任务另有 `PER_TASK_TIMEOUT` 墙钟上限，超时以标注形式进入该条结果。
- **错误传播**：单个子任务异常 → 该条结果标 `[Error: …]`（不拖垮整批）；
  整体配置错误（无 LLM 客户端等）→ `ToolResult.fail`（走 registry 的 tool_error 路径）。
- **结果回传**：每条结论截断到 `RESULT_SNIPPET_LIMIT` 字符，防止父代理上下文被压爆；
  汇总时按任务顺序编号，父代理可追溯每条结论对应哪个子任务。
"""

import logging
import time
from typing import Any

from app.agent.registry import ToolResult, register_tool
from app.agent.untrusted_content import contains_untrusted_payload

logger = logging.getLogger(__name__)

MAX_TASKS = 3
PER_TASK_TIMEOUT = 300.0
RESULT_SNIPPET_LIMIT = 1200


def _parent_delegation_untrusted(
    run_context: Any,
    context: Any,
    tasks: Any,
    plan: Any,
    roles: Any,
) -> bool:
    """父轮次委派调用是否受不可信内容影响（批次七十六，含 DAG 路径）。

    判定优先级：执行器下传的影响元数据；其次是 base64/已包裹载荷兜底。
    DAG 路径的 ``plan[].task`` 与角色 instructions 同样检查，避免多代理
    角色/计划成为新的 provenance laundering 通道。
    """
    extra = getattr(run_context, "extra", None) if run_context is not None else None
    if isinstance(extra, dict):
        raw_influence = extra.get("untrusted_influence")
        if isinstance(raw_influence, dict) and raw_influence.get("required"):
            return True
    if contains_untrusted_payload(context):
        return True
    for item in tasks or []:
        if contains_untrusted_payload(item):
            return True
    for node in plan or []:
        if isinstance(node, dict) and contains_untrusted_payload(node.get("task")):
            return True
    for role in roles or []:
        if isinstance(role, dict):
            if contains_untrusted_payload(role.get("name")):
                return True
            if contains_untrusted_payload(role.get("instructions")):
                return True
    return False


def _delegation_enabled(config) -> bool:
    """issue #509：委派工具默认关闭（AgentConfig.enable_delegation=False）。

    开启后 delegate_subtask 才进入 schema；子代理配置默认 False 且 tag 不含
    delegation，递归防护不变。
    """
    return bool(getattr(config, "enable_delegation", False))


@register_tool(
    name="delegate_subtask",
    description=(
        "把子任务委派给子代理执行。两种用法：\n"
        "1) tasks=[字符串]（旧行为）：1-3 个互相独立的子任务并行执行，子代理有独立"
        "上下文与受限工具集（检索/分析类），完成后各自返回简洁结论；任务之间不共享状态。\n"
        "2) plan=[{id, task, role, depends_on, budget_tokens}] + roles=[{name, "
        "instructions, allowed_tools, model, context_mode}]（批次七十四）：按依赖 DAG "
        "执行，无依赖的节点并行，依赖完成后再执行；角色工具白名单永不超出父代理权限；"
        "深度上限 4、扇出上限 8。plan 与 tasks 二选一。"
    ),
    parameters={
        "type": "object",
        "properties": {
            "tasks": {
                "type": "array",
                "items": {"type": "string"},
                "description": "旧用法：1-3 个互相独立的子任务（与 plan 二选一）",
                "minItems": 1,
                "maxItems": 3,
            },
            "context": {
                "type": "string",
                "description": "可选的背景信息；旧用法原样交给每个子代理，DAG 用法按角色 "
                "context_mode 处理（isolated 不传、summary 传有界摘要、shared 传只读共享）",
                "default": "",
            },
            "roles": {
                "type": "array",
                "description": "角色定义；DAG 用法中 plan[].role 引用这里的 name",
                "maxItems": 16,
                "items": {
                    "type": "object",
                    "properties": {
                        "name": {"type": "string", "maxLength": 64},
                        "instructions": {"type": "string", "maxLength": 8000},
                        "allowed_tools": {
                            "type": "array",
                            "items": {"type": "string"},
                            "maxItems": 32,
                        },
                        "model": {"type": "string", "maxLength": 100},
                        "context_mode": {
                            "type": "string",
                            "enum": ["isolated", "summary", "shared"],
                        },
                    },
                    "required": ["name"],
                },
            },
            "plan": {
                "type": "array",
                "description": "DAG 任务节点（批次七十四）；与 tasks 二选一",
                "maxItems": 32,
                "items": {
                    "type": "object",
                    "properties": {
                        "id": {"type": "string", "maxLength": 64},
                        "task": {"type": "string", "maxLength": 4000},
                        "role": {"type": "string", "maxLength": 64},
                        "depends_on": {
                            "type": "array",
                            "items": {"type": "string"},
                        },
                        "budget_tokens": {"type": "integer", "minimum": 1},
                    },
                    "required": ["id", "task"],
                },
            },
            "failure_policy": {
                "type": "string",
                "enum": ["continue", "fail"],
                "description": "子任务失败策略：continue=继续独立分支（默认），fail=停止并失败",
            },
            "budget_tokens": {
                "type": "integer",
                "minimum": 0,
                "description": "本次 DAG 所有子任务共享的 token 预算；0=不限",
            },
        },
        "required": [],
    },
    tags=["delegation"],
    # 批次五十九：委派会启动子代理（独立 LLM/工具副作用），失败不得自动重放。
    semantic={"type": "mutating", "idempotent": False, "retry_safe": False},
    timeout=600.0,
    enabled_predicate=_delegation_enabled,
)
async def delegate_subtask(
    tasks: list[str] | None = None,
    context: str = "",
    roles: list[dict[str, Any]] | None = None,
    plan: list[dict[str, Any]] | None = None,
    failure_policy: str = "continue",
    budget_tokens: int = 0,
    organization_id: int | None = None,
    user_id: int | None = None,
    run_context=None,
    **_: Any,
) -> str | ToolResult:
    parent_untrusted = _parent_delegation_untrusted(run_context, context, tasks, plan, roles)
    multi_agent_requested = bool(plan) or bool(roles)
    if multi_agent_requested:
        return await _delegate_plan(
            plan=plan,
            roles=roles,
            tasks=tasks,
            context=context,
            failure_policy=failure_policy,
            budget_tokens=budget_tokens,
            organization_id=organization_id,
            user_id=user_id,
            run_context=run_context,
            parent_untrusted=parent_untrusted,
        )
    if not tasks:
        return ToolResult.fail(code="validation_error", message="tasks 不能为空")
    if len(tasks) > MAX_TASKS:
        return ToolResult.fail(
            code="validation_error",
            message=f"最多 {MAX_TASKS} 个子任务（与子代理并发上限一致），收到 {len(tasks)} 个",
        )

    # 安全加固（issue #257）：此前 `organization_id or 1` 把无组织调用静默落到
    # 1 号组织——子代理的检索会在错误的租户上下文里跑。现在 fail-closed（风格与
    # compare_documents 一致）：缺组织上下文直接拒绝，绝不伪造。
    if organization_id is None:
        return ToolResult.fail(
            code="auth_required",
            message="无法确定组织范围，禁止委派子任务（子代理检索依赖组织上下文）",
        )
    # issue #511 P0-1: subagents inherit the viewer's identity. Without a
    # real user_id, a delegated search would run as loop default 0 and skip
    # private-document ACLs. Only an explicitly marked internal system task
    # may delegate without a viewer. The marker is server-side RunContext only.
    internal_system_task = bool(
        run_context is not None and run_context.extra.get("internal_system_task", False)
    )
    # 批次十四 C4：父运行的组织工具白名单随 RunContext 下传；子代理在
    # SUBAGENT_ALLOWED_TAGS 之上再叠加该名单（永不比父更宽）。
    tool_whitelist: list[str] | None = None
    session_id: str | None = None
    workspace_access = "none"
    if run_context is not None:
        extra = getattr(run_context, "extra", None)
        if isinstance(extra, dict):
            raw_whitelist = extra.get("tool_whitelist")
            if isinstance(raw_whitelist, list) and all(
                isinstance(name, str) for name in raw_whitelist
            ):
                tool_whitelist = raw_whitelist
            # 批次五十八：子代理继承父运行的会话工作区策略（缺省 none 是
            # fail-closed；父为 rw/ro 时与父一致，绝不放大）。
            raw_access = extra.get("workspace_access", "none")
            if raw_access in ("rw", "ro", "none"):
                workspace_access = raw_access
        raw_session = getattr(run_context, "session_id", None)
        if isinstance(raw_session, str) and raw_session and not raw_session.startswith("session:"):
            session_id = raw_session
    if not user_id and not internal_system_task:
        return ToolResult.fail(
            code="auth_required",
            message="viewer user_id is required for delegation",
        )

    try:
        from app.dependencies import get_rag_pipeline

        client = get_rag_pipeline().openai_client
    except Exception as e:
        client = None
        logger.warning("[DELEGATE] 获取 LLM 客户端失败: %s", e)
    if client is None:
        return ToolResult.fail(
            code="invalid_configuration",
            message="LLM 客户端未配置，无法委派子任务",
        )

    from app.agent.subagent import run_parallel_subtasks

    start = time.perf_counter()
    results = await run_parallel_subtasks(
        client=client,
        tasks=tasks,
        organization_id=organization_id,
        user_id=user_id,
        internal_system_task=internal_system_task,
        parent_context=context,
        per_task_timeout=PER_TASK_TIMEOUT,
        tool_whitelist=tool_whitelist,
        session_id=session_id,
        workspace_access=workspace_access,
        parent_untrusted=parent_untrusted,
    )
    elapsed = time.perf_counter() - start

    timed_out = sum(1 for r in results if r.startswith("[子任务超时"))
    failed = sum(1 for r in results if r.startswith("[Error"))
    logger.info(
        "[DELEGATE] 子任务完成 %d 个（超时 %d / 失败 %d）| 用时 %.1fs",
        len(results),
        timed_out,
        failed,
        elapsed,
    )

    sections = []
    for i, (task, result) in enumerate(zip(tasks, results, strict=True), 1):
        snippet = result[:RESULT_SNIPPET_LIMIT]
        if len(result) > RESULT_SNIPPET_LIMIT:
            snippet += "…（已截断）"
        sections.append(f"【子任务{i}】{task}\n{snippet}")
    return "\n\n".join(sections)


async def _delegate_plan(
    *,
    plan: list[dict[str, Any]] | None,
    roles: list[dict[str, Any]] | None,
    tasks: list[str] | None,
    context: str,
    failure_policy: str,
    budget_tokens: int,
    organization_id: int | None,
    user_id: int | None,
    run_context,
    parent_untrusted: bool = False,
) -> str | ToolResult:
    """批次七十四：角色 + 依赖 DAG + 持久子任务的委派路径。

    旧 ``tasks=[str]``（无 roles/plan）不走这里，行为与批次前逐字一致。
    """
    from app.agent import multi_agent as ma

    if organization_id is None:
        return ToolResult.fail(
            code="auth_required",
            message="无法确定组织范围，禁止委派子任务（子代理检索依赖组织上下文）",
        )
    internal_system_task = bool(
        run_context is not None and run_context.extra.get("internal_system_task", False)
    )
    if not user_id and not internal_system_task:
        return ToolResult.fail(
            code="auth_required", message="viewer user_id is required for delegation"
        )

    extra = getattr(run_context, "extra", None) if run_context is not None else None
    extra = extra if isinstance(extra, dict) else {}
    parent_run_id = extra.get("task_id")
    if not isinstance(parent_run_id, str) or not parent_run_id:
        return ToolResult.fail(
            code="validation_error",
            message="DAG 委派需要父运行 task_id（无父 run 时无法持久化/恢复子任务）",
        )
    raw_whitelist = extra.get("tool_whitelist")
    parent_tool_whitelist = (
        raw_whitelist
        if isinstance(raw_whitelist, list) and all(isinstance(n, str) for n in raw_whitelist)
        else None
    )
    workspace_access = extra.get("workspace_access", "none")
    if workspace_access not in ("rw", "ro", "none"):
        workspace_access = "none"
    session_id = None
    raw_session = getattr(run_context, "session_id", None) if run_context is not None else None
    if isinstance(raw_session, str) and raw_session and not raw_session.startswith("session:"):
        session_id = raw_session
    cancel_check = extra.get("cancel_check")
    if not callable(cancel_check):
        cancel_check = None

    try:
        parsed_roles = ma.parse_roles(roles or [])
        if plan:
            nodes = ma.parse_task_nodes(plan)
        else:
            if not tasks:
                return ToolResult.fail(
                    code="validation_error", message="tasks 或 plan 必须提供其一"
                )
            nodes = ma.plan_from_plain_tasks(tasks, parsed_roles)
        dag = ma.build_plan(nodes)
        effective_roles = parsed_roles or (ma.SubagentRole(name="default"),)
        ma.validate_role_references(dag, effective_roles)
    except ma.MultiAgentValidationError as exc:
        return ToolResult.fail(code="validation_error", message=str(exc))

    try:
        from app.dependencies import get_rag_pipeline

        client = get_rag_pipeline().openai_client
    except Exception as e:
        client = None
        logger.warning("[DELEGATE] 获取 LLM 客户端失败: %s", e)
    if client is None:
        return ToolResult.fail(
            code="invalid_configuration", message="LLM 客户端未配置，无法委派子任务"
        )

    try:
        orchestrator = ma.MultiAgentOrchestrator(
            parent_run_id=parent_run_id,
            organization_id=organization_id,
            user_id=user_id,
            client=client,
            parent_tool_whitelist=parent_tool_whitelist,
            internal_system_task=internal_system_task,
            session_id=session_id,
            workspace_access=workspace_access,
            budget_tokens=budget_tokens,
            failure_policy=failure_policy,
            cancel_check=cancel_check,
            parent_context=context,
            default_model=extra.get("default_model"),
            parent_untrusted=parent_untrusted,
        )
        result = await orchestrator.run(dag, effective_roles)
    except ma.MultiAgentBudgetExceededError as exc:
        return ToolResult.fail(code="budget_exceeded", message=str(exc))
    except ma.MultiAgentCancelledError:
        return ToolResult.fail(code="cancelled", message="父 run 已取消，子任务已全部取消")
    except ma.MultiAgentChildFailedError as exc:
        return ToolResult.fail(
            code="subagent_failed",
            message=f"子任务失败且 failure_policy=fail：{', '.join(exc.failed)}",
        )
    except ma.MultiAgentValidationError as exc:
        return ToolResult.fail(code="validation_error", message=str(exc))

    by_id = {str(item.get("child_task_id")): item for item in result.children}
    sections: list[str] = []
    for node in dag.nodes:
        item = by_id.get(node.id, {})
        status = str(item.get("status") or "unknown")
        role_name = node.role or "default"
        context_mode = str(item.get("context_mode") or "isolated")
        total_tokens = int(item.get("total_tokens") or 0)
        cost = item.get("cost_usd")
        cost_text = f"${float(cost):.6f}" if isinstance(cost, (int, float)) else "—"
        header = (
            f"【子任务 {node.id}｜角色 {role_name}｜{status}｜"
            f"context={context_mode}｜tokens={total_tokens}｜cost={cost_text}】"
        )
        if status == "completed":
            summary = str(item.get("summary") or "")
            snippet = summary[:RESULT_SNIPPET_LIMIT]
            if len(summary) > RESULT_SNIPPET_LIMIT:
                snippet += "…（已截断）"
            sections.append(f"{header}\n{snippet}")
        else:
            error_type = item.get("error_type") or status
            error_message = item.get("error_message") or "未完成"
            sections.append(f"{header}\n[Error: {error_type}] {error_message}")
    if result.budget_exhausted:
        sections.append(
            f"[budget_exhausted] 共享预算 {budget_tokens} tokens 已用尽，剩余子任务未执行"
        )
    return "\n\n".join(sections)

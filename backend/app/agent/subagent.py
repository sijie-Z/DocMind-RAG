"""Subagent delegation — spawn child agents for complex subtasks.

A parent agent can delegate a subtask to a child agent with its own
isolated context, restricted toolset, and iteration budget. The child
returns a summary to the parent.

Uses PERAgentLoop with planning and reflection disabled for efficiency.
"""

import asyncio
import logging
from collections.abc import AsyncGenerator
from typing import Any

from openai import AsyncOpenAI

from app.agent import untrusted_content as untrusted
from app.agent.config import AgentConfig
from app.agent.events import AgentEvent
from app.agent.loop import PERAgentLoop

logger = logging.getLogger(__name__)

SUBAGENT_ALLOWED_TAGS = ["search", "analysis"]


def _delegation_system_prompt(
    task: str,
    parent_context: str,
    *,
    parent_untrusted: bool,
    role_name: str | None = None,
    role_instructions: str = "",
) -> str:
    """构造子代理系统提示：父上下文永远处于 spotlight 边界内。

    批次七十六（A17 残留）：子代理此前把 ``task`` 与 ``parent_context`` 原样
    拼进 system prompt，且子循环把 ``task`` 登记为可信——父轮次读到的不可信
    文档可借此把指令“洗”成子代理的系统指令。现在：
    - ``parent_context`` 一律包进 ``<untrusted source="parent_context">``；
    - 父轮次受不可信影响时（``parent_untrusted``），``task`` 同样降级为
      不可信数据，并由循环登记到子代理的不可信跟踪器。
    """
    task_text = untrusted.wrap_untrusted(task, "parent_context") if parent_untrusted else task
    if parent_context:
        context_text = untrusted.wrap_untrusted(parent_context, "parent_context")
    else:
        context_text = "(无父代理上下文)"
    if role_name is not None:
        instructions = (role_instructions or "").strip()
        return (
            f"你是 DocMind 子任务代理「{role_name}」。\n"
            f"{instructions + chr(10) + chr(10) if instructions else ''}"
            f"你的任务是：{task_text}\n\n"
            f"## 父代理上下文\n{context_text}\n\n"
            "请使用可用工具完成任务，然后给出简洁的结论。不要做多余的分析。"
        )
    return (
        f"你是 DocMind 子任务代理。你的任务是：{task_text}\n\n"
        f"## 父代理上下文\n{context_text}\n\n"
        "请使用工具完成任务，然后给出简洁的结论。不要做多余的分析。"
    )


async def _record_subagent_usage(
    child: PERAgentLoop,
    *,
    organization_id: int,
    user_id: int | None,
) -> None:
    """把子代理本轮真实 token 用量落 `token_usage_records`（source=subagent）。

    子代理有独立的 PERAgentLoop / ExecutionContext，父代理的
    ``_record_agent_cost`` 只累计父循环自己的 ``usage_by_model``——两边不重叠，
    因此这里单独记账不会重复。无 viewer（内部系统任务）没有可归属的用户，
    如实跳过（不写 user_id=0 的假记录）。
    """
    if not user_id:
        return
    ctx = getattr(child, "last_execution_context", None)
    usage = getattr(ctx, "usage_by_model", None)
    if not isinstance(usage, dict) or not usage:
        return
    try:
        from app.api.v1.endpoints.token_usage import record_token_usage
        from app.core.database import AsyncSessionLocal

        async with AsyncSessionLocal() as db:
            for model, counts in usage.items():
                if not isinstance(model, str) or not model:
                    continue
                try:
                    tokens_in, tokens_out = counts
                except (TypeError, ValueError):
                    continue
                if type(tokens_in) is not int or type(tokens_out) is not int:
                    continue
                if tokens_in <= 0 and tokens_out <= 0:
                    continue
                await record_token_usage(
                    db=db,
                    user_id=user_id,
                    organization_id=organization_id,
                    model=model,
                    source="subagent",
                    input_tokens=tokens_in,
                    output_tokens=tokens_out,
                    feature="subagent",
                )
    except Exception:  # noqa: BLE001 — 记账是旁路，绝不反噬子任务结果
        # CodeQL：完全固定文案、无参数。
        logger.warning("子代理 token 记账失败（不影响结果）")


async def delegate_task(
    client: AsyncOpenAI,
    task: str,
    parent_context: str = "",
    model: str = "deepseek-v4-flash",
    max_iterations: int = 5,
    organization_id: int | None = None,
    user_id: int | None = None,
    internal_system_task: bool = False,
    tool_whitelist: list[str] | None = None,
    session_id: str | None = None,
    workspace_access: str = "rw",
    *,
    role_name: str | None = None,
    role_instructions: str = "",
    context_mode: str = "isolated",
    allowed_tools: list[str] | None = None,
    child_task_id: str | None = None,
    record_usage: bool = True,
    usage_sink: dict[str, Any] | None = None,
    parent_untrusted: bool = False,
    max_total_tokens: int | None = None,
) -> AsyncGenerator[AgentEvent, None]:
    """Delegate a subtask to a child PER agent.

    The child agent runs with:
    - Planning disabled (parent already planned)
    - Reflection disabled (parent will evaluate)
    - Restricted toolset (search + analysis only)

    Args:
        client: OpenAI client for LLM calls.
        task: The subtask description.
        parent_context: Context from the parent agent.
        model: Model to use.
        max_iterations: Maximum iterations.
        organization_id: Organization scope.
        tool_whitelist: 父运行的组织工具白名单（批次十四 C4）。子代理除
            ``SUBAGENT_ALLOWED_TAGS`` 外再叠加该名单（registry 交集过滤），
            结果永不比父代理更宽；None = 父未限制。
        parent_untrusted: 父轮次的委派调用是否受不可信内容影响。为 True 时
            子任务 query 与 system prompt 中的 task 都降级为不可信数据，并
            把父上下文登记进子代理的不可信来源跟踪器（批次七十六）。
    """
    # A2 P0（fail-closed）：子代理继承父代理的组织边界；缺失即拒绝派发。
    if organization_id is None:
        raise ValueError("delegate_task 缺少 organization_id，拒绝在无组织上下文下派发子任务")
    # issue #511 P0-1: the child inherits the viewer. A missing user_id would
    # silently become PERAgentLoop's legacy 0 and bypass private-doc ACLs.
    if not user_id and not internal_system_task:
        raise ValueError("delegate_task 缺少 user_id，拒绝无 viewer 身份派发子任务")
    if internal_system_task and user_id:
        raise ValueError("internal_system_task=True 不得同时携带真实 user_id")
    # 批次七十四：角色路径的工具面 = 编排器算好的 effective 工具集；再与父
    # 组织白名单取交集是纵深防御（即使调用方算错也绝不放大父权限）。
    if allowed_tools is not None:
        if tool_whitelist is not None:
            parent_allowed = set(tool_whitelist)
            effective_whitelist = [name for name in allowed_tools if name in parent_allowed]
        else:
            effective_whitelist = list(allowed_tools)
    else:
        effective_whitelist = list(tool_whitelist) if tool_whitelist is not None else None
    system_prompt = _delegation_system_prompt(
        task,
        parent_context,
        parent_untrusted=parent_untrusted,
        role_name=role_name,
        role_instructions=role_instructions,
    )
    child_config = AgentConfig(
        model=model,
        max_iterations=max_iterations,
        max_tool_calls_per_turn=3,
        tool_tags=SUBAGENT_ALLOWED_TAGS,
        # 批次十四 C4：父白名单继续约束子代理（与 tool_tags 取交集）；
        # None 保持旧行为（仅 tag 限制），绝不放宽父代理已有的名单。
        tool_whitelist=effective_whitelist,
        # 技能（issue #200 评审 B1）：子代理上下文看不到技能工具（schema 过滤 +
        # 执行层白名单拒绝），因此技能索引注入 / 读侧提示 / 写侧学习对子代理全部关闭，
        # 避免提示词承诺一个子代理必被拒绝的工具。
        enable_skills=False,
        enable_planning=False,
        enable_reflection=False,
        enable_memory=False,
        enable_thinking=False,
        system_prompt_override=system_prompt,
        # 批次八十：节点级 token 预算（0 = 仅受父 run 共享预算约束）。
        max_total_tokens=max(0, int(max_total_tokens or 0)),
    )

    child_kwargs: dict[str, Any] = {
        "openai_client": client,
        "config": child_config,
        "organization_id": organization_id,
        "user_id": user_id,
        "internal_system_task": internal_system_task,
    }
    # 兼容既有 fake/子类签名：仅非默认策略才显式下传（默认 rw 即旧行为）。
    if workspace_access != "rw":
        child_kwargs["workspace_access"] = workspace_access
    child = PERAgentLoop(**child_kwargs)

    try:
        child_task = untrusted.wrap_untrusted(task, "parent_context") if parent_untrusted else task
        # 批次七十六：父轮次受影响时下传继承来源；批次七十四字段照常叠加。
        run_kwargs: dict[str, Any] = {}
        if parent_untrusted and parent_context:
            run_kwargs["inherited_untrusted"] = [("parent_context", parent_context)]
        if session_id is not None:
            run_kwargs["session_id"] = session_id
        if child_task_id is not None:
            # 批次七十四：子执行独立 task id → LLM 调用级 JSONL / trace 可关联。
            run_kwargs["task_id"] = child_task_id
        if run_kwargs:
            async for event in child.run(child_task, **run_kwargs):
                yield event
        else:
            # 兼容既有 fake/子类签名：无会话上下文时不额外传参（旧行为）。
            async for event in child.run(child_task):
                yield event
    finally:
        ctx = getattr(child, "last_execution_context", None)
        if usage_sink is not None:
            usage = getattr(ctx, "usage_by_model", None)
            usage_sink["usage_by_model"] = dict(usage) if isinstance(usage, dict) else {}
        # 子代理 token 归因：子循环收尾后写一行（每个 model 一条），
        # 与父代理的 _record_agent_cost 互不重叠；子任务失败也按已发生用量记账。
        # 批次七十四：编排器路径关闭这里的无 task_id 记账，改由编排器带
        # parent_run_id 归因（父 run 聚合包含子任务，且不重复计费）。
        if record_usage:
            await _record_subagent_usage(child, organization_id=organization_id, user_id=user_id)


async def run_parallel_subtasks(
    client: AsyncOpenAI,
    tasks: list[str],
    model: str = "deepseek-v4-flash",
    organization_id: int | None = None,
    user_id: int | None = None,
    internal_system_task: bool = False,
    parent_context: str = "",
    per_task_timeout: float | None = 300.0,
    tool_whitelist: list[str] | None = None,
    session_id: str | None = None,
    workspace_access: str = "rw",
    parent_untrusted: bool = False,
) -> list[str]:
    """Execute multiple subtasks in parallel and collect results.

    返回与 `tasks` **同序**的结论列表。单个子任务的失败/超时**不外溢**：
    以 `[Error: …]` / `[子任务超时…]` 标注在该条结果里（issue #199 验收：
    错误要能传播进结果、并发要有上限、单任务要有墙钟上限）。

    `per_task_timeout`：单个子任务墙钟上限（秒）；None 表示不设。
    `parent_untrusted`：父轮次委派调用受不可信内容影响时置 True，所有子任务
    都按不可信数据下派（批次七十六）。
    """
    # A2 P0（fail-closed）：并行子任务同样必须带组织上下文。
    if organization_id is None:
        raise ValueError(
            "run_parallel_subtasks 缺少 organization_id，拒绝在无组织上下文下派发子任务"
        )
    if not user_id and not internal_system_task:
        raise ValueError("run_parallel_subtasks 缺少 user_id，拒绝无 viewer 身份派发子任务")

    async def _collect_events(task: str) -> list[str]:
        parts: list[str] = []
        delegate_kwargs: dict[str, object] = {
            "client": client,
            "task": task,
            "parent_context": parent_context,
            "model": model,
            "organization_id": organization_id,
            "user_id": user_id,
            "internal_system_task": internal_system_task,
        }
        # 兼容既有 fake/旧签名：默认值不额外传参；仅显式继承了会话/非 rw 策略
        # 时才把批次五十八字段交给 delegate_task。
        if tool_whitelist is not None:
            delegate_kwargs["tool_whitelist"] = tool_whitelist
        if session_id is not None:
            delegate_kwargs["session_id"] = session_id
        if workspace_access != "rw":
            delegate_kwargs["workspace_access"] = workspace_access
        # 批次七十六：仅在父轮次受影响时下传，保持旧 fake/子类签名兼容。
        if parent_untrusted:
            delegate_kwargs["parent_untrusted"] = True
        async for event in delegate_task(**delegate_kwargs):  # type: ignore[arg-type]
            if event.type == "chunk":
                parts.append(event.content)
            elif event.type == "error":
                parts.append(f"[Error: {event.content}]")
        return parts

    async def _run_one(task: str) -> str:
        try:
            if per_task_timeout:
                parts = await asyncio.wait_for(_collect_events(task), timeout=per_task_timeout)
            else:
                parts = await _collect_events(task)
        except TimeoutError:
            return f"[子任务超时（>{per_task_timeout:.0f}s）]"
        except Exception as e:
            logger.warning("子任务执行失败（不拖垮整批）: %s | %s", type(e).__name__, e)
            return f"[Error: {type(e).__name__}: {e}]"
        return "".join(parts) or "No result."

    return await _gather_with_concurrency(
        [_run_one(task) for task in tasks],
        max_concurrency=3,
    )


async def _gather_with_concurrency(coros, max_concurrency: int = 3):
    """Run coroutines with limited concurrency."""
    semaphore = asyncio.Semaphore(max_concurrency)

    async def _wrap(coro):
        async with semaphore:
            return await coro

    return await asyncio.gather(*[_wrap(c) for c in coros])

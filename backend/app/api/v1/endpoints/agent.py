"""Agent API endpoints — PER agent chat via SSE, session & config management.

Endpoints:
    POST /api/v1/agent/chat           — PER agent chat (SSE streaming)
    GET  /api/v1/agent/tasks          — Recent agent tasks (with has_replay flag)
    GET  /api/v1/agent/tasks/{id}     — Agent task status (checkpoint/resume, #201)
    GET  /api/v1/agent/tasks/{id}/replay — Execution replay (Redis → local fallback)
    POST /api/v1/agent/tasks/{id}/resume — Resume an interrupted task (SSE, #201)
    POST /api/v1/agent/tasks/{id}/approval — HITL 审批应答 (SSE; approve/deny/改指令)
    POST /api/v1/agent/tasks/{id}/cancel   — HITL 协作式取消 (服务端停止协议)
    POST /api/v1/agent/tasks/{id}/steer    — 运行中转向（有界队列；步边界注入）
    POST /api/v1/agent/tasks/{id}/plan-approval — 计划审批（approve/edit/reject）
    GET  /api/v1/agent/tools          — List available tools with status
    GET  /api/v1/agent/skills         — List learned skills
    GET  /api/v1/agent/sessions       — List agent sessions
    POST /api/v1/agent/sessions       — Create agent session
    GET  /api/v1/agent/sessions/{id}  — Get session messages
    DELETE /api/v1/agent/sessions/{id} — Delete session
    GET  /api/v1/agent/config         — Get user agent config
    PUT  /api/v1/agent/config         — Update user agent config
"""

import asyncio
import contextlib
import json
import logging
import time
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, Literal

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, Field, field_validator, model_validator
from sqlalchemy import desc, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent import checkpoint, steering
from app.agent.active_runs import active_run_registry
from app.agent.commands import (
    CommandContext,
    command_registry,
    iter_command_events,
    resolve_is_admin,
    resolve_session_scope_for_command,
)
from app.agent.config import DEFAULT_DISABLED_TOOLS, AgentConfig
from app.agent.events import AgentEvent, FinalAnswerAccumulator
from app.agent.registry import tool_registry
from app.agent.replay.engine import ReplayEngine
from app.agent.runtime import claim as runtime_claim
from app.agent.runtime import follower as runtime_follower
from app.agent.runtime import queue_resume as runtime_queue_resume
from app.agent.runtime import runtime_mode
from app.agent.runtime import store as runtime_store
from app.agent.service import agent_service, notify_task_terminal
from app.core.config import settings
from app.core.database import AsyncSessionLocal, get_db
from app.core.error_mapping import (
    public_agent_event_data,
    public_exception_message,
    resolve_request_id,
)
from app.core.log_safety import log_safe
from app.core.prometheus import AGENT_FEEDBACK_TOTAL
from app.core.security import (
    get_current_user,
    is_platform_admin_unbound,
    require_organization,
    require_scope,
)
from app.core.sse import SSEStream, format_sse, keepalive_stream
from app.exceptions import (
    AuthorizationError,
    NotFoundError,
    ServiceUnavailableError,
    UnprocessableEntityError,
    ValidationError,
)
from app.models.agent_task import TaskStatus
from app.models.chat import (
    ChatMessage,
    ChatSession,
    ChatSessionStatus,
    DeletedChatSession,
    MessageType,
)
from app.models.user import User
from app.services import eval_online_loop_service
from app.services.approval_inbox_service import is_org_approval_supervisor
from app.services.llm_settings_service import resolve_for_user
from app.services.organization_settings_service import organization_settings_service
from app.services.session_service import (
    SessionAccessScope,
    load_accessible_session,
    resolve_session_access_scope,
    resolve_session_scope,
    save_session_interaction,
    session_access_conditions,
    session_access_org_conditions,
    session_visibility_conditions,
)
from app.services.terminal_service import terminal_service

logger = logging.getLogger(__name__)
router = APIRouter()

_replay_engine = ReplayEngine()


def _sse_response(stream) -> StreamingResponse:
    """SSE 响应包装（issue #480 §5.2）：统一 keepalive/断连保留口径。"""
    orphan_ttl = (
        int(settings.SSE_ORPHAN_TTL_SECONDS) if settings.SSE_KEEPALIVE_ON_DISCONNECT else None
    )
    return StreamingResponse(
        keepalive_stream(stream, ttl_seconds=orphan_ttl),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
            "Connection": "keep-alive",
        },
    )


async def _replay_only_response(
    *,
    task_id: str,
    effective_org_id: int | None,
    current_user: User,
    request: Request,
) -> StreamingResponse | None:
    """B2/B4：带 ``Last-Event-ID`` 的续传请求只回放缓冲，不认领、不重跑。

    必须在 ``prepare_resume`` / ``apply_*_decision`` **之前**调用：否则 GONE 分支
    会让任务停在 RUNNING / 审批已记账却无人执行。
    """

    last_event_id = request.headers.get("Last-Event-ID")
    if not last_event_id:
        return None
    task, payload = await checkpoint.load_for_resume(
        task_id=task_id,
        user_id=current_user.id,
        organization_id=effective_org_id,
    )
    session_id = (payload or {}).get("session_id") or task.session_id or None
    emitter = SSEStream(session_id or task_id, scope=f"u{current_user.id}")
    frames, gone = await emitter.replay(last_event_id)

    async def _frames():
        if gone:
            yield format_sse("error", {"code": "SSE_RESUME_GONE"})
            return
        for frame in frames:
            yield frame

    return _sse_response(_frames())


def _merge_disabled_tools(client_disabled: list[str] | None) -> list[str]:
    """安全加固：服务端强制合并高危工具禁用列表，客户端无法解除。

    即使客户端传了非空 disabled_tools，execute_python/execute_sql/mcp_call
    也始终处于禁用状态。
    """
    return sorted(set(client_disabled or []) | set(DEFAULT_DISABLED_TOOLS))


# ── Request/Response models ──────────────────────────────────────────────────


class AgentChatRequest(BaseModel):
    query: str = Field(..., min_length=1, description="User query")
    session_id: str | None = Field(None, description="Agent session ID for persistence")
    history: list[dict[str, str]] | None = Field(None, description="Previous messages")
    enable_tools: bool = Field(True, description="Enable tool calling")
    enable_planning: bool = Field(True, description="Enable planning phase")
    enable_reflection: bool = Field(True, description="Enable reflection phase")
    enable_memory: bool = Field(True, description="Enable memory recall")
    enable_thinking: bool = Field(True, description="Stream thinking tokens")
    model: str = Field("deepseek-v4-flash", description="Model to use")
    temperature: float = Field(0.1, ge=0.0, le=2.0, description="LLM temperature")
    disabled_tools: list[str] = Field(default_factory=list, description="Tools to disable")
    tool_tags: list[str] | None = Field(
        None,
        description=("issue #509：工具 tag 显式选择（非空时解锁对应扩展工具；None=默认常驻档）"),
    )
    enable_delegation: bool | None = Field(
        None, description="issue #509：开启 delegate_subtask（默认关闭）"
    )
    system_prompt_override: str | None = Field(None, description="Custom system prompt")
    approval_mode: Literal["never", "risky", "always"] | None = Field(
        None,
        description=(
            "HITL 审批模式（覆盖用户已保存配置）：never=不审批 / risky=高危工具需审批（默认）"
            " / always=所有工具调用需审批"
        ),
    )
    plan_approval_mode: Literal["never", "always"] | None = Field(
        None,
        description=(
            "B：计划审批模式（覆盖用户已保存配置）：never=planner 出计划即执行（默认）"
            " / always=每版计划先暂停等人类批准/编辑/拒绝"
        ),
    )
    referenced_document_ids: list[str] | None = Field(
        None,
        description=(
            "体验第四波 @引用：用户显式引用的知识库文档 id 列表——关键摘要注入"
            " planner 上下文；失效/无权限逐条以 warning 事件诚实外发"
        ),
    )


class AgentConfigUpdate(BaseModel):
    model: str | None = None
    temperature: float | None = None
    max_tokens: int | None = Field(None, ge=256, le=32768, description="单次 LLM 调用输出上限")
    max_plan_steps: int | None = Field(None, ge=1, le=50, description="单个计划的步数上限")
    max_retries_per_step: int | None = Field(None, ge=0, le=10, description="每步重试次数上限")
    enable_planning: bool | None = None
    enable_reflection: bool | None = None
    enable_tools: bool | None = None
    enable_memory: bool | None = None
    enable_thinking: bool | None = None
    personality: str | None = None
    system_prompt_override: str | None = None
    disabled_tools: list[str] | None = None
    tool_tags: list[str] | None = Field(
        None, description="issue #509：工具 tag 显式选择（非空=解锁对应扩展工具）"
    )
    enable_delegation: bool | None = Field(
        None, description="issue #509：开启 delegate_subtask（默认关闭）"
    )
    approval_mode: Literal["never", "risky", "always"] | None = Field(
        None, description="HITL 审批模式：never / risky / always"
    )
    approval_timeout_seconds: int | None = Field(
        None,
        ge=0,
        le=86400,
        description="审批等待时限（秒）；0=无限等待（默认，绝不伪造超时拒绝）",
    )
    plan_approval_mode: Literal["never", "always"] | None = Field(
        None, description="B：计划审批模式：never（默认）/ always"
    )


class SessionCreate(BaseModel):
    title: str = Field("New Agent Session", max_length=80)


async def _build_agent_config(body: AgentChatRequest, user_id: int) -> AgentConfig:
    """组合一次 run 的 AgentConfig：加载用户已保存配置为基底 + 请求字段覆盖。

    优先级：请求字段 > 用户已保存配置 > 数据类默认值。issue #242：此前基底被整体
    忽略（纯请求构造）——设置页里 `max_plan_steps` / `max_retries_per_step` /
    `max_tokens` 等请求不携带的旋钮，保存成功也永不生效。

    - 请求模型里恒有值的字段（model / temperature / enable_*）总是以请求为准；
    - 可选字段（system_prompt_override）仅在请求显式给值时覆盖；
    - 列表字段（disabled_tools）：请求非空时以请求为准、为空时以已保存值（或数据类
      默认值）为准；**两条路径都会强制合并服务端禁用清单**（安全保证与改动前的
      无条件重合并一致，见下方注释）。
    """
    stored = await AgentConfig.load_from_redis(f"user:{user_id}")
    config = stored or AgentConfig()
    # issue #509：扩展面 / 委派的显式 opt-in（请求覆盖已保存配置）。
    if body.tool_tags is not None:
        config.tool_tags = body.tool_tags or None
    if body.enable_delegation is not None:
        config.enable_delegation = body.enable_delegation
    config.model = body.model
    config.temperature = body.temperature
    config.enable_tools = body.enable_tools
    config.enable_planning = body.enable_planning
    config.enable_reflection = body.enable_reflection
    config.enable_memory = body.enable_memory
    config.enable_thinking = body.enable_thinking
    if body.system_prompt_override is not None:
        config.system_prompt_override = body.system_prompt_override
    if body.approval_mode is not None:
        config.approval_mode = body.approval_mode
    if body.plan_approval_mode is not None:
        config.plan_approval_mode = body.plan_approval_mode
    # 安全加固：无论请求是否携带 disabled_tools，服务端强制禁用清单都必须合并。
    # 继承存储值时同样重新合并——存储可能来自旧版本或带外写入（不含后来新增的默认
    # 禁用项），原样继承会把 execute_python/execute_sql/mcp_call 在聊天中放开；
    # 改动前的 chat 每次无条件重合并，这里保持同等保证（评审 B-1）。
    config.disabled_tools = _merge_disabled_tools(body.disabled_tools or config.disabled_tools)
    return config


async def _resolve_chat_history(
    body: AgentChatRequest, current_user: User, effective_org_id: int | None
) -> list[dict[str, str]]:
    """会话历史解析（inline 与 queue 两条入口共用；T4 组织口径不变）。"""
    history = body.history or []
    if body.session_id and not body.history:
        # T4：历史加载与详情/落库同一 org 口径——不得把其他组织的
        # 会话历史喂给本轮运行。超管保持旁路（与列表一致）。
        history_scope = SessionAccessScope(
            bypass_org=is_platform_admin_unbound(current_user),
            org_id=effective_org_id,
        )
        loaded_history = await _load_session_messages(
            body.session_id, current_user.id, history_scope
        )
        if loaded_history:
            history = loaded_history
    return history


def _bound_org_bypass(current_user: User) -> bool:
    """落库/会话旁路的绑定超管语义：仅未绑定平台超管可拿 org 旁路。"""
    return is_platform_admin_unbound(current_user)


def _resume_save_bypass_org(current_user: User, resume_user: User | None) -> bool:
    """审批续跑落库的 org 旁路：请求者与任务所有者都必须是未绑定平台超管。

    V4-H3：组织绑定超管 Key 即使审批的是平台超管的任务，也不能因 DB 读取到
    的任务所有者没有绑定属性而获得 bypass_org=True；先约束当前请求者。
    """
    return is_platform_admin_unbound(current_user) and is_platform_admin_unbound(
        resume_user or current_user
    )


# ── Durable Agent Runtime（批次四十八：queue 模式的 API 面）──────────────────


def _queue_mode_active(body: AgentChatRequest) -> bool:
    """queue 模式判定：用户命令保持内联命令通道（不建行、不入队）。"""
    if runtime_mode() != "queue":
        return False
    return not (settings.COMMANDS_ENABLED and body.query.strip().startswith("/"))


async def _queue_chat_response(
    *,
    body: AgentChatRequest,
    request: Request,
    current_user: User,
    effective_org_id: int | None,
):
    """queue 模式：建 PENDING 任务 → 存配置 → 入队 → SSE 跟随事件流。

    入队失败是**开流前**的 503（绝不给客户端一个永远等不到任务的 200 空流）；
    任务行按现有语义如实置 FAILED（可经 resume 收敛）。
    """
    config = await _build_agent_config(body, current_user.id)
    history = await _resolve_chat_history(body, current_user, effective_org_id)
    # Ownership/config are written with a pre-generated id BEFORE the DB row is
    # committed: a crash can then only leave orphan Redis keys (TTL-cleaned), not
    # a PENDING row that looks unowned forever (batch 48 reliability residual 1).
    task_id = uuid.uuid4().hex[:12]
    payload = {
        "query": body.query,
        "history": history,
        "session_id": body.session_id,
        "config": config.to_dict(),
        "referenced_document_ids": body.referenced_document_ids,
        "request_id": resolve_request_id(request),
        "user_id": current_user.id,
        "organization_id": effective_org_id,
    }
    try:
        await runtime_store.store_run_config(task_id, payload)
        # Explicit ownership marker: only queue-created runs are claimable by the
        # worker/reconciler (review B-1). Inline/HITL/resume rows never get it.
        await runtime_store.mark_queue_owned(task_id)
    except runtime_store.RuntimeConfigError as exc:
        logger.warning("queue 模式运行配置无效（task=%s）: %s", log_safe(task_id), log_safe(exc))
        await runtime_store.revoke_queue_ownership(task_id)
        raise UnprocessableEntityError("请求内容过大或配置无效，无法进入队列执行")
    except runtime_store.RuntimeUnavailable as exc:
        logger.error("queue 模式运行配置写入失败（task=%s）: %s", log_safe(task_id), log_safe(exc))
        await runtime_store.revoke_queue_ownership(task_id)
        raise ServiceUnavailableError("任务入队失败（协调存储不可用），请稍后重试")

    created = await checkpoint.create_pending_task(
        task_id=task_id,
        user_id=current_user.id,
        organization_id=effective_org_id,
        query=body.query,
        session_id=body.session_id,
    )
    if created is None:
        await runtime_store.revoke_queue_ownership(task_id)
        raise ServiceUnavailableError("任务创建失败，请稍后重试")

    try:
        await runtime_store.enqueue_run(task_id)
    except runtime_store.RuntimeUnavailable as exc:
        logger.error("queue 模式入队失败（task=%s）: %s", log_safe(task_id), log_safe(exc))
        # PENDING→FAILED 不是合法状态机边：先条件领取（PENDING→RUNNING）再如实置
        # FAILED。抢不到说明并发取消/领取已发生——绝不覆盖；所有权先撤销，
        # 防止对账把半入队任务重新投递。
        await runtime_store.revoke_queue_ownership(task_id)
        if await runtime_claim.promote_pending_to_running(task_id):
            await checkpoint.mark_terminal(
                task_id,
                TaskStatus.FAILED,
                error="入队失败（协调存储不可用）",
                error_type="runtime_enqueue_failed",
            )
        raise ServiceUnavailableError("任务入队失败（协调存储不可用），请稍后重试")

    async def event_stream():
        run_started_at = datetime.now(UTC)
        session_id = body.session_id
        answers = FinalAnswerAccumulator()
        last_event_type = ""
        assistant_message_id = None
        save_error: str | None = None
        # 首个帧立即把 task_id 交给客户端（断线后经 GET /tasks/{id}/stream 续读）。
        yield format_sse(
            "thinking",
            {
                "type": "thinking",
                "content": "任务已入队，等待执行…",
                "thinking_type": "reasoning",
                "task_id": task_id,
                "timestamp": time.time(),
            },
        )

        async def _probe_task_state() -> str | None:
            return await runtime_claim.read_task_state(task_id)

        try:
            async for frame in runtime_follower.follow_run_events(
                task_id,
                last_event_id=(getattr(request, "headers", None) or {}).get("Last-Event-ID"),
                terminal_probe=_probe_task_state,
            ):
                if frame.heartbeat:
                    yield runtime_follower.encode_frame(frame)
                    continue
                data = frame.data
                view = SimpleNamespace(
                    type=str(data.get("type") or frame.event or ""),
                    content=str(data.get("content") or ""),
                    task_id=str(data.get("task_id") or task_id),
                    task_state=str(data.get("task_state") or ""),
                    final_answer=str(data.get("final_answer") or ""),
                )
                answers.add(view)
                last_event_type = view.type
                if not frame.terminal:
                    yield format_sse(frame.event, data, frame.id)
                    continue

                # ── 终态：落库（与 inline 同一规则/同一包装）→ 装饰 done → 结束 ──
                terminal_payload = dict(data)
                terminal_payload.setdefault("task_id", task_id)
                done_request_id = resolve_request_id(request)
                if done_request_id:
                    terminal_payload["request_id"] = done_request_id
                if session_id and _final_save_allowed(last_event_type, answers):
                    try:
                        assistant_message_id = await _save_session_interaction(
                            session_id,
                            current_user.id,
                            body.query,
                            effective_org_id,
                            answers.answer,
                            bypass_org=_bound_org_bypass(current_user),
                            agent_task_id=task_id,
                            create_if_missing=True,
                            run_started_at=run_started_at,
                        )
                        if answers.answer and assistant_message_id is None:
                            save_error = "session_save_rejected"
                    except Exception as save_exc:
                        save_error = log_safe(save_exc)
                        logger.error(
                            "Failed to persist queued agent interaction (session=%s user=%s): %s",
                            session_id,
                            current_user.id,
                            save_error,
                            exc_info=True,
                        )
                if session_id:
                    terminal_payload["saved"] = save_error is None and _final_save_allowed(
                        last_event_type, answers
                    )
                if assistant_message_id:
                    terminal_payload["message_id"] = assistant_message_id
                if (
                    answers.terminal_answer
                    and answers.task_state != "failed"
                    and last_event_type
                    not in ("approval_required", "plan_approval_required", "run_cancelled", "error")
                ):
                    terminal_payload["final_answer"] = answers.terminal_answer
                if save_error is not None:
                    yield format_sse(
                        "warning",
                        {
                            "type": "warning",
                            "content": "回答已生成，但会话记录保存失败，刷新后本轮对话可能不可见",
                        },
                    )
                yield format_sse(frame.event, terminal_payload, frame.id)
                return
        except Exception as e:  # noqa: BLE001 - 与 inline 同口径的安全兜底
            request_id = resolve_request_id(request)
            logger.error(
                "Queued agent stream error (request_id=%s org=%s user=%s task=%s): %s",
                log_safe(request_id),
                effective_org_id,
                current_user.id,
                log_safe(task_id),
                log_safe(e),
                exc_info=True,
            )
            yield format_sse(
                "error",
                {
                    "type": "error",
                    "content": public_exception_message(
                        e, request_id, generic="Agent 执行出错，请稍后重试"
                    ),
                },
            )
            return

    return _sse_response(event_stream())


async def _safe_last_run_event_id(task_id: str) -> str | None:
    """Pause-boundary cursor for a queue continuation (None if unavailable)."""
    try:
        return await runtime_store.last_event_id(task_id)
    except runtime_store.RuntimeUnavailable as exc:
        logger.warning("读取续跑游标失败（task=%s）: %s", log_safe(task_id), log_safe(exc))
        return None


def _queue_continuation_response(
    *,
    task_id: str,
    query: str,
    session_id: str | None,
    run_started_at: datetime,
    request: Request,
    current_user: User,
    effective_org_id: int | None,
    last_event_id: str | None,
    lead_message: str = "审批已受理，任务已重新入队…",
    owner_user_id: int | None = None,
    owner_user: User | None = None,
):
    """SSE response for a queue-mode continuation (batch 53).

    The request never executes the resumed agent inline: the decision endpoint
    has already CAS-transitioned the run, and this stream only follows the
    worker-published per-run event stream until its next terminal frame.
    ``last_event_id`` is the pause-boundary entry id read **before** enqueueing,
    so the replay starts exactly at the new episode.
    """
    save_user_id = owner_user_id if owner_user_id is not None else current_user.id
    save_bypass_org = (
        _bound_org_bypass(current_user)
        if save_user_id == current_user.id
        else (owner_user is not None and _resume_save_bypass_org(current_user, owner_user))
    )

    async def event_stream():
        answers = FinalAnswerAccumulator()
        last_event_type = ""
        assistant_message_id = None
        save_error: str | None = None
        yield format_sse(
            "thinking",
            {
                "type": "thinking",
                "content": lead_message,
                "thinking_type": "reasoning",
                "task_id": task_id,
                "timestamp": time.time(),
            },
        )

        async def _probe_task_state() -> str | None:
            return await runtime_claim.read_task_state(task_id)

        try:
            async for frame in runtime_follower.follow_run_events(
                task_id,
                last_event_id=last_event_id,
                terminal_probe=_probe_task_state,
            ):
                if frame.heartbeat:
                    yield runtime_follower.encode_frame(frame)
                    continue
                data = frame.data
                view = SimpleNamespace(
                    type=str(data.get("type") or frame.event or ""),
                    content=str(data.get("content") or ""),
                    task_id=str(data.get("task_id") or task_id),
                    task_state=str(data.get("task_state") or ""),
                    final_answer=str(data.get("final_answer") or ""),
                )
                answers.add(view)
                last_event_type = view.type
                if not frame.terminal:
                    yield format_sse(frame.event, data, frame.id)
                    continue

                terminal_payload = dict(data)
                terminal_payload.setdefault("task_id", task_id)
                done_request_id = resolve_request_id(request)
                if done_request_id:
                    terminal_payload["request_id"] = done_request_id
                if session_id and _final_save_allowed(last_event_type, answers):
                    try:
                        assistant_message_id = await _save_session_interaction(
                            session_id,
                            save_user_id,
                            query,
                            effective_org_id,
                            answers.answer,
                            bypass_org=save_bypass_org,
                            agent_task_id=task_id,
                            create_if_missing=True,
                            replace_existing_assistant=True,
                            run_started_at=run_started_at,
                        )
                        if answers.answer and assistant_message_id is None:
                            save_error = "session_save_rejected"
                    except Exception as save_exc:
                        save_error = log_safe(save_exc)
                        logger.error(
                            "Failed to persist queue-continuation interaction "
                            "(session=%s user=%s): %s",
                            session_id,
                            save_user_id,
                            save_error,
                            exc_info=True,
                        )
                if session_id:
                    terminal_payload["saved"] = save_error is None and _final_save_allowed(
                        last_event_type, answers
                    )
                if assistant_message_id:
                    terminal_payload["message_id"] = assistant_message_id
                if (
                    answers.terminal_answer
                    and answers.task_state != "failed"
                    and last_event_type
                    not in ("approval_required", "plan_approval_required", "run_cancelled", "error")
                ):
                    terminal_payload["final_answer"] = answers.terminal_answer
                if save_error is not None:
                    yield format_sse(
                        "warning",
                        {
                            "type": "warning",
                            "content": "回答已生成，但会话记录保存失败，刷新后本轮对话可能不可见",
                        },
                    )
                yield format_sse(frame.event, terminal_payload, frame.id)
                return
        except Exception as e:  # noqa: BLE001 - same safe fallback as /chat
            request_id = resolve_request_id(request)
            logger.error(
                "Queued continuation stream error (request_id=%s org=%s user=%s task=%s): %s",
                log_safe(request_id),
                effective_org_id,
                current_user.id,
                log_safe(task_id),
                log_safe(e),
                exc_info=True,
            )
            yield format_sse(
                "error",
                {
                    "type": "error",
                    "content": public_exception_message(
                        e, request_id, generic="Agent 执行出错，请稍后重试"
                    ),
                },
            )
            return

    return _sse_response(event_stream())


# ── Agent Chat (SSE) ─────────────────────────────────────────────────────────


@router.post("/chat")
async def agent_chat(
    body: AgentChatRequest,
    request: Request,
    current_user: User = Depends(require_scope("chat:write")),
    db: AsyncSession = Depends(get_db),
):
    """PER agent chat with streaming events via SSE.

    Events: thinking, plan_start, plan_step, plan_complete,
            tool_call, tool_result, tool_error, reflection, chunk, done
    """
    # S3 安全加固：无组织用户直接 403（必须在进入 SSE 流之前抛出），
    # 不再兜底到 1 号组织去读取其他租户的数据；
    # 无组织的超管解析到库里真实存在的组织（无组织则 403，issue #168）
    effective_org_id = await require_organization(current_user, db)

    # 批次十四 C4：配额检查必须在返回 StreamingResponse 之前——开流后只剩 200，
    # 超限必须是真正的 HTTP 429（不产生半截 SSE）。`Last-Event-ID` 纯回放只
    # 消费缓冲帧、不调用 LLM，与 chat /stream 同源跳过配额（会话归属校验仍
    # 在生成器内照常执行）。
    # 防御式读取：直接调用端点的测试替身可能没有 headers 属性。
    replay_headers = getattr(request, "headers", None)
    if not (replay_headers.get("Last-Event-ID") if replay_headers else None):
        await organization_settings_service.ensure_monthly_quota(
            db, effective_org_id, user=current_user, request=request
        )

    # 批次四十八：queue 模式走持久化 Runtime（默认 inline 不进入本分支，行为
    # 逐字节不变）。/chat 的 Last-Event-ID 无法定位 run 流（请求里没有 task_id），
    # 续读必须用 GET /tasks/{id}/stream——此处如实 GONE，绝不静默从头重跑。
    if _queue_mode_active(body):
        if replay_headers and replay_headers.get("Last-Event-ID"):

            async def _queue_chat_gone():
                yield format_sse("error", {"type": "error", "code": "SSE_RESUME_GONE"})

            return _sse_response(_queue_chat_gone())
        return await _queue_chat_response(
            body=body,
            request=request,
            current_user=current_user,
            effective_org_id=effective_org_id,
        )

    async def event_stream():
        assistant_message_id = None
        save_error: str | None = None
        last_event_type = ""
        run_started_at = datetime.now(UTC)
        # issue #480 §5.2：流键 = session_id；无会话时由首个事件的 task_id 绑定。
        emitter = SSEStream(body.session_id, scope=f"u{current_user.id}")
        # 防御式读取：测试替身 request 可能没有 headers 属性（生产 Request 不变）。
        headers = getattr(request, "headers", None)
        last_event_id = headers.get("Last-Event-ID") if headers else None
        if last_event_id:
            if body.session_id:
                replay_scope = await resolve_session_access_scope(current_user, db)
                accessible = await load_accessible_session(
                    db, body.session_id, current_user, replay_scope
                )
                if accessible is None:
                    yield format_sse("error", {"content": "会话不存在或无权访问"})
                    return
            frames, gone = await emitter.replay(last_event_id)
            if gone:
                yield format_sse("error", {"code": "SSE_RESUME_GONE"})
                return
            # B4：续传只回放，不重跑整轮（避免重复回答/落库/双份 LLM）。
            for frame in frames:
                yield frame
            return
        try:
            # User Commands（issue #475）："/" 前缀在进入 PER 之前短路——命令文本
            # 绝不作为 prompt 漏给模型；命令不写用户消息、不创建模型轮次/任务行。
            # 关闭 COMMANDS_ENABLED 时整段回退旧行为（斜杠文本按普通提示词处理）。
            if settings.COMMANDS_ENABLED and body.query.strip().startswith("/"):
                session_ok, _session_scope = await resolve_session_scope_for_command(
                    db, current_user, body.session_id
                )
                if not session_ok:
                    # 纵深防御：命令作用域不得使用调用者不可见的会话 id。
                    error_text = "会话不存在或无权访问"
                    rejection = AgentEvent(
                        type="command_error",
                        content=error_text,
                        error_type="session_not_found",
                    )
                    yield await emitter.emit(rejection.type, public_agent_event_data(rejection))
                    yield await emitter.emit("chunk", {"type": "chunk", "content": error_text})
                    rejection_done: dict[str, Any] = {"type": "done", "content": ""}
                    # issue #510：命令通道（含拒绝）同样携带请求编号。
                    command_request_id = resolve_request_id(request)
                    if command_request_id:
                        rejection_done["request_id"] = command_request_id
                    if body.session_id:
                        rejection_done["saved"] = False
                    yield await emitter.emit("done", rejection_done)
                    return
                command_ctx = CommandContext(
                    user_id=current_user.id,
                    organization_id=effective_org_id,
                    session_id=body.session_id,
                    is_admin=await resolve_is_admin(db, current_user, effective_org_id),
                    is_superuser=is_platform_admin_unbound(current_user),
                    db=db,
                )
                command_content = ""
                async for command_event in iter_command_events(
                    command_ctx, body.query, registry=command_registry
                ):
                    yield await emitter.emit(
                        command_event.type, public_agent_event_data(command_event)
                    )
                    if command_event.type in ("command_result", "command_error"):
                        command_content = command_event.content
                if command_content:
                    # 兼容层（issue #475 任务 4 的前置）：当前 Agent 页只渲染
                    # chunk；命令结果同时走既有内容通道，保证 /status、/export、
                    # /tools 在现有 UI 立即可见。前端接入 command_* 后可移除。
                    yield await emitter.emit("chunk", {"type": "chunk", "content": command_content})
                done_payload: dict[str, Any] = {"type": "done", "content": ""}
                # issue #510：命令通道同样携带请求编号（与主 Agent 路径一致）。
                command_request_id = resolve_request_id(request)
                if command_request_id:
                    done_payload["request_id"] = command_request_id
                if body.session_id:
                    done_payload["saved"] = False  # 命令不写用户消息
                yield await emitter.emit("done", done_payload)
                return

            # Build AgentConfig：用户已保存配置为基底 + 请求字段覆盖（issue #242）。
            # 此前基底被整体忽略——设置页旋钮保存成功也永不生效。
            config = await _build_agent_config(body, current_user.id)

            # Load history from session if provided（inline/queue 共用解析，T4 口径）
            history = await _resolve_chat_history(body, current_user, effective_org_id)

            # Run agent
            answers = FinalAnswerAccumulator()
            agent_sample_context: list[str] = []
            # 个人 AI 模型设置（本批）：用户选择 provider/model/key 后，PER loop
            # 的真实 LLM 调用使用该配置；未配置/无效时回退服务端默认。
            llm_resolution = await resolve_for_user(db, current_user)
            async for event in agent_service.chat(
                query=body.query,
                history=history,
                organization_id=effective_org_id,
                user_id=current_user.id,
                session_id=body.session_id,
                config=config,
                referenced_document_ids=body.referenced_document_ids,
                # issue #510 第二步：request_id = 本次 HTTP 请求（X-Request-ID 同源）
                request_id=resolve_request_id(request),
                llm_client=(llm_resolution.client if llm_resolution.source == "user" else None),
                llm_model=(llm_resolution.model if llm_resolution.source == "user" else None),
                # 批次十四 C4：复用请求会话读取组织工具白名单（不污染持久化配置）
                db=db,
            ):
                last_event_type = event.type
                sse_data = public_agent_event_data(event)
                emitter.bind(getattr(event, "task_id", None))
                if (
                    event.type == "tool_result"
                    and getattr(event, "tool_name", "")
                    in ("search_knowledge_base", "vector_search")
                    and getattr(event, "content", "")
                ):
                    agent_sample_context.append(str(event.content)[:4000])
                yield await emitter.emit(event.type, sse_data)
                answers.add(event)

            # 批次八十三：Agent 成功完成 → 后台在线采样（失败/暂停/取消不采）。
            if _final_save_allowed(last_event_type, answers) and answers.answer.strip():
                agent_ref = answers.task_id or resolve_request_id(request) or uuid.uuid4().hex
                eval_online_loop_service.schedule_production_sample(
                    organization_id=effective_org_id,
                    source="agent",
                    run_ref=f"agent:{agent_ref}",
                    source_ref=answers.task_id or None,
                    user_id=current_user.id,
                    payload=eval_online_loop_service.sanitize_sample_payload(
                        input_text=body.query,
                        answer=answers.answer,
                        context=agent_sample_context,
                    ),
                )

            # Save interaction to session (user query + assistant response)
            # HITL：暂停（approval_required）/取消（run_cancelled）不是"完成"——
            # 不落库半成品回答：真完成由 approval/resume 流收尾时补写，
            # 避免同一轮问答落成两条消息。
            if body.session_id and _final_save_allowed(last_event_type, answers):
                # issue #277（评审 or1268 R2 收账）：会话落库 org 必须与运行读侧
                # 同一来源（resolved org）——此前传 raw current_user.organization_id，
                # 凡 org 来自 token_organization_id 回退（或走无组织超管回源）的用户，
                # 会话落库 None 而运行读 42 → feedback lesson 命名空间写读不一致、
                # 静默失效。
                try:
                    assistant_message_id = await _save_session_interaction(
                        body.session_id,
                        current_user.id,
                        body.query,
                        effective_org_id,
                        answers.answer,
                        bypass_org=is_platform_admin_unbound(current_user),
                        agent_task_id=answers.task_id or None,
                        create_if_missing=True,
                        run_started_at=run_started_at,
                    )
                    if answers.answer and assistant_message_id is None:
                        save_error = "session_save_rejected"
                except Exception as save_exc:
                    # issue #301 批 D（#22）：落库失败不再静默。回答已流给用户，
                    # 但必须显式告知（warning 事件 + done.saved=false + ERROR 日志）：
                    # 修前 done 照发、无任何信号，刷新后本轮问答消失。
                    save_error = log_safe(save_exc)
                    logger.error(
                        "Failed to persist agent interaction (session=%s user=%s): %s",
                        body.session_id,
                        current_user.id,
                        save_error,
                        exc_info=True,
                    )

        except Exception as e:
            # W0-5：完整异常/堆栈只进服务端日志（带 request_id/org/user）；
            # 客户端只收映射后的通用文案（可带请求编号），绝不出现 str(e)。
            request_id = resolve_request_id(request)
            logger.error(
                "Agent chat error (request_id=%s org=%s user=%s): %s",
                log_safe(request_id),
                effective_org_id,
                current_user.id,
                log_safe(e),
                exc_info=True,
            )
            error_data = {
                "type": "error",
                "content": public_exception_message(
                    e, request_id, generic="Agent 执行出错，请稍后重试"
                ),
            }
            yield await emitter.emit("error", error_data)

        if save_error is not None:
            warning_data = {
                "type": "warning",
                "content": "回答已生成，但会话记录保存失败，刷新后本轮对话可能不可见",
            }
            yield await emitter.emit("warning", warning_data)

        done_data: dict[str, Any] = {"type": "done", "content": ""}
        # issue #510 第二步：终帧携带请求编号（与事件/日志/JSONL 可关联）。
        done_request_id = resolve_request_id(request)
        if done_request_id:
            done_data["request_id"] = done_request_id
        if body.session_id:
            # saved=false 专门标记"本轮落库出错"（None 且无异常 = 越权拒绝或空回复，
            # 两者都不写、也都没有落库错误）。
            done_data["saved"] = save_error is None and _final_save_allowed(
                last_event_type, answers
            )
        if assistant_message_id:
            done_data["message_id"] = assistant_message_id
        # HITL：暂停/取消时如实盖章任务态——前端据此显示"等待审批/已取消"，
        # 而不是把流结束静默当作完成（诚实的流终结信号）。
        if last_event_type == "approval_required":
            done_data["task_state"] = "waiting_approval"
        elif last_event_type == "plan_approval_required":
            # B：计划审批挂起——如实盖章（前端保持计划卡在屏）。
            done_data["task_state"] = "waiting_plan_approval"
        elif last_event_type == "run_cancelled":
            done_data["task_state"] = "cancelled"
        if answers.task_state and last_event_type not in (
            "approval_required",
            "plan_approval_required",
            "run_cancelled",
        ):
            done_data["task_state"] = answers.task_state
        if (
            answers.terminal_answer
            and answers.task_state != "failed"
            and last_event_type
            not in ("approval_required", "plan_approval_required", "run_cancelled", "error")
        ):
            done_data["final_answer"] = answers.terminal_answer
        yield await emitter.emit("done", done_data)

    return _sse_response(event_stream())


# ── Checkpoint / Resume（issue #201 最小版）───────────────────────────────────


async def _fallback_resume_config(user_id: int) -> AgentConfig:
    """快照缺失/损坏（安全降级路径）时 resume 用的规则：用户已保存配置为基底，
    并强制合并服务端禁用清单（与 _build_agent_config 同一安全保证）。"""
    config = await AgentConfig.load_from_redis(f"user:{user_id}") or AgentConfig()
    config.disabled_tools = _merge_disabled_tools(config.disabled_tools)
    return config


@router.get("/tasks")
async def list_agent_tasks(
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    current_user: User = Depends(require_scope("chat:read")),
    db: AsyncSession = Depends(get_db),
):
    """最近任务列表（回放消费面的发现性入口）。

    - 归属纪律与 GET /tasks/{id} 完全一致：403（无组织）/ 本人 + 严格同组织；
    - 每条任务带 `has_replay` 布尔——完成态（或任何已落回放的 run）标出
      "有回放可看"，前端据此渲染「回放」入口；无数据如实 False（不虚标）。
    """
    effective_org_id = await require_organization(current_user, db)
    total, rows = await checkpoint.list_tasks(
        user_id=current_user.id,
        organization_id=effective_org_id,
        offset=(page - 1) * page_size,
        limit=page_size,
    )

    flags = await asyncio.gather(*(_replay_engine.has_replay(t.id) for t in rows)) if rows else []
    data = [
        {**checkpoint.task_to_status_dict(t), "has_replay": has_replay}
        for t, has_replay in zip(rows, flags, strict=True)
    ]
    return {
        "success": True,
        "data": {"tasks": data, "total": total, "page": page, "page_size": page_size},
    }


@router.get("/tasks/{task_id}")
async def get_agent_task(
    task_id: str,
    current_user: User = Depends(require_scope("chat:read")),
    db: AsyncSession = Depends(get_db),
):
    """任务状态视图（checkpoint/resume 的发现性入口；只读行、不解快照）。

    - 403：未登录 / 用户无组织上下文（S3 纪律，与 /chat 完全一致——无组织用户
      绝不带着 None 组织上下文去读任务，那会放行"已被移出组织的前成员"在旧
      组织上读取任务，评审 B1）；
    - 404：任务不存在 / 非本人 / 组织不一致（不区分，避免泄露归属）。
    - HITL：waiting_approval 时附带审批详情（approval：工具/参数/风险/时限 +
      approval_expired 只读判定）——刷新/重连后的"回到审批现场"入口。
    - has_replay：该任务是否有可回放数据（前端据此决定是否亮出「查看回放」）。
    """
    effective_org_id = await require_organization(current_user, db)
    task = await checkpoint.load_task(
        task_id=task_id,
        user_id=current_user.id,
        organization_id=effective_org_id,
    )
    data = checkpoint.task_to_status_dict(task)
    data["has_replay"] = await _replay_engine.has_replay(task_id)
    if task.status == TaskStatus.WAITING_APPROVAL:
        pending = await checkpoint.get_pending_approval(task_id)
        if pending is not None:
            from app.agent import approval as _approval

            data["approval"] = pending
            data["approval_expired"] = _approval.approval_expired(pending)
    elif task.status == TaskStatus.WAITING_PLAN_APPROVAL:
        # B：等待计划审批时的现场（刷新/重连回到计划卡的入口）。
        pending_plan = await checkpoint.get_pending_plan_approval(task_id)
        if pending_plan is not None:
            data["plan_approval"] = pending_plan
    return {"success": True, "data": data}


@router.get("/tasks/{task_id}/stream")
async def stream_agent_task(
    task_id: str,
    request: Request,
    current_user: User = Depends(require_scope("chat:read")),
    db: AsyncSession = Depends(get_db),
):
    """批次四十八：跟随/续读 queue 模式 run 的事件流（SSE）。

    - 归属闸门与 GET /tasks/{id} 完全一致（403 无组织 / 404 非本人或跨组织）；
    - 无 ``Last-Event-ID``：从事件流起点回放并继续 tail（close enqueue/follow
      竞态）；
    - ``Last-Event-ID``：Redis Stream 条目 id（即 SSE ``id:``）——从该条之后
      回放，再转 live；游标已被 MAXLEN 裁剪或流不存在 → ``SSE_RESUME_GONE``；
    - 心跳是 SSE 注释帧（``: ping``），不写入事件流；
    - 终态条目（transport 标记 terminal=1）发出后流结束。
    - DB 已终态但事件流缺失（过期/从未产生）时，经 DB 读回补一帧诚实的 done。
    """
    effective_org_id = await require_organization(current_user, db)
    await checkpoint.load_task(
        task_id=task_id,
        user_id=current_user.id,
        organization_id=effective_org_id,
    )
    headers = getattr(request, "headers", None)
    last_event_id = headers.get("Last-Event-ID") if headers else None

    async def _probe_task_state() -> str | None:
        return await runtime_claim.read_task_state(task_id)

    async def event_stream():
        async for frame in runtime_follower.follow_run_events(
            task_id,
            last_event_id=last_event_id,
            terminal_probe=_probe_task_state,
        ):
            yield runtime_follower.encode_frame(frame)

    return _sse_response(event_stream())


@router.get("/tasks/{task_id}/replay")
async def get_agent_task_replay(
    task_id: str,
    format_: Literal["json", "text"] = Query("json", alias="format"),
    current_user: User = Depends(require_scope("chat:read")),
    db: AsyncSession = Depends(get_db),
):
    """执行回放读取（Redis 优先 → 本地 benchmark/replay/ 兜底；无数据如实 404）。

    - 403：无组织上下文（与 GET /tasks/{id} 同纪律）；
    - 404 TASK_NOT_FOUND：任务不存在 / 非本人 / 组织不一致——回放数据含查询
      原文与执行细节，必须先过与任务状态视图同一个归属闸门，绝不按裸 task_id
      放行；
    - 404 REPLAY_NOT_FOUND：任务存在但没有回放数据（未完整结束 / 已过期 /
      从未落盘）——诚实空态：**绝不**编造空轨迹冒充"有回放"；
    - format=json（默认）：结构化 timeline（字段与 ExecutionContext.to_dict()
      写侧逐字对齐，见 ReplayEngine.format_timeline）；
    - format=text：format_replay 的人类可读文本（CLI 同款格式，原样保留）。
    """
    effective_org_id = await require_organization(current_user, db)
    await checkpoint.load_task(
        task_id=task_id,
        user_id=current_user.id,
        organization_id=effective_org_id,
    )
    ctx = await _replay_engine.load(task_id, exact=True)
    if ctx is None:
        raise NotFoundError(
            "该任务没有可回放的数据",
            error_code="REPLAY_NOT_FOUND",
            detail={"task_id": task_id},
        )
    if format_ == "text":
        return {
            "success": True,
            "data": {
                "task_id": task_id,
                "format": "text",
                "text": _replay_engine.format_replay(ctx),
            },
        }
    return {"success": True, "data": _replay_engine.format_timeline(ctx)}


@router.post("/tasks/{task_id}/resume")
async def resume_agent_task(
    task_id: str,
    request: Request,
    current_user: User = Depends(require_scope("chat:write")),
    db: AsyncSession = Depends(get_db),
):
    """从 checkpoint 恢复中断的任务（SSE 流；事件契约与 /chat 完全一致）。

    - 200：从断点继续执行，事件流正常产出（不回放中断前事件——最小版边界）；
    - 403：未登录 / 用户无组织上下文（S3 纪律，与 /chat 一致；无组织用户不得在
      "旧组织"的执行上下文里续跑任务——评审 B1）；
    - 404：任务不存在 / 非本人 / 组织不一致（不区分）；
    - 409：任务已终态，或正被另一个 resume 持有（detail 回带当前 state）。

    预检与认领（prepare_resume）必须在开流之前完成：HTTP 状态码只在开始
    流式输出前可写，403/404/409 语义全靠它拍板。
    """
    effective_org_id = await require_organization(current_user, db)
    # B2/B4：续传请求（Last-Event-ID）在认领之前只回放，不重复跑、不卡 RUNNING。
    replay_response = await _replay_only_response(
        task_id=task_id,
        effective_org_id=effective_org_id,
        current_user=current_user,
        request=request,
    )
    if replay_response is not None:
        return replay_response
    # 批次十四 C4：续跑会在流内真实调用 LLM——配额必须在认领/开流前以 HTTP 429
    # 拒绝（回放请求已在上面短路：只回放缓冲，不消耗 token）。
    await organization_settings_service.ensure_monthly_quota(
        db, effective_org_id, user=current_user, request=request
    )
    # 批次四十八：queue 模式下 RUNNING + 活跃 runtime 租约 = worker 正在执行；
    # 此时走 inline resume 会与 worker 双跑。409 拒绝（租约过期/暂停态无租约时
    # 照常放行——审批恢复的目标任务在暂停时已释放 worker 租约）。
    queue_mode = runtime_mode() == "queue"
    if queue_mode:
        gate_task = await checkpoint.load_task(
            task_id=task_id,
            user_id=current_user.id,
            organization_id=effective_org_id,
        )
        if gate_task.status == TaskStatus.RUNNING and await runtime_store.lease_exists(task_id):
            raise checkpoint.TaskBusyError(
                "任务正由 Agent Runtime worker 执行，请稍后重试或先取消",
                detail={"task_id": task_id, "state": "running"},
            )
        task, payload = await checkpoint.prepare_queue_resume(
            task_id=task_id,
            user_id=current_user.id,
            organization_id=effective_org_id,
        )
        if not checkpoint.is_ready_final_snapshot(payload):
            # Batch 53: queue-mode resume re-arms ownership/config and enqueues a
            # manual_resume continuation; the worker executes it (never inline).
            cursor = await _safe_last_run_event_id(task_id)
            try:
                await runtime_queue_resume.arm_continuation(
                    task,
                    payload,
                    claim_kind="manual_resume",
                    request_id=resolve_request_id(request),
                )
            except runtime_store.RuntimeConfigError as exc:
                logger.error(
                    "恢复续跑配置重建失败（task=%s）: %s", log_safe(task_id), log_safe(exc)
                )
                raise UnprocessableEntityError("任务状态已更新，但续跑配置重建失败；请重试恢复")
            except runtime_store.RuntimeUnavailable as exc:
                logger.error("恢复续跑入队失败（task=%s）: %s", log_safe(task_id), log_safe(exc))
                raise ServiceUnavailableError(
                    "任务状态已更新，但重新入队失败；协调存储恢复后可经对账继续，或稍后重试恢复"
                )
            raw_owner_id = getattr(task, "user_id", None)
            return _queue_continuation_response(
                task_id=task_id,
                query=task.query,
                session_id=(payload or {}).get("session_id") or getattr(task, "session_id", None),
                run_started_at=task.created_at,
                request=request,
                current_user=current_user,
                effective_org_id=effective_org_id,
                last_event_id=cursor,
                lead_message="任务已重新入队…",
                owner_user_id=int(raw_owner_id) if raw_owner_id is not None else current_user.id,
            )
        # Ready final snapshot is a read-only delivery replay: keep it inline,
        # but hand ownership back so reconciliation cannot race it.
        await checkpoint.revoke_runtime_ownership(task_id)
    else:
        task, payload = await agent_service.prepare_resume(
            task_id,
            user_id=current_user.id,
            organization_id=effective_org_id,
        )
    session_id = (payload or {}).get("session_id") or getattr(task, "session_id", None)
    # final_answer 优先级由统一累加器处理；legacy partial 仅用于旧 v1。
    answers = FinalAnswerAccumulator(payload)
    fallback_config = await _fallback_resume_config(current_user.id)
    # 个人 AI 模型设置（与 /agent/chat 同源）：续跑/审批续跑同样使用用户模型。
    llm_resolution = await resolve_for_user(db, current_user)

    async def event_stream():
        assistant_message_id = None
        save_error: str | None = None
        last_event_type = ""
        # issue #480 §5.2：流键 = 会话 id，解析不到时退回 task_id。
        emitter = SSEStream(session_id or task_id, scope=f"u{current_user.id}")
        try:
            async for event in agent_service.resume_chat(
                task_id,
                user_id=current_user.id,
                config=fallback_config,
                claim=False,  # 已在上方 prepare_resume 认领（HTTP 409 语义在开流前）
                request_id=resolve_request_id(request),  # issue #510：resume 请求编号
                llm_client=(llm_resolution.client if llm_resolution.source == "user" else None),
                llm_model=(llm_resolution.model if llm_resolution.source == "user" else None),
            ):
                last_event_type = event.type
                sse_data = public_agent_event_data(event)
                emitter.bind(getattr(event, "task_id", None))
                yield await emitter.emit(event.type, sse_data)
                answers.add(event)

            # 收尾补写会话（与 /chat 同口径）。能走到这里说明原流从未完成落库
            # （任务可恢复 ⇒ chat 的正常收尾分支没跑过），不存在重复写入窗口。
            # HITL：resume 流也可能再次暂停（多审批循环）或被取消——不落半成品
            # （同 /chat 口径），等这次 run 真正完成时再补写。
            # org 与 /chat 同链（issue #277/R2 对齐）：传 resolved org
            # （effective_org_id，含 token 组织回退 / 无组织超管回源），
            # 不传 raw current_user.organization_id——两者对回退用户不相等。
            if session_id and _final_save_allowed(last_event_type, answers):
                try:
                    assistant_message_id = await _save_session_interaction(
                        session_id,
                        current_user.id,
                        task.query,
                        effective_org_id,
                        answers.answer,
                        bypass_org=_bound_org_bypass(current_user),
                        agent_task_id=task_id,
                        # Resume/approval completion is the authoritative answer
                        # for this task: correct a stale failure-derived assistant
                        # row left by older legacy builds without adding a row.
                        replace_existing_assistant=True,
                        run_started_at=task.created_at,
                    )
                    if answers.answer and assistant_message_id is None:
                        save_error = "session_save_rejected"
                except Exception as save_exc:
                    # issue #301 批 D（#22）：与 /chat 同口径——落库失败显式告知。
                    save_error = log_safe(save_exc)
                    logger.error(
                        "Failed to persist resumed interaction (session=%s user=%s): %s",
                        session_id,
                        current_user.id,
                        save_error,
                        exc_info=True,
                    )
        except Exception as e:
            # W0-5：完整异常/堆栈只进服务端日志；客户端收映射后通用文案。
            request_id = resolve_request_id(request)
            logger.error(
                "Agent resume error (request_id=%s org=%s user=%s): %s",
                log_safe(request_id),
                effective_org_id,
                current_user.id,
                log_safe(e),
                exc_info=True,
            )
            error_data = {
                "type": "error",
                "content": public_exception_message(
                    e, request_id, generic="Agent 恢复执行出错，请稍后重试"
                ),
            }
            yield await emitter.emit("error", error_data)

        if save_error is not None:
            warning_data = {
                "type": "warning",
                "content": "回答已生成，但会话记录保存失败，刷新后本轮对话可能不可见",
            }
            yield await emitter.emit("warning", warning_data)

        done_data: dict[str, Any] = {"type": "done", "content": "", "task_id": task_id}
        done_request_id = resolve_request_id(request)  # issue #510：resume 请求编号
        if done_request_id:
            done_data["request_id"] = done_request_id
        if session_id:
            done_data["saved"] = save_error is None and _final_save_allowed(
                last_event_type, answers
            )
        if assistant_message_id:
            done_data["message_id"] = assistant_message_id
        # HITL：同 /chat——再次暂停/取消时如实盖章任务态。
        if last_event_type == "approval_required":
            done_data["task_state"] = "waiting_approval"
        elif last_event_type == "plan_approval_required":
            # B：计划审批挂起——如实盖章（前端保持计划卡在屏）。
            done_data["task_state"] = "waiting_plan_approval"
        elif last_event_type == "run_cancelled":
            done_data["task_state"] = "cancelled"
        if answers.task_state and last_event_type not in (
            "approval_required",
            "plan_approval_required",
            "run_cancelled",
        ):
            done_data["task_state"] = answers.task_state
        if (
            answers.terminal_answer
            and answers.task_state != "failed"
            and last_event_type
            not in ("approval_required", "plan_approval_required", "run_cancelled", "error")
        ):
            done_data["final_answer"] = answers.terminal_answer
        yield await emitter.emit("done", done_data)

    return _sse_response(event_stream())


# ── HITL：审批应答 / 协作式取消（app/agent/approval.py 的 HTTP 面）────────────


class TaskApprovalRequest(BaseModel):
    decision: Literal["approve", "deny"] = Field(
        ..., description="审批决定：approve=批准执行 / deny=拒绝（结构化失败喂给反思链路）"
    )
    approval_id: str | None = Field(
        None,
        max_length=128,
        description=(
            "动作绑定（批次五十三）：approval_required 事件携带的 args_hash"
            "（或 tool_call_id）。与当前待审批项不匹配 → 409 TASK_APPROVAL_STALE。"
        ),
    )
    modified_instruction: str | None = Field(
        None,
        max_length=2000,
        description="改指令续跑（仅 approve 生效）：附加人工指导，注入后续步骤提示词",
    )
    note: str | None = Field(
        None, max_length=500, description="备注（拒绝理由等；透传给反思上下文）"
    )


@router.post("/tasks/{task_id}/approval")
async def decide_agent_task_approval(
    task_id: str,
    body: TaskApprovalRequest,
    request: Request,
    current_user: User = Depends(require_scope("chat:write")),
    db: AsyncSession = Depends(get_db),
):
    """审批应答（approve / deny / 改指令）→ 记账 + 认领 + SSE 续跑。

    语义（app/agent/approval.py 的模块契约）：
    - approve：批准的具体行动 = (tool_name, args 指纹)——粘滞于本 run，同调用
      不再打扰；续跑复用 checkpoint/resume 链（同一步骤重跑一次，at-least-once
      语义与既有 resume 一致）。
    - deny：该调用**不执行**，以结构化失败 approval_denied 喂给反思器继续/收敛
      （粘滞：同 (tool, args) 本 run 内不再执行、也不再打扰人类）。
    - approve + modified_instruction：改指令续跑——指令作为人工指导注入后续
      步骤提示词（见 loop.run 的 human_guidance）。
    续跑可能再次停在下一个未决审批点：流内再发 approval_required，done 带
    task_state=waiting_approval（前端回到审批卡片）。

    - 200：决定已记账，从暂停点续跑（SSE；事件契约与 /chat 一致）；
    - 403/404/409：与 resume 同纪律（预检必须在开流前完成）。409 细分：
      TASK_NOT_WAITING_APPROVAL（状态不符/无待审批请求，含审批超时——
      超时如实置 FAILED(approval_timeout)，**绝不**伪装成"被拒绝"）、
      TASK_NOT_RESUMABLE（已终态，含已取消）、TASK_BUSY（并发应答）。
    """
    effective_org_id = await require_organization(current_user, db)
    replay_response = await _replay_only_response(
        task_id=task_id,
        effective_org_id=effective_org_id,
        current_user=current_user,
        request=request,
    )
    if replay_response is not None:
        return replay_response
    # 批次十四 C4：审批续跑会真实调用 LLM——与 resume 同口径，在记账/认领/
    # 开流前以 HTTP 429 拒绝（纯回放已在上方短路，不受配额影响）。
    await organization_settings_service.ensure_monthly_quota(
        db, effective_org_id, user=current_user, request=request
    )
    # 批次五十六：统一审批收件箱允许组织管理员（+VIEW_ORGANIZATION）应答本组织
    # 他人的审批。判定先于读行：非管理员只会看到 owner-only 的 404 语义。
    # 判定失败按 fail-closed 处理（保留 owner-only），不因权限查询故障放宽授权。
    try:
        allow_org_admin = await is_org_approval_supervisor(db, current_user, effective_org_id)
    except Exception as exc:  # noqa: BLE001 — 授权查询故障绝不放大权限
        logger.warning(
            "组织管理员审批判定失败，按 owner-only 处理 (user=%s org=%s): %s",
            log_safe(str(current_user.id)),
            log_safe(str(effective_org_id)),
            log_safe(exc),
        )
        allow_org_admin = False
    queue_mode = runtime_mode() == "queue"
    if queue_mode:
        # Ownership/org check BEFORE the lease probe: a non-owner must get 404
        # and must not be able to use 409-vs-404 as a task-existence oracle.
        await checkpoint.load_task(
            task_id=task_id,
            user_id=current_user.id,
            organization_id=effective_org_id,
            allow_org_admin=allow_org_admin,
        )
        if await runtime_store.lease_exists(task_id):
            # The pause path releases the worker lease before the decision is
            # visible; a still-held lease means the worker is between
            # mark_waiting and its final release.  Re-enqueueing now would be
            # swallowed as lease-busy — reject with the existing 409 semantics.
            raise checkpoint.TaskBusyError(
                "任务仍由 Agent Runtime worker 持有租约，请稍后重试",
                detail={"task_id": task_id, "state": "running"},
            )
    task, payload, decision_record = await checkpoint.apply_approval_decision(
        task_id=task_id,
        user_id=current_user.id,
        organization_id=effective_org_id,
        decision=body.decision,
        modified_instruction=body.modified_instruction,
        note=body.note,
        approval_id=body.approval_id,
        queue_resume=queue_mode,
        allow_org_admin=allow_org_admin,
    )
    session_id = (payload or {}).get("session_id") or getattr(task, "session_id", None)
    logger.info(
        "审批应答 (task=%s, decision=%s, tool=%s, by=%s)",
        log_safe(task_id),
        decision_record.get("decision"),
        log_safe(str(decision_record.get("tool_name"))),
        current_user.id,
    )
    if queue_mode:
        # Batch 53: queue mode never executes the continuation inline.  The
        # decision CAS already moved the run to RUNNING; re-arm owner/config and
        # enqueue an explicit approval_resume delivery for a worker to claim.
        cursor = await _safe_last_run_event_id(task_id)
        try:
            await runtime_queue_resume.arm_continuation(
                task,
                payload,
                claim_kind="approval_resume",
                request_id=resolve_request_id(request),
            )
        except runtime_store.RuntimeConfigError as exc:
            logger.error("审批续跑配置重建失败（task=%s）: %s", log_safe(task_id), log_safe(exc))
            raise UnprocessableEntityError("审批已记录，但续跑配置重建失败；请改用恢复接口重试")
        except runtime_store.RuntimeUnavailable as exc:
            logger.error("审批续跑入队失败（task=%s）: %s", log_safe(task_id), log_safe(exc))
            raise ServiceUnavailableError(
                "审批已记录，但任务重新入队失败；协调存储恢复后可经对账继续，或稍后重试恢复"
            )
        raw_owner_id = getattr(task, "user_id", None)
        return _queue_continuation_response(
            task_id=task_id,
            query=task.query,
            session_id=session_id,
            run_started_at=task.created_at,
            request=request,
            current_user=current_user,
            effective_org_id=effective_org_id,
            last_event_id=cursor,
            lead_message="审批已受理，任务已重新入队…",
            owner_user_id=int(raw_owner_id) if raw_owner_id is not None else current_user.id,
        )
    # F1（批次五十六评审）：审批可能由组织管理员代答，但续跑必须使用
    # **任务所有者**身份——checkpoint 的 load_for_resume 是 owner-only；若沿用
    # 管理员身份会在记账/CAS 已提交后失败，把任务留在 RUNNING 且租约悬置。
    resume_user_id = int(task.user_id)
    resume_user = (
        current_user
        if getattr(current_user, "id", None) == resume_user_id
        else await db.get(User, resume_user_id)
    )

    async def _release_lease_after_failed_resume() -> None:
        """续跑未接管时归还本请求持有的 inline 租约（避免 900s TaskBusy）。

        只在本任务仍 RUNNING（没有走到终态/暂停）时释放：终态/暂停路径已由
        resume_chat 的收尾释放，重复删除可能误删后续 resume 的新租约。
        """
        try:
            row = await checkpoint.load_task_row(task_id)
        except Exception:  # noqa: BLE001 — 状态不可读时按最坏情形归还
            row = None
        if row is None or row.status == TaskStatus.RUNNING:
            await checkpoint.release_task(task_id)

    # final_answer 优先级由统一累加器处理；legacy partial 仅用于旧 v1。
    answers = FinalAnswerAccumulator(payload)
    try:
        fallback_config = await _fallback_resume_config(resume_user_id)
        # 个人 AI 模型设置（与 /agent/chat 同源）：使用任务所有者的模型。
        if resume_user is not None:
            llm_resolution = await resolve_for_user(db, resume_user)
        else:
            llm_resolution = await resolve_for_user(db, user_id=resume_user_id)
    except Exception:
        await _release_lease_after_failed_resume()
        raise

    async def event_stream():
        assistant_message_id = None
        save_error: str | None = None
        last_event_type = ""
        emitter = SSEStream(session_id or task_id, scope=f"u{resume_user_id}")
        try:
            async for event in agent_service.resume_chat(
                task_id,
                user_id=resume_user_id,
                config=fallback_config,
                claim=False,  # 已在上方 apply_approval_decision 认领（HTTP 409 在开流前）
                request_id=resolve_request_id(request),  # issue #510：审批续跑请求编号
                llm_client=(llm_resolution.client if llm_resolution.source == "user" else None),
                llm_model=(llm_resolution.model if llm_resolution.source == "user" else None),
            ):
                last_event_type = event.type
                sse_data = public_agent_event_data(event)
                emitter.bind(getattr(event, "task_id", None))
                yield await emitter.emit(event.type, sse_data)
                answers.add(event)

            # 会话补写：只在 run 真正完成时（再次暂停/取消不写半成品，同 /chat 口径）。
            if session_id and _final_save_allowed(last_event_type, answers):
                try:
                    assistant_message_id = await _save_session_interaction(
                        session_id,
                        resume_user_id,
                        task.query,
                        effective_org_id,
                        answers.answer,
                        bypass_org=_resume_save_bypass_org(current_user, resume_user),
                        agent_task_id=task_id,
                        # Resume/approval completion is the authoritative answer
                        # for this task: correct a stale failure-derived assistant
                        # row left by older legacy builds without adding a row.
                        replace_existing_assistant=True,
                        run_started_at=task.created_at,
                    )
                    if answers.answer and assistant_message_id is None:
                        save_error = "session_save_rejected"
                except Exception as save_exc:
                    save_error = log_safe(save_exc)
                    logger.error(
                        "Failed to persist approved interaction (session=%s user=%s): %s",
                        session_id,
                        resume_user_id,
                        save_error,
                        exc_info=True,
                    )
        except Exception as e:
            # W0-5：完整异常/堆栈只进服务端日志；客户端收映射后通用文案。
            request_id = resolve_request_id(request)
            logger.error(
                "Agent approval resume error (request_id=%s org=%s actor=%s owner=%s): %s",
                log_safe(request_id),
                effective_org_id,
                current_user.id,
                resume_user_id,
                log_safe(e),
                exc_info=True,
            )
            await _release_lease_after_failed_resume()
            error_data = {
                "type": "error",
                "content": public_exception_message(
                    e, request_id, generic="Agent 审批续跑出错，请稍后重试"
                ),
            }
            yield await emitter.emit("error", error_data)
        except BaseException:
            # 客户端断流（GeneratorExit）/取消：resume_chat 可能尚未进入自己的
            # try/finally，租约仍在本次请求名下——归还后原样抛出。
            await _release_lease_after_failed_resume()
            raise

        if save_error is not None:
            warning_data = {
                "type": "warning",
                "content": "回答已生成，但会话记录保存失败，刷新后本轮对话可能不可见",
            }
            yield await emitter.emit("warning", warning_data)

        done_data: dict[str, Any] = {
            "type": "done",
            "content": "",
            "task_id": task_id,
            "decision": decision_record.get("decision"),
        }
        done_request_id = resolve_request_id(request)  # issue #510：审批续跑请求编号
        if done_request_id:
            done_data["request_id"] = done_request_id
        if session_id:
            done_data["saved"] = save_error is None and _final_save_allowed(
                last_event_type, answers
            )
        if assistant_message_id:
            done_data["message_id"] = assistant_message_id
        if last_event_type == "approval_required":
            done_data["task_state"] = "waiting_approval"
        elif last_event_type == "plan_approval_required":
            # B：计划审批挂起——如实盖章（前端保持计划卡在屏）。
            done_data["task_state"] = "waiting_plan_approval"
        elif last_event_type == "run_cancelled":
            done_data["task_state"] = "cancelled"
        if answers.task_state and last_event_type not in (
            "approval_required",
            "plan_approval_required",
            "run_cancelled",
        ):
            done_data["task_state"] = answers.task_state
        if (
            answers.terminal_answer
            and answers.task_state != "failed"
            and last_event_type
            not in ("approval_required", "plan_approval_required", "run_cancelled", "error")
        ):
            done_data["final_answer"] = answers.terminal_answer
        yield await emitter.emit("done", done_data)

    return _sse_response(event_stream())


# ── B：计划审批（plan_approval_mode=always 的 HTTP 面）───────────────────────


class PlanStepEdit(BaseModel):
    """编辑后的步骤（白名单字段；与快照 PlanStep 形状对齐的子集）。"""

    id: str = Field(..., min_length=1, max_length=36, description="步骤 id（唯一）")
    description: str = Field(..., min_length=1, max_length=2000, description="步骤描述")
    dependencies: list[str] = Field(
        default_factory=list, max_length=20, description="依赖的步骤 id（必须在列表内）"
    )
    tool_hint: str | None = Field(None, max_length=100, description="建议工具名（可空）")


class TaskPlanApprovalRequest(BaseModel):
    """计划审批决定：approve（照计划执行）/ edit（校验后替换步骤再执行）/ reject（带理由重规划一次）。"""

    decision: Literal["approve", "edit", "reject"]
    plan_id: str | None = Field(
        None,
        max_length=64,
        description=(
            "动作绑定（批次五十三）：待审批计划的 plan_id；与当前 pending 不匹配 → "
            "409 TASK_APPROVAL_STALE。省略 = 旧客户端兼容。"
        ),
    )
    edited_steps: list[PlanStepEdit] | None = Field(
        None, max_length=50, description="edit 必填：整体替换计划的步骤列表（1..50）"
    )
    note: str | None = Field(
        None,
        max_length=500,
        description="拒绝理由（透传为重规划反馈）；edit/approve 时忽略",
    )

    @model_validator(mode="after")
    def _validate_decision_payload(self):
        """决策 × 载荷一致性（非法输入由 FastAPI 自然映射 422）。"""
        if self.decision == "edit":
            if not self.edited_steps:
                raise ValueError("edit 决策必须提供 edited_steps（至少 1 个步骤）")
            ids = [s.id for s in self.edited_steps]
            if len(set(ids)) != len(ids):
                raise ValueError("edited_steps 的 id 必须唯一")
            id_set = set(ids)
            for s in self.edited_steps:
                unknown = [d for d in s.dependencies if d not in id_set]
                if unknown:
                    raise ValueError(f"步骤 {s.id} 的 dependencies 引用了不存在的步骤: {unknown}")
                if s.id in s.dependencies:
                    raise ValueError(f"步骤 {s.id} 不能依赖自身")
        elif self.edited_steps:
            raise ValueError("edited_steps 仅在 decision=edit 时可携带")
        return self


@router.post("/tasks/{task_id}/plan-approval")
async def decide_agent_task_plan_approval(
    task_id: str,
    body: TaskPlanApprovalRequest,
    request: Request,
    current_user: User = Depends(require_scope("chat:write")),
    db: AsyncSession = Depends(get_db),
):
    """计划审批应答（approve / edit / reject）→ 记账 + 认领 + 续跑。

    语义（app/agent/checkpoint.py 的 apply_plan_approval_decision）：
    - approve：照计划执行（resume 复用既有链）；
    - edit：校验步骤 schema（非法输入 422）后整体替换快照计划的步骤再执行；
    - reject：**带理由重规划一次**（note → planner 反馈）——上限 1 次；
      **再次拒绝 → 终态 rejected**（last_error 记理由，诚实失败原因），
      此决定无流可续，返回 JSON（非 SSE）。

    - 200 + SSE：approve/edit/reject#1 的续跑流（事件契约与 /chat 一致；
      可能再次停在计划审批点：流内再发 plan_approval_required）；
    - 200 + JSON：reject#2（终态 rejected，data.state="rejected"）；
    - 403/404/409：与 resume 同纪律；409 细分：TASK_NOT_WAITING_PLAN_APPROVAL
      （状态不符/无待审批计划）、TASK_NOT_RESUMABLE（已终态）、TASK_BUSY（并发）。
    """
    effective_org_id = await require_organization(current_user, db)
    replay_response = await _replay_only_response(
        task_id=task_id,
        effective_org_id=effective_org_id,
        current_user=current_user,
        request=request,
    )
    if replay_response is not None:
        return replay_response
    # 批次十四 C4：计划审批续跑同样会调用 LLM——记账/认领前先过配额（429），
    # 纯回放已在上面短路。
    await organization_settings_service.ensure_monthly_quota(
        db, effective_org_id, user=current_user, request=request
    )
    queue_mode = runtime_mode() == "queue"
    if queue_mode:
        await checkpoint.load_task(
            task_id=task_id,
            user_id=current_user.id,
            organization_id=effective_org_id,
        )
        if await runtime_store.lease_exists(task_id):
            raise checkpoint.TaskBusyError(
                "任务仍由 Agent Runtime worker 持有租约，请稍后重试",
                detail={"task_id": task_id, "state": "running"},
            )
    task, payload, record = await checkpoint.apply_plan_approval_decision(
        task_id=task_id,
        user_id=current_user.id,
        organization_id=effective_org_id,
        decision=body.decision,
        edited_steps=(
            [s.model_dump() for s in body.edited_steps]
            if body.decision == "edit" and body.edited_steps
            else None
        ),
        note=body.note,
        plan_id=body.plan_id,
        queue_resume=queue_mode,
    )
    logger.info(
        "计划审批应答 (task=%s, decision=%s, rejections=%s, by=%s)",
        log_safe(task_id),
        record.get("decision"),
        record.get("rejections"),
        current_user.id,
    )

    # 终态拒绝（reject#2）：决定已被受理并导致终态——JSON 回执（无流可续）。
    if record.get("terminal"):
        if queue_mode:
            # End the run stream with the honest terminal state; followers that
            # attach after the pause probe the DB anyway (belt and braces).
            try:
                await runtime_store.publish_event(
                    task_id,
                    "done",
                    {
                        "type": "done",
                        "content": "",
                        "task_id": task_id,
                        "task_state": "rejected",
                    },
                    terminal=True,
                )
            except runtime_store.RuntimeUnavailable as exc:
                logger.warning(
                    "计划拒绝终态事件发布失败（task=%s）: %s", log_safe(task_id), log_safe(exc)
                )
        return {
            "success": True,
            "data": {
                "task_id": task_id,
                "state": task.status.value,
                "decision": "reject",
                "rejections": record.get("rejections"),
                "message": record.get("message"),
            },
        }

    session_id = (payload or {}).get("session_id") or getattr(task, "session_id", None)
    if queue_mode:
        # Batch 53: no inline continuation in queue mode (same discipline as the
        # tool-approval endpoint).
        cursor = await _safe_last_run_event_id(task_id)
        try:
            await runtime_queue_resume.arm_continuation(
                task,
                payload,
                claim_kind="approval_resume",
                request_id=resolve_request_id(request),
            )
        except runtime_store.RuntimeConfigError as exc:
            logger.error(
                "计划审批续跑配置重建失败（task=%s）: %s", log_safe(task_id), log_safe(exc)
            )
            raise UnprocessableEntityError("计划审批已记录，但续跑配置重建失败；请改用恢复接口重试")
        except runtime_store.RuntimeUnavailable as exc:
            logger.error("计划审批续跑入队失败（task=%s）: %s", log_safe(task_id), log_safe(exc))
            raise ServiceUnavailableError(
                "计划审批已记录，但任务重新入队失败；协调存储恢复后可经对账继续，或稍后重试恢复"
            )
        raw_owner_id = getattr(task, "user_id", None)
        return _queue_continuation_response(
            task_id=task_id,
            query=task.query,
            session_id=session_id,
            run_started_at=task.created_at,
            request=request,
            current_user=current_user,
            effective_org_id=effective_org_id,
            last_event_id=cursor,
            lead_message="计划审批已受理，任务已重新入队…",
            owner_user_id=int(raw_owner_id) if raw_owner_id is not None else current_user.id,
        )
    answers = FinalAnswerAccumulator(payload)
    fallback_config = await _fallback_resume_config(current_user.id)
    # 个人 AI 模型设置（与 /agent/chat 同源）：续跑/审批续跑同样使用用户模型。
    llm_resolution = await resolve_for_user(db, current_user)

    async def event_stream():
        assistant_message_id = None
        save_error: str | None = None
        last_event_type = ""
        emitter = SSEStream(session_id or task_id, scope=f"u{current_user.id}")
        try:
            async for event in agent_service.resume_chat(
                task_id,
                user_id=current_user.id,
                config=fallback_config,
                claim=False,  # 已在上方 apply_plan_approval_decision 认领（HTTP 409 在开流前）
                request_id=resolve_request_id(request),  # issue #510：计划审批续跑请求编号
                llm_client=(llm_resolution.client if llm_resolution.source == "user" else None),
                llm_model=(llm_resolution.model if llm_resolution.source == "user" else None),
            ):
                last_event_type = event.type
                sse_data = public_agent_event_data(event)
                emitter.bind(getattr(event, "task_id", None))
                yield await emitter.emit(event.type, sse_data)
                answers.add(event)

            # 会话补写：只在 run 真正完成时（再次暂停/取消不写半成品，同 /chat 口径）。
            if session_id and _final_save_allowed(last_event_type, answers):
                try:
                    assistant_message_id = await _save_session_interaction(
                        session_id,
                        current_user.id,
                        task.query,
                        effective_org_id,
                        answers.answer,
                        bypass_org=_bound_org_bypass(current_user),
                        agent_task_id=task_id,
                        # Resume/approval completion is the authoritative answer
                        # for this task: correct a stale failure-derived assistant
                        # row left by older legacy builds without adding a row.
                        replace_existing_assistant=True,
                        run_started_at=task.created_at,
                    )
                    if answers.answer and assistant_message_id is None:
                        save_error = "session_save_rejected"
                except Exception as save_exc:
                    save_error = log_safe(save_exc)
                    logger.error(
                        "Failed to persist plan-approved interaction (session=%s user=%s): %s",
                        session_id,
                        current_user.id,
                        save_error,
                        exc_info=True,
                    )
        except Exception as e:
            # W0-5：完整异常/堆栈只进服务端日志；客户端收映射后通用文案。
            request_id = resolve_request_id(request)
            logger.error(
                "Agent plan-approval resume error (request_id=%s org=%s user=%s): %s",
                log_safe(request_id),
                effective_org_id,
                current_user.id,
                log_safe(e),
                exc_info=True,
            )
            error_data = {
                "type": "error",
                "content": public_exception_message(
                    e, request_id, generic="Agent 计划审批续跑出错，请稍后重试"
                ),
            }
            yield await emitter.emit("error", error_data)

        if save_error is not None:
            warning_data = {
                "type": "warning",
                "content": "回答已生成，但会话记录保存失败，刷新后本轮对话可能不可见",
            }
            yield await emitter.emit("warning", warning_data)

        done_data: dict[str, Any] = {
            "type": "done",
            "content": "",
            "task_id": task_id,
            "decision": record.get("decision"),
        }
        done_request_id = resolve_request_id(request)  # issue #510：计划审批续跑请求编号
        if done_request_id:
            done_data["request_id"] = done_request_id
        if session_id:
            done_data["saved"] = save_error is None and _final_save_allowed(
                last_event_type, answers
            )
        if assistant_message_id:
            done_data["message_id"] = assistant_message_id
        if last_event_type == "approval_required":
            done_data["task_state"] = "waiting_approval"
        elif last_event_type == "plan_approval_required":
            done_data["task_state"] = "waiting_plan_approval"
        elif last_event_type == "run_cancelled":
            done_data["task_state"] = "cancelled"
        if answers.task_state and last_event_type not in (
            "approval_required",
            "plan_approval_required",
            "run_cancelled",
        ):
            done_data["task_state"] = answers.task_state
        if (
            answers.terminal_answer
            and answers.task_state != "failed"
            and last_event_type
            not in ("approval_required", "plan_approval_required", "run_cancelled", "error")
        ):
            done_data["final_answer"] = answers.terminal_answer
        yield await emitter.emit("done", done_data)

    return _sse_response(event_stream())


@router.post("/tasks/{task_id}/cancel")
async def cancel_agent_task(
    task_id: str,
    current_user: User = Depends(require_scope("chat:write")),
    db: AsyncSession = Depends(get_db),
):
    """协作式取消（服务端停止协议；**诚实边界**：合作式，不是硬杀）。

    - waiting_approval / waiting_plan_approval / paused（无活跃流）：直接如实置
      终态 cancelled（200），并留下取消旗作围栏——并发/迟到的 approval、resume
      尝试都会被拒（state=cancelled），任务绝不复活；
    - running / pending / waiting_tool / waiting_human（可能有活跃流）：
      置取消旗（202，state=cancel_requested）。活跃 run 在下一个检查点
      （步间 / 工具前 / 阶段间）观察到并收敛：流内发 run_cancelled、任务置
      cancelled。**正在执行的工具调用 / LLM 调用不会被中断**——等它返回到
      检查点才生效（诚实：取消有个收敛窗口）；
    - 已终态：409 TASK_NOT_CANCELLABLE；已 cancelled → 幂等 200；
    - Redis 不可用（取消旗通道缺失）→ 503：**绝不**假装已受理取消。
    """
    effective_org_id = await require_organization(current_user, db)
    task = await checkpoint.load_task(
        task_id=task_id,
        user_id=current_user.id,
        organization_id=effective_org_id,
    )
    delivery_state = await checkpoint.read_final_delivery_state(task_id)
    if delivery_state is None:
        raise ServiceUnavailableError("最终提交状态未知，不能确认取消是否生效")
    if task.status in (TaskStatus.RUNNING, TaskStatus.COMPLETED) and delivery_state:
        return {
            "success": True,
            "data": {
                "task_id": task_id,
                "state": task.status.value,
                "cancel_requested": False,
                "message": "final_ready 已提交，迟到取消不生效",
            },
        }
    if task.status == TaskStatus.CANCELLED:
        return {
            "success": True,
            "data": {"task_id": task_id, "state": "cancelled", "already": True},
        }
    if task.is_terminal:
        raise checkpoint.TaskNotCancellableError(
            f"任务已处于终态 {task.status.value}，无法取消",
            detail={"task_id": task_id, "state": task.status.value},
        )
    if task.status in (
        TaskStatus.WAITING_APPROVAL,
        TaskStatus.WAITING_PLAN_APPROVAL,
        # issue #476：PAUSED 是 fork 克隆出的快照任务——没有活跃 run 去消费取消旗，
        # 必须与审批等待同款"DB 态权威收敛"（否则 202 永远不落地）。
        TaskStatus.PAUSED,
    ):
        # 无活跃流：DB 态权威收敛 + 取消旗围栏（拦并发应答/恢复的竞态窗口）。
        if task.status == TaskStatus.WAITING_PLAN_APPROVAL:
            waiting_label = "计划审批等待中"
        elif task.status == TaskStatus.PAUSED:
            waiting_label = "分叉快照任务"
        else:
            waiting_label = "审批等待中"
        # Batch 53: single-winner CAS against approval/plan-approval decisions.
        # Only one of {cancel, decision} may transition the row out of WAITING_*.
        won = await checkpoint.cancel_waiting_task(
            task_id,
            error=f"用户取消（{waiting_label}）",
            error_type="user_cancelled",
        )
        if won:
            # Best-effort flag fence (the DB terminal is already authoritative).
            await checkpoint.request_cancel(task_id)
            if runtime_mode() == "queue":
                try:
                    await runtime_store.publish_event(
                        task_id,
                        "done",
                        {
                            "type": "done",
                            "content": "",
                            "task_id": task_id,
                            "task_state": "cancelled",
                        },
                        terminal=True,
                    )
                except runtime_store.RuntimeUnavailable:
                    pass
            # 终态站内通知（best-effort 旁路；通知失败绝不影响刚落的 cancelled 终态）。
            await notify_task_terminal(task_id, TaskStatus.CANCELLED)
            return {"success": True, "data": {"task_id": task_id, "state": "cancelled"}}
        # Lost the CAS: a decision (or another actor) moved the row first.
        # Re-read and answer from the truth — never overwrite the winner.
        fresh = await checkpoint.load_task(
            task_id=task_id,
            user_id=current_user.id,
            organization_id=effective_org_id,
        )
        if fresh.status == TaskStatus.CANCELLED:
            return {
                "success": True,
                "data": {"task_id": task_id, "state": "cancelled", "already": True},
            }
        if fresh.is_terminal:
            raise checkpoint.TaskNotCancellableError(
                f"任务已处于终态 {fresh.status.value}，无法取消",
                detail={"task_id": task_id, "state": fresh.status.value},
            )
        # Approval won and the run is active again: cooperative + active cancel request.
        if not await checkpoint.request_cancel(task_id):
            raise ServiceUnavailableError("取消通道暂不可用（协调存储不可达），请稍后重试")
        active_interrupted = active_run_registry.cancel(task_id, reason="user_cancelled")
        return JSONResponse(
            status_code=202,
            content={
                "success": True,
                "data": {
                    "task_id": task_id,
                    "state": "cancel_requested",
                    "active_interrupted": active_interrupted,
                    "message": (
                        "审批已受理、任务已继续；已发出立即中断信号并将在检查点收敛"
                        if active_interrupted
                        else "审批已受理、任务已继续；取消请求将在下一个检查点收敛"
                    ),
                },
            },
        )
    if task.status == TaskStatus.PENDING and runtime_mode() == "queue":
        # 批次四十八：队列中尚未执行的任务——没有活跃 run 去消费取消旗，必须
        # DB 态权威收敛（否则 202 永远不落地）；取消旗作为围栏拦住并发领取，
        # 并向事件流补终态帧（已有 follower 在等时立即结束；失败不影响取消）。
        ok = await checkpoint.mark_terminal(
            task_id,
            TaskStatus.CANCELLED,
            error="用户取消（队列中尚未执行）",
            error_type="user_cancelled",
        )
        if not ok:
            raise ServiceUnavailableError("取消失败：任务状态未能落库，请重试")
        await checkpoint.request_cancel(task_id)
        try:
            await runtime_store.publish_event(
                task_id,
                "done",
                {
                    "type": "done",
                    "content": "",
                    "task_id": task_id,
                    "task_state": "cancelled",
                },
                terminal=True,
            )
        except runtime_store.RuntimeUnavailable:
            # 事件流不可达时取消仍然成立（DB 已是终态）；follower 会在下一次
            # DB 探测时收到诚实 done。
            pass
        await notify_task_terminal(task_id, TaskStatus.CANCELLED)
        return {"success": True, "data": {"task_id": task_id, "state": "cancelled"}}
    # 活跃运行期：置旗，并在同进程命中活跃句柄时立即中断在途调用（202 = 已受理）。
    if not await checkpoint.request_cancel(task_id):
        raise ServiceUnavailableError("取消通道暂不可用（协调存储不可达），请稍后重试")
    active_interrupted = active_run_registry.cancel(task_id, reason="user_cancelled")
    return JSONResponse(
        status_code=202,
        content={
            "success": True,
            "data": {
                "task_id": task_id,
                "state": "cancel_requested",
                "active_interrupted": active_interrupted,
                "message": "已发出取消请求；运行中的任务将立即中断并在检查点收敛为 cancelled",
            },
        },
    )


# ── 运行中转向（mid-run steering；见 app/agent/steering.py）────────────────────


class TaskSteerRequest(BaseModel):
    message: str = Field(
        ...,
        min_length=1,
        max_length=2000,
        description="运行中指导：下一个步边界注入后续步骤提示词（不打断当前步骤）",
    )

    @field_validator("message")
    @classmethod
    def _message_not_blank(cls, value: str) -> str:
        """判词 strip 后不得为空（评审 MINOR-A：纯空格消息曾以空串入队，
        步边界冒出内容为空的幻影 steer_applied）。422 明确拒绝 + 归一化。"""
        stripped = value.strip()
        if not stripped:
            raise ValueError("指导内容不能为空或仅空白")
        return stripped


@router.post("/tasks/{task_id}/steer")
async def steer_agent_task(
    task_id: str,
    body: TaskSteerRequest,
    current_user: User = Depends(require_scope("chat:write")),
    db: AsyncSession = Depends(get_db),
):
    """运行中转向：向 running / waiting_approval 的任务发送一句人工指导。

    语义（app/agent/steering.py 的模块契约）：
    - 不打断当前步骤；loop 在**下一个步边界**（步骤终态之后）取出，注入后续
      步骤提示词，并发 SSE ``steer_applied``（含消息摘要）；
    - waiting_approval（无活跃 run）：消息留在队列，审批恢复的 run 起点并入
      引导（与"改指令续跑"的 steering 通道合流）；
    - 缓冲有界（MAX_STEER_QUEUE=5）：满 → 429 如实拒绝（等消费后再发）；
      终态清缓冲。

    - 200：已入队（data.pending = 当前待消费条数）；
    - 403/404：与任务状态端点同纪律；
    - 409：任务不在可转向状态（仅 running / waiting_approval）；
    - 429：缓冲已满（STEER_BUFFER_FULL）；
    - 503：协调存储不可达——**绝不**假装已受理（诚实边界同取消旗）。
    """
    effective_org_id = await require_organization(current_user, db)
    task = await checkpoint.load_task(
        task_id=task_id,
        user_id=current_user.id,
        organization_id=effective_org_id,
    )
    if task.status not in (TaskStatus.RUNNING, TaskStatus.WAITING_APPROVAL):
        raise steering.TaskNotSteerableError(
            f"任务当前状态为 {task.status.value}，不能接收运行中指导"
            f"（仅 running / waiting_approval）",
            detail={"task_id": task_id, "state": task.status.value},
        )
    pending = await steering.push_steer(task_id, body.message)  # 已由校验器 strip
    if pending is None:
        raise ServiceUnavailableError("转向通道暂不可用（协调存储不可达），请稍后重试")
    if pending < 0:
        raise steering.SteerBufferFullError(
            f"转向缓冲已满（上限 {steering.MAX_STEER_QUEUE} 条），请等待 agent 消费后再发送",
            detail={"task_id": task_id, "pending": steering.MAX_STEER_QUEUE},
        )
    if task.status == TaskStatus.WAITING_APPROVAL:
        note = "任务正在等待审批；指导已入队，将并入审批恢复后的执行"
    else:
        note = "指导已入队；将在下一个步边界生效"
    logger.info(
        "转向入队 (task=%s, by=%s, pending=%d, state=%s)",
        log_safe(task_id),
        current_user.id,
        pending,
        task.status.value,
    )
    return {
        "success": True,
        "data": {
            "task_id": task_id,
            "state": "queued",
            "pending": pending,
            "message": note,
        },
    }


# ── Agent Feedback ──────────────────────────────────────────────────────
class AgentFeedbackRequest(BaseModel):
    message_id: str = Field(..., description="Assistant message ID to rate")
    feedback: int = Field(..., ge=-1, le=1, description="反馈: 1=点赞, 0=取消, -1=点踩")
    note: str | None = Field(None, max_length=500, description="反馈备注")


@router.post("/feedback")
async def agent_feedback(
    body: AgentFeedbackRequest,
    current_user: User = Depends(require_scope("chat:write")),
    db: AsyncSession = Depends(get_db),
):
    """Submit user feedback on an agent response.

    Thumbs-down feedback is recorded as a lesson in agent memory
    so the system learns from mistakes.
    """
    # W0-3 / T4 补漏：反馈是**写路径**——按消息 id 访问必须与详情/删除同一
    # org 口径（超管旁路 / 本组织 + 历史 NULL）。切到 B 组织后不得改写自己在
    # A 组织会话里消息的反馈；跨组织消息视同「不存在」（404），且不会触发
    # 后续 lesson 写入。
    scope = await resolve_session_access_scope(current_user, db)
    try:
        stmt = (
            select(ChatMessage)
            .join(ChatSession)
            .where(
                ChatMessage.id == body.message_id,
                ChatSession.user_id == current_user.id,
                *session_access_org_conditions(scope),
            )
        )
        message_obj = (await db.execute(stmt)).scalar_one_or_none()
        if not message_obj:
            raise NotFoundError("消息不存在或无权评价")

        message_obj.feedback = body.feedback
        if body.note is not None:
            message_obj.feedback_note = body.note
        await db.commit()

        # Record Prometheus metric
        fb_type = (
            "thumbs_up"
            if body.feedback == 1
            else ("thumbs_down" if body.feedback == -1 else "neutral")
        )
        AGENT_FEEDBACK_TOTAL.labels(feedback_type=fb_type).inc()

        # On negative feedback, record a lesson in agent memory so the
        # agent can learn from the mistake.
        if body.feedback == -1:
            try:
                from app.agent.memory_bridge import AgentMemoryBridge

                # Derive the agent_id from the session
                session_stmt = select(ChatSession).where(ChatSession.id == message_obj.session_id)
                session_result = await db.execute(session_stmt)
                session = session_result.scalar_one_or_none()
                if session:
                    # issue #277（评审 or1268 R2 收账）：lesson 命名空间的 org 必须与
                    # agent 运行侧同一条解析链（require_organization → resolved org，
                    # 含 token 组织回退 / 无组织超管回源）——运行读 42 而 feedback 按
                    # raw session.org 写 None 时，「自己写的 lesson 自己学不到」。
                    # （#268 只对齐了「无组织 ↔ 1 号组织」这一种组合。）
                    # 调用者完全无组织上下文时（无组织非超管）退回会话自身记录的
                    # org：与对应的无组织运行（/chat/stream useAgent 传 None）同键。
                    try:
                        lesson_org_id = await require_organization(current_user, db)
                    except AuthorizationError:
                        lesson_org_id = session.organization_id
                    bridge = AgentMemoryBridge(
                        agent_id=f"session:{message_obj.session_id}",
                        organization_id=lesson_org_id,
                        user_id=current_user.id,
                    )
                    await bridge.ensure_loaded()
                    lesson = body.note or "用户对 Agent 回应不满意（未提供具体说明）"
                    await bridge.record_lesson(
                        lesson=lesson,
                        trigger=f"User feedback on message: {message_obj.content[:100]}",
                        solution="需要改进回应质量",
                    )
            except Exception as mem_err:
                logger.warning(f"Failed to record feedback lesson: {mem_err}")

        return {"success": True, "message": "感谢您的反馈！"}
    except NotFoundError:
        raise
    except Exception as e:
        await db.rollback()
        logger.error(f"Agent feedback error: {e}")
        raise ValidationError(f"操作失败: {str(e)}")


# ── Tools & Skills ───────────────────────────────────────────────────────────


@router.get("/tools")
async def list_tools(
    current_user: User = Depends(require_scope("chat:read")),
):
    """List all available agent tools with their metadata.

    issue #509：活动面与 loop/executor/planner 同源（``list_active_tools``），但
    本端点保留“工具目录”契约：返回全部非 hidden 工具（31），并标注
    ``active_by_default`` / ``disabled_by_default`` / ``gated_by_predicate``。
    这样配置面板仍能开关门控工具，SDK 的 ``tools.list()`` 也不会从 39 突然缩到 10。
    """
    default_config = AgentConfig()
    active_names = {t.name for t in tool_registry.list_active_tools(default_config)}
    default_disabled = set(DEFAULT_DISABLED_TOOLS)
    tools = tool_registry.list_tools()  # 非 hidden 的工具目录

    return {
        "success": True,
        "data": [
            {
                "name": t.name,
                "description": t.description,
                "tags": t.tags,
                "parameters": t.parameters,
                "requires_auth": t.requires_auth,
                "active_by_default": t.name in active_names,
                # 保留既有字段名：true = 默认不注入（含配置禁用 / 门控 / 扩展面）。
                "disabled_by_default": t.name not in active_names,
                "gated_by_predicate": t.enabled_predicate is not None,
                "config_disabled": t.name in default_disabled,
            }
            for t in tools
        ],
        "total": len(tools),
        "active_by_default": len(active_names),
    }


@router.get("/skills")
async def list_skills(
    current_user: User = Depends(require_scope("chat:read")),
    db: AsyncSession = Depends(get_db),
):
    """List the org's reviewed+enabled skills（兼容面；不读 Redis）。

    批次十起技能库是评审门控的组织资产：本端点只返回 approved + enabled +
    哈希校验通过的版本，字段沿用旧契约（``success_rate`` 固定 0.0）。完整的
    列表/审核/版本/diff 在 ``/org-skills``。
    """
    from app.services import org_skill_service

    organization_id = await require_organization(current_user, db)
    data = await org_skill_service.list_runtime_skills(db, organization_id=organization_id)
    return {"success": True, "data": data}


# ── Session Management ──────────────────────────────────────────────────────


@router.get("/sessions")
async def list_sessions(
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    # 普通默认值即为查询参数；不用 Query(None)，否则直接调用（单测）会拿到
    # Query 对象而不是 None（issue #476 评审口径）。
    parent_session_id: str | None = None,
    # issue #496：会话列表读取需要 chat:read。
    current_user: User = Depends(require_scope("chat:read")),
    db: AsyncSession = Depends(get_db),
):
    """List agent sessions for the current user."""
    # B2 / D3：与 /chat/conversations 共用同一套 org + user 可见范围。
    # A2 口径：非超管 fail-closed（无组织 403），超管保留旁路（仍限本人）。
    org_id = await resolve_session_scope(current_user, db)
    try:
        skip = (page - 1) * page_size
        conditions = session_visibility_conditions(current_user, org_id)
        # issue #476：列表支持按母会话过滤（前端谱系/分支视图）。
        if parent_session_id:
            conditions.append(ChatSession.parent_session_id == parent_session_id)

        total_stmt = select(func.count(ChatSession.id)).where(*conditions)
        total = (await db.execute(total_stmt)).scalar() or 0

        stmt = (
            select(ChatSession)
            .where(*conditions)
            .order_by(desc(ChatSession.updated_at))
            .offset(skip)
            .limit(page_size)
        )
        sessions = (await db.execute(stmt)).scalars().all()

        # 批次四十九：消息计数改为一次分组查询，避免每个会话一条 COUNT 的 N+1。
        # 与 /chat/conversations 既有实现同口径；无会话时不发这条查询。
        msg_counts: dict[str, int] = {}
        if sessions:
            count_stmt = (
                select(ChatMessage.session_id, func.count(ChatMessage.id))
                .where(ChatMessage.session_id.in_([s.id for s in sessions]))
                .group_by(ChatMessage.session_id)
            )
            msg_counts = {
                session_id: count for session_id, count in (await db.execute(count_stmt)).all()
            }

        data = []
        for s in sessions:
            msg_count = msg_counts.get(s.id, 0)

            data.append(
                {
                    "id": s.id,
                    "title": s.title or "Untitled",
                    "message_count": msg_count,
                    "created_at": s.created_at.isoformat() if s.created_at else "",
                    "updated_at": s.updated_at.isoformat() if s.updated_at else "",
                    # issue #476：谱系字段（前端徽标 / 分支过滤）
                    "parent_session_id": s.parent_session_id,
                    "root_session_id": s.root_session_id or s.id,
                    "fork_point_message_id": s.fork_point_message_id,
                    "fork_reason": s.fork_reason,
                    "is_fork": s.parent_session_id is not None,
                    "is_seeded": bool(
                        isinstance(s.settings, dict)
                        and isinstance(s.settings.get("fork"), dict)
                        and s.settings["fork"].get("is_seeded")
                    ),
                }
            )

        return {
            "success": True,
            "data": {
                "sessions": data,
                "total": total,
                "page": page,
                "page_size": page_size,
            },
        }
    except Exception as e:
        logger.error(f"List agent sessions error: {e}")
        raise ValidationError(f"获取会话列表失败: {str(e)}")


@router.post("/sessions")
async def create_session(
    body: SessionCreate,
    current_user: User = Depends(require_scope("chat:write")),
    db: AsyncSession = Depends(get_db),
):
    """Create a new agent session."""
    # issue #277（评审 or1268 R2 收账）：该端点是前端 agent 页「新建会话」入口，
    # 会话 org 必须与 /agent/chat 的运行解析同链（resolved：含 token 组织回退、
    # 无组织超管回源）。此前落库 raw organization_id——token 回退 / 无组织超管
    # 建出的会话记 None，与随后 chat 的运行 org 不对称（feedback lesson 失效）。
    org_id = await require_organization(current_user, db)
    from app.core.database import AsyncSessionLocal

    async with AsyncSessionLocal() as session:
        try:
            session_id = str(uuid.uuid4())
            new_session = ChatSession(
                id=session_id,
                user_id=current_user.id,
                title=body.title[:80],
                status=ChatSessionStatus.ACTIVE,
                organization_id=org_id,
                # issue #476：根会话 = 自身（fork 子会话才指向最初会话）。
                root_session_id=session_id,
            )
            session.add(new_session)
            await session.commit()

            return {
                "success": True,
                "data": {
                    "id": session_id,
                    "title": new_session.title,
                },
            }
        except Exception as e:
            await session.rollback()
            logger.error(f"Create session error: {e}")
            raise ValidationError(f"创建会话失败: {str(e)}")


@router.get("/sessions/{session_id}")
async def get_session(
    session_id: str,
    # issue #496：按 id 读取会话需要 chat:read。
    current_user: User = Depends(require_scope("chat:read")),
    db: AsyncSession = Depends(get_db),
):
    """Get an agent session with its messages."""
    try:
        # T4：按 id 访问与列表同一 org 口径（超管旁路 / 组织 + 历史 NULL）。
        scope = await resolve_session_access_scope(current_user, db)
        session = await load_accessible_session(db, session_id, current_user, scope)
        if not session:
            raise NotFoundError("会话不存在")

        msg_stmt = (
            select(ChatMessage)
            .where(ChatMessage.session_id == session_id)
            .order_by(ChatMessage.seq.asc(), ChatMessage.created_at.asc())
        )
        messages = (await db.execute(msg_stmt)).scalars().all()

        formatted = []
        for msg in messages:
            msg_dict = {
                "id": msg.id,
                "content": msg.content,
                "message_type": msg.message_type.value
                if hasattr(msg.message_type, "value")
                else str(msg.message_type),
                "created_at": msg.created_at.isoformat() if msg.created_at else "",
            }
            if msg.meta_data:
                if isinstance(msg.meta_data, dict):
                    # 批次 79：dict-shaped legacy meta_data 直接返回；json.loads
                    # 对 dict 抛 TypeError，旧 suppress 只捕获 JSONDecodeError。
                    msg_dict["meta"] = msg.meta_data
                else:
                    with contextlib.suppress(json.JSONDecodeError, TypeError):
                        msg_dict["meta"] = json.loads(msg.meta_data)
            formatted.append(msg_dict)

        # Try to load agent config
        agent_config = await AgentConfig.load_from_redis(session_id)

        fork_meta = session.settings.get("fork") if isinstance(session.settings, dict) else None
        if not isinstance(fork_meta, dict):
            fork_meta = {}
        return {
            "success": True,
            "data": {
                "id": session.id,
                "title": session.title,
                "messages": formatted,
                "config": agent_config.to_dict() if agent_config else None,
                # issue #476：谱系元数据（前端消息级分叉入口 / 谱系徽标）
                "parent_session_id": session.parent_session_id,
                "root_session_id": session.root_session_id or session.id,
                "fork_point_message_id": session.fork_point_message_id,
                "fork_reason": session.fork_reason,
                "is_fork": session.parent_session_id is not None,
                "is_seeded": bool(fork_meta.get("is_seeded")),
                "created_at": session.created_at.isoformat() if session.created_at else "",
                "updated_at": session.updated_at.isoformat() if session.updated_at else "",
            },
        }
    except NotFoundError:
        raise
    except Exception as e:
        logger.error(f"Get session error: {e}")
        raise ValidationError(f"获取会话失败: {str(e)}")


@router.delete("/sessions/{session_id}")
async def delete_session(
    session_id: str,
    current_user: User = Depends(require_scope("chat:write")),
    db: AsyncSession = Depends(get_db),
):
    """Delete an agent session and its messages."""
    try:
        # T4：跨组织的会话与不存在同样处理（404），不得删除他人组织的数据行。
        scope = await resolve_session_access_scope(current_user, db)
        session = await load_accessible_session(db, session_id, current_user, scope)
        if not session:
            raise NotFoundError("会话不存在或无权删除")

        from sqlalchemy import delete as sql_delete

        # 与迟到保存串行化：先锁会话行；删除提交后保存侧会看到缺失行 + 墓碑。
        await db.execute(select(ChatSession).where(ChatSession.id == session_id).with_for_update())
        await db.execute(sql_delete(ChatMessage).where(ChatMessage.session_id == session_id))
        await db.delete(session)
        await db.execute(
            sql_delete(DeletedChatSession).where(DeletedChatSession.session_id == session_id)
        )
        db.add(
            DeletedChatSession(
                session_id=session_id,
                user_id=session.user_id,
                organization_id=session.organization_id,
            )
        )
        # 批次五十八：会话删除钩子——同事务标记工作区文件并释放配额；对象在
        # 提交后清理（失败保留 tombstone，由 reaper 重试）。
        workspace_cleanup = None
        if session.organization_id is not None:
            from app.services import workspace_service

            workspace_cleanup = await workspace_service.delete_session_workspace(
                db,
                organization_id=int(session.organization_id),
                session_id=session_id,
            )
        await db.commit()
        if workspace_cleanup and workspace_cleanup["file_ids"]:
            try:
                await workspace_service.purge_tombstones(db, file_ids=workspace_cleanup["file_ids"])
                await db.commit()
            except Exception:  # noqa: BLE001 — 回收失败不反噬会话删除
                await db.rollback()
                logger.warning("workspace purge after session delete failed")

        # Clean up Redis keys
        try:
            from app.core.redis import redis_client

            if redis_client:
                await redis_client.delete(f"agent:config:{session_id}")
                await redis_client.delete(f"agent:session_state:{session_id}")
        except Exception:
            pass

        return {"success": True, "message": "会话已删除"}
    except NotFoundError:
        raise
    except Exception as e:
        await db.rollback()
        logger.error(f"Delete session error: {e}")
        raise ValidationError(f"删除失败: {str(e)}")


# ── Agent Configuration ─────────────────────────────────────────────────────


@router.get("/config")
async def get_config(
    current_user: User = Depends(get_current_user),
):
    """Get the current user's default agent configuration."""
    config = AgentConfig()
    # Try loading from Redis
    saved = await AgentConfig.load_from_redis(f"user:{current_user.id}")
    if saved:
        config = saved

    return {
        "success": True,
        "data": config.to_dict(),
        # 服务端能力/强制策略：前端据此禁用开关、隐藏不可用入口（不再假装可配置）
        "capabilities": {
            "enforced_disabled_tools": list(DEFAULT_DISABLED_TOOLS),
            "terminal_enabled": terminal_service.enabled(),
        },
    }


@router.put("/config")
async def update_config(
    body: AgentConfigUpdate,
    current_user: User = Depends(get_current_user),
):
    """Update the current user's default agent configuration."""
    # Load existing or create default
    existing = await AgentConfig.load_from_redis(f"user:{current_user.id}")
    config = existing or AgentConfig()

    # Update fields
    if body.model is not None:
        config.model = body.model
    if body.temperature is not None:
        config.temperature = body.temperature
    if body.max_tokens is not None:
        config.max_tokens = body.max_tokens
    if body.max_plan_steps is not None:
        config.max_plan_steps = body.max_plan_steps
    if body.max_retries_per_step is not None:
        config.max_retries_per_step = body.max_retries_per_step
    if body.enable_planning is not None:
        config.enable_planning = body.enable_planning
    if body.enable_reflection is not None:
        config.enable_reflection = body.enable_reflection
    if body.enable_tools is not None:
        config.enable_tools = body.enable_tools
    if body.enable_memory is not None:
        config.enable_memory = body.enable_memory
    if body.enable_thinking is not None:
        config.enable_thinking = body.enable_thinking
    if body.personality is not None:
        config.personality = body.personality  # type: ignore
    if body.system_prompt_override is not None:
        config.system_prompt_override = body.system_prompt_override
    if body.approval_mode is not None:
        config.approval_mode = body.approval_mode
    if body.plan_approval_mode is not None:
        config.plan_approval_mode = body.plan_approval_mode
    if body.approval_timeout_seconds is not None:
        config.approval_timeout_seconds = body.approval_timeout_seconds
    if body.disabled_tools is not None:
        # 安全加固：高危工具由服务端强制禁用，客户端无法解除
        config.disabled_tools = _merge_disabled_tools(body.disabled_tools)
    # issue #509：扩展面 / 委派显式 opt-in（为空列表时回到默认常驻档）。
    if body.tool_tags is not None:
        config.tool_tags = body.tool_tags or None
    if body.enable_delegation is not None:
        config.enable_delegation = body.enable_delegation

    await config.save_to_redis(f"user:{current_user.id}")

    return {
        "success": True,
        "data": config.to_dict(),
        "message": "配置已更新",
    }


# ── Helpers ──────────────────────────────────────────────────────────────────


# issue #499：会话历史加载条数。普通会话默认 20；fork 子会话在 settings 写
# history_limit=200（session_fork_service.FORK_CHILD_HISTORY_LIMIT）。
DEFAULT_SESSION_HISTORY_LIMIT = 20
MAX_SESSION_HISTORY_LIMIT = 1000


def _resolve_history_limit(session_settings: Any) -> int:
    """从 ``ChatSession.settings["history_limit"]`` 解析历史条数（安全默认 20）。"""
    if not isinstance(session_settings, dict):
        return DEFAULT_SESSION_HISTORY_LIMIT
    raw = session_settings.get("history_limit", DEFAULT_SESSION_HISTORY_LIMIT)
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return DEFAULT_SESSION_HISTORY_LIMIT
    if value <= 0:
        return DEFAULT_SESSION_HISTORY_LIMIT
    return min(value, MAX_SESSION_HISTORY_LIMIT)


async def _load_session_messages(
    session_id: str,
    user_id: int,
    scope: SessionAccessScope,
) -> list[dict[str, str]]:
    """Load session messages as history for the agent.

    T4：历史加载与详情读取同一 org 口径（``scope``）——切到其他组织后，
    旧组织会话的历史不得进入本轮运行上下文；历史 NULL 组织会话不受影响。

    issue #499：加载条数取会话 ``settings["history_limit"]``（默认 20；fork
    子会话为 200）。
    """
    try:
        async with AsyncSessionLocal() as session:
            stmt = select(ChatSession).where(*session_access_conditions(session_id, user_id, scope))
            result = await session.execute(stmt)
            session_obj = result.scalar_one_or_none()
            if not session_obj:
                return []

            history_limit = _resolve_history_limit(session_obj.settings)
            msg_stmt = (
                select(ChatMessage)
                .where(ChatMessage.session_id == session_id)
                .order_by(ChatMessage.seq.asc(), ChatMessage.created_at.asc())
                .limit(history_limit)
            )
            messages = (await session.execute(msg_stmt)).scalars().all()

            return [
                {
                    "role": "user" if m.message_type == MessageType.USER else "assistant",
                    "content": m.content,
                }
                for m in messages
            ]
    except Exception as e:
        logger.warning(f"Failed to load session messages: {e}")
        return []


def _final_save_allowed(last_event_type: str, answers: FinalAnswerAccumulator) -> bool:
    """Only an explicit successful terminal frame may persist an assistant row.

    A truncated stream, a missing task_state, cancellation/pause/error, or a
    run-level failure must never be promoted to a replayable answer.
    """
    return last_event_type == "done" and answers.task_state == "completed" and not answers.blocked


async def _save_session_interaction(
    session_id: str,
    user_id: int,
    query: str,
    organization_id: int | None,
    assistant_response: str = "",
    *,
    bypass_org: bool = False,
    agent_task_id: str | None = None,
    create_if_missing: bool | None = None,
    replace_existing_assistant: bool = False,
    run_started_at: datetime | None = None,
) -> str | None:
    """兼容包装：实现已提升为 app.services.session_service.save_session_interaction。

    B2 / D3：/chat 的 Agent 模式与 /agent/chat 必须落同一套库。保留本包装是
    为了让既有调用方与测试（monkeypatch agent 模块的 ``_save_session_interaction``
    或 ``AsyncSessionLocal``）行为不变——工厂显式传入，猴子补丁仍然生效。
    T4：``bypass_org`` 透传超管旁路（与列表可见范围同口径）。
    """
    return await save_session_interaction(
        session_id,
        user_id,
        query,
        organization_id,
        assistant_response,
        session_factory=AsyncSessionLocal,
        bypass_org=bypass_org,
        agent_task_id=agent_task_id,
        create_if_missing=create_if_missing,
        replace_existing_assistant=replace_existing_assistant,
        run_started_at=run_started_at,
    )

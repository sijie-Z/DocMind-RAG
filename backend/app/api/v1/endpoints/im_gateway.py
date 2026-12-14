"""IM 网关 HTTP 面（飞书/钉钉/Slack，批次五十七）。

两个面：

- **入站**（无 JWT，只认证 provider 签名 + channel 绑定）：限流（channel+IP，
  先于读 body/验签）→ body 上限 → 验签/解密 → 幂等登记 → 202 异步处理。
  验签失败 401、未知/禁用渠道 404、body 超限 413、限流 429 + Retry-After。
  挑战请求（飞书 URL challenge / Slack url_verification / 钉钉 check_url）
  直接同步返回（Slack 必须 3 秒内 ack），不落业务行。
- **管理**（组织管理员）：渠道 CRUD、密钥更新/轮换（写-only，永不回传明文/
  密文）、测试发送、绑定映射、入站事件/投递失败查看。

组织隔离：渠道/绑定/事件查询全部带组织；跨组织一律 404（不泄露存在性），
同组织非管理员 403。绑定只能映射到本组织成员（跨组织映射 403/400）。

Slack 交互审批回调（``/slack/{channel_id}/interactions``）额外要求：验签通过
后按 (team, channel, user) 解析绑定，必须映射到本组织用户；决定走现有
``checkpoint.apply_approval_decision`` 的 CAS（重复/越权 409/403）。未实现
飞书交互卡片——飞书渠道走审批深链（见 ``build_approval_link``）。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import time
from typing import Any, Literal

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.events import FinalAnswerAccumulator
from app.agent.runtime import queue_resume as runtime_queue_resume
from app.agent.runtime import runtime_mode
from app.agent.runtime import store as runtime_store
from app.core.config import settings
from app.core.database import AsyncSessionLocal, get_db
from app.core.error_mapping import resolve_request_id
from app.core.log_safety import log_safe
from app.core.security import (
    coerce_org_id,
    get_bound_api_key_org_id,
    get_current_user,
    get_user_org_id,
    is_platform_admin,
    require_org_admin,
    require_scope,
)
from app.exceptions import (
    AuthenticationError,
    AuthorizationError,
    NotFoundError,
    RateLimitError,
    ServiceUnavailableError,
    UnprocessableEntityError,
    ValidationError,
)
from app.models.im_gateway import (
    IMChannelBinding,
    IMChannelConfig,
    IMInboundEvent,
    IMInboundStatus,
    IMProvider,
    IMSessionMode,
)
from app.models.organization import user_organization
from app.models.user import User
from app.services.audit_service import audit_service, extract_client_ip
from app.services.im_gateway.crypto import (
    IMEncryptionError,
    encrypt_text,
    enforce_rate_limit,
    mark_idempotency_in_redis,
    read_body_with_limit,
    reject_replayed_nonce,
    validate_im_settings,
)
from app.services.im_gateway.providers import (
    ChannelSecrets,
    ParsedEvent,
    ProviderChallenge,
    stored_event_payload,
    verify_and_parse,
    verify_slack_interactivity,
)
from app.services.im_gateway.senders import IMReplySender, SendOutcome
from app.services.im_gateway.service import (
    GENERIC_ERROR_TEXT,
    build_approval_message,
    channel_secrets,
    register_event,
)

logger = logging.getLogger(__name__)

router = APIRouter()

_BACKGROUND_TASKS: set[asyncio.Task] = set()


# ── 请求/响应模型 ──────────────────────────────────────────────────────


class ChannelCreateRequest(BaseModel):
    organization_id: int | None = None
    provider: Literal["feishu", "dingtalk", "slack"]
    name: str = Field(min_length=1, max_length=100)
    app_id: str = Field(default="", max_length=255)
    app_secret: str = Field(min_length=1, max_length=4096)
    signing_secret: str | None = Field(default=None, max_length=4096)
    verification_token: str | None = Field(default=None, max_length=4096)
    enabled: bool = False


class ChannelUpdateRequest(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=100)
    app_id: str | None = Field(default=None, max_length=255)
    app_secret: str | None = Field(default=None, min_length=1, max_length=4096)
    signing_secret: str | None = Field(default=None, max_length=4096)
    verification_token: str | None = Field(default=None, max_length=4096)
    enabled: bool | None = None


class RotateSecretsRequest(BaseModel):
    app_secret: str | None = Field(default=None, min_length=1, max_length=4096)
    signing_secret: str | None = Field(default=None, max_length=4096)
    verification_token: str | None = Field(default=None, max_length=4096)


class TestSendRequest(BaseModel):
    external_chat_id: str | None = Field(default=None, max_length=128)
    session_webhook: str | None = Field(default=None, max_length=2048)
    text: str | None = Field(default=None, max_length=2000)


class BindingCreateRequest(BaseModel):
    external_tenant_id: str = Field(default="", max_length=128)
    external_chat_id: str = Field(min_length=1, max_length=128)
    external_user_id: str = Field(min_length=1, max_length=128)
    docmind_user_id: int | None = None
    default_agent_id: str | None = Field(default=None, max_length=36)
    session_mode: Literal["per_user", "per_chat"] = "per_user"


class BindingUpdateRequest(BaseModel):
    docmind_user_id: int | None = None
    default_agent_id: str | None = Field(default=None, max_length=36)
    session_mode: Literal["per_user", "per_chat"] | None = None


# ── 运行时门控 ─────────────────────────────────────────────────────────


def _runtime_available() -> bool:
    if not settings.IM_GATEWAY_ENABLED:
        return False
    try:
        validate_im_settings()
    except IMEncryptionError:
        return False
    return True


def _ensure_admin_runtime() -> None:
    if not settings.IM_GATEWAY_ENABLED:
        raise ServiceUnavailableError(
            "IM 网关未启用（IM_GATEWAY_ENABLED=false）", error_code="IM_DISABLED"
        )
    try:
        validate_im_settings()
    except IMEncryptionError:
        raise ServiceUnavailableError(
            "IM 加密密钥未配置或非法（IM_ENCRYPTION_KEY）", error_code="IM_KEY_MISSING"
        ) from None


# ── 权限/组织辅助 ──────────────────────────────────────────────────────


def _resolve_org(current_user: User, organization_id: int | None) -> int:
    target = (
        coerce_org_id(organization_id)
        if organization_id is not None
        else coerce_org_id(get_user_org_id(current_user))
    )
    if target is None:
        raise AuthorizationError("无法确定组织上下文")
    return target


async def _is_org_member(db: AsyncSession, current_user: User, org_id: int) -> bool:
    if coerce_org_id(get_user_org_id(current_user)) == org_id:
        return True
    membership = await db.execute(
        select(user_organization.c.user_id).where(
            user_organization.c.user_id == current_user.id,
            user_organization.c.organization_id == org_id,
        )
    )
    return membership.scalar_one_or_none() is not None


async def _load_channel_for_admin(
    db: AsyncSession, current_user: User, channel_id: str
) -> IMChannelConfig:
    channel = await db.get(IMChannelConfig, channel_id)
    if channel is None:
        raise NotFoundError("IM 渠道不存在")
    # 批次八十复审 H02：绑定 key 的组织边界先于超管旁路。
    bound_key_org_id = get_bound_api_key_org_id(current_user)
    if bound_key_org_id is not None and channel.organization_id != bound_key_org_id:
        raise NotFoundError("IM 渠道不存在")
    if is_platform_admin(current_user):
        return channel
    if not await _is_org_member(db, current_user, channel.organization_id):
        raise NotFoundError("IM 渠道不存在")
    await require_org_admin(db, current_user, channel.organization_id)
    return channel


async def _ensure_user_in_org(db: AsyncSession, user_id: int, org_id: int) -> User:
    user = await db.get(User, user_id)
    if user is None or not getattr(user, "is_active", True):
        raise ValidationError("映射的 DocMind 用户不存在或已停用", field="docmind_user_id")
    if coerce_org_id(getattr(user, "organization_id", None)) == org_id:
        return user
    membership = await db.execute(
        select(user_organization.c.user_id).where(
            user_organization.c.user_id == user_id,
            user_organization.c.organization_id == org_id,
        )
    )
    if membership.scalar_one_or_none() is None:
        raise AuthorizationError("映射用户不属于该组织（禁止跨组织绑定）")
    return user


def _masked(token: str | None) -> bool:
    return bool((token or "").strip())


def _validate_feishu_secrets(provider: str, signing_secret: str, verification_token: str) -> None:
    """飞书渠道必须至少有一个共享密钥，否则任何入站都无法认证（fail-closed）。"""
    if provider == IMProvider.FEISHU and not (signing_secret or verification_token):
        raise ValidationError(
            "飞书渠道必须配置签名密钥（Encrypt Key）或验证 Token",
            field="signing_secret",
        )


def _channel_data(channel: IMChannelConfig) -> dict[str, Any]:
    base = (settings.PUBLIC_BASE_URL or "").strip().rstrip("/")
    events_path = f"/api/v1/im/{channel.provider}/{channel.id}/events"
    data: dict[str, Any] = {
        "id": channel.id,
        "organization_id": channel.organization_id,
        "provider": channel.provider,
        "name": channel.name,
        "app_id": channel.app_id,
        "enabled": channel.enabled,
        "has_app_secret": _masked(channel.app_secret_encrypted),
        "has_signing_secret": _masked(channel.signing_secret_encrypted),
        "has_verification_token": _masked(channel.verification_token_encrypted),
        "webhook_url": f"{base}{events_path}" if base else events_path,
        "created_by": channel.created_by,
        "created_at": channel.created_at,
        "updated_at": channel.updated_at,
    }
    if channel.provider == IMProvider.SLACK:
        data["interactions_url"] = (
            f"{base}/api/v1/im/slack/{channel.id}/interactions"
            if base
            else f"/api/v1/im/slack/{channel.id}/interactions"
        )
    return data


def _binding_data(binding: IMChannelBinding) -> dict[str, Any]:
    return {
        "id": binding.id,
        "organization_id": binding.organization_id,
        "channel_id": binding.channel_id,
        "external_tenant_id": binding.external_tenant_id,
        "external_chat_id": binding.external_chat_id,
        "external_user_id": binding.external_user_id,
        "docmind_user_id": binding.docmind_user_id,
        "default_agent_id": binding.default_agent_id,
        "session_mode": binding.session_mode,
        "created_at": binding.created_at,
    }


def _event_data(event: IMInboundEvent) -> dict[str, Any]:
    """安全序列化：永不回传 payload/回复正文（含密文）、密钥或原始消息正文。"""
    return {
        "id": event.id,
        "channel_id": event.channel_id,
        "organization_id": event.organization_id,
        "provider": event.provider,
        "event_id": event.event_id,
        "event_type": event.event_type,
        "status": event.status,
        "payload_hash": event.payload_hash,
        "binding_status": event.binding_status,
        "reply_kind": event.reply_kind,
        "reply_attempts": event.reply_attempts,
        "reply_error": event.reply_error,
        "last_error_code": event.last_error_code,
        "attempts": event.attempts,
        "external_chat_id": event.external_chat_id,
        "external_user_id": event.external_user_id,
        "received_at": event.received_at,
        "processed_at": event.processed_at,
        "reply_sent_at": event.reply_sent_at,
    }


def _client_ip(request: Request) -> str:
    return extract_client_ip(request) or "unknown"


# ── 入站公共面 ─────────────────────────────────────────────────────────


async def _ingress(
    provider: str,
    channel_id: str,
    request: Request,
    db: AsyncSession,
) -> Any:
    if not _runtime_available():
        # 未启用/密钥不可用与“渠道不存在”同形：不泄露配置状态。
        raise NotFoundError("IM 渠道不存在")

    channel = await db.get(IMChannelConfig, channel_id)
    rate_bucket = channel.id if channel is not None else "unknown"
    try:
        await enforce_rate_limit(rate_bucket, _client_ip(request))
    except RateLimitError as exc:
        retry_after = int((exc.detail or {}).get("retry_after", 60))
        return JSONResponse(
            status_code=429,
            content={
                "success": False,
                "code": 429,
                "error_code": "RATE_LIMIT_EXCEEDED",
                "message": exc.message,
                "detail": exc.detail,
                "request_id": getattr(getattr(request, "state", None), "request_id", None),
                "data": None,
            },
            headers={"Retry-After": str(retry_after)},
        )

    if channel is None or channel.provider != provider or not channel.enabled:
        raise NotFoundError("IM 渠道不存在")

    raw_body = await read_body_with_limit(request, max(1, int(settings.IM_MAX_BODY_BYTES)))
    try:
        secrets = channel_secrets(channel)
    except IMEncryptionError:
        raise NotFoundError("IM 渠道不存在") from None

    result = verify_and_parse(provider, secrets, raw_body, request.headers, request.query_params)
    if isinstance(result, ProviderChallenge):
        return JSONResponse(status_code=result.status_code, content=result.body)
    if not isinstance(result, ParsedEvent):
        raise AuthenticationError("IM 事件解析失败")

    # 飞书签名 nonce 一次性校验（Redis 快路径；不可用时降级为时间窗 + event_id）。
    if provider == IMProvider.FEISHU:
        await reject_replayed_nonce(
            f"feishu:{channel.id}", request.headers.get("x-lark-request-nonce")
        )

    await mark_idempotency_in_redis(channel.id, result.event_id)
    # 存储**归一化**解密后事件（由 IM 数据密钥加密落库）：加密 provider 的原始
    # body 只是 {"encrypt":...} 信封，worker 无验签上下文时无法还原身份/正文。
    payload_text = json.dumps(stored_event_payload(result), ensure_ascii=False)

    registration = await register_event(
        db,
        channel,
        result,
        payload_text=payload_text,
        payload_hash=hashlib.sha256(raw_body).hexdigest(),
    )
    if channel.created_by:
        await audit_service.log_activity(
            user_id=channel.created_by,
            action="receive_im_event",
            target_type="im_inbound_event",
            target_id=registration.event_row_id,
            detail=json.dumps(
                {
                    "provider": provider,
                    "event_type": result.event_type,
                    "status": registration.status,
                    "duplicate": registration.duplicate,
                },
                ensure_ascii=False,
            ),
        )
    return JSONResponse(
        status_code=registration.http_status,
        content={"success": True, "data": registration.to_data()},
    )


@router.post("/feishu/{channel_id}/events", summary="接收飞书事件（验签/解密）")
async def receive_feishu_event(
    channel_id: str, request: Request, db: AsyncSession = Depends(get_db)
):
    return await _ingress(IMProvider.FEISHU, channel_id, request, db)


@router.post("/dingtalk/{channel_id}/events", summary="接收钉钉事件（验签/解密）")
async def receive_dingtalk_event(
    channel_id: str, request: Request, db: AsyncSession = Depends(get_db)
):
    return await _ingress(IMProvider.DINGTALK, channel_id, request, db)


@router.post("/slack/{channel_id}/events", summary="接收 Slack 事件（签名验签）")
async def receive_slack_event(
    channel_id: str, request: Request, db: AsyncSession = Depends(get_db)
):
    return await _ingress(IMProvider.SLACK, channel_id, request, db)


# ── Slack 交互审批回调（验签 + 绑定 + 现有 CAS）──────────────────────────


def _schedule_background(coro: Any) -> None:
    try:
        task = asyncio.create_task(coro)
    except RuntimeError:  # pragma: no cover - 无事件循环（同步测试直调）
        return
    _BACKGROUND_TASKS.add(task)
    task.add_done_callback(_BACKGROUND_TASKS.discard)


async def resume_after_im_approval(task_id: str, user_id: int, response_url: str) -> None:
    """inline 模式审批决定后的续跑（后台消费 SSE 流）；结果尽力回送 response_url。

    这是“审批处理”而非“回答发送”的必要收尾：inline CAS 已把任务置为 RUNNING，
    没有调用方续跑会让任务悬空。queue 模式由既有队列 worker 续跑，不进入这里。

    批次六十一：续跑前必须过组织预算闸门；拒绝时把任务诚实收敛为 FAILED
    （不能留 RUNNING 僵尸），并回送固定文案（不回显组织用量/配额）。
    """
    from app.agent import checkpoint
    from app.agent.service import AgentService
    from app.exceptions import QuotaExceededError
    from app.services.organization_settings_service import enforce_organization_quota

    answers = FinalAnswerAccumulator()
    approval_event = None
    try:
        org_id: int | None = None
        try:
            async with AsyncSessionLocal() as db:
                task = await checkpoint._load_task_row(db, task_id)
            if task is not None and task.organization_id is not None:
                org_id = int(task.organization_id)
        except Exception:  # noqa: BLE001 — 读不到归属时按无组织内部任务策略
            org_id = None
        try:
            await enforce_organization_quota(AsyncSessionLocal, org_id, user_id=user_id)
        except QuotaExceededError:
            from app.models.agent_task import TaskStatus

            await checkpoint.mark_terminal(
                task_id,
                TaskStatus.FAILED,
                error="组织本月配额已用尽，审批续跑未执行",
                error_type="org_quota_exceeded",
            )
            text = "组织本月配额已用尽，本次审批续跑未执行。"
        else:
            async for event in AgentService().resume_chat(task_id, user_id=user_id, claim=False):
                answers.add(event)
                if getattr(event, "type", "") in ("approval_required", "plan_approval_required"):
                    approval_event = event
            if approval_event is not None:
                text = build_approval_message(approval_event, task_id)
            else:
                text = answers.answer or GENERIC_ERROR_TEXT
    except Exception as exc:  # noqa: BLE001 — 后台任务失败只记日志/尽力告知
        logger.error("IM 审批续跑失败（task=%s）: %s", log_safe(task_id), log_safe(exc))
        text = GENERIC_ERROR_TEXT
    if not response_url:
        return
    sender = IMReplySender()
    await sender.send(
        provider=IMProvider.SLACK,
        secrets=ChannelSecrets(app_id="", app_secret=""),
        context={"response_url": response_url},
        text=text,
        idempotency_key=f"approval-{task_id}"[:128],
    )


def _approval_result_error(exc: Exception) -> None:
    """把 checkpoint CAS 的 404/403 统一映射为 403（不泄露任务存在性）。"""
    status = getattr(exc, "status_code", None)
    if status in (403, 404):
        raise AuthorizationError("当前 IM 用户无权处理该审批") from None
    raise exc


@router.post("/slack/{channel_id}/interactions", summary="Slack 审批交互回调（验签+CAS）")
async def slack_interactions(channel_id: str, request: Request, db: AsyncSession = Depends(get_db)):
    if not _runtime_available():
        raise NotFoundError("IM 渠道不存在")
    channel = await db.get(IMChannelConfig, channel_id)
    try:
        await enforce_rate_limit(channel.id if channel else "unknown", _client_ip(request))
    except RateLimitError as exc:
        retry_after = int((exc.detail or {}).get("retry_after", 60))
        return JSONResponse(
            status_code=429,
            content={
                "success": False,
                "code": 429,
                "error_code": "RATE_LIMIT_EXCEEDED",
                "message": exc.message,
                "data": None,
            },
            headers={"Retry-After": str(retry_after)},
        )
    if channel is None or channel.provider != IMProvider.SLACK or not channel.enabled:
        raise NotFoundError("IM 渠道不存在")
    raw_body = await read_body_with_limit(request, max(1, int(settings.IM_MAX_BODY_BYTES)))
    try:
        secrets = channel_secrets(channel)
    except IMEncryptionError:
        raise NotFoundError("IM 渠道不存在") from None
    payload = verify_slack_interactivity(secrets, raw_body, request.headers)

    actions = payload.get("actions") if isinstance(payload.get("actions"), list) else []
    if not actions or not isinstance(actions[0], dict):
        raise ValidationError("Slack 交互 payload 缺少 actions")
    action = actions[0]
    action_id = str(action.get("action_id") or "")
    if action_id not in ("docmind_approve", "docmind_deny"):
        raise ValidationError("不支持的 Slack 审批动作")
    try:
        value = json.loads(str(action.get("value") or "{}"))
    except ValueError as exc:
        raise ValidationError("Slack 审批动作缺少有效绑定信息") from exc
    if not isinstance(value, dict):
        raise ValidationError("Slack 审批动作绑定信息非法")
    task_id = str(value.get("task_id") or "").strip()
    approval_id = str(value.get("approval_id") or "").strip() or None
    if not task_id:
        raise ValidationError("Slack 审批动作缺少 task_id")

    user_block = payload.get("user") if isinstance(payload.get("user"), dict) else {}
    team_block = payload.get("team") if isinstance(payload.get("team"), dict) else {}
    channel_block = payload.get("channel") if isinstance(payload.get("channel"), dict) else {}
    external_user_id = str(user_block.get("id") or "").strip()
    external_tenant_id = str(team_block.get("id") or "").strip()
    external_chat_id = str(channel_block.get("id") or "").strip()

    binding = (
        (
            await db.execute(
                select(IMChannelBinding).where(
                    IMChannelBinding.channel_id == channel.id,
                    IMChannelBinding.external_tenant_id == external_tenant_id,
                    IMChannelBinding.external_chat_id == external_chat_id,
                    IMChannelBinding.external_user_id == external_user_id,
                )
            )
        )
        .scalars()
        .first()
    )
    if (
        binding is None
        or binding.docmind_user_id is None
        or binding.organization_id != channel.organization_id
    ):
        raise AuthorizationError("当前 Slack 用户未绑定到该组织，不能处理审批")

    decision = "approve" if action_id == "docmind_approve" else "deny"
    queue_mode = runtime_mode() == "queue"
    from app.agent import checkpoint

    try:
        # 批次八十二：与 /agent/tasks/{id}/approval 的 queue 路径同纪律——
        # worker 仍持租约（mark_waiting 到 final release 之间）时先 409，
        # 否则重新入队会被 lease-busy 吞掉，任务悬空。
        if queue_mode and await runtime_store.lease_exists(task_id):
            raise checkpoint.TaskBusyError(
                "任务仍由 Agent Runtime worker 持有租约，请稍后重试",
                detail={"task_id": task_id, "state": "running"},
            )
        task, payload_snapshot, _decision_record = await checkpoint.apply_approval_decision(
            task_id=task_id,
            user_id=int(binding.docmind_user_id),
            organization_id=channel.organization_id,
            decision=decision,
            approval_id=approval_id,
            queue_resume=queue_mode,
        )
    except Exception as exc:  # noqa: BLE001 — 映射为稳定的 403/409
        _approval_result_error(exc)
        raise  # pragma: no cover - _approval_result_error 必然抛错

    await audit_service.log_activity(
        user_id=int(binding.docmind_user_id),
        action="im_approval_decision",
        target_type="agent_task",
        target_id=task_id,
        detail=json.dumps(
            {
                "provider": IMProvider.SLACK,
                "channel_id": channel.id,
                "decision": decision,
                "queue_mode": queue_mode,
            },
            ensure_ascii=False,
        ),
    )
    if queue_mode:
        # 与 /agent/tasks/{id}/approval 的 queue 路径一致：CAS 已把任务置 RUNNING，
        # 必须重建 owner/config 并入队 approval_resume，否则任务悬空不完成。
        try:
            await runtime_queue_resume.arm_continuation(
                task,
                payload_snapshot,
                claim_kind="approval_resume",
                request_id=resolve_request_id(request),
            )
        except runtime_store.RuntimeConfigError as exc:
            logger.error("IM 审批续跑配置重建失败（task=%s）: %s", log_safe(task_id), log_safe(exc))
            raise UnprocessableEntityError(
                "审批已记录，但续跑配置重建失败；请改用恢复接口重试"
            ) from None
        except runtime_store.RuntimeUnavailable as exc:
            logger.error("IM 审批续跑入队失败（task=%s）: %s", log_safe(task_id), log_safe(exc))
            raise ServiceUnavailableError(
                "审批已记录，但任务重新入队失败；协调存储恢复后可经对账继续，或稍后重试恢复"
            ) from None
    else:
        response_url = str(payload.get("response_url") or "")
        _schedule_background(
            resume_after_im_approval(task_id, int(binding.docmind_user_id), response_url)
        )
    return {
        "success": True,
        "data": {"task_id": task_id, "decision": decision, "queue_mode": queue_mode},
    }


# ── 管理面：渠道 CRUD/密钥/测试发送 ─────────────────────────────────────


@router.get("/channels", summary="IM 渠道列表（组织管理员）")
async def list_channels(
    organization_id: int | None = Query(default=None),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    if (
        organization_id is None
        and is_platform_admin(current_user)
        and (get_bound_api_key_org_id(current_user) is None)
    ):
        # 平台管理员全局健康视图：跨组织列表，仍只回掩码/配置状态，不读密钥。
        _ensure_admin_runtime()
        rows = (
            (
                await db.execute(
                    select(IMChannelConfig).order_by(
                        IMChannelConfig.organization_id,
                        IMChannelConfig.created_at.desc(),
                        IMChannelConfig.id,
                    )
                )
            )
            .scalars()
            .all()
        )
        return {"success": True, "data": {"items": [_channel_data(row) for row in rows]}}
    org_id = _resolve_org(current_user, organization_id)
    await require_org_admin(db, current_user, org_id)
    _ensure_admin_runtime()
    rows = (
        (
            await db.execute(
                select(IMChannelConfig)
                .where(IMChannelConfig.organization_id == org_id)
                .order_by(IMChannelConfig.created_at.desc(), IMChannelConfig.id)
            )
        )
        .scalars()
        .all()
    )
    return {"success": True, "data": {"items": [_channel_data(row) for row in rows]}}


@router.post(
    "/channels",
    summary="创建 IM 渠道（组织管理员）",
    dependencies=[Depends(require_scope("credentials:manage"))],
)
async def create_channel(
    payload: ChannelCreateRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    org_id = _resolve_org(current_user, payload.organization_id)
    await require_org_admin(db, current_user, org_id)
    _ensure_admin_runtime()
    _validate_feishu_secrets(
        payload.provider,
        payload.signing_secret or "",
        payload.verification_token or "",
    )
    channel = IMChannelConfig(
        organization_id=org_id,
        provider=payload.provider,
        name=payload.name,
        app_id=payload.app_id,
        app_secret_encrypted=encrypt_text(payload.app_secret),
        signing_secret_encrypted=(
            encrypt_text(payload.signing_secret) if payload.signing_secret else None
        ),
        verification_token_encrypted=(
            encrypt_text(payload.verification_token) if payload.verification_token else None
        ),
        enabled=payload.enabled,
        created_by=current_user.id,
    )
    db.add(channel)
    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        raise ValidationError("同组织下 provider+渠道名 已存在", field="name") from None
    await db.refresh(channel)
    await audit_service.log_activity(
        user_id=current_user.id,
        action="create_im_channel",
        target_type="im_channel",
        target_id=channel.id,
        detail=json.dumps(
            {"provider": channel.provider, "name": channel.name, "org_id": org_id},
            ensure_ascii=False,
        ),
        request=request,
    )
    return {"success": True, "data": _channel_data(channel)}


@router.patch(
    "/channels/{channel_id}",
    summary="更新 IM 渠道（组织管理员）",
    dependencies=[Depends(require_scope("credentials:manage"))],
)
async def update_channel(
    channel_id: str,
    payload: ChannelUpdateRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    channel = await _load_channel_for_admin(db, current_user, channel_id)
    _ensure_admin_runtime()
    changes = payload.model_dump(exclude_unset=True)
    effective_signing = (
        changes["signing_secret"] or ""
        if "signing_secret" in changes
        else ("set" if channel.signing_secret_encrypted else "")
    )
    effective_verification = (
        changes["verification_token"] or ""
        if "verification_token" in changes
        else ("set" if channel.verification_token_encrypted else "")
    )
    _validate_feishu_secrets(channel.provider, effective_signing, effective_verification)
    if "name" in changes and changes["name"] is not None:
        channel.name = changes["name"]
    if "app_id" in changes and changes["app_id"] is not None:
        channel.app_id = changes["app_id"]
    if "enabled" in changes and changes["enabled"] is not None:
        channel.enabled = bool(changes["enabled"])
    if changes.get("app_secret"):
        channel.app_secret_encrypted = encrypt_text(changes["app_secret"])
    for field, value in (
        ("signing_secret", "signing_secret_encrypted"),
        ("verification_token", "verification_token_encrypted"),
    ):
        if field in changes and changes[field] is not None:
            setattr(channel, value, encrypt_text(changes[field]) if changes[field] else None)
    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        raise ValidationError("同组织下 provider+渠道名 已存在", field="name") from None
    await db.refresh(channel)
    await audit_service.log_activity(
        user_id=current_user.id,
        action="update_im_channel",
        target_type="im_channel",
        target_id=channel.id,
        detail=json.dumps(
            {
                key: ("***" if "secret" in key or "token" in key else value)
                for key, value in changes.items()
            },
            ensure_ascii=False,
            default=str,
        ),
        request=request,
    )
    return {"success": True, "data": _channel_data(channel)}


@router.delete(
    "/channels/{channel_id}",
    summary="删除 IM 渠道（组织管理员）",
    dependencies=[Depends(require_scope("credentials:manage"))],
)
async def delete_channel(
    channel_id: str,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    channel = await _load_channel_for_admin(db, current_user, channel_id)
    _ensure_admin_runtime()
    # 显式删子行：SQLite 测试路径未开外键级联；MySQL 侧 FK 亦有 CASCADE。
    await db.execute(delete(IMInboundEvent).where(IMInboundEvent.channel_id == channel.id))
    await db.execute(delete(IMChannelBinding).where(IMChannelBinding.channel_id == channel.id))
    await db.delete(channel)
    await db.commit()
    await audit_service.log_activity(
        user_id=current_user.id,
        action="delete_im_channel",
        target_type="im_channel",
        target_id=channel_id,
        detail=None,
        request=request,
    )
    return {"success": True, "data": {"deleted": True, "id": channel_id}}


@router.post(
    "/channels/{channel_id}/rotate-secret",
    summary="更新/轮换 IM 渠道密钥",
    dependencies=[Depends(require_scope("credentials:manage"))],
)
async def rotate_channel_secret(
    channel_id: str,
    payload: RotateSecretsRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    channel = await _load_channel_for_admin(db, current_user, channel_id)
    _ensure_admin_runtime()
    changes = payload.model_dump(exclude_unset=True)
    if not changes:
        raise ValidationError("至少提供一个要更新/轮换的密钥字段")
    effective_signing = (
        changes["signing_secret"] or ""
        if "signing_secret" in changes
        else ("set" if channel.signing_secret_encrypted else "")
    )
    effective_verification = (
        changes["verification_token"] or ""
        if "verification_token" in changes
        else ("set" if channel.verification_token_encrypted else "")
    )
    _validate_feishu_secrets(channel.provider, effective_signing, effective_verification)
    if changes.get("app_secret"):
        channel.app_secret_encrypted = encrypt_text(changes["app_secret"])
    for field, value in (
        ("signing_secret", "signing_secret_encrypted"),
        ("verification_token", "verification_token_encrypted"),
    ):
        if field in changes and changes[field] is not None:
            setattr(channel, value, encrypt_text(changes[field]) if changes[field] else None)
    await db.commit()
    await db.refresh(channel)
    await audit_service.log_activity(
        user_id=current_user.id,
        action="rotate_im_channel_secret",
        target_type="im_channel",
        target_id=channel.id,
        detail=json.dumps({"fields": sorted(changes.keys())}, ensure_ascii=False),
        request=request,
    )
    return {"success": True, "data": _channel_data(channel)}


@router.post("/channels/{channel_id}/test", summary="IM 渠道测试发送（组织管理员）")
async def test_channel_send(
    channel_id: str,
    payload: TestSendRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    channel = await _load_channel_for_admin(db, current_user, channel_id)
    _ensure_admin_runtime()
    secrets = channel_secrets(channel)
    if channel.provider == IMProvider.DINGTALK:
        context = {"session_webhook": payload.session_webhook or ""}
    elif channel.provider == IMProvider.SLACK:
        context = {"channel": payload.external_chat_id or ""}
    else:
        context = {"chat_id": payload.external_chat_id or "", "receive_id_type": "chat_id"}
    text = payload.text or "DocMind 测试消息 / DocMind test message"
    started = time.monotonic()
    outcome: SendOutcome = await IMReplySender().send(
        provider=channel.provider,
        secrets=secrets,
        context=context,
        text=text,
        idempotency_key=f"test-{channel.id}-{int(time.time())}",
    )
    latency_ms = int((time.monotonic() - started) * 1000)
    await audit_service.log_activity(
        user_id=current_user.id,
        action="test_im_channel",
        target_type="im_channel",
        target_id=channel.id,
        detail=json.dumps(
            {
                "provider": channel.provider,
                "success": outcome.success,
                "error": outcome.error_code or "",
            },
            ensure_ascii=False,
        ),
        request=request,
    )
    return {
        "success": True,
        "data": {
            "success": outcome.success,
            "status_code": outcome.status_code,
            "error_code": outcome.error_code,
            "latency_ms": latency_ms,
        },
    }


# ── 管理面：绑定映射 ───────────────────────────────────────────────────


@router.get("/channels/{channel_id}/bindings", summary="IM 绑定映射列表（组织管理员）")
async def list_bindings(
    channel_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    channel = await _load_channel_for_admin(db, current_user, channel_id)
    _ensure_admin_runtime()
    rows = (
        (
            await db.execute(
                select(IMChannelBinding)
                .where(IMChannelBinding.channel_id == channel.id)
                .order_by(IMChannelBinding.created_at.desc(), IMChannelBinding.id)
            )
        )
        .scalars()
        .all()
    )
    return {"success": True, "data": {"items": [_binding_data(row) for row in rows]}}


@router.post("/channels/{channel_id}/bindings", summary="创建 IM 绑定映射（组织管理员）")
async def create_binding(
    channel_id: str,
    payload: BindingCreateRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    channel = await _load_channel_for_admin(db, current_user, channel_id)
    _ensure_admin_runtime()
    if payload.session_mode not in IMSessionMode.ALL:
        raise ValidationError("session_mode 仅支持 per_user/per_chat", field="session_mode")
    if payload.docmind_user_id is not None:
        await _ensure_user_in_org(db, payload.docmind_user_id, channel.organization_id)
    binding = IMChannelBinding(
        organization_id=channel.organization_id,
        channel_id=channel.id,
        external_tenant_id=payload.external_tenant_id,
        external_chat_id=payload.external_chat_id,
        external_user_id=payload.external_user_id,
        docmind_user_id=payload.docmind_user_id,
        default_agent_id=payload.default_agent_id,
        session_mode=payload.session_mode,
    )
    db.add(binding)
    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        raise ValidationError("该外部身份已存在绑定", field="external_user_id") from None
    await db.refresh(binding)
    await audit_service.log_activity(
        user_id=current_user.id,
        action="create_im_binding",
        target_type="im_channel_binding",
        target_id=binding.id,
        detail=json.dumps(
            {
                "channel_id": channel.id,
                "external_chat_id": binding.external_chat_id,
                "external_user_id": binding.external_user_id,
                "docmind_user_id": binding.docmind_user_id,
                "session_mode": binding.session_mode,
            },
            ensure_ascii=False,
        ),
        request=request,
    )
    return {"success": True, "data": _binding_data(binding)}


@router.patch("/bindings/{binding_id}", summary="更新 IM 绑定映射（组织管理员）")
async def update_binding(
    binding_id: str,
    payload: BindingUpdateRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    binding = await db.get(IMChannelBinding, binding_id)
    if binding is None:
        raise NotFoundError("IM 绑定不存在")
    channel = await _load_channel_for_admin(db, current_user, binding.channel_id)
    _ensure_admin_runtime()
    changes = payload.model_dump(exclude_unset=True)
    if "docmind_user_id" in changes:
        if changes["docmind_user_id"] is not None:
            await _ensure_user_in_org(db, changes["docmind_user_id"], channel.organization_id)
        binding.docmind_user_id = changes["docmind_user_id"]
    if "session_mode" in changes and changes["session_mode"] is not None:
        binding.session_mode = changes["session_mode"]
    if "default_agent_id" in changes:
        binding.default_agent_id = changes["default_agent_id"]
    await db.commit()
    await db.refresh(binding)
    await audit_service.log_activity(
        user_id=current_user.id,
        action="update_im_binding",
        target_type="im_channel_binding",
        target_id=binding.id,
        detail=json.dumps(changes, ensure_ascii=False, default=str),
        request=request,
    )
    return {"success": True, "data": _binding_data(binding)}


@router.delete("/bindings/{binding_id}", summary="删除 IM 绑定映射（组织管理员）")
async def delete_binding(
    binding_id: str,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    binding = await db.get(IMChannelBinding, binding_id)
    if binding is None:
        raise NotFoundError("IM 绑定不存在")
    await _load_channel_for_admin(db, current_user, binding.channel_id)
    _ensure_admin_runtime()
    await db.delete(binding)
    await db.commit()
    await audit_service.log_activity(
        user_id=current_user.id,
        action="delete_im_binding",
        target_type="im_channel_binding",
        target_id=binding_id,
        detail=None,
        request=request,
    )
    return {"success": True, "data": {"deleted": True, "id": binding_id}}


# ── 管理面：入站事件/投递失败查看 ──────────────────────────────────────


@router.get("/channels/{channel_id}/events", summary="IM 入站事件/投递失败列表")
async def list_channel_events(
    channel_id: str,
    status: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    channel = await _load_channel_for_admin(db, current_user, channel_id)
    _ensure_admin_runtime()
    stmt = select(IMInboundEvent).where(IMInboundEvent.channel_id == channel.id)
    if status is not None:
        normalized = status.lower()
        if normalized not in IMInboundStatus.ALL:
            raise ValidationError(
                "status 仅支持 received/processing/replying/succeeded/failed/ignored",
                field="status",
            )
        stmt = stmt.where(IMInboundEvent.status == normalized)
    stmt = stmt.order_by(IMInboundEvent.received_at.desc()).limit(limit)
    rows = (await db.execute(stmt)).scalars().all()
    return {"success": True, "data": {"items": [_event_data(row) for row in rows]}}


__all__ = [
    "resume_after_im_approval",
    "router",
]

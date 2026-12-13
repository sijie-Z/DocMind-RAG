"""工作流 Webhook 入站端点（批次七十二）。

``POST /api/v1/workflow-hooks/{token}``：公开端点，token 即身份定位，HMAC
secret 即认证。安全语义：

- 未知/停用/跨组织/工作流停用一律 **404**（统一「Webhook 不存在」，不泄露
  存在性）；
- 签名缺失/错误/过期/重放一律 **401**（统一「签名无效」）；
- 限流先于读 body/验签（坏签名同样消耗配额）；超限 429 + Retry-After；
- 正文有硬上限（413），验签对**原始字节**做 HMAC（timestamp + "." + body），
  禁止重序列化后验签；5 分钟时间窗 + ``(trigger,replay_key)`` 唯一拒绝重放；
- 审计与运行记录不含 secret/正文，仅状态与执行 id。
"""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import UTC, datetime, timedelta

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.database import get_db
from app.core.time_utils import utcnow
from app.exceptions import (
    AuthenticationError,
    NotFoundError,
    QuotaExceededError,
    RateLimitError,
    ValidationError,
)
from app.models.workflow import Workflow
from app.models.workflow_trigger import WorkflowTrigger, WorkflowTriggerRun
from app.services import identity_rate_limit
from app.services.audit_service import audit_service
from app.services.workflow_run_service import session_factory_for
from app.services.workflow_trigger_service import (
    apply_input_mapping,
    execute_trigger,
    read_body_with_limit,
    redact_sensitive_text,
    sha256_hex,
    verify_webhook_signature,
)

router = APIRouter()
logger = logging.getLogger(__name__)

_HOOK_MISSING = "Webhook 不存在"
_SIGNATURE_INVALID = "签名无效"


def _client_ip(request: Request) -> str:
    client = request.client
    return client.host if client is not None and client.host else "unknown"


def _rate_limited(exc: RateLimitError, request: Request) -> JSONResponse:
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


@router.post("/{token}")
async def receive_workflow_hook(
    token: str,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    limit = max(1, int(settings.WORKFLOW_HOOK_RATE_LIMIT_PER_MINUTE))
    token_hash = sha256_hex(token)
    trigger = (
        await db.execute(
            select(WorkflowTrigger).where(
                WorkflowTrigger.webhook_token_hash == token_hash,
                WorkflowTrigger.trigger_type == "webhook",
            )
        )
    ).scalar_one_or_none()

    # 1) 限流：未知 token 按 IP 桶（避免枚举成本为零）；已知 token 按 token 桶。
    identifier = f"token:{token_hash}" if trigger is not None else f"unknown:{_client_ip(request)}"
    try:
        await identity_rate_limit.enforce(
            "workflow-hook", identifier, limit=limit, window_seconds=60
        )
    except RateLimitError as exc:
        return _rate_limited(exc, request)

    if trigger is None or not trigger.enabled:
        raise NotFoundError(_HOOK_MISSING)

    # 2) 组织绑定 + 工作流 active（数据被改写时 fail-closed）。
    workflow = await db.get(Workflow, trigger.workflow_id)
    if (
        workflow is None
        or not workflow.is_active
        or workflow.organization_id != trigger.organization_id
    ):
        raise NotFoundError(_HOOK_MISSING)

    # 3) 原始 body（大小上限）→ 验签 → 解析 JSON。
    raw = await read_body_with_limit(request, max(1024, int(settings.WORKFLOW_HOOK_MAX_BODY_BYTES)))
    replay_key = verify_webhook_signature(trigger, raw, request.headers)
    try:
        payload_obj = json.loads(raw)
    except ValueError as exc:
        raise ValidationError("webhook body 必须是合法 JSON") from exc

    # 4) 单工作流并发上限（与调度器同口径；超过直接 429，不排队）。
    max_concurrent = max(1, int(settings.WORKFLOW_TRIGGER_MAX_CONCURRENT_PER_WORKFLOW))
    # 僵尸运行（进程崩溃遗留）不计入并发：超过时间预算 + 60s 视为已中断。
    stale_cutoff = utcnow() - timedelta(
        seconds=max(1, int(settings.WORKFLOW_TRIGGER_MAX_RUNTIME_SECONDS)) + 60
    )
    running = (
        await db.execute(
            select(func.count())
            .select_from(WorkflowTriggerRun)
            .join(WorkflowTrigger, WorkflowTrigger.id == WorkflowTriggerRun.trigger_id)
            .where(
                WorkflowTrigger.workflow_id == trigger.workflow_id,
                WorkflowTriggerRun.status == "running",
                WorkflowTriggerRun.created_at >= stale_cutoff,
            )
        )
    ).scalar_one()
    if running >= max_concurrent:
        return _rate_limited(
            RateLimitError(
                "触发器并发上限已达，请稍后重试",
                detail={"limit": max_concurrent, "retry_after": 1},
            ),
            request,
        )

    input_data = apply_input_mapping(payload_obj, trigger.input_mapping_json)

    # 5) 防重放领取：唯一 (trigger_id, replay_key) 是原子闸门。
    run = WorkflowTriggerRun(
        trigger_id=trigger.id,
        status="running",
        scheduled_for=None,
        replay_key=replay_key,
        attempts=1,
        is_test=False,
        started_at=utcnow(),
    )
    db.add(run)
    try:
        await db.flush()
        run_id = run.id
        await db.commit()
    except IntegrityError:
        await db.rollback()
        # 同一份已签名请求被重复投递：统一按签名失败处理（不泄露细节）。
        raise AuthenticationError(_SIGNATURE_INVALID) from None

    # 6) 执行（同步等待工作流终态；与手动执行共用引擎与落库口径）。
    # 提交后请求会话不再持有事务/连接；长执行期间只由独立会话写入，
    # 避免 900s 级执行占住连接池（31 个并发即可耗尽默认池）。
    factory = session_factory_for(db)

    async def finalize(
        status: str,
        execution_id: int | None,
        error: str | None,
        *,
        paused: bool = False,
    ) -> None:
        error_text = redact_sensitive_text(error, input_data)
        if error_text:
            raw_text = raw.decode("utf-8", errors="ignore")
            if raw_text and raw_text in error_text:
                error_text = "工作流执行失败（错误详情已脱敏）"
        async with factory() as final_db:
            run_row = await final_db.get(WorkflowTriggerRun, run_id)
            if run_row is not None:
                run_row.status = status
                run_row.execution_id = execution_id
                run_row.error = error_text[:2000] if error_text else None
                run_row.finished_at = None if paused else utcnow()
            trigger_row = await final_db.get(WorkflowTrigger, trigger.id)
            if trigger_row is not None:
                trigger_row.last_run_at = utcnow()
                trigger_row.last_status = status
            await final_db.commit()

    try:
        outcome = await execute_trigger(
            trigger.id,
            input_data=input_data,
            is_test=False,
            session_factory=factory,
            trigger_run_id=run_id,
        )
    except QuotaExceededError as exc:
        # 运行记录如实收口为 quota_exceeded；429 交给统一错误信封。
        await finalize("quota_exceeded", None, exc.message)
        raise
    except asyncio.CancelledError:
        # 关闭/断连取消：shield 保证运行记录不留 running（否则并发槽被占满）。
        try:
            await asyncio.shield(finalize("cancelled", None, "执行被取消"))
        except Exception:  # noqa: BLE001 — 收口尽力而为
            logger.warning("Webhook 触发器取消收口失败")
        raise
    except Exception as exc:  # noqa: BLE001 — 未预期异常也必须收口，不能永卡 running
        await finalize("failed", None, f"{type(exc).__name__}: {exc}")
        raise

    # 运行记录/审计不得包含 webhook 正文或 secret：错误摘要按映射后的输入值
    # 与原始 body 双重脱敏后再落库。
    await finalize(
        outcome.status,
        outcome.execution_id,
        outcome.error,
        paused=outcome.status == "paused",
    )

    await audit_service.log_activity(
        trigger.created_by,
        "workflow_hook_triggered",
        target_type="workflow_trigger",
        target_id=str(trigger.id),
        detail=f"status={outcome.status} execution={outcome.execution_id}",
        request=request,
        db=db,
    )

    return {
        "success": outcome.status in {"success", "paused"},
        "data": {
            "trigger_run_id": run_id,
            "execution_id": outcome.execution_id,
            "status": outcome.status,
            "received_at": datetime.now(UTC).isoformat(),
        },
    }

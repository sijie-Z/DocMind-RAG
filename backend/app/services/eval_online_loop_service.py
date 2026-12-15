"""批次八十三：生产在线采样 hook / 自动评委 / 看板聚合 / 回归告警。

边界与复用：

- 采样写入复用 ``eval_platform_service.capture_sample``（脱敏、每日上限、保留期、
  payload 去重）；本模块只负责把四类生产成功完成（chat / agent / workflow /
  公开 KB）规范化为脱敏 payload，并带上 ``run_ref`` 做「同一运行/消息只采一次」
  的幂等约束（迁移 087 的 ``uq_eval_online_samples_org_run_ref``）。
- 自动评委复用 ``app.rag.evaluator.RAGEvaluator``（与答案质量评测同一评分核心：
  faithfulness / relevancy / context_precision）。失败 / 预算 429 / 未配置 LLM
  时如实记录状态且 ``judged_score`` 保持 NULL——绝不伪造 0 分。
- 人工评分仍在 ``eval_annotations.score``（1-5）；自动评委只写样本表的 judge_*
  列，绝不触碰 annotation / sample.status，二者并存互不覆盖。
- 自动评委的 LLM 调用走组织月度预算闸门（``ensure_monthly_quota``）：命中 429
  时记录 ``skipped_budget`` 并跳过，不调用评委、不阻断原请求。
- 生产 hook 一律后台任务 + 独立 DB 会话 + 吞掉异常：采样/评委任何失败都不会
  影响用户请求（端点只做一次非阻塞 ``schedule_production_sample``）。
- 看板与回归告警只读聚合指标；告警去重键 = sha256(org|metric|window_start|
  source|dataset_id)，每窗口桶至多一条告警/站内通知/邮件 outbox；审计只记
  元数据（指标/计数/阈值/窗口），绝不写样本正文或 payload。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import case, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.v1.endpoints.token_usage import _estimate_cost, record_token_usage
from app.core.database import AsyncSessionLocal
from app.core.time_utils import utcnow
from app.exceptions import NotFoundError, QuotaExceededError, ValidationError
from app.models.eval_platform import (
    JUDGE_STATUSES,
    REGRESSION_METRICS,
    SAMPLE_SOURCES,
    SAMPLE_STATUSES,
    EvalAnnotation,
    EvalDataset,
    EvalDatasetCase,
    EvalOnlineSample,
    EvalRegressionAlert,
    EvalSamplingSettings,
)
from app.models.organization import Organization
from app.models.user import User
from app.rag import evaluator as rag_evaluator
from app.rag.errors import EvalJudgeContractError, EvalJudgeUnavailableError
from app.services import audit_service as audit_service_module
from app.services import email_service, eval_platform_service, notification_service
from app.services.organization_settings_service import organization_settings_service

logger = logging.getLogger(__name__)

# ── 常量 ───────────────────────────────────────────────────────────────────

JUDGE_STATUS_JUDGED = "judged"
JUDGE_STATUS_FAILED = "failed"
JUDGE_STATUS_SKIPPED_BUDGET = "skipped_budget"
JUDGE_ANNOTATOR_AUTO = "auto"

ERROR_SAMPLE_NOT_FOUND = "EVAL_SAMPLE_NOT_FOUND"
ERROR_JUDGE_LLM_NOT_CONFIGURED = "LLM_NOT_CONFIGURED"
ERROR_JUDGE_UNAVAILABLE = "JUDGE_UNAVAILABLE"
ERROR_JUDGE_CONTRACT = "JUDGE_CONTRACT_VIOLATION"
ERROR_JUDGE_TIMEOUT = "JUDGE_TIMEOUT"
ERROR_JUDGE_FAILED = "JUDGE_ERROR"
ERROR_MISSING_INPUT = "MISSING_INPUT"
ERROR_MISSING_ANSWER = "MISSING_ANSWER"

PRODUCTION_SOURCES = ("chat", "agent", "workflow", "public_kb")

EVAL_JUDGE_USAGE_SOURCE = "eval_online_judge"
EVAL_JUDGE_USAGE_FEATURE_PREFIX = "eval_online_judge:"
JUDGE_CALL_TIMEOUT_SECONDS = 120.0

MAX_SAMPLE_TEXT_CHARS = 4000
MAX_SAMPLE_CONTEXT_ITEMS = 8
MAX_PAYLOAD_JSON_CHARS = 8000

AUTO_SCORE_BUCKETS = ("0.0-0.2", "0.2-0.4", "0.4-0.6", "0.6-0.8", "0.8-1.0")
MANUAL_SCORE_KEYS = ("1", "2", "3", "4", "5")

# 后台挂钩任务的强引用（避免 asyncio 只持弱引用导致任务被 GC 取消）。
_HANDOFF_TASKS: set[asyncio.Task] = set()


# ── payload 规范化（只保留有界文本；脱敏仍由 capture_sample 统一执行）──────


def _bounded_text(value: Any, limit: int = MAX_SAMPLE_TEXT_CHARS) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value[:limit]
    try:
        text = json.dumps(value, ensure_ascii=False, sort_keys=True)
    except (TypeError, ValueError):
        text = str(value)
    return text[:limit]


def _bounded_context(context: Any) -> list[dict[str, str]]:
    if context is None:
        return []
    if isinstance(context, dict):
        for key in ("items", "docs", "documents", "chunks", "sources"):
            nested = context.get(key)
            if isinstance(nested, list):
                context = nested
                break
        else:
            context = [context]
    if isinstance(context, str):
        context = [context]
    if not isinstance(context, list):
        return []
    allowed = (
        "title",
        "filename",
        "prompt_text",
        "text",
        "content",
        "snippet",
        "original_text",
        "quote",
    )
    items: list[dict[str, str]] = []
    for entry in context[:MAX_SAMPLE_CONTEXT_ITEMS]:
        if isinstance(entry, str):
            text = entry.strip()
            if text:
                items.append({"prompt_text": text[:MAX_SAMPLE_TEXT_CHARS]})
            continue
        if not isinstance(entry, dict):
            continue
        cleaned: dict[str, str] = {}
        for key in allowed:
            value = entry.get(key)
            if isinstance(value, str) and value.strip():
                cleaned[key] = value[:MAX_SAMPLE_TEXT_CHARS]
        if cleaned:
            items.append(cleaned)
    return items


def sanitize_sample_payload(
    *,
    input_text: Any,
    answer: Any,
    context: Any = None,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """构造有界的采样 payload（input/answer/context）；脱敏由 capture_sample 完成。"""
    payload: dict[str, Any] = {
        "input": _bounded_text(input_text),
        "answer": _bounded_text(answer),
        "context": _bounded_context(context),
    }
    if extra:
        for key, value in extra.items():
            if key in ("input", "answer", "context"):
                continue
            if isinstance(value, (str, int, float, bool)) or value is None:
                payload[str(key)] = _bounded_text(value, 200) if isinstance(value, str) else value
    return payload


def _payload_input(payload: Any) -> str | None:
    if isinstance(payload, dict):
        for key in ("input", "query", "question", "message", "prompt"):
            value = payload.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()[:MAX_SAMPLE_TEXT_CHARS]
        return None
    if isinstance(payload, str) and payload.strip():
        return payload.strip()[:MAX_SAMPLE_TEXT_CHARS]
    return None


def _payload_answer(payload: Any) -> str | None:
    if not isinstance(payload, dict):
        return None
    for key in ("answer", "output", "response", "completion", "assistant"):
        value = payload.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()[:MAX_SAMPLE_TEXT_CHARS]
        if isinstance(value, (dict, list)) and value:
            text = _bounded_text(value)
            if text.strip():
                return text
    return None


def _payload_context(payload: Any) -> list[dict[str, str]]:
    if not isinstance(payload, dict):
        return []
    for key in ("context", "sources", "documents", "chunks"):
        if payload.get(key):
            bounded = _bounded_context(payload.get(key))
            if bounded:
                return bounded
    return []


# ── 采样 hook ───────────────────────────────────────────────────────────────


async def record_production_sample(
    db: AsyncSession,
    *,
    organization_id: int | None,
    source: str,
    run_ref: str | None,
    source_ref: str | None = None,
    payload: Any = None,
) -> dict[str, Any]:
    """在给定会话中执行一次生产采样（调用现有 capture_sample）。

    永不向外抛异常：任何失败只记录类型名并返回 ``status="error"``，调用方的
    用户请求不受影响。``run_ref`` 保证同一 run/message 只采样一次。
    """
    if organization_id is None:
        return {"status": "skipped", "reason": "no_org", "sample": None}
    if source not in SAMPLE_SOURCES:
        return {"status": "skipped", "reason": "invalid_source", "sample": None}
    try:
        return await eval_platform_service.capture_sample(
            db,
            organization_id=int(organization_id),
            source=source,
            source_ref=source_ref,
            payload=payload,
            run_ref=run_ref,
        )
    except Exception as exc:  # noqa: BLE001 — 生产旁路绝不阻断用户请求
        logger.warning("online eval sample hook failed: %s", type(exc).__name__)
        try:
            await db.rollback()
        except Exception:  # noqa: BLE001 — 回滚失败也不能外抛
            pass
        return {"status": "error", "reason": type(exc).__name__, "sample": None}


def _spawn_handoff(coro: Any) -> asyncio.Task | None:
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        coro.close()
        logger.warning("online eval hook skipped: no running event loop")
        return None
    task = loop.create_task(coro)
    _HANDOFF_TASKS.add(task)

    def _done(done_task: asyncio.Task) -> None:
        _HANDOFF_TASKS.discard(done_task)
        try:
            done_task.exception()
        except (asyncio.CancelledError, Exception):  # noqa: BLE001 — 已消费，避免告警
            pass

    task.add_done_callback(_done)
    return task


async def _run_production_sample(
    *,
    organization_id: int | None,
    source: str,
    run_ref: str | None,
    source_ref: str | None,
    payload: Any,
    user_id: int | None,
    auto_judge: bool,
) -> dict[str, Any]:
    """后台任务体：独立会话采样，成功后接着做自动评委（同会话链路各自收口）。"""
    try:
        async with AsyncSessionLocal() as db:
            result = await record_production_sample(
                db,
                organization_id=organization_id,
                source=source,
                run_ref=run_ref,
                source_ref=source_ref,
                payload=payload,
            )
        if result.get("status") == "captured" and auto_judge:
            sample = result.get("sample") or {}
            sample_id = sample.get("id")
            if sample_id is not None and organization_id is not None:
                await _auto_judge_with_own_session(
                    sample_id=int(sample_id),
                    organization_id=int(organization_id),
                    user_id=user_id,
                )
        return result
    except Exception as exc:  # noqa: BLE001 — 后台 hook 绝不外抛
        logger.warning("online eval hook task failed: %s", type(exc).__name__)
        return {"status": "error", "reason": type(exc).__name__, "sample": None}


def schedule_production_sample(
    *,
    organization_id: int | None,
    source: str,
    run_ref: str | None,
    source_ref: str | None = None,
    payload: Any = None,
    user_id: int | None = None,
    auto_judge: bool = True,
) -> asyncio.Task | None:
    """生产完成点调用：非阻塞地排队采样（+ 自动评委）。

    返回后台 Task（测试可 await）；无组织上下文直接跳过，不创建任务。
    """
    if organization_id is None:
        return None
    return _spawn_handoff(
        _run_production_sample(
            organization_id=organization_id,
            source=source,
            run_ref=run_ref,
            source_ref=source_ref,
            payload=payload,
            user_id=user_id,
            auto_judge=auto_judge,
        )
    )


async def _auto_judge_with_own_session(
    *, sample_id: int, organization_id: int, user_id: int | None = None
) -> dict[str, Any]:
    try:
        async with AsyncSessionLocal() as db:
            return await judge_sample(
                db,
                organization_id=organization_id,
                sample_id=sample_id,
                user_id=user_id,
            )
    except Exception as exc:  # noqa: BLE001 — 后台评委失败不反噬任何请求
        logger.warning("online eval auto judge failed: %s", type(exc).__name__)
        return {"status": "error", "reason": type(exc).__name__}


def schedule_auto_judge(
    *, sample_id: int, organization_id: int, user_id: int | None = None
) -> asyncio.Task | None:
    """显式排入后台自动评委（测试/异步入口复用）。"""
    return _spawn_handoff(
        _auto_judge_with_own_session(
            sample_id=sample_id, organization_id=organization_id, user_id=user_id
        )
    )


async def drain_pending_hooks() -> None:
    """等待当前所有后台采样/评委任务完成（测试与优雅关闭用）。"""
    while _HANDOFF_TASKS:
        tasks = list(_HANDOFF_TASKS)
        await asyncio.gather(*tasks, return_exceptions=True)


# ── 自动评委 ───────────────────────────────────────────────────────────────


def _evaluator_usage(evaluator: Any, fallback_model: str | None) -> tuple[int, int, float]:
    """从 RAGEvaluator.usage_by_model 汇总真实 token 与估算成本（不估算缺失 usage）。"""
    usage = getattr(evaluator, "usage_by_model", None)
    if not isinstance(usage, dict):
        return 0, 0, 0.0
    total_in = 0
    total_out = 0
    cost = 0.0
    for model_name, pair in usage.items():
        if not isinstance(pair, (tuple, list)) or len(pair) != 2:
            continue
        try:
            tokens_in = max(0, int(pair[0]))
            tokens_out = max(0, int(pair[1]))
        except (TypeError, ValueError):
            continue
        total_in += tokens_in
        total_out += tokens_out
        cost += _estimate_cost(
            str(model_name or fallback_model or "unknown"), tokens_in, tokens_out
        )
    return total_in, total_out, round(cost, 8)


def _validate_scores(result: Any) -> tuple[float, float, float]:
    values: list[float] = []
    for name in ("faithfulness", "relevancy", "context_precision"):
        raw = getattr(result, name, None)
        if isinstance(raw, bool) or not isinstance(raw, (int, float)):
            raise EvalJudgeContractError(f"missing numeric {name}")
        value = float(raw)
        if not (0.0 <= value <= 1.0):
            raise EvalJudgeContractError(f"{name} out of range")
        values.append(round(value, 4))
    return values[0], values[1], values[2]


async def judge_sample(
    db: AsyncSession,
    *,
    organization_id: int,
    sample_id: int,
    evaluator: Any = None,
    judge_model: str | None = None,
    user_id: int | None = None,
    request: Any = None,
    force: bool = False,
) -> dict[str, Any]:
    """对一条在线样本执行自动评委并落库（失败不伪造分数，不覆盖人工标注）。

    成功：judge_status=judged、judged_score=三维均值(0-1)、score_json 存逐维
    数值与 prompt 版本、judge_annotator=auto、judge_model、judge_cost_usd。
    失败/契约违规/未配置 LLM：judge_status=failed，judged_score/score_json=NULL。
    预算 429：judge_status=skipped_budget，不调用评委，同样不写分数。
    系统级归属：``public_kb`` 样本或未提供 ``user_id`` 时只用服务端/组织默认 LLM
    配置（绝不读取任何个人 key），用量只归属组织（``user_id=NULL``）。
    """
    sample = (
        await db.execute(
            select(EvalOnlineSample).where(
                EvalOnlineSample.id == sample_id,
                EvalOnlineSample.organization_id == organization_id,
            )
        )
    ).scalar_one_or_none()
    if sample is None:
        raise NotFoundError("在线样本不存在", error_code=ERROR_SAMPLE_NOT_FOUND)
    if not force and sample.judge_status == JUDGE_STATUS_JUDGED and sample.judged_score is not None:
        return {"status": "already_judged", "sample": eval_platform_service._sample_to_dict(sample)}

    # 公开 KB 样本与无用户后台评委属于系统级归属：不碰个人 LLM key，不把用量
    # 记到任何个人（包括发布创建人）名下。
    system_actor = user_id is None or sample.source == "public_kb"
    now = utcnow()
    payload = sample.payload_json
    question = _payload_input(payload)
    answer = _payload_answer(payload)
    context = _payload_context(payload)

    async def _persist(**fields: Any) -> None:
        for key, value in fields.items():
            setattr(sample, key, value)
        await db.commit()
        await db.refresh(sample)

    if not question:
        await _persist(
            judge_status=JUDGE_STATUS_FAILED,
            judge_annotator=JUDGE_ANNOTATOR_AUTO,
            judge_error=ERROR_MISSING_INPUT,
            judged_score=None,
            score_json=None,
            judge_cost_usd=None,
            judged_at=now,
        )
        return {
            "status": JUDGE_STATUS_FAILED,
            "sample": eval_platform_service._sample_to_dict(sample),
        }
    if not answer:
        await _persist(
            judge_status=JUDGE_STATUS_FAILED,
            judge_annotator=JUDGE_ANNOTATOR_AUTO,
            judge_error=ERROR_MISSING_ANSWER,
            judged_score=None,
            score_json=None,
            judge_cost_usd=None,
            judged_at=now,
        )
        return {
            "status": JUDGE_STATUS_FAILED,
            "sample": eval_platform_service._sample_to_dict(sample),
        }

    model = judge_model
    if evaluator is None:
        # 预算闸门：与全部 LLM 入口共用同一评估器；429 时跳过并记录，不调用评委。
        try:
            await organization_settings_service.ensure_monthly_quota(
                db,
                organization_id,
                user=None,
                request=request,
            )
        except QuotaExceededError as exc:
            await _persist(
                judge_status=JUDGE_STATUS_SKIPPED_BUDGET,
                judge_annotator=JUDGE_ANNOTATOR_AUTO,
                judge_error=str(getattr(exc, "error_code", None) or "ORG_QUOTA_EXCEEDED")[:64],
                judged_score=None,
                score_json=None,
                judge_cost_usd=None,
                judged_at=now,
            )
            return {
                "status": JUDGE_STATUS_SKIPPED_BUDGET,
                "sample": eval_platform_service._sample_to_dict(sample),
            }
        try:
            from app.services.llm_settings_service import LLMResolution, resolve_for_user

            if system_actor:
                # 只用服务端/组织默认 LLM 配置：user_id=None 使个人配置解析短路，
                # 再叠加组织 default_model（服务端客户端仍为平台配置）。
                resolution = await resolve_for_user(db, user=None, user_id=None)
                effective_model = await organization_settings_service.get_effective_model(
                    db, organization_id
                )
                if resolution is not None and effective_model:
                    resolution = LLMResolution(
                        client=resolution.client,
                        model=effective_model,
                        source="server",
                    )
            else:
                resolution = await resolve_for_user(db, user_id=user_id)
        except Exception as exc:  # noqa: BLE001 — 解析失败按未配置处理，不假装评分
            logger.warning("online eval judge LLM resolve failed: %s", type(exc).__name__)
            resolution = None
        if resolution is None or getattr(resolution, "client", None) is None:
            await _persist(
                judge_status=JUDGE_STATUS_FAILED,
                judge_annotator=JUDGE_ANNOTATOR_AUTO,
                judge_model=None,
                judge_error=ERROR_JUDGE_LLM_NOT_CONFIGURED,
                judged_score=None,
                score_json=None,
                judge_cost_usd=None,
                judged_at=now,
            )
            return {
                "status": JUDGE_STATUS_FAILED,
                "sample": eval_platform_service._sample_to_dict(sample),
            }
        model = resolution.model
        evaluator = rag_evaluator.RAGEvaluator(client=resolution.client, model=resolution.model)
    elif model is None:
        model = getattr(evaluator, "model", None)
    model_label = str(model or "unknown")[:128]

    result: Any = None
    error_code: str | None = None
    try:
        result = await asyncio.wait_for(
            evaluator.evaluate(question=question, answer=answer, context=context),
            timeout=JUDGE_CALL_TIMEOUT_SECONDS,
        )
    except EvalJudgeUnavailableError:
        error_code = ERROR_JUDGE_UNAVAILABLE
    except EvalJudgeContractError:
        error_code = ERROR_JUDGE_CONTRACT
    except TimeoutError:
        error_code = ERROR_JUDGE_TIMEOUT
    except Exception as exc:  # noqa: BLE001 — 评委失败必须落 failed，绝不外泄正文
        logger.warning("online eval judge call failed: %s", type(exc).__name__)
        error_code = ERROR_JUDGE_FAILED

    tokens_in, tokens_out, cost = _evaluator_usage(evaluator, model_label)
    usage_user_id = None if system_actor else (int(user_id) if user_id else None)
    if tokens_in > 0 or tokens_out > 0:
        try:
            await record_token_usage(
                db=None,  # type: ignore[arg-type] — 独立 session（旁路）
                user_id=usage_user_id,
                organization_id=organization_id,
                model=model_label,
                source=EVAL_JUDGE_USAGE_SOURCE,
                input_tokens=tokens_in,
                output_tokens=tokens_out,
                feature=f"{EVAL_JUDGE_USAGE_FEATURE_PREFIX}{sample.id}",
            )
        except Exception as exc:  # noqa: BLE001 — 记账旁路
            logger.warning("online eval judge usage record failed: %s", type(exc).__name__)

    if error_code is None and result is not None:
        try:
            faithfulness, relevancy, context_precision = _validate_scores(result)
        except EvalJudgeContractError:
            error_code = ERROR_JUDGE_CONTRACT
    if error_code is not None or result is None:
        await _persist(
            judge_status=JUDGE_STATUS_FAILED,
            judge_annotator=JUDGE_ANNOTATOR_AUTO,
            judge_model=model_label,
            judge_error=(error_code or ERROR_JUDGE_FAILED)[:64],
            judged_score=None,
            score_json=None,
            judge_cost_usd=cost if (tokens_in or tokens_out) else None,
            judged_at=now,
        )
        data = eval_platform_service._sample_to_dict(sample)
        return {"status": JUDGE_STATUS_FAILED, "sample": data}

    composite = round((faithfulness + relevancy + context_precision) / 3.0, 4)
    score_json = {
        "faithfulness": faithfulness,
        "relevancy": relevancy,
        "context_precision": context_precision,
        "composite": composite,
        "prompt_version": getattr(rag_evaluator, "PROMPT_VERSION", "rag-eval-v1"),
    }
    await _persist(
        judge_status=JUDGE_STATUS_JUDGED,
        judge_annotator=JUDGE_ANNOTATOR_AUTO,
        judge_model=model_label,
        judge_error=None,
        judged_score=composite,
        score_json=score_json,
        judge_cost_usd=cost,
        judged_at=now,
    )
    # 回归告警是旁路：失败绝不影响评委结果。
    try:
        await evaluate_regression_alert(db, organization_id=organization_id)
    except Exception as exc:  # noqa: BLE001 — 告警旁路
        logger.warning("online eval regression alert check failed: %s", type(exc).__name__)
    return {
        "status": JUDGE_STATUS_JUDGED,
        "sample": eval_platform_service._sample_to_dict(sample),
    }


# ── 看板聚合 ────────────────────────────────────────────────────────────────


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def _sample_filter_conditions(
    *,
    organization_id: int,
    start: datetime,
    end: datetime,
    source: str | None,
    dataset_id: int | None,
    end_inclusive: bool = False,
) -> list[Any]:
    conditions: list[Any] = [
        EvalOnlineSample.organization_id == organization_id,
        EvalOnlineSample.captured_at >= start,
        EvalOnlineSample.captured_at <= end
        if end_inclusive
        else EvalOnlineSample.captured_at < end,
    ]
    if source:
        conditions.append(EvalOnlineSample.source == source)
    if dataset_id is not None:
        conditions.append(
            or_(
                EvalOnlineSample.dataset_case_id.in_(
                    select(EvalDatasetCase.id).where(EvalDatasetCase.dataset_id == dataset_id)
                ),
                EvalOnlineSample.id.in_(
                    select(EvalAnnotation.sample_id).where(
                        EvalAnnotation.dataset_id == dataset_id,
                        EvalAnnotation.sample_id.is_not(None),
                    )
                ),
            )
        )
    return conditions


async def _ensure_dataset_owned(
    db: AsyncSession, *, organization_id: int, dataset_id: int | None
) -> None:
    """数据集过滤必须属于当前组织（跨组织/不存在一律 404）。"""
    if dataset_id is None:
        return
    owned = (
        await db.execute(
            select(EvalDataset.id).where(
                EvalDataset.id == dataset_id,
                EvalDataset.organization_id == organization_id,
            )
        )
    ).scalar_one_or_none()
    if owned is None:
        raise NotFoundError("数据集不存在", error_code="EVAL_DATASET_NOT_FOUND")


async def _manual_scores(
    db: AsyncSession,
    *,
    organization_id: int,
    sample_conditions: list[Any],
) -> dict[int, int]:
    rows = (
        await db.execute(
            select(EvalAnnotation.score, func.count(EvalAnnotation.id))
            .join(EvalOnlineSample, EvalAnnotation.sample_id == EvalOnlineSample.id)
            .where(
                EvalAnnotation.organization_id == organization_id,
                EvalAnnotation.status == "done",
                EvalAnnotation.score.is_not(None),
                *sample_conditions,
            )
            .group_by(EvalAnnotation.score)
        )
    ).all()
    return {int(score): int(count) for score, count in rows if score is not None}


async def online_dashboard(
    db: AsyncSession,
    *,
    organization_id: int,
    window_days: int = 7,
    source: str | None = None,
    dataset_id: int | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """在线采样评测看板聚合（按时间窗口 / 来源 / 数据集过滤）。"""
    if not 1 <= int(window_days) <= 90:
        raise ValidationError("window_days 必须在 1-90 之间")
    if source is not None and source not in SAMPLE_SOURCES:
        raise ValidationError("source 非法")
    await _ensure_dataset_owned(db, organization_id=organization_id, dataset_id=dataset_id)
    until = now or utcnow()
    since = until - timedelta(days=int(window_days))
    raw_conditions = _sample_filter_conditions(
        organization_id=organization_id,
        start=since,
        end=until,
        source=source,
        dataset_id=dataset_id,
        end_inclusive=True,
    )
    # 批次八十三复审：discarded 样本不计入任何评测指标（采样量/完成率/分数/成本）。
    conditions = [*raw_conditions, EvalOnlineSample.status != "discarded"]
    discarded = int(
        (
            await db.execute(
                select(func.count(EvalOnlineSample.id)).where(
                    *raw_conditions, EvalOnlineSample.status == "discarded"
                )
            )
        ).scalar_one()
        or 0
    )

    by_source_rows = (
        await db.execute(
            select(EvalOnlineSample.source, func.count(EvalOnlineSample.id))
            .where(*conditions)
            .group_by(EvalOnlineSample.source)
        )
    ).all()
    by_source = {name: 0 for name in SAMPLE_SOURCES}
    for name, count in by_source_rows:
        by_source[str(name)] = by_source.get(str(name), 0) + int(count)
    total = sum(by_source.values())

    by_status_rows = (
        await db.execute(
            select(EvalOnlineSample.status, func.count(EvalOnlineSample.id))
            .where(*conditions)
            .group_by(EvalOnlineSample.status)
        )
    ).all()
    by_status = {name: 0 for name in SAMPLE_STATUSES}
    for name, count in by_status_rows:
        by_status[str(name)] = by_status.get(str(name), 0) + int(count)

    judge_rows = (
        await db.execute(
            select(EvalOnlineSample.judge_status, func.count(EvalOnlineSample.id))
            .where(*conditions)
            .group_by(EvalOnlineSample.judge_status)
        )
    ).all()
    judge_counts = {"judged": 0, "failed": 0, "skipped_budget": 0}
    for name, count in judge_rows:
        if name in judge_counts:
            judge_counts[str(name)] += int(count)
    judged = judge_counts["judged"]
    failed = judge_counts["failed"]
    skipped_budget = judge_counts["skipped_budget"]
    unjudged = max(0, total - judged - failed - skipped_budget)

    completed = int(
        (
            await db.execute(
                select(func.count(EvalOnlineSample.id)).where(
                    *conditions,
                    or_(
                        EvalOnlineSample.judge_status == JUDGE_STATUS_JUDGED,
                        EvalOnlineSample.status == "labeled",
                    ),
                )
            )
        ).scalar_one()
        or 0
    )
    promoted = int(
        (
            await db.execute(
                select(func.count(EvalOnlineSample.id)).where(
                    *conditions, EvalOnlineSample.dataset_case_id.is_not(None)
                )
            )
        ).scalar_one()
        or 0
    )

    score_conditions = [
        *conditions,
        EvalOnlineSample.judge_status == JUDGE_STATUS_JUDGED,
        EvalOnlineSample.judged_score.is_not(None),
    ]
    auto_count, auto_avg, auto_min, auto_max = (
        await db.execute(
            select(
                func.count(EvalOnlineSample.judged_score),
                func.avg(EvalOnlineSample.judged_score),
                func.min(EvalOnlineSample.judged_score),
                func.max(EvalOnlineSample.judged_score),
            ).where(*score_conditions)
        )
    ).one()
    bucket = case(
        (EvalOnlineSample.judged_score < 0.2, "0.0-0.2"),
        (EvalOnlineSample.judged_score < 0.4, "0.2-0.4"),
        (EvalOnlineSample.judged_score < 0.6, "0.4-0.6"),
        (EvalOnlineSample.judged_score < 0.8, "0.6-0.8"),
        else_="0.8-1.0",
    )
    auto_distribution = {key: 0 for key in AUTO_SCORE_BUCKETS}
    for key, count in (
        await db.execute(
            select(bucket, func.count(EvalOnlineSample.id))
            .where(*score_conditions)
            .group_by(bucket)
        )
    ).all():
        if key in auto_distribution:
            auto_distribution[str(key)] += int(count)

    manual_map = await _manual_scores(
        db, organization_id=organization_id, sample_conditions=conditions
    )
    manual_distribution = {key: int(manual_map.get(int(key), 0)) for key in MANUAL_SCORE_KEYS}
    manual_count = sum(manual_distribution.values())
    manual_avg = (
        round(
            sum(int(key) * count for key, count in manual_distribution.items()) / manual_count,
            4,
        )
        if manual_count
        else None
    )

    cost_rows = (
        await db.execute(
            select(
                EvalOnlineSample.source,
                func.coalesce(func.sum(EvalOnlineSample.judge_cost_usd), 0.0),
            )
            .where(*conditions, EvalOnlineSample.judge_cost_usd.is_not(None))
            .group_by(EvalOnlineSample.source)
        )
    ).all()
    cost_by_source: dict[str, float] = {}
    for name, value in cost_rows:
        cost_by_source[str(name)] = round(float(value or 0.0), 8)
    total_cost = round(sum(cost_by_source.values()), 8)

    model_rows = (
        await db.execute(
            select(EvalOnlineSample.judge_model, func.count(EvalOnlineSample.id))
            .where(*conditions, EvalOnlineSample.judge_model.is_not(None))
            .group_by(EvalOnlineSample.judge_model)
        )
    ).all()
    by_model = {str(name): int(count) for name, count in model_rows}

    return {
        "window": {"days": int(window_days), "since": _iso(since), "until": _iso(until)},
        "filters": {"source": source, "dataset_id": dataset_id},
        "sampling": {
            "total": total,
            "discarded": discarded,
            "by_source": by_source,
            "by_status": by_status,
        },
        "completion": {
            "total": total,
            "completed": completed,
            "completion_rate": round(completed / total, 4) if total else None,
            "judged": judged,
            "judged_rate": round(judged / total, 4) if total else None,
            "failed": failed,
            "skipped_budget": skipped_budget,
            "unjudged": unjudged,
            "labeled": by_status.get("labeled", 0),
            "promoted": promoted,
        },
        "auto_scores": {
            "count": int(auto_count or 0),
            "avg": round(float(auto_avg), 4) if auto_avg is not None else None,
            "min": round(float(auto_min), 4) if auto_min is not None else None,
            "max": round(float(auto_max), 4) if auto_max is not None else None,
            "distribution": auto_distribution,
        },
        "manual_scores": {
            "count": manual_count,
            "avg": manual_avg,
            "distribution": manual_distribution,
        },
        "cost": {"total_usd": total_cost, "by_source": cost_by_source},
        "judge": {
            "by_status": {**judge_counts, "unjudged": unjudged},
            "by_model": by_model,
        },
    }


# ── 回归告警 ────────────────────────────────────────────────────────────────


async def _compute_window_metric(
    db: AsyncSession,
    *,
    organization_id: int,
    start: datetime,
    end: datetime,
    metric: str,
    source: str | None,
    dataset_id: int | None,
) -> tuple[float | None, int]:
    conditions = [
        *_sample_filter_conditions(
            organization_id=organization_id,
            start=start,
            end=end,
            source=source,
            dataset_id=dataset_id,
        ),
        # discarded 样本（保留期过期/人工跳过）不进入任何告警指标。
        EvalOnlineSample.status != "discarded",
    ]
    if metric == "auto_score":
        count, avg = (
            await db.execute(
                select(
                    func.count(EvalOnlineSample.judged_score),
                    func.avg(EvalOnlineSample.judged_score),
                ).where(
                    *conditions,
                    EvalOnlineSample.judge_status == JUDGE_STATUS_JUDGED,
                    EvalOnlineSample.judged_score.is_not(None),
                )
            )
        ).one()
        sample_count = int(count or 0)
        return (round(float(avg), 6) if avg is not None and sample_count else None), sample_count
    if metric == "manual_score":
        count, avg = (
            await db.execute(
                select(
                    func.count(EvalAnnotation.score),
                    func.avg(EvalAnnotation.score),
                )
                .join(EvalOnlineSample, EvalAnnotation.sample_id == EvalOnlineSample.id)
                .where(
                    EvalAnnotation.organization_id == organization_id,
                    EvalAnnotation.status == "done",
                    EvalAnnotation.score.is_not(None),
                    *conditions,
                )
            )
        ).one()
        sample_count = int(count or 0)
        if avg is None or not sample_count:
            return None, sample_count
        return round(float(avg) / 5.0, 6), sample_count
    if metric == "completion_rate":
        total = int(
            (
                await db.execute(select(func.count(EvalOnlineSample.id)).where(*conditions))
            ).scalar_one()
            or 0
        )
        if not total:
            return None, 0
        completed = int(
            (
                await db.execute(
                    select(func.count(EvalOnlineSample.id)).where(
                        *conditions,
                        or_(
                            EvalOnlineSample.judge_status == JUDGE_STATUS_JUDGED,
                            EvalOnlineSample.status == "labeled",
                        ),
                    )
                )
            ).scalar_one()
            or 0
        )
        return round(completed / total, 6), total
    raise ValidationError("regression_metric 必须是合法指标")


def _alert_dedupe_key(
    *,
    organization_id: int,
    metric: str,
    window_start: datetime,
    source: str | None,
    dataset_id: int | None,
) -> str:
    raw = (
        f"{int(organization_id)}|{metric}|{window_start.isoformat()}|"
        f"{source or '*'}|{int(dataset_id) if dataset_id is not None else 0}"
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _alert_to_dict(row: EvalRegressionAlert) -> dict[str, Any]:
    return {
        "id": row.id,
        "organization_id": row.organization_id,
        "metric": row.metric,
        "source": row.source,
        "dataset_id": row.dataset_id,
        "window_start": _iso(row.window_start),
        "window_end": _iso(row.window_end),
        "baseline_start": _iso(row.baseline_start),
        "baseline_end": _iso(row.baseline_end),
        "current_value": row.current_value,
        "baseline_value": row.baseline_value,
        "drop_ratio": row.drop_ratio,
        "threshold": row.threshold,
        "sample_count": row.sample_count,
        "baseline_count": row.baseline_count,
        "status": row.status,
        "created_at": _iso(row.created_at),
    }


_METRIC_LABELS = {
    "auto_score": "自动评分",
    "manual_score": "人工评分",
    "completion_rate": "评测完成率",
}


async def evaluate_regression_alert(
    db: AsyncSession,
    *,
    organization_id: int,
    now: datetime | None = None,
    source: str | None = None,
    dataset_id: int | None = None,
) -> dict[str, Any]:
    """检查当前时间桶相对基线是否回归；触发时写入告警行 + 通知 + 邮件 outbox。

    默认关闭（``regression_alert_enabled`` 为 NULL/False 时直接返回 disabled）。
    同一 (org, metric, window_start, source, dataset_id) 只产生一条告警，
    重复检查返回 deduped 且不再写通知/outbox。
    """
    if source is not None and source not in SAMPLE_SOURCES:
        raise ValidationError("source 非法")
    await _ensure_dataset_owned(db, organization_id=organization_id, dataset_id=dataset_id)
    row = (
        await db.execute(
            select(EvalSamplingSettings).where(
                EvalSamplingSettings.organization_id == organization_id
            )
        )
    ).scalar_one_or_none()
    settings = eval_platform_service._settings_to_dict(row)
    if not settings["regression_alert_enabled"]:
        return {
            "status": "disabled",
            "alert_created": False,
            "metric": settings["regression_metric"],
            "threshold": settings["regression_threshold"],
        }
    metric = settings["regression_metric"]
    if metric not in REGRESSION_METRICS:
        metric = eval_platform_service.DEFAULT_REGRESSION_METRIC
    threshold = float(settings["regression_threshold"])
    min_samples = int(settings["regression_min_samples"])
    window_hours = int(settings["regression_window_hours"])
    baseline_hours = int(settings["regression_baseline_hours"])

    current = now or utcnow()
    window_seconds = max(3600, window_hours * 3600)
    epoch = int(current.replace(tzinfo=UTC).timestamp())
    bucket_start_epoch = (epoch // window_seconds) * window_seconds
    window_start = datetime.fromtimestamp(bucket_start_epoch, tz=UTC).replace(tzinfo=None)
    window_end = window_start + timedelta(seconds=window_seconds)
    baseline_end = window_start
    baseline_start = baseline_end - timedelta(hours=baseline_hours)

    current_value, current_count = await _compute_window_metric(
        db,
        organization_id=organization_id,
        start=window_start,
        end=window_end,
        metric=metric,
        source=source,
        dataset_id=dataset_id,
    )
    window_info = {
        "start": _iso(window_start),
        "end": _iso(window_end),
        "baseline_start": _iso(baseline_start),
        "baseline_end": _iso(baseline_end),
    }
    if current_value is None or current_count < min_samples:
        return {
            "status": "insufficient_data",
            "alert_created": False,
            "metric": metric,
            "current": current_value,
            "sample_count": current_count,
            "min_samples": min_samples,
            "threshold": threshold,
            "window": window_info,
        }
    baseline_value, baseline_count = await _compute_window_metric(
        db,
        organization_id=organization_id,
        start=baseline_start,
        end=baseline_end,
        metric=metric,
        source=source,
        dataset_id=dataset_id,
    )
    if baseline_value is None or baseline_value <= 0 or baseline_count == 0:
        return {
            "status": "no_baseline",
            "alert_created": False,
            "metric": metric,
            "current": current_value,
            "baseline": baseline_value,
            "sample_count": current_count,
            "baseline_count": baseline_count,
            "threshold": threshold,
            "window": window_info,
        }
    drop_ratio = (baseline_value - current_value) / baseline_value
    if drop_ratio < threshold - 1e-12:
        return {
            "status": "ok",
            "alert_created": False,
            "metric": metric,
            "current": current_value,
            "baseline": baseline_value,
            "drop_ratio": round(drop_ratio, 6),
            "sample_count": current_count,
            "baseline_count": baseline_count,
            "threshold": threshold,
            "window": window_info,
        }

    dedupe_key = _alert_dedupe_key(
        organization_id=organization_id,
        metric=metric,
        window_start=window_start,
        source=source,
        dataset_id=dataset_id,
    )
    existing = (
        await db.execute(
            select(EvalRegressionAlert).where(
                EvalRegressionAlert.organization_id == organization_id,
                EvalRegressionAlert.dedupe_key == dedupe_key,
            )
        )
    ).scalar_one_or_none()
    if existing is not None:
        return {
            "status": "deduped",
            "alert_created": False,
            "alert_id": existing.id,
            "dedupe_key": dedupe_key,
            "metric": metric,
            "current": existing.current_value,
            "baseline": existing.baseline_value,
            "drop_ratio": existing.drop_ratio,
            "sample_count": existing.sample_count,
            "baseline_count": existing.baseline_count,
            "threshold": existing.threshold,
            "window": window_info,
        }

    alert = EvalRegressionAlert(
        organization_id=organization_id,
        metric=metric,
        source=source,
        dataset_id=dataset_id,
        window_start=window_start,
        window_end=window_end,
        baseline_start=baseline_start,
        baseline_end=baseline_end,
        current_value=round(float(current_value), 6),
        baseline_value=round(float(baseline_value), 6),
        drop_ratio=round(float(drop_ratio), 6),
        threshold=threshold,
        sample_count=current_count,
        baseline_count=baseline_count,
        dedupe_key=dedupe_key,
        status="created",
        created_at=current,
    )
    db.add(alert)
    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        existing = (
            await db.execute(
                select(EvalRegressionAlert).where(
                    EvalRegressionAlert.organization_id == organization_id,
                    EvalRegressionAlert.dedupe_key == dedupe_key,
                )
            )
        ).scalar_one_or_none()
        if existing is not None:
            return {
                "status": "deduped",
                "alert_created": False,
                "alert_id": existing.id,
                "dedupe_key": dedupe_key,
                "metric": metric,
                "current": existing.current_value,
                "baseline": existing.baseline_value,
                "drop_ratio": existing.drop_ratio,
                "sample_count": existing.sample_count,
                "baseline_count": existing.baseline_count,
                "threshold": existing.threshold,
                "window": window_info,
            }
        raise
    await db.refresh(alert)

    notified, emailed = await _dispatch_regression_alert(db, alert=alert)
    await _audit_regression_alert(
        db,
        alert=alert,
        notified=notified,
        emailed=emailed,
    )
    return {
        "status": "alerted",
        "alert_created": True,
        "alert_id": alert.id,
        "dedupe_key": dedupe_key,
        "metric": metric,
        "current": alert.current_value,
        "baseline": alert.baseline_value,
        "drop_ratio": alert.drop_ratio,
        "sample_count": alert.sample_count,
        "baseline_count": alert.baseline_count,
        "threshold": alert.threshold,
        "window": window_info,
        "notified": notified,
        "emailed": emailed,
    }


_SOURCE_LABELS = {
    "run": "运行",
    "chat": "对话",
    "agent": "Agent",
    "workflow": "工作流",
    "public_kb": "公开知识库",
}


def _alert_scope(alert: EvalRegressionAlert) -> str:
    parts: list[str] = []
    if alert.source:
        parts.append(f"来源 {_SOURCE_LABELS.get(alert.source, alert.source)}")
    if alert.dataset_id is not None:
        parts.append(f"数据集 #{alert.dataset_id}")
    return " · ".join(parts) if parts else "全部来源 · 全部数据集"


def _alert_text(alert: EvalRegressionAlert) -> tuple[str, str]:
    """告警站内通知/邮件文案：只含聚合指标，绝不含任何样本正文。

    标题包含 source/dataset 作用域：同一分钟不同过滤组合的告警不会因
    ``create_notification`` 的 title+user 1 分钟去重而互相吞并。
    """
    label = _METRIC_LABELS.get(alert.metric, alert.metric)
    window = alert.window_start.strftime("%Y-%m-%d %H:%M")
    scope = _alert_scope(alert)
    title = f"评测回归告警：{label}（{scope}）{window} UTC 低于基线"
    content = (
        f"组织 {alert.organization_id} 在线评测{label}（{scope}）在新窗口（{window} UTC 起，"
        f"{alert.sample_count} 条样本）为 {alert.current_value:.4f}，基线为 "
        f"{alert.baseline_value:.4f}（{alert.baseline_count} 条），相对下降 "
        f"{alert.drop_ratio * 100:.1f}%，达到阈值 {alert.threshold * 100:.1f}%。"
        "请前往通用评测平台查看在线看板。"
    )
    return title, content


async def _dispatch_regression_alert(
    db: AsyncSession,
    *,
    alert: EvalRegressionAlert,
) -> tuple[int, int]:
    """写入站内通知 + 邮件 outbox（复用审批/预算通道）；失败只 warning。

    评测告警邮件复用既有的预算邮件偏好（``email_notify_budget``：组织 AND 用户，
    NULL/True=允许）作为开关；关闭时只抑制邮件，站内通知照常投递。``email``
    outbox 写入与通知去重均只依赖聚合指标与作用域，不含样本正文。
    """
    title, content = _alert_text(alert)
    notified = 0
    emailed = 0
    try:
        recipients = await organization_settings_service.resolve_budget_alert_recipients(
            db, alert.organization_id, None
        )
    except Exception as exc:  # noqa: BLE001 — 收件人解析失败不反噬告警行
        logger.warning("eval regression alert recipients failed: %s", type(exc).__name__)
        recipients = []
    for user_id in recipients:
        try:
            await notification_service.create_notification(
                db,
                user_id,
                title=title,
                content=content,
                type="system",
                target_route="EvaluationPlatform",
                target_id=str(alert.organization_id),
            )
            notified += 1
        except Exception as exc:  # noqa: BLE001 — 单收件人失败不阻断其余
            logger.warning("eval regression alert notify failed: %s", type(exc).__name__)
    if not recipients:
        return notified, emailed
    try:
        org_name = (
            await db.execute(
                select(Organization.name).where(Organization.id == int(alert.organization_id))
            )
        ).scalar_one_or_none() or str(alert.organization_id)
        user_rows = (
            await db.execute(
                select(User.id, User.email).where(
                    User.id.in_(recipients),
                    User.is_active.is_(True),
                    User.email.is_not(None),
                )
            )
        ).all()
        label = _METRIC_LABELS.get(alert.metric, alert.metric)
        context = {
            "org_name": org_name,
            "metric_label": label,
            "current": f"{float(alert.current_value or 0.0):.4f}",
            "baseline": f"{float(alert.baseline_value or 0.0):.4f}",
            "drop_percent": f"{float(alert.drop_ratio or 0.0) * 100:.1f}",
            "threshold_percent": f"{float(alert.threshold) * 100:.1f}",
            "window_start": alert.window_start.strftime("%Y-%m-%d %H:%M UTC"),
            "sample_count": alert.sample_count,
            "baseline_count": alert.baseline_count,
            "scope": _alert_scope(alert),
        }
        for recipient_id, recipient_email in user_rows:
            if not recipient_email:
                continue
            try:
                # 复用预算邮件偏好（email_notify_budget）作为评测告警邮件开关。
                if not await email_service.email_notifications_allowed(
                    db, int(recipient_id), "budget", int(alert.organization_id)
                ):
                    continue
                locale = await email_service.user_locale(db, int(recipient_id))
                row = await email_service.send_email(
                    db,
                    organization_id=int(alert.organization_id),
                    recipient=str(recipient_email),
                    template="eval_regression_alert",
                    locale=locale,
                    context=context,
                )
                if row is not None:
                    emailed += 1
            except Exception as exc:  # noqa: BLE001 — 单收件人邮件失败不阻断其余
                logger.warning("eval regression alert email failed: %s", type(exc).__name__)
    except Exception as exc:  # noqa: BLE001 — 邮件是旁路
        logger.warning("eval regression alert email dispatch failed: %s", type(exc).__name__)
    return notified, emailed


async def _audit_regression_alert(
    db: AsyncSession,
    *,
    alert: EvalRegressionAlert,
    notified: int,
    emailed: int,
) -> None:
    """审计只记聚合元数据（不含任何样本正文/payload）。"""
    try:
        owner_id = (
            await db.execute(
                select(Organization.owner_id).where(Organization.id == int(alert.organization_id))
            )
        ).scalar_one_or_none()
        detail = json.dumps(
            {
                "organization_id": alert.organization_id,
                "metric": alert.metric,
                "window_start": _iso(alert.window_start),
                "window_end": _iso(alert.window_end),
                "current": alert.current_value,
                "baseline": alert.baseline_value,
                "drop_ratio": alert.drop_ratio,
                "threshold": alert.threshold,
                "sample_count": alert.sample_count,
                "baseline_count": alert.baseline_count,
                "notified": notified,
                "emailed": emailed,
            },
            ensure_ascii=False,
            sort_keys=True,
        )
        await audit_service_module.audit_service.log_activity(
            user_id=int(owner_id) if owner_id is not None else 0,
            action="eval_regression_alert",
            target_type="eval_regression_alert",
            target_id=str(alert.id),
            detail=detail,
        )
    except Exception as exc:  # noqa: BLE001 — 审计旁路
        logger.warning("eval regression alert audit failed: %s", type(exc).__name__)


async def list_regression_alerts(
    db: AsyncSession, *, organization_id: int, limit: int = 20
) -> dict[str, Any]:
    limit = max(1, min(int(limit), 100))
    conditions = [EvalRegressionAlert.organization_id == organization_id]
    total = int(
        (
            await db.execute(select(func.count(EvalRegressionAlert.id)).where(*conditions))
        ).scalar_one()
        or 0
    )
    rows = (
        (
            await db.execute(
                select(EvalRegressionAlert)
                .where(*conditions)
                .order_by(EvalRegressionAlert.created_at.desc(), EvalRegressionAlert.id.desc())
                .limit(limit)
            )
        )
        .scalars()
        .all()
    )
    return {"items": [_alert_to_dict(row) for row in rows], "total": total}


__all__ = [
    "JUDGE_STATUSES",
    "PRODUCTION_SOURCES",
    "online_dashboard",
    "evaluate_regression_alert",
    "judge_sample",
    "list_regression_alerts",
    "record_production_sample",
    "sanitize_sample_payload",
    "schedule_auto_judge",
    "schedule_production_sample",
    "drain_pending_hooks",
]

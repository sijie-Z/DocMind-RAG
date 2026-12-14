"""通用评测平台服务（批次七十三）：数据集 / 标注 / 在线采样 / A-B 实验。

产品语义（与既有三套评测面的分工）：

- ``/knowledge/eval/*`` 评检索（recall@k / MRR）；``/eval/rubrics`` 评答案是否
  满足加权 yes/no 评分表；``/eval/answer-quality`` 评固定三维连续分。本模块
  提供的是**可复用数据集 + 人工标注队列 + 在线采样 + 跨配置实验**，不替代
  上述任一判定对象。
- ``mode=simulated`` 的实验是确定性链路自检（不调用外部模型），不是质量
  结论；``mode=live`` 才真实调用 LLM。对比结果只给描述统计（计数/均值/
  p50/成本/延迟），**不做统计显著性承诺**（``significance.evaluated=false``）。
- 所有 LLM 入口复用组织月度预算闸门；超限返回 429，且不产生半截运行。
- 隐私：数据集的用例内容在写入/导入时做秘密扫描（疑似凭据拒绝保存）；
  在线采样只持久化脱敏后的 payload；审计/日志只记元数据，不记正文。
- 租户：所有读写带 ``organization_id`` 过滤，跨组织一律 404。组织管理员
  可见全组织；普通成员只能读自己创建的数据集/实验（组织作用域数据集全组织
  可读），标注队列成员可认领未认领项。
"""

from __future__ import annotations

import asyncio
import base64
import csv
import hashlib
import io
import json
import logging
import re
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Awaitable, Callable

from sqlalchemy import delete, func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.observability_masking import mask_observability_text
from app.core.config import settings
from app.core.time_utils import utcnow
from app.exceptions import (
    AuthorizationError,
    ConflictError,
    NotFoundError,
    QuotaExceededError,
    ValidationError,
)
from app.models.eval_platform import (
    ANNOTATION_STATUSES,
    CASE_SOURCES,
    DATASET_SCOPES,
    EXPERIMENT_STATUSES,
    EXPERIMENT_VARIANTS,
    REGRESSION_METRICS,
    SAMPLE_SOURCES,
    SAMPLE_STATUSES,
    EvalAnnotation,
    EvalDataset,
    EvalDatasetCase,
    EvalExperiment,
    EvalExperimentRun,
    EvalOnlineSample,
    EvalSamplingSettings,
)
from app.models.retrieval_eval import RetrievalEvalCase
from app.services.organization_settings_service import organization_settings_service

logger = logging.getLogger(__name__)

# ── 上限（schema 先拦，服务层再拦一次）────────────────────────────────────
MAX_CASES_PER_DATASET = 2000
MAX_IMPORT_CASES = 1000
MAX_IMPORT_BYTES = 2 * 1024 * 1024
MAX_CASE_INPUT_CHARS = 20_000
MAX_CASE_EXPECTED_CHARS = 20_000
MAX_CASE_CONTEXT_BYTES = 32 * 1024
MAX_CASE_TAGS = 30
MAX_CASE_TAG_CHARS = 50
MAX_CASE_KEY_CHARS = 200
MAX_DATASET_NAME_CHARS = 200
MAX_DATASET_DESCRIPTION_CHARS = 2000

MAX_ANNOTATION_LABEL_CHARS = 100
MAX_ANNOTATION_NOTES_CHARS = 2000
MAX_CLAIM_LIMIT = 50

MAX_SAMPLE_TEXT_CHARS = 4000
MAX_SAMPLE_PAYLOAD_CHARS = 50_000
MAX_SAMPLES_PER_PROMOTE = 200

MAX_EXPERIMENT_CASES = 50
MAX_EXPERIMENT_CONCURRENCY = 2
MAX_EXPERIMENT_CALL_SECONDS = 30.0
# 批次八十一 H-06：live 实验每次 completion 的 provider 用量必须记账
# （org/user/source/feature 可归因）。单次运行总 token 预算在运行中复核，
# 超出后剩余 (case, variant) 如实落 budget_exceeded，不伪装完成。
MAX_EXPERIMENT_RUN_TOKENS = 1_000_000
EXPERIMENT_TOKEN_BUDGET_ERROR = "EVAL_EXPERIMENT_TOKEN_BUDGET"
EVAL_USAGE_SOURCE = "eval_experiment"
EVAL_USAGE_FEATURE_PREFIX = "eval_experiment:"
# 批次八十三：回归告警默认值（与模型可空列 / 迁移 087 对齐；None 时回退）。
DEFAULT_REGRESSION_METRIC = "auto_score"
DEFAULT_REGRESSION_THRESHOLD = 0.1
DEFAULT_REGRESSION_MIN_SAMPLES = 5
DEFAULT_REGRESSION_WINDOW_HOURS = 24
DEFAULT_REGRESSION_BASELINE_HOURS = 168
MAX_RUN_REF_CHARS = 150
# 批次七十七：单次 A/B 运行的墙钟预算（可由 settings 覆盖）。超时后未执行的
# (case, variant) 如实落 budget_exceeded，不伪装完成。
EXPERIMENT_TIME_BUDGET_ERROR = "EVAL_EXPERIMENT_TIME_BUDGET"

ERROR_DATASET_NOT_FOUND = "EVAL_DATASET_NOT_FOUND"
ERROR_DATASET_NAME_EXISTS = "EVAL_DATASET_NAME_EXISTS"
ERROR_DATASET_IN_USE = "EVAL_DATASET_IN_USE"
ERROR_CASE_NOT_FOUND = "EVAL_CASE_NOT_FOUND"
ERROR_CASE_KEY_EXISTS = "EVAL_CASE_KEY_EXISTS"
ERROR_CASE_IN_USE = "EVAL_CASE_IN_USE"
ERROR_CASE_LIMIT = "EVAL_CASE_LIMIT_EXCEEDED"
ERROR_CASE_SECRET = "EVAL_CASE_SECRET_DETECTED"
ERROR_IMPORT_INVALID = "EVAL_IMPORT_INVALID"
ERROR_IMPORT_LIMIT = "EVAL_IMPORT_LIMIT_EXCEEDED"
ERROR_ANNOTATION_NOT_FOUND = "EVAL_ANNOTATION_NOT_FOUND"
ERROR_ANNOTATION_DONE = "EVAL_ANNOTATION_ALREADY_DONE"
ERROR_EXPERIMENT_NOT_FOUND = "EVAL_EXPERIMENT_NOT_FOUND"
ERROR_EXPERIMENT_RUNNING = "EVAL_EXPERIMENT_RUNNING"
ERROR_EXPERIMENT_EMPTY = "EVAL_DATASET_EMPTY"
ERROR_RUNNER = "EVAL_RUNNER_ERROR"
ERROR_RUNNER_TIMEOUT = "EVAL_RUNNER_TIMEOUT"
ERROR_BUDGET = "EVAL_BUDGET_EXCEEDED"
ERROR_CONFIG_INVALID = "EVAL_CONFIG_INVALID"

# ── 秘密扫描（与 org_skill_service 同一模式集；命中即拒绝，绝不回显原文）──
_SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bsk-[A-Za-z0-9_-]{16,}\b"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b"),
    re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b"),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._-]{20,}\b"),
    re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b"),
    re.compile(r"\b(?:sk|pk)_(?:live|test)_[A-Za-z0-9]{16,}\b"),
    re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b"),
    re.compile(r"(?i)\b(?:api[_-]?key|access[_-]?token|client[_-]?secret)\s*[:=]\s*\S{16,}"),
)

_SENSITIVE_KEY_RE = re.compile(
    r"(?i)(password|passwd|secret|token|api[_-]?key|authorization|access[_-]?key"
    r"|private[_-]?key|client[_-]?secret|credential)"
)
_CONDITION_KEYS = frozenset({"sources", "min_chars", "max_chars"})
_CONFIG_KEYS = frozenset(
    {
        "retriever",
        "rerank",
        "prompt",
        "model",
        "mode",
        "price_per_1k_input",
        "price_per_1k_output",
    }
)
_RETRIEVERS = frozenset({"vector", "hybrid", "keyword", "none"})


def _now() -> datetime:
    return utcnow()


def _day_start(now: datetime) -> datetime:
    return now.replace(hour=0, minute=0, second=0, microsecond=0)


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


# ── 序列化 ────────────────────────────────────────────────────────────────


def _dataset_to_dict(row: EvalDataset, case_count: int = 0) -> dict[str, Any]:
    return {
        "id": row.id,
        "organization_id": row.organization_id,
        "name": row.name,
        "description": row.description,
        "scope": row.scope,
        "created_by": row.created_by,
        "case_count": case_count,
        "created_at": _iso(row.created_at),
        "updated_at": _iso(row.updated_at),
    }


def _preview(value: Any, limit: int = 500) -> str | None:
    """列表投影的短预览：绝不返回完整正文（payload/expected/context）。"""
    if value is None:
        return None
    if isinstance(value, str):
        text = value
    else:
        try:
            text = json.dumps(value, ensure_ascii=False)
        except (TypeError, ValueError):
            text = str(value)
    return text[:limit]


def _case_to_dict(row: EvalDatasetCase) -> dict[str, Any]:
    return {
        "id": row.id,
        "dataset_id": row.dataset_id,
        "case_key": row.case_key,
        "input": row.input_text,
        "expected_output": row.expected_output,
        "context": row.context_json,
        "metadata": row.metadata_json,
        "tags": row.tags or [],
        "source": row.source,
        "created_at": _iso(row.created_at),
    }


def _case_to_list_dict(row: EvalDatasetCase) -> dict[str, Any]:
    """批次七十七：列表瘦身投影（omit context/expected 正文）。

    表格只需要预览；完整正文通过详情/编辑接口按 id 获取。这样 200 条/页
    不再携带多 MB context/expected。
    """
    data = _case_to_dict(row)
    expected = data.pop("expected_output", None)
    data.pop("context", None)
    data["expected_output_preview"] = _preview(expected)
    data["has_expected_output"] = expected is not None
    data["has_context"] = row.context_json is not None
    return data


def _case_to_summary_dict(row: EvalDatasetCase) -> dict[str, Any]:
    """标注队列内嵌用例的摘要（只保留表格需要的最小字段）。"""
    return {
        "id": row.id,
        "dataset_id": row.dataset_id,
        "case_key": row.case_key,
        "input": _preview(row.input_text, 500),
        "tags": row.tags or [],
        "source": row.source,
    }


def _annotation_to_dict(row: EvalAnnotation, case: EvalDatasetCase | None = None) -> dict[str, Any]:
    data = {
        "id": row.id,
        "organization_id": row.organization_id,
        "dataset_id": row.dataset_id,
        "case_id": row.case_id,
        "run_id": row.run_id,
        "sample_id": row.sample_id,
        "annotator_id": row.annotator_id,
        "label": row.label,
        "score": row.score,
        "notes": row.notes,
        "status": row.status,
        "claimed_at": _iso(row.claimed_at),
        "completed_at": _iso(row.completed_at),
        "created_at": _iso(row.created_at),
        "updated_at": _iso(row.updated_at),
    }
    if case is not None:
        data["case"] = _case_to_summary_dict(case)
    return data


def _sample_to_dict(row: EvalOnlineSample) -> dict[str, Any]:
    return {
        "id": row.id,
        "organization_id": row.organization_id,
        "source": row.source,
        "source_ref": row.source_ref,
        "run_ref": row.run_ref,
        "sample_rate": row.sample_rate,
        "payload_hash": row.payload_hash,
        "payload": row.payload_json,
        "redaction_count": row.redaction_count,
        "status": row.status,
        "dataset_case_id": row.dataset_case_id,
        "annotation_id": row.annotation_id,
        # 批次八十三：自动评委字段（score_json 只含数值指标；失败/跳过 score 为 None）。
        "judged_score": row.judged_score,
        "score_json": row.score_json,
        "judge_status": row.judge_status,
        "judge_annotator": row.judge_annotator,
        "judge_model": row.judge_model,
        "judge_cost_usd": row.judge_cost_usd,
        "judge_error": row.judge_error,
        "judged_at": _iso(row.judged_at),
        "captured_at": _iso(row.captured_at),
        "created_at": _iso(row.created_at),
    }


def _sample_to_list_dict(row: EvalOnlineSample) -> dict[str, Any]:
    """批次七十七：样本列表 omit 完整 payload（单行上限 50KB、100 行≈5MB）。"""
    data = _sample_to_dict(row)
    data.pop("payload", None)
    data["payload_preview"] = _preview(row.payload_json)
    data["has_payload"] = row.payload_json is not None
    return data


def _experiment_to_dict(row: EvalExperiment, run_count: int = 0) -> dict[str, Any]:
    return {
        "id": row.id,
        "organization_id": row.organization_id,
        "dataset_id": row.dataset_id,
        "name": row.name,
        "config_a": row.config_a_json,
        "config_b": row.config_b_json,
        "status": row.status,
        "comparison": row.comparison_json,
        "error_code": row.error_code,
        "created_by": row.created_by,
        "started_at": _iso(row.started_at),
        "finished_at": _iso(row.finished_at),
        "created_at": _iso(row.created_at),
        "updated_at": _iso(row.updated_at),
        "run_count": run_count,
    }


def _run_to_dict(row: EvalExperimentRun) -> dict[str, Any]:
    return {
        "id": row.id,
        "experiment_id": row.experiment_id,
        "case_id": row.case_id,
        "variant": row.variant,
        "status": row.status,
        "output": row.output,
        "metrics": row.metrics_json,
        "cost_usd": row.cost_usd,
        "latency_ms": row.latency_ms,
        "tokens_in": row.tokens_in,
        "tokens_out": row.tokens_out,
        "error_code": row.error_code,
        "created_at": _iso(row.created_at),
    }


# ── 校验工具 ──────────────────────────────────────────────────────────────


def _contains_secret(value: str) -> bool:
    return any(pattern.search(value) for pattern in _SECRET_PATTERNS)


def _walk_strings(value: Any) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        found: list[str] = []
        for key, item in value.items():
            found.append(str(key))
            found.extend(_walk_strings(item))
        return found
    if isinstance(value, (list, tuple)):
        found = []
        for item in value:
            found.extend(_walk_strings(item))
        return found
    return []


def reject_secrets(*values: Any) -> None:
    """秘密扫描：命中直接拒绝，错误信息固定，不回显命中片段。"""
    for value in values:
        for text in _walk_strings(value):
            if _contains_secret(text):
                raise ValidationError(
                    "用例内容疑似包含秘密凭据，已拒绝保存",
                    error_code=ERROR_CASE_SECRET,
                )


def _json_size(value: Any) -> int:
    try:
        return len(json.dumps(value, ensure_ascii=False, sort_keys=True))
    except (TypeError, ValueError) as exc:
        raise ValidationError(
            "结构化字段必须是可 JSON 序列化的内容", error_code=ERROR_IMPORT_INVALID
        ) from exc


def _validate_case_fields(
    *,
    case_key: str,
    input_text: str,
    expected_output: str | None,
    context: Any,
    metadata: Any,
    tags: list[str] | None,
) -> None:
    if not case_key or len(case_key) > MAX_CASE_KEY_CHARS:
        raise ValidationError("用例键长度必须在 1-200 之间", error_code=ERROR_IMPORT_INVALID)
    if not input_text.strip():
        raise ValidationError("用例输入不能为空", error_code=ERROR_IMPORT_INVALID)
    if len(input_text) > MAX_CASE_INPUT_CHARS:
        raise ValidationError(
            f"用例输入不能超过 {MAX_CASE_INPUT_CHARS} 字符",
            error_code=ERROR_IMPORT_INVALID,
        )
    if expected_output is not None and len(expected_output) > MAX_CASE_EXPECTED_CHARS:
        raise ValidationError(
            f"期望输出不能超过 {MAX_CASE_EXPECTED_CHARS} 字符",
            error_code=ERROR_IMPORT_INVALID,
        )
    if context is not None and _json_size(context) > MAX_CASE_CONTEXT_BYTES:
        raise ValidationError(
            f"context 不能超过 {MAX_CASE_CONTEXT_BYTES} 字节",
            error_code=ERROR_IMPORT_INVALID,
        )
    if metadata is not None and _json_size(metadata) > MAX_CASE_CONTEXT_BYTES:
        raise ValidationError(
            f"metadata 不能超过 {MAX_CASE_CONTEXT_BYTES} 字节",
            error_code=ERROR_IMPORT_INVALID,
        )
    if tags:
        if len(tags) > MAX_CASE_TAGS:
            raise ValidationError(
                f"标签不能超过 {MAX_CASE_TAGS} 个", error_code=ERROR_IMPORT_INVALID
            )
        for tag in tags:
            if not isinstance(tag, str) or not tag.strip():
                raise ValidationError("标签必须是非空字符串", error_code=ERROR_IMPORT_INVALID)
            if len(tag.strip()) > MAX_CASE_TAG_CHARS:
                raise ValidationError(
                    f"单个标签不能超过 {MAX_CASE_TAG_CHARS} 字符",
                    error_code=ERROR_IMPORT_INVALID,
                )
    reject_secrets(case_key, input_text, expected_output, context, metadata, tags)


def _default_case_key(input_text: str, expected_output: str | None) -> str:
    digest = hashlib.sha256(f"{input_text}\x00{expected_output or ''}".encode()).hexdigest()
    return f"case-{digest[:24]}"


def _normalize_space(value: str | None) -> str:
    return " ".join((value or "").split()).casefold()


# ── 数据集 ────────────────────────────────────────────────────────────────


def _dataset_visible_clause(organization_id: int, user_id: int, is_admin: bool):
    base = EvalDataset.organization_id == organization_id
    if is_admin:
        return base
    return base & or_(EvalDataset.scope == "org", EvalDataset.created_by == user_id)


async def _dataset_case_count(db: AsyncSession, dataset_id: int) -> int:
    return int(
        (
            await db.execute(
                select(func.count(EvalDatasetCase.id)).where(
                    EvalDatasetCase.dataset_id == dataset_id
                )
            )
        ).scalar_one()
        or 0
    )


async def list_datasets(
    db: AsyncSession,
    *,
    organization_id: int,
    user_id: int,
    is_admin: bool,
    scope: str | None = None,
    q: str | None = None,
    page: int = 1,
    page_size: int = 20,
) -> dict[str, Any]:
    conditions = [_dataset_visible_clause(organization_id, user_id, is_admin)]
    if scope in DATASET_SCOPES:
        conditions.append(EvalDataset.scope == scope)
    if q and q.strip():
        conditions.append(EvalDataset.name.ilike(f"%{q.strip()}%"))
    total = int(
        (await db.execute(select(func.count(EvalDataset.id)).where(*conditions))).scalar_one() or 0
    )
    rows = (
        (
            await db.execute(
                select(EvalDataset)
                .where(*conditions)
                .order_by(EvalDataset.created_at.desc(), EvalDataset.id.desc())
                .offset((page - 1) * page_size)
                .limit(page_size)
            )
        )
        .scalars()
        .all()
    )
    counts: dict[int, int] = {}
    if rows:
        ids = [row.id for row in rows]
        for dataset_id, count in (
            await db.execute(
                select(EvalDatasetCase.dataset_id, func.count(EvalDatasetCase.id))
                .where(EvalDatasetCase.dataset_id.in_(ids))
                .group_by(EvalDatasetCase.dataset_id)
            )
        ).all():
            counts[int(dataset_id)] = int(count)
    return {
        "items": [_dataset_to_dict(row, counts.get(row.id, 0)) for row in rows],
        "page": page,
        "page_size": page_size,
        "total": total,
    }


async def create_dataset(
    db: AsyncSession,
    *,
    organization_id: int,
    user_id: int,
    is_admin: bool,
    name: str,
    description: str | None,
    scope: str,
) -> dict[str, Any]:
    name = name.strip()
    if not name or len(name) > MAX_DATASET_NAME_CHARS:
        raise ValidationError("数据集名称长度必须在 1-200 之间")
    if description is not None and len(description) > MAX_DATASET_DESCRIPTION_CHARS:
        raise ValidationError("数据集描述不能超过 2000 字符")
    if scope not in DATASET_SCOPES:
        raise ValidationError("scope 必须是 org 或 personal")
    if scope == "org" and not is_admin:
        raise AuthorizationError("组织作用域数据集需要组织管理员权限")
    owner_key = "org" if scope == "org" else str(user_id)
    reject_secrets(name, description)
    row = EvalDataset(
        organization_id=organization_id,
        name=name,
        description=description,
        scope=scope,
        owner_key=owner_key,
        created_by=user_id,
        created_at=_now(),
        updated_at=_now(),
    )
    db.add(row)
    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise ConflictError("同名数据集已存在", error_code=ERROR_DATASET_NAME_EXISTS) from exc
    await db.refresh(row)
    return _dataset_to_dict(row, 0)


async def get_dataset(
    db: AsyncSession,
    *,
    organization_id: int,
    dataset_id: int,
    user_id: int,
    is_admin: bool,
) -> EvalDataset:
    row = (
        await db.execute(
            select(EvalDataset).where(
                EvalDataset.id == dataset_id,
                _dataset_visible_clause(organization_id, user_id, is_admin),
            )
        )
    ).scalar_one_or_none()
    if row is None:
        raise NotFoundError("数据集不存在", error_code=ERROR_DATASET_NOT_FOUND)
    return row


async def get_dataset_detail(
    db: AsyncSession,
    *,
    organization_id: int,
    dataset_id: int,
    user_id: int,
    is_admin: bool,
) -> dict[str, Any]:
    row = await get_dataset(
        db,
        organization_id=organization_id,
        dataset_id=dataset_id,
        user_id=user_id,
        is_admin=is_admin,
    )
    case_count = await _dataset_case_count(db, row.id)
    stats = await annotation_stats(
        db,
        organization_id=organization_id,
        dataset_id=row.id,
        user_id=user_id,
        is_admin=is_admin,
    )
    data = _dataset_to_dict(row, case_count)
    data["annotation_stats"] = stats
    return data


async def update_dataset(
    db: AsyncSession,
    *,
    organization_id: int,
    dataset_id: int,
    user_id: int,
    is_admin: bool,
    name: str | None,
    description: str | None,
) -> dict[str, Any]:
    row = await get_dataset(
        db,
        organization_id=organization_id,
        dataset_id=dataset_id,
        user_id=user_id,
        is_admin=is_admin,
    )
    if not is_admin and row.created_by != user_id:
        raise AuthorizationError("只有创建者或组织管理员可以修改数据集")
    if name is not None:
        name = name.strip()
        if not name or len(name) > MAX_DATASET_NAME_CHARS:
            raise ValidationError("数据集名称长度必须在 1-200 之间")
        reject_secrets(name)
        row.name = name
    if description is not None:
        if len(description) > MAX_DATASET_DESCRIPTION_CHARS:
            raise ValidationError("数据集描述不能超过 2000 字符")
        reject_secrets(description)
        row.description = description
    row.updated_at = _now()
    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise ConflictError("同名数据集已存在", error_code=ERROR_DATASET_NAME_EXISTS) from exc
    await db.refresh(row)
    return _dataset_to_dict(row, await _dataset_case_count(db, row.id))


async def delete_dataset(
    db: AsyncSession,
    *,
    organization_id: int,
    dataset_id: int,
    user_id: int,
    is_admin: bool,
) -> dict[str, Any]:
    row = await get_dataset(
        db,
        organization_id=organization_id,
        dataset_id=dataset_id,
        user_id=user_id,
        is_admin=is_admin,
    )
    if not is_admin and row.created_by != user_id:
        raise AuthorizationError("只有创建者或组织管理员可以删除数据集")
    experiments = int(
        (
            await db.execute(
                select(func.count(EvalExperiment.id)).where(EvalExperiment.dataset_id == row.id)
            )
        ).scalar_one()
        or 0
    )
    if experiments:
        raise ConflictError("数据集仍被实验引用，不能删除", error_code=ERROR_DATASET_IN_USE)
    await db.execute(delete(EvalAnnotation).where(EvalAnnotation.dataset_id == row.id))
    case_count = await _dataset_case_count(db, row.id)
    await db.execute(delete(EvalDatasetCase).where(EvalDatasetCase.dataset_id == row.id))
    await db.delete(row)
    await db.commit()
    return {"id": dataset_id, "deleted_cases": case_count}


# ── 数据集用例 ────────────────────────────────────────────────────────────


async def _ensure_case_capacity(db: AsyncSession, dataset_id: int, adding: int) -> None:
    current = await _dataset_case_count(db, dataset_id)
    if current + adding > MAX_CASES_PER_DATASET:
        raise ValidationError(
            f"数据集用例数不能超过 {MAX_CASES_PER_DATASET}",
            error_code=ERROR_CASE_LIMIT,
        )


async def list_cases(
    db: AsyncSession,
    *,
    organization_id: int,
    dataset_id: int,
    user_id: int,
    is_admin: bool,
    source: str | None = None,
    q: str | None = None,
    page: int = 1,
    page_size: int = 50,
    after_id: int | None = None,
    view: str = "full",
) -> dict[str, Any]:
    """用例列表：页码/keyset 双模式；``view=lean`` 启用瘦身投影。

    默认 ``full`` 保持既有 API 契约（context/expected_output 原样返回）；
    UI 显式请求 ``lean`` 才省略正文，避免旧客户端/测试被静默破坏。

    ``after_id``（上一页最后一条 id）走 ``(dataset_id, id)`` 索引，不再
    使用 OFFSET；页码模式保留（调用方 UI 已有分页控件）。
    """
    await get_dataset(
        db,
        organization_id=organization_id,
        dataset_id=dataset_id,
        user_id=user_id,
        is_admin=is_admin,
    )
    conditions = [EvalDatasetCase.dataset_id == dataset_id]
    if source in CASE_SOURCES:
        conditions.append(EvalDatasetCase.source == source)
    if q and q.strip():
        needle = f"%{q.strip()}%"
        conditions.append(
            or_(EvalDatasetCase.input_text.ilike(needle), EvalDatasetCase.case_key.ilike(needle))
        )
    if view not in ("full", "lean"):
        raise ValidationError("view 必须是 full/lean", field="view")
    page_size = max(1, min(int(page_size), 200))
    to_item = _case_to_list_dict if view == "lean" else _case_to_dict
    if after_id is not None:
        conditions.append(EvalDatasetCase.id > int(after_id))
        rows = (
            (
                await db.execute(
                    select(EvalDatasetCase)
                    .where(*conditions)
                    .order_by(EvalDatasetCase.id)
                    .limit(page_size + 1)
                )
            )
            .scalars()
            .all()
        )
        has_more = len(rows) > page_size
        rows = rows[:page_size]
        return {
            "items": [to_item(row) for row in rows],
            "page": page,
            "page_size": page_size,
            "total": None,
            "view": view,
            "has_more": has_more,
            "next_after_id": (int(rows[-1].id) if has_more and rows else None),
        }
    total = int(
        (await db.execute(select(func.count(EvalDatasetCase.id)).where(*conditions))).scalar_one()
        or 0
    )
    rows = (
        (
            await db.execute(
                select(EvalDatasetCase)
                .where(*conditions)
                .order_by(EvalDatasetCase.id)
                .offset((page - 1) * page_size)
                .limit(page_size)
            )
        )
        .scalars()
        .all()
    )
    return {
        "items": [to_item(row) for row in rows],
        "page": page,
        "page_size": page_size,
        "total": total,
        "view": view,
        "has_more": page * page_size < total,
        "next_after_id": (int(rows[-1].id) if rows and page * page_size < total else None),
    }


async def _add_case_row(
    db: AsyncSession,
    *,
    dataset: EvalDataset,
    case_key: str | None,
    input_text: str,
    expected_output: str | None,
    context: Any,
    metadata: Any,
    tags: list[str] | None,
    source: str,
) -> EvalDatasetCase:
    key = (case_key or _default_case_key(input_text, expected_output)).strip()
    _validate_case_fields(
        case_key=key,
        input_text=input_text,
        expected_output=expected_output,
        context=context,
        metadata=metadata,
        tags=tags,
    )
    if source not in CASE_SOURCES:
        raise ValidationError("用例来源非法", error_code=ERROR_IMPORT_INVALID)
    existing = (
        await db.execute(
            select(EvalDatasetCase.id).where(
                EvalDatasetCase.dataset_id == dataset.id,
                EvalDatasetCase.case_key == key,
            )
        )
    ).scalar_one_or_none()
    if existing is not None:
        raise ConflictError("同 dataset 内 case_key 已存在", error_code=ERROR_CASE_KEY_EXISTS)
    row = EvalDatasetCase(
        dataset_id=dataset.id,
        case_key=key,
        input_text=input_text,
        expected_output=expected_output,
        context_json=context,
        metadata_json=metadata,
        tags=tags or [],
        source=source,
        created_at=_now(),
    )
    try:
        async with db.begin_nested():
            db.add(row)
            await db.flush()
    except IntegrityError as exc:
        raise ConflictError(
            "同 dataset 内 case_key 已存在", error_code=ERROR_CASE_KEY_EXISTS
        ) from exc
    return row


async def create_case(
    db: AsyncSession,
    *,
    organization_id: int,
    dataset_id: int,
    user_id: int,
    is_admin: bool,
    case_key: str | None,
    input_text: str,
    expected_output: str | None,
    context: Any,
    metadata: Any,
    tags: list[str] | None,
    source: str,
) -> dict[str, Any]:
    dataset = await get_dataset(
        db,
        organization_id=organization_id,
        dataset_id=dataset_id,
        user_id=user_id,
        is_admin=is_admin,
    )
    if not is_admin and dataset.created_by != user_id:
        raise AuthorizationError("只有创建者或组织管理员可以添加用例")
    await _ensure_case_capacity(db, dataset.id, 1)
    row = await _add_case_row(
        db,
        dataset=dataset,
        case_key=case_key,
        input_text=input_text,
        expected_output=expected_output,
        context=context,
        metadata=metadata,
        tags=tags,
        source=source,
    )
    await db.commit()
    await db.refresh(row)
    return _case_to_dict(row)


async def get_case_row(db: AsyncSession, *, dataset_id: int, case_id: int) -> EvalDatasetCase:
    row = (
        await db.execute(
            select(EvalDatasetCase).where(
                EvalDatasetCase.id == case_id,
                EvalDatasetCase.dataset_id == dataset_id,
            )
        )
    ).scalar_one_or_none()
    if row is None:
        raise NotFoundError("用例不存在", error_code=ERROR_CASE_NOT_FOUND)
    return row


async def update_case(
    db: AsyncSession,
    *,
    organization_id: int,
    dataset_id: int,
    case_id: int,
    user_id: int,
    is_admin: bool,
    **changes: Any,
) -> dict[str, Any]:
    dataset = await get_dataset(
        db,
        organization_id=organization_id,
        dataset_id=dataset_id,
        user_id=user_id,
        is_admin=is_admin,
    )
    if not is_admin and dataset.created_by != user_id:
        raise AuthorizationError("只有创建者或组织管理员可以修改用例")
    row = await get_case_row(db, dataset_id=dataset.id, case_id=case_id)
    new_key = changes.get("case_key")
    if new_key is not None:
        new_key = new_key.strip()
        if new_key != row.case_key:
            duplicate = (
                await db.execute(
                    select(EvalDatasetCase.id).where(
                        EvalDatasetCase.dataset_id == dataset.id,
                        EvalDatasetCase.case_key == new_key,
                        EvalDatasetCase.id != row.id,
                    )
                )
            ).scalar_one_or_none()
            if duplicate is not None:
                raise ConflictError(
                    "同 dataset 内 case_key 已存在", error_code=ERROR_CASE_KEY_EXISTS
                )
            row.case_key = new_key
    if changes.get("input") is not None:
        row.input_text = changes["input"]
    if "expected_output" in changes:
        row.expected_output = changes.get("expected_output")
    if "context" in changes:
        row.context_json = changes.get("context")
    if "metadata" in changes:
        row.metadata_json = changes.get("metadata")
    if "tags" in changes:
        row.tags = changes.get("tags") or []
    if changes.get("source") is not None:
        if changes["source"] not in CASE_SOURCES:
            raise ValidationError("用例来源非法", error_code=ERROR_IMPORT_INVALID)
        row.source = changes["source"]
    _validate_case_fields(
        case_key=row.case_key,
        input_text=row.input_text,
        expected_output=row.expected_output,
        context=row.context_json,
        metadata=row.metadata_json,
        tags=row.tags,
    )
    await db.commit()
    await db.refresh(row)
    return _case_to_dict(row)


async def delete_case(
    db: AsyncSession,
    *,
    organization_id: int,
    dataset_id: int,
    case_id: int,
    user_id: int,
    is_admin: bool,
) -> dict[str, Any]:
    dataset = await get_dataset(
        db,
        organization_id=organization_id,
        dataset_id=dataset_id,
        user_id=user_id,
        is_admin=is_admin,
    )
    if not is_admin and dataset.created_by != user_id:
        raise AuthorizationError("只有创建者或组织管理员可以删除用例")
    row = await get_case_row(db, dataset_id=dataset.id, case_id=case_id)
    run_count = int(
        (
            await db.execute(
                select(func.count(EvalExperimentRun.id)).where(EvalExperimentRun.case_id == row.id)
            )
        ).scalar_one()
        or 0
    )
    if run_count:
        # 运行行是实验历史的一部分：物理删除用例会留下孤儿运行。显式 409，
        # 不做级联删除（不能静默销毁实验历史）。
        raise ConflictError("用例仍被实验引用，不能删除", error_code=ERROR_CASE_IN_USE)
    await db.execute(
        delete(EvalAnnotation).where(
            EvalAnnotation.dataset_id == dataset.id, EvalAnnotation.case_id == row.id
        )
    )
    await db.delete(row)
    await db.commit()
    return {"id": case_id}


# ── 导入 / 导出 / 从来源加入 ──────────────────────────────────────────────


def _parse_tags(raw: Any) -> list[str] | None:
    if raw is None or raw == "":
        return None
    if isinstance(raw, list):
        return [str(item) for item in raw]
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return None
        if text.startswith("["):
            try:
                parsed = json.loads(text)
            except ValueError as exc:
                raise ValidationError(
                    "tags 字段 JSON 非法", error_code=ERROR_IMPORT_INVALID
                ) from exc
            if not isinstance(parsed, list):
                raise ValidationError("tags 字段必须是数组", error_code=ERROR_IMPORT_INVALID)
            return [str(item) for item in parsed]
        return [part.strip() for part in re.split(r"[|;]", text) if part.strip()]
    raise ValidationError("tags 字段必须是数组或字符串", error_code=ERROR_IMPORT_INVALID)


def _parse_json_cell(raw: Any) -> Any:
    if raw is None or raw == "":
        return None
    if isinstance(raw, (dict, list)):
        return raw
    if isinstance(raw, str):
        try:
            return json.loads(raw)
        except ValueError as exc:
            raise ValidationError(
                "context/metadata 字段 JSON 非法", error_code=ERROR_IMPORT_INVALID
            ) from exc
    raise ValidationError("context/metadata 字段必须是 JSON", error_code=ERROR_IMPORT_INVALID)


def _normalize_import_case(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ValidationError("导入用例必须是对象", error_code=ERROR_IMPORT_INVALID)
    input_text = raw.get("input", raw.get("question", raw.get("query")))
    if not isinstance(input_text, str) or not input_text.strip():
        raise ValidationError("导入用例缺少 input", error_code=ERROR_IMPORT_INVALID)
    expected = raw.get("expected_output", raw.get("expected"))
    if expected is not None and not isinstance(expected, str):
        expected = json.dumps(expected, ensure_ascii=False)
    case_key = raw.get("case_key") or raw.get("key")
    if case_key is not None and not isinstance(case_key, str):
        case_key = str(case_key)
    source = raw.get("source") or "custom"
    if source not in CASE_SOURCES:
        source = "custom"
    return {
        "case_key": case_key,
        "input_text": input_text,
        "expected_output": expected,
        "context": _parse_json_cell(raw.get("context")),
        "metadata": _parse_json_cell(raw.get("metadata")),
        "tags": _parse_tags(raw.get("tags")),
        "source": source,
    }


def _parse_import_payload(fmt: str, content: str) -> list[Any]:
    if fmt == "json":
        try:
            parsed = json.loads(content)
        except ValueError as exc:
            raise ValidationError("导入 JSON 非法", error_code=ERROR_IMPORT_INVALID) from exc
        if isinstance(parsed, dict):
            parsed = parsed.get("cases")
        if not isinstance(parsed, list):
            raise ValidationError(
                "导入 JSON 必须是数组或 {cases: []}", error_code=ERROR_IMPORT_INVALID
            )
        return parsed
    if fmt == "csv":
        try:
            reader = csv.DictReader(io.StringIO(content.lstrip("\ufeff")))
            return [dict(row) for row in reader]
        except csv.Error as exc:
            raise ValidationError("导入 CSV 非法", error_code=ERROR_IMPORT_INVALID) from exc
    raise ValidationError("导入格式必须是 json 或 csv", error_code=ERROR_IMPORT_INVALID)


async def import_cases(
    db: AsyncSession,
    *,
    organization_id: int,
    dataset_id: int,
    user_id: int,
    is_admin: bool,
    fmt: str,
    content: str,
    source: str,
) -> dict[str, Any]:
    dataset = await get_dataset(
        db,
        organization_id=organization_id,
        dataset_id=dataset_id,
        user_id=user_id,
        is_admin=is_admin,
    )
    if not is_admin and dataset.created_by != user_id:
        raise AuthorizationError("只有创建者或组织管理员可以导入用例")
    if len(content.encode("utf-8")) > MAX_IMPORT_BYTES:
        raise ValidationError(
            f"导入内容不能超过 {MAX_IMPORT_BYTES} 字节",
            error_code=ERROR_IMPORT_LIMIT,
        )
    items = _parse_import_payload(fmt, content)
    if len(items) > MAX_IMPORT_CASES:
        raise ValidationError(f"单次最多导入 {MAX_IMPORT_CASES} 条", error_code=ERROR_IMPORT_LIMIT)
    await _ensure_case_capacity(db, dataset.id, len(items))
    imported = 0
    skipped = 0
    failed = 0
    for raw in items:
        try:
            normalized = _normalize_import_case(raw)
        except ValidationError:
            failed += 1
            continue
        normalized["source"] = source
        key = normalized["case_key"]
        if key:
            existing = (
                await db.execute(
                    select(EvalDatasetCase.id).where(
                        EvalDatasetCase.dataset_id == dataset.id,
                        EvalDatasetCase.case_key == key.strip(),
                    )
                )
            ).scalar_one_or_none()
            if existing is not None:
                skipped += 1
                continue
        try:
            await _add_case_row(db, dataset=dataset, **normalized)
            imported += 1
        except ConflictError:
            skipped += 1
        except ValidationError:
            failed += 1
    await db.commit()
    return {
        "imported": imported,
        "skipped": skipped,
        "failed": failed,
        "total": len(items),
        "dataset_id": dataset.id,
    }


def redact_export_value(value: Any) -> Any:
    """导出兜底脱敏：即使库内存在绕过 API 写入的历史行，也不导出秘密原文。"""
    if isinstance(value, str):
        masked = value
        for pattern in _SECRET_PATTERNS:
            masked = pattern.sub("[SECRET_REDACTED]", masked)
        return masked
    if isinstance(value, dict):
        return {key: redact_export_value(item) for key, item in value.items()}
    if isinstance(value, list):
        return [redact_export_value(item) for item in value]
    return value


EXPORT_CSV_FIELDS = (
    "case_key",
    "input",
    "expected_output",
    "context",
    "metadata",
    "tags",
    "source",
)


async def export_dataset(
    db: AsyncSession,
    *,
    organization_id: int,
    dataset_id: int,
    user_id: int,
    is_admin: bool,
    fmt: str,
) -> tuple[str, str]:
    dataset = await get_dataset(
        db,
        organization_id=organization_id,
        dataset_id=dataset_id,
        user_id=user_id,
        is_admin=is_admin,
    )
    rows = (
        (
            await db.execute(
                select(EvalDatasetCase)
                .where(EvalDatasetCase.dataset_id == dataset.id)
                .order_by(EvalDatasetCase.id)
            )
        )
        .scalars()
        .all()
    )
    if fmt == "json":
        payload = {
            "schema_version": 1,
            "export_type": "eval_dataset",
            "dataset": {
                "id": dataset.id,
                "name": dataset.name,
                "description": dataset.description,
                "scope": dataset.scope,
            },
            "cases": [
                redact_export_value(
                    {
                        "case_key": row.case_key,
                        "input": row.input_text,
                        "expected_output": row.expected_output,
                        "context": row.context_json,
                        "metadata": row.metadata_json,
                        "tags": row.tags or [],
                        "source": row.source,
                    }
                )
                for row in rows
            ],
        }
        return f"eval-dataset-{dataset.id}.json", json.dumps(payload, ensure_ascii=False, indent=2)
    if fmt != "csv":
        raise ValidationError("导出格式必须是 json 或 csv", error_code=ERROR_IMPORT_INVALID)
    buffer = io.StringIO()
    writer = csv.DictWriter(buffer, fieldnames=EXPORT_CSV_FIELDS, lineterminator="\n")
    writer.writeheader()
    for row in rows:
        writer.writerow(
            redact_export_value(
                {
                    "case_key": row.case_key,
                    "input": row.input_text,
                    "expected_output": row.expected_output or "",
                    "context": json.dumps(row.context_json, ensure_ascii=False)
                    if row.context_json is not None
                    else "",
                    "metadata": json.dumps(row.metadata_json, ensure_ascii=False)
                    if row.metadata_json is not None
                    else "",
                    "tags": json.dumps(row.tags or [], ensure_ascii=False),
                    "source": row.source,
                }
            )
        )
    return f"eval-dataset-{dataset.id}.csv", buffer.getvalue()


def _golden_cases(source_ids: list[str] | None, limit: int) -> list[dict[str, Any]]:
    path = Path(__file__).resolve().parents[2] / "evals" / "golden_set" / "clause_set_v1_5.json"
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ConflictError("内置 golden 集不可用", error_code="EVAL_GOLDEN_UNAVAILABLE") from exc
    items = payload.get("items") if isinstance(payload, dict) else None
    if not isinstance(items, list):
        raise ConflictError("内置 golden 集结构非法", error_code="EVAL_GOLDEN_UNAVAILABLE")
    selected: list[dict[str, Any]] = []
    wanted = set(source_ids) if source_ids else None
    for item in items:
        if not isinstance(item, dict):
            continue
        item_id = str(item.get("id") or "")
        if wanted is not None and item_id not in wanted:
            continue
        selected.append(
            {
                "case_key": f"golden:{item_id}",
                "input_text": str(item.get("query") or item.get("id") or ""),
                "expected_output": json.dumps(item.get("gold") or [], ensure_ascii=False),
                "context": None,
                "metadata": {"golden_type": item.get("type"), "expect": item.get("expect")},
                "tags": [str(item.get("type"))] if item.get("type") else ["golden"],
                "source": "golden",
            }
        )
        if len(selected) >= limit:
            break
    return selected


async def _badcase_cases(
    db: AsyncSession, organization_id: int, source_ids: list[str] | None, limit: int
) -> list[dict[str, Any]]:
    conditions = [RetrievalEvalCase.organization_id == organization_id]
    if source_ids:
        conditions.append(RetrievalEvalCase.id.in_(source_ids))
    rows = (
        (
            await db.execute(
                select(RetrievalEvalCase)
                .where(*conditions)
                .order_by(RetrievalEvalCase.created_at.desc())
                .limit(limit)
            )
        )
        .scalars()
        .all()
    )
    return [
        {
            "case_key": f"badcase:{row.id}",
            "input_text": row.query,
            "expected_output": json.dumps(row.expected_document_ids, ensure_ascii=False),
            "context": None,
            "metadata": {"retrieval_eval_case_id": row.id, "name": row.name},
            "tags": [str(tag) for tag in (row.tags or [])] or ["badcase"],
            "source": "badcase",
        }
        for row in rows
    ]


async def _online_cases(
    db: AsyncSession, organization_id: int, source_ids: list[str] | None, limit: int
) -> list[dict[str, Any]]:
    conditions = [
        EvalOnlineSample.organization_id == organization_id,
        EvalOnlineSample.status != "discarded",
        EvalOnlineSample.dataset_case_id.is_(None),
    ]
    if source_ids:
        try:
            ids = [int(item) for item in source_ids]
        except (TypeError, ValueError) as exc:
            raise ValidationError(
                "在线样本 id 必须是整数", error_code=ERROR_IMPORT_INVALID
            ) from exc
        conditions.append(EvalOnlineSample.id.in_(ids))
    rows = (
        (
            await db.execute(
                select(EvalOnlineSample)
                .where(*conditions)
                .order_by(EvalOnlineSample.captured_at.desc())
                .limit(limit)
            )
        )
        .scalars()
        .all()
    )
    cases: list[dict[str, Any]] = []
    for row in rows:
        payload = row.payload_json
        input_text = _sample_input_text(payload)
        expected = None
        if isinstance(payload, dict):
            raw_expected = payload.get("expected_output") or payload.get("expected")
            if isinstance(raw_expected, str):
                expected = raw_expected
        cases.append(
            {
                "case_key": f"online:{row.id}",
                "input_text": input_text,
                "expected_output": expected,
                "context": payload,
                "metadata": {"sample_id": row.id, "source_ref": row.source_ref},
                "tags": ["online", row.source],
                "source": "online",
            }
        )
    return cases


async def add_cases_from_source(
    db: AsyncSession,
    *,
    organization_id: int,
    dataset_id: int,
    user_id: int,
    is_admin: bool,
    source: str,
    source_ids: list[str] | None,
    limit: int,
) -> dict[str, Any]:
    dataset = await get_dataset(
        db,
        organization_id=organization_id,
        dataset_id=dataset_id,
        user_id=user_id,
        is_admin=is_admin,
    )
    if not is_admin and dataset.created_by != user_id:
        raise AuthorizationError("只有创建者或组织管理员可以从来源导入用例")
    # 批次七十五 H-03：在线采样是组织管理员专属能力（list_samples 已 admin-only）。
    # 若普通成员可通过「个人数据集 + import-source(source=online)」读取全组织
    # 采样内容，管理员专属边界被完全绕过。在线来源必须管理员。
    if source == "online" and not is_admin:
        raise AuthorizationError("只有组织管理员可以导入在线采样数据")
    if source == "golden":
        cases = _golden_cases(source_ids, limit)
    elif source == "badcase":
        cases = await _badcase_cases(db, organization_id, source_ids, limit)
    elif source == "online":
        cases = await _online_cases(db, organization_id, source_ids, limit)
    else:
        raise ValidationError("来源必须是 golden/badcase/online", error_code=ERROR_IMPORT_INVALID)
    await _ensure_case_capacity(db, dataset.id, len(cases))
    imported = 0
    skipped = 0
    failed = 0
    for case in cases:
        try:
            await _add_case_row(db, dataset=dataset, **case)
            imported += 1
        except ConflictError:
            skipped += 1
        except ValidationError:
            failed += 1
    await db.commit()
    return {
        "imported": imported,
        "skipped": skipped,
        "failed": failed,
        "total": len(cases),
        "dataset_id": dataset.id,
        "source": source,
    }


# ── 标注队列 ──────────────────────────────────────────────────────────────


def _annotation_visible_clause(organization_id: int, user_id: int, is_admin: bool):
    base = (EvalAnnotation.organization_id == organization_id) & EvalAnnotation.dataset_id.in_(
        select(EvalDataset.id).where(_dataset_visible_clause(organization_id, user_id, is_admin))
    )
    if is_admin:
        return base
    # 成员可见：待认领公共项 + 自己认领/完成的项。
    return base & or_(
        (EvalAnnotation.status == "pending") & EvalAnnotation.annotator_id.is_(None),
        EvalAnnotation.annotator_id == user_id,
    )


async def list_annotations(
    db: AsyncSession,
    *,
    organization_id: int,
    user_id: int,
    is_admin: bool,
    dataset_id: int | None = None,
    status: str | None = None,
    mine: bool = False,
    page: int = 1,
    page_size: int = 20,
    after_id: int | None = None,
    view: str = "full",
) -> dict[str, Any]:
    if view not in ("full", "lean"):
        raise ValidationError("view 必须是 full/lean", field="view")
    conditions = [_annotation_visible_clause(organization_id, user_id, is_admin)]
    if dataset_id is not None:
        conditions.append(EvalAnnotation.dataset_id == dataset_id)
    if status in ANNOTATION_STATUSES:
        conditions.append(EvalAnnotation.status == status)
    if mine:
        conditions.append(EvalAnnotation.annotator_id == user_id)
    page_size = max(1, min(int(page_size), 100))
    if after_id is not None:
        keyset_conditions = [*conditions, EvalAnnotation.id > int(after_id)]
        rows = (
            (
                await db.execute(
                    select(EvalAnnotation)
                    .where(*keyset_conditions)
                    .order_by(EvalAnnotation.id)
                    .limit(page_size + 1)
                )
            )
            .scalars()
            .all()
        )
        has_more = len(rows) > page_size
        rows = rows[:page_size]
        total: int | None = None
    else:
        total = int(
            (
                await db.execute(select(func.count(EvalAnnotation.id)).where(*conditions))
            ).scalar_one()
            or 0
        )
        rows = (
            (
                await db.execute(
                    select(EvalAnnotation)
                    .where(*conditions)
                    .order_by(EvalAnnotation.id)
                    .offset((page - 1) * page_size)
                    .limit(page_size)
                )
            )
            .scalars()
            .all()
        )
        has_more = page * page_size < total
    cases: dict[int, EvalDatasetCase] = {}
    if rows:
        case_ids = [row.case_id for row in rows]
        case_rows = (
            (await db.execute(select(EvalDatasetCase).where(EvalDatasetCase.id.in_(case_ids))))
            .scalars()
            .all()
        )
        cases = {case.id: case for case in case_rows}
    if view == "lean":
        case_mapper = lambda case: (  # noqa: E731
            _case_to_summary_dict(case) if case is not None else None
        )
    else:
        case_mapper = lambda case: (  # noqa: E731
            _case_to_dict(case) if case is not None else None
        )
    items = []
    for row in rows:
        item = _annotation_to_dict(row)
        embedded = case_mapper(cases.get(row.case_id))
        if embedded is not None:
            item["case"] = embedded
        items.append(item)
    return {
        "items": items,
        "page": page,
        "page_size": page_size,
        "total": total,
        "view": view,
        "has_more": has_more,
        "next_after_id": (int(rows[-1].id) if after_id is not None and has_more and rows else None),
    }


async def annotation_stats(
    db: AsyncSession,
    *,
    organization_id: int,
    user_id: int,
    is_admin: bool,
    dataset_id: int | None = None,
) -> dict[str, int]:
    conditions = [_annotation_visible_clause(organization_id, user_id, is_admin)]
    if dataset_id is not None:
        conditions.append(EvalAnnotation.dataset_id == dataset_id)
    counts = {"pending": 0, "claimed": 0, "done": 0, "skip": 0, "total": 0}
    for status, annotator_id, count in (
        await db.execute(
            select(
                EvalAnnotation.status,
                EvalAnnotation.annotator_id,
                func.count(EvalAnnotation.id),
            )
            .where(*conditions)
            .group_by(EvalAnnotation.status, EvalAnnotation.annotator_id)
        )
    ).all():
        count = int(count)
        counts["total"] += count
        counts[str(status)] = counts.get(str(status), 0) + count
        if status == "pending" and annotator_id is not None:
            counts["claimed"] += count
    return counts


async def enqueue_dataset_cases(
    db: AsyncSession,
    *,
    organization_id: int,
    dataset_id: int,
    user_id: int,
    is_admin: bool,
) -> dict[str, Any]:
    dataset = await get_dataset(
        db,
        organization_id=organization_id,
        dataset_id=dataset_id,
        user_id=user_id,
        is_admin=is_admin,
    )
    if not is_admin and dataset.created_by != user_id:
        raise AuthorizationError("只有创建者或组织管理员可以把用例加入标注队列")
    case_ids = (
        (
            await db.execute(
                select(EvalDatasetCase.id).where(EvalDatasetCase.dataset_id == dataset.id)
            )
        )
        .scalars()
        .all()
    )
    existing = set(
        (
            await db.execute(
                select(EvalAnnotation.case_id).where(EvalAnnotation.dataset_id == dataset.id)
            )
        )
        .scalars()
        .all()
    )
    created = 0
    for case_id in case_ids:
        if case_id in existing:
            continue
        db.add(
            EvalAnnotation(
                organization_id=organization_id,
                dataset_id=dataset.id,
                case_id=case_id,
                status="pending",
                created_at=_now(),
                updated_at=_now(),
            )
        )
        created += 1
    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise ConflictError(
            "标注队列已有并发写入，请重试", error_code="EVAL_ANNOTATION_CONFLICT"
        ) from exc
    return {"dataset_id": dataset.id, "created": created}


async def claim_one(
    db: AsyncSession, *, organization_id: int, user_id: int, annotation_id: int
) -> bool:
    """条件 UPDATE 认领单条：``annotator_id IS NULL`` 保证并发只有一人成功。"""
    result = await db.execute(
        update(EvalAnnotation)
        .where(
            EvalAnnotation.id == annotation_id,
            EvalAnnotation.organization_id == organization_id,
            EvalAnnotation.status == "pending",
            EvalAnnotation.annotator_id.is_(None),
        )
        .values(annotator_id=user_id, claimed_at=_now(), updated_at=_now())
    )
    await db.commit()
    return int(result.rowcount or 0) == 1


async def claim_annotations(
    db: AsyncSession,
    *,
    organization_id: int,
    user_id: int,
    dataset_id: int | None,
    limit: int,
    is_admin: bool = False,
) -> list[dict[str, Any]]:
    limit = max(1, min(int(limit), MAX_CLAIM_LIMIT))
    conditions = [
        EvalAnnotation.organization_id == organization_id,
        EvalAnnotation.status == "pending",
        EvalAnnotation.annotator_id.is_(None),
        # 认领也必须受数据集可见性约束：个人数据集只有创建者/管理员可认领，
        # 不能只按组织过滤（否则成员可认领别人的私有数据）。
        EvalAnnotation.dataset_id.in_(
            select(EvalDataset.id).where(
                _dataset_visible_clause(organization_id, user_id, is_admin)
            )
        ),
    ]
    if dataset_id is not None:
        conditions.append(EvalAnnotation.dataset_id == dataset_id)
    candidate_ids = (
        (
            await db.execute(
                select(EvalAnnotation.id)
                .where(*conditions)
                .order_by(EvalAnnotation.id)
                .limit(limit)
            )
        )
        .scalars()
        .all()
    )
    claimed_ids: list[int] = []
    for annotation_id in candidate_ids:
        if await claim_one(
            db,
            organization_id=organization_id,
            user_id=user_id,
            annotation_id=annotation_id,
        ):
            claimed_ids.append(int(annotation_id))
    if not claimed_ids:
        return []
    rows = (
        (
            await db.execute(
                select(EvalAnnotation)
                .where(EvalAnnotation.id.in_(claimed_ids))
                .order_by(EvalAnnotation.id)
            )
        )
        .scalars()
        .all()
    )
    cases = {
        case.id: case
        for case in (
            (
                await db.execute(
                    select(EvalDatasetCase).where(
                        EvalDatasetCase.id.in_([row.case_id for row in rows])
                    )
                )
            )
            .scalars()
            .all()
        )
    }
    return [_annotation_to_dict(row, cases.get(row.case_id)) for row in rows]


async def _get_annotation(
    db: AsyncSession,
    *,
    organization_id: int,
    annotation_id: int,
    user_id: int,
    is_admin: bool,
) -> EvalAnnotation:
    row = (
        await db.execute(
            select(EvalAnnotation).where(
                EvalAnnotation.id == annotation_id,
                _annotation_visible_clause(organization_id, user_id, is_admin),
            )
        )
    ).scalar_one_or_none()
    if row is None:
        raise NotFoundError("标注项不存在", error_code=ERROR_ANNOTATION_NOT_FOUND)
    return row


async def complete_annotation(
    db: AsyncSession,
    *,
    organization_id: int,
    annotation_id: int,
    user_id: int,
    is_admin: bool,
    label: str,
    score: int | None,
    notes: str | None,
) -> dict[str, Any]:
    row = await _get_annotation(
        db,
        organization_id=organization_id,
        annotation_id=annotation_id,
        user_id=user_id,
        is_admin=is_admin,
    )
    if row.status != "pending":
        raise ConflictError("标注项已完成或已跳过", error_code=ERROR_ANNOTATION_DONE)
    if row.annotator_id is None:
        if not await claim_one(
            db,
            organization_id=organization_id,
            user_id=user_id,
            annotation_id=row.id,
        ):
            await db.refresh(row)
            if row.annotator_id != user_id and not is_admin:
                raise AuthorizationError("标注项已被其他标注者认领")
        else:
            await db.refresh(row)
    elif row.annotator_id != user_id and not is_admin:
        raise AuthorizationError("只有认领者或组织管理员可以完成标注")
    label = label.strip()
    if not label or len(label) > MAX_ANNOTATION_LABEL_CHARS:
        raise ValidationError("标注标签长度必须在 1-100 之间")
    if score is not None and not 1 <= int(score) <= 5:
        raise ValidationError("分数必须在 1-5 之间")
    if notes is not None and len(notes) > MAX_ANNOTATION_NOTES_CHARS:
        raise ValidationError("备注不能超过 2000 字符")
    reject_secrets(label, notes)
    row.label = label
    row.score = int(score) if score is not None else None
    row.notes = notes
    row.status = "done"
    row.completed_at = _now()
    row.updated_at = _now()
    if row.annotator_id is None:
        row.annotator_id = user_id
    if row.sample_id is not None:
        await db.execute(
            update(EvalOnlineSample)
            .where(
                EvalOnlineSample.id == row.sample_id,
                EvalOnlineSample.organization_id == organization_id,
            )
            .values(status="labeled")
        )
    await db.commit()
    await db.refresh(row)
    return _annotation_to_dict(row)


async def skip_annotation(
    db: AsyncSession,
    *,
    organization_id: int,
    annotation_id: int,
    user_id: int,
    is_admin: bool,
    notes: str | None,
) -> dict[str, Any]:
    row = await _get_annotation(
        db,
        organization_id=organization_id,
        annotation_id=annotation_id,
        user_id=user_id,
        is_admin=is_admin,
    )
    if row.status != "pending":
        raise ConflictError("标注项已完成或已跳过", error_code=ERROR_ANNOTATION_DONE)
    if row.annotator_id is None:
        if not await claim_one(
            db,
            organization_id=organization_id,
            user_id=user_id,
            annotation_id=row.id,
        ):
            await db.refresh(row)
            if row.annotator_id != user_id and not is_admin:
                raise AuthorizationError("标注项已被其他标注者认领")
        else:
            await db.refresh(row)
    elif row.annotator_id != user_id and not is_admin:
        raise AuthorizationError("只有认领者或组织管理员可以跳过标注")
    if notes is not None and len(notes) > MAX_ANNOTATION_NOTES_CHARS:
        raise ValidationError("备注不能超过 2000 字符")
    reject_secrets(notes)
    row.notes = notes
    row.status = "skip"
    row.completed_at = _now()
    row.updated_at = _now()
    if row.sample_id is not None:
        await db.execute(
            update(EvalOnlineSample)
            .where(
                EvalOnlineSample.id == row.sample_id,
                EvalOnlineSample.organization_id == organization_id,
            )
            .values(status="discarded")
        )
    await db.commit()
    await db.refresh(row)
    return _annotation_to_dict(row)


# ── 在线采样 ──────────────────────────────────────────────────────────────


def _settings_to_dict(row: EvalSamplingSettings | None) -> dict[str, Any]:
    if row is None:
        return {
            "organization_id": None,
            "enabled": False,
            "sample_rate": 0.0,
            "condition": None,
            "max_per_day": 200,
            "retention_days": 30,
            "source": "any",
            "target_dataset_id": None,
            "regression_alert_enabled": False,
            "regression_metric": DEFAULT_REGRESSION_METRIC,
            "regression_threshold": DEFAULT_REGRESSION_THRESHOLD,
            "regression_min_samples": DEFAULT_REGRESSION_MIN_SAMPLES,
            "regression_window_hours": DEFAULT_REGRESSION_WINDOW_HOURS,
            "regression_baseline_hours": DEFAULT_REGRESSION_BASELINE_HOURS,
            "updated_by": None,
            "updated_at": None,
        }
    return {
        "organization_id": row.organization_id,
        "enabled": row.enabled,
        "sample_rate": row.sample_rate,
        "condition": row.condition_json,
        "max_per_day": row.max_per_day,
        "retention_days": row.retention_days,
        "source": row.source,
        "target_dataset_id": row.target_dataset_id,
        # 批次八十三：可空列 NULL 回退默认（默认关闭）。
        "regression_alert_enabled": bool(row.regression_alert_enabled),
        "regression_metric": row.regression_metric
        if row.regression_metric in REGRESSION_METRICS
        else DEFAULT_REGRESSION_METRIC,
        "regression_threshold": (
            float(row.regression_threshold)
            if row.regression_threshold is not None
            else DEFAULT_REGRESSION_THRESHOLD
        ),
        "regression_min_samples": (
            int(row.regression_min_samples)
            if row.regression_min_samples is not None
            else DEFAULT_REGRESSION_MIN_SAMPLES
        ),
        "regression_window_hours": (
            int(row.regression_window_hours)
            if row.regression_window_hours is not None
            else DEFAULT_REGRESSION_WINDOW_HOURS
        ),
        "regression_baseline_hours": (
            int(row.regression_baseline_hours)
            if row.regression_baseline_hours is not None
            else DEFAULT_REGRESSION_BASELINE_HOURS
        ),
        "updated_by": row.updated_by,
        "updated_at": _iso(row.updated_at),
    }


async def get_sampling_settings(db: AsyncSession, *, organization_id: int) -> dict[str, Any]:
    row = (
        await db.execute(
            select(EvalSamplingSettings).where(
                EvalSamplingSettings.organization_id == organization_id
            )
        )
    ).scalar_one_or_none()
    return _settings_to_dict(row)


def _validate_condition(condition: dict[str, Any] | None) -> dict[str, Any] | None:
    if condition is None:
        return None
    if not isinstance(condition, dict):
        raise ValidationError("condition 必须是对象")
    unknown = set(condition) - _CONDITION_KEYS
    if unknown:
        raise ValidationError("condition 含不支持的键")
    cleaned: dict[str, Any] = {}
    if "sources" in condition:
        sources = condition["sources"]
        if not isinstance(sources, list) or any(item not in SAMPLE_SOURCES for item in sources):
            raise ValidationError("condition.sources 必须是合法来源数组")
        cleaned["sources"] = list(sources)
    for key in ("min_chars", "max_chars"):
        if key in condition:
            value = condition[key]
            if not isinstance(value, int) or isinstance(value, bool) or value < 0:
                raise ValidationError(f"condition.{key} 必须是非负整数")
            cleaned[key] = value
    if "min_chars" in cleaned and "max_chars" in cleaned:
        if cleaned["min_chars"] > cleaned["max_chars"]:
            raise ValidationError("condition.min_chars 不能大于 max_chars")
    return cleaned


async def update_sampling_settings(
    db: AsyncSession,
    *,
    organization_id: int,
    user_id: int,
    changes: dict[str, Any],
) -> dict[str, Any]:
    row = (
        await db.execute(
            select(EvalSamplingSettings).where(
                EvalSamplingSettings.organization_id == organization_id
            )
        )
    ).scalar_one_or_none()
    if row is None:
        row = EvalSamplingSettings(
            organization_id=organization_id,
            enabled=False,
            sample_rate=0.0,
            max_per_day=200,
            retention_days=30,
            source="any",
            created_at=_now(),
            updated_at=_now(),
        )
        db.add(row)
        try:
            await db.flush()
        except IntegrityError as exc:
            await db.rollback()
            raise ConflictError(
                "采样设定并发创建，请重试", error_code="EVAL_SAMPLING_CONFLICT"
            ) from exc
    if "enabled" in changes and changes["enabled"] is not None:
        row.enabled = bool(changes["enabled"])
    if "sample_rate" in changes and changes["sample_rate"] is not None:
        rate = float(changes["sample_rate"])
        if not 0.0 <= rate <= 1.0:
            raise ValidationError("sample_rate 必须在 0-1 之间")
        row.sample_rate = rate
    if "condition" in changes:
        row.condition_json = _validate_condition(changes["condition"])
    if "max_per_day" in changes and changes["max_per_day"] is not None:
        value = int(changes["max_per_day"])
        if not 1 <= value <= 10_000:
            raise ValidationError("max_per_day 必须在 1-10000 之间")
        row.max_per_day = value
    if "retention_days" in changes and changes["retention_days"] is not None:
        value = int(changes["retention_days"])
        if not 1 <= value <= 365:
            raise ValidationError("retention_days 必须在 1-365 之间")
        row.retention_days = value
    if "source" in changes and changes["source"] is not None:
        source = str(changes["source"])
        if source != "any" and source not in SAMPLE_SOURCES:
            raise ValidationError("source 必须是 any 或合法来源")
        row.source = source
    if "target_dataset_id" in changes:
        target = changes["target_dataset_id"]
        if target is not None:
            await get_dataset(
                db,
                organization_id=organization_id,
                dataset_id=int(target),
                user_id=user_id,
                is_admin=True,
            )
        row.target_dataset_id = int(target) if target is not None else None
    if "regression_alert_enabled" in changes and changes["regression_alert_enabled"] is not None:
        row.regression_alert_enabled = bool(changes["regression_alert_enabled"])
    if "regression_metric" in changes and changes["regression_metric"] is not None:
        metric = str(changes["regression_metric"])
        if metric not in REGRESSION_METRICS:
            raise ValidationError("regression_metric 必须是合法指标")
        row.regression_metric = metric
    if "regression_threshold" in changes and changes["regression_threshold"] is not None:
        threshold = float(changes["regression_threshold"])
        if not 0.0 <= threshold <= 1.0:
            raise ValidationError("regression_threshold 必须在 0-1 之间")
        row.regression_threshold = threshold
    if "regression_min_samples" in changes and changes["regression_min_samples"] is not None:
        value = int(changes["regression_min_samples"])
        if not 1 <= value <= 10_000:
            raise ValidationError("regression_min_samples 必须在 1-10000 之间")
        row.regression_min_samples = value
    if "regression_window_hours" in changes and changes["regression_window_hours"] is not None:
        value = int(changes["regression_window_hours"])
        if not 1 <= value <= 24 * 90:
            raise ValidationError("regression_window_hours 必须在 1-2160 之间")
        row.regression_window_hours = value
    if "regression_baseline_hours" in changes and changes["regression_baseline_hours"] is not None:
        value = int(changes["regression_baseline_hours"])
        if not 1 <= value <= 24 * 365:
            raise ValidationError("regression_baseline_hours 必须在 1-8760 之间")
        row.regression_baseline_hours = value
    row.updated_by = user_id
    row.updated_at = _now()
    await db.commit()
    await db.refresh(row)
    return _settings_to_dict(row)


def _payload_hash(source: str, payload: Any) -> str:
    canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(f"{source}\x00{canonical}".encode()).hexdigest()


def _redact_payload(value: Any) -> tuple[Any, int]:
    if isinstance(value, dict):
        result: dict[str, Any] = {}
        count = 0
        for key, item in value.items():
            if _SENSITIVE_KEY_RE.search(str(key)):
                result[str(key)] = "[SECRET_REDACTED]"
                count += 1
                continue
            cleaned, child_count = _redact_payload(item)
            result[str(key)] = cleaned
            count += child_count
        return result, count
    if isinstance(value, list):
        cleaned_items: list[Any] = []
        count = 0
        for item in value:
            cleaned, child_count = _redact_payload(item)
            cleaned_items.append(cleaned)
            count += child_count
        return cleaned_items, count
    if isinstance(value, str):
        masked = mask_observability_text(value, max_len=MAX_SAMPLE_TEXT_CHARS)
        return masked, 0 if masked == value else 1
    if isinstance(value, bool):
        return value, 0
    if isinstance(value, (int, float)):
        # 数字型手机号/身份证号同样属于 PII：转文本走同一模式匹配；只有命中
        # 才替换为占位符，普通数值（分数、年份、金额）保持原类型。
        text = str(value)
        masked = mask_observability_text(text, max_len=MAX_SAMPLE_TEXT_CHARS)
        if masked != text:
            return masked, 1
        return value, 0
    return value, 0


def _sample_input_text(payload: Any) -> str:
    if isinstance(payload, dict):
        for key in ("input", "query", "question", "message", "prompt"):
            value = payload.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()[:MAX_CASE_INPUT_CHARS]
    if isinstance(payload, str) and payload.strip():
        return payload.strip()[:MAX_CASE_INPUT_CHARS]
    try:
        text = json.dumps(payload, ensure_ascii=False, sort_keys=True)
    except (TypeError, ValueError):
        text = str(payload)
    return text[:MAX_CASE_INPUT_CHARS]


def _payload_char_count(payload: Any) -> int:
    try:
        return len(json.dumps(payload, ensure_ascii=False, sort_keys=True))
    except (TypeError, ValueError):
        return len(str(payload))


def _condition_matches(condition: dict[str, Any] | None, source: str, chars: int) -> bool:
    if not condition:
        return True
    sources = condition.get("sources")
    if sources and source not in sources:
        return False
    if "min_chars" in condition and chars < int(condition["min_chars"]):
        return False
    return not ("max_chars" in condition and chars > int(condition["max_chars"]))


def _selected_by_rate(organization_id: int, payload_hash: str, rate: float) -> bool:
    if rate >= 1.0:
        return True
    if rate <= 0.0:
        return False
    bucket = (
        int(
            hashlib.sha256(f"{organization_id}:{payload_hash}".encode()).hexdigest()[:8],
            16,
        )
        / 0xFFFFFFFF
    )
    return bucket < rate


async def _expire_samples(db: AsyncSession, *, organization_id: int, retention_days: int) -> int:
    cutoff = _now() - timedelta(days=retention_days)
    result = await db.execute(
        update(EvalOnlineSample)
        .where(
            EvalOnlineSample.organization_id == organization_id,
            EvalOnlineSample.status != "discarded",
            EvalOnlineSample.captured_at < cutoff,
        )
        .values(status="discarded")
    )
    await db.commit()
    return int(result.rowcount or 0)


def _normalize_run_ref(value: str | None) -> str | None:
    """运行/消息唯一引用归一：空白→None；超长按确定性摘要压缩到 150 字符。"""
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    if len(text) <= MAX_RUN_REF_CHARS:
        return text
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
    return f"{text[: MAX_RUN_REF_CHARS - 41]}:{digest[:40]}"


async def capture_sample(
    db: AsyncSession,
    *,
    organization_id: int,
    source: str,
    source_ref: str | None = None,
    payload: Any = None,
    force: bool = False,
    run_ref: str | None = None,
) -> dict[str, Any]:
    if source not in SAMPLE_SOURCES:
        raise ValidationError("采样来源非法")
    normalized_run_ref = _normalize_run_ref(run_ref)
    settings = (
        await db.execute(
            select(EvalSamplingSettings).where(
                EvalSamplingSettings.organization_id == organization_id
            )
        )
    ).scalar_one_or_none()
    effective = _settings_to_dict(settings)
    # 保留期是数据生命周期策略，与采样开关/比例无关：即使采样关闭或比例为 0，
    # 每次入口也要把过期样本标记 discarded，避免旧数据无限期留存。
    expired = await _expire_samples(
        db,
        organization_id=organization_id,
        retention_days=int(effective["retention_days"]),
    )
    if not effective["enabled"] and not force:
        return {"status": "skipped", "reason": "disabled", "sample": None, "expired": expired}
    condition = effective["condition"]
    if effective["source"] != "any" and source != effective["source"] and not force:
        return {
            "status": "skipped",
            "reason": "source_filtered",
            "sample": None,
            "expired": expired,
        }
    chars = _payload_char_count(payload)
    if not _condition_matches(condition, source, chars) and not force:
        return {
            "status": "skipped",
            "reason": "condition_not_matched",
            "sample": None,
            "expired": expired,
        }
    # 批次八十三：同一 run/message 只采样一次（幂等；先于 payload 去重与比例判定）。
    if normalized_run_ref is not None:
        existing_run = (
            await db.execute(
                select(EvalOnlineSample).where(
                    EvalOnlineSample.organization_id == organization_id,
                    EvalOnlineSample.run_ref == normalized_run_ref,
                )
            )
        ).scalar_one_or_none()
        if existing_run is not None:
            return {
                "status": "duplicate",
                "reason": "run_ref_duplicate",
                "sample": _sample_to_dict(existing_run),
                "expired": expired,
            }
    payload_hash = _payload_hash(source, payload)
    existing = (
        await db.execute(
            select(EvalOnlineSample).where(
                EvalOnlineSample.organization_id == organization_id,
                EvalOnlineSample.payload_hash == payload_hash,
            )
        )
    ).scalar_one_or_none()
    if existing is not None:
        return {
            "status": "duplicate",
            "reason": None,
            "sample": _sample_to_dict(existing),
            "expired": expired,
        }
    now = _now()
    day_count = int(
        (
            await db.execute(
                select(func.count(EvalOnlineSample.id)).where(
                    EvalOnlineSample.organization_id == organization_id,
                    EvalOnlineSample.captured_at >= _day_start(now),
                    EvalOnlineSample.status != "discarded",
                )
            )
        ).scalar_one()
        or 0
    )
    if day_count >= int(effective["max_per_day"]):
        return {
            "status": "skipped",
            "reason": "daily_cap_reached",
            "sample": None,
            "expired": expired,
        }
    if not force and not _selected_by_rate(
        organization_id, payload_hash, float(effective["sample_rate"])
    ):
        return {
            "status": "skipped",
            "reason": "not_selected",
            "sample": None,
            "expired": expired,
        }
    redacted, redaction_count = _redact_payload(payload)
    row = EvalOnlineSample(
        organization_id=organization_id,
        source=source,
        source_ref=source_ref,
        run_ref=normalized_run_ref,
        sample_rate=float(effective["sample_rate"]),
        payload_hash=payload_hash,
        payload_json=redacted,
        redaction_count=redaction_count,
        status="pending",
        captured_at=now,
        created_at=now,
    )
    db.add(row)
    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        if normalized_run_ref is not None:
            duplicate_run = (
                await db.execute(
                    select(EvalOnlineSample).where(
                        EvalOnlineSample.organization_id == organization_id,
                        EvalOnlineSample.run_ref == normalized_run_ref,
                    )
                )
            ).scalar_one_or_none()
            if duplicate_run is not None:
                return {
                    "status": "duplicate",
                    "reason": "run_ref_duplicate",
                    "sample": _sample_to_dict(duplicate_run),
                    "expired": expired,
                }
        duplicate = (
            await db.execute(
                select(EvalOnlineSample).where(
                    EvalOnlineSample.organization_id == organization_id,
                    EvalOnlineSample.payload_hash == payload_hash,
                )
            )
        ).scalar_one_or_none()
        if duplicate is not None:
            return {
                "status": "duplicate",
                "reason": None,
                "sample": _sample_to_dict(duplicate),
                "expired": expired,
            }
        raise ConflictError("采样写入冲突，请重试", error_code="EVAL_SAMPLE_CONFLICT") from exc
    await db.refresh(row)
    return {
        "status": "captured",
        "reason": None,
        "sample": _sample_to_dict(row),
        "expired": expired,
    }


def _encode_sample_cursor(row: EvalOnlineSample) -> str:
    captured = row.captured_at
    payload = {
        "v": 1,
        "c": captured.isoformat() if hasattr(captured, "isoformat") else str(captured or ""),
        "i": int(row.id),
    }
    raw = json.dumps(payload, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _decode_sample_cursor(value: str | None) -> tuple[datetime | None, int] | None:
    if not value:
        return None
    try:
        padded = value + "=" * (-len(value) % 4)
        payload = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8"))
        raw_captured = str(payload.get("c") or "")
        captured = datetime.fromisoformat(raw_captured) if raw_captured else None
        sample_id = int(payload["i"])
    except Exception as exc:  # noqa: BLE001 — 损坏游标按参数错误处理
        raise ValidationError("无效的样本分页游标", field="cursor") from exc
    return captured, sample_id


async def list_samples(
    db: AsyncSession,
    *,
    organization_id: int,
    status: str | None = None,
    page: int = 1,
    page_size: int = 20,
    cursor: str | None = None,
    view: str = "full",
) -> dict[str, Any]:
    """在线样本列表：页码/keyset；``view=lean`` 省略完整 payload。

    排序键 ``(captured_at desc, id desc)`` 与迁移 085 的
    ``(organization_id, captured_at, id)`` 索引一致；游标页不再 OFFSET。
    """
    if view not in ("full", "lean"):
        raise ValidationError("view 必须是 full/lean", field="view")
    to_item = _sample_to_list_dict if view == "lean" else _sample_to_dict
    conditions = [EvalOnlineSample.organization_id == organization_id]
    if status in SAMPLE_STATUSES:
        conditions.append(EvalOnlineSample.status == status)
    page_size = max(1, min(int(page_size), 100))
    decoded = _decode_sample_cursor(cursor)
    if decoded is not None:
        captured, sample_id = decoded
        if captured is not None:
            conditions.append(
                or_(
                    EvalOnlineSample.captured_at < captured,
                    (EvalOnlineSample.captured_at == captured) & (EvalOnlineSample.id < sample_id),
                )
            )
        else:
            conditions.append(EvalOnlineSample.id < sample_id)
        rows = (
            (
                await db.execute(
                    select(EvalOnlineSample)
                    .where(*conditions)
                    .order_by(EvalOnlineSample.captured_at.desc(), EvalOnlineSample.id.desc())
                    .limit(page_size + 1)
                )
            )
            .scalars()
            .all()
        )
        has_more = len(rows) > page_size
        rows = rows[:page_size]
        return {
            "items": [to_item(row) for row in rows],
            "page": page,
            "page_size": page_size,
            "total": None,
            "view": view,
            "has_more": has_more,
            "next_cursor": (_encode_sample_cursor(rows[-1]) if has_more and rows else None),
        }
    total = int(
        (await db.execute(select(func.count(EvalOnlineSample.id)).where(*conditions))).scalar_one()
        or 0
    )
    rows = (
        (
            await db.execute(
                select(EvalOnlineSample)
                .where(*conditions)
                .order_by(EvalOnlineSample.captured_at.desc(), EvalOnlineSample.id.desc())
                .offset((page - 1) * page_size)
                .limit(page_size)
            )
        )
        .scalars()
        .all()
    )
    has_more = page * page_size < total
    return {
        "items": [to_item(row) for row in rows],
        "page": page,
        "page_size": page_size,
        "total": total,
        "view": view,
        "has_more": has_more,
        "next_cursor": (_encode_sample_cursor(rows[-1]) if has_more and rows else None),
    }


async def promote_samples(
    db: AsyncSession,
    *,
    organization_id: int,
    dataset_id: int,
    sample_ids: list[int],
    user_id: int,
    is_admin: bool,
) -> dict[str, Any]:
    dataset = await get_dataset(
        db,
        organization_id=organization_id,
        dataset_id=dataset_id,
        user_id=user_id,
        is_admin=is_admin,
    )
    if not is_admin and dataset.created_by != user_id:
        raise AuthorizationError("只有创建者或组织管理员可以把样本加入数据集")
    # 批次七十五 H-03：推进在线样本 = 读取组织采样全 payload，与采样列表
    # 同属管理员能力；普通成员即使拥有数据集也不得调用。
    if not is_admin:
        raise AuthorizationError("只有组织管理员可以推进在线采样数据")
    if len(sample_ids) > MAX_SAMPLES_PER_PROMOTE:
        raise ValidationError(f"单次最多推进 {MAX_SAMPLES_PER_PROMOTE} 条样本")
    samples = (
        (
            await db.execute(
                select(EvalOnlineSample).where(
                    EvalOnlineSample.organization_id == organization_id,
                    EvalOnlineSample.status == "pending",
                    EvalOnlineSample.id.in_(sample_ids),
                )
            )
        )
        .scalars()
        .all()
    )
    await _ensure_case_capacity(db, dataset.id, len(samples))
    created_cases = 0
    created_annotations = 0
    for sample in samples:
        if sample.dataset_case_id is not None:
            continue
        case = await _add_case_row(
            db,
            dataset=dataset,
            case_key=f"online:{sample.id}",
            input_text=_sample_input_text(sample.payload_json),
            expected_output=None,
            context=sample.payload_json,
            metadata={"sample_id": sample.id, "source_ref": sample.source_ref},
            tags=["online", sample.source],
            source="online",
        )
        annotation = EvalAnnotation(
            organization_id=organization_id,
            dataset_id=dataset.id,
            case_id=case.id,
            sample_id=sample.id,
            status="pending",
            created_at=_now(),
            updated_at=_now(),
        )
        db.add(annotation)
        await db.flush()
        sample.dataset_case_id = case.id
        sample.annotation_id = annotation.id
        created_cases += 1
        created_annotations += 1
    await db.commit()
    return {
        "dataset_id": dataset.id,
        "promoted": created_cases,
        "annotations_created": created_annotations,
        # 丢弃/已推进/不存在/非 pending 的样本都计入 skipped，调用方能看到
        # “请求了 N 条、实际推进 M 条”的差额。
        "skipped": max(0, len(set(sample_ids)) - created_cases),
    }


# ── 实验（A/B）────────────────────────────────────────────────────────────


def _validate_experiment_config(config: Any, label: str) -> dict[str, Any]:
    if not isinstance(config, dict):
        raise ValidationError(f"{label} 必须是对象", error_code=ERROR_CONFIG_INVALID)
    unknown = set(config) - _CONFIG_KEYS
    if unknown:
        raise ValidationError(f"{label} 含不支持的配置键", error_code=ERROR_CONFIG_INVALID)
    retriever = config.get("retriever", "vector")
    if retriever not in _RETRIEVERS:
        raise ValidationError(f"{label}.retriever 非法", error_code=ERROR_CONFIG_INVALID)
    rerank = config.get("rerank", False)
    if not isinstance(rerank, bool):
        raise ValidationError(f"{label}.rerank 必须是布尔值", error_code=ERROR_CONFIG_INVALID)
    prompt = config.get("prompt", "")
    if not isinstance(prompt, str) or len(prompt) > 10_000:
        raise ValidationError(f"{label}.prompt 非法", error_code=ERROR_CONFIG_INVALID)
    model = config.get("model", "")
    if not isinstance(model, str) or len(model) > 100:
        raise ValidationError(f"{label}.model 非法", error_code=ERROR_CONFIG_INVALID)
    mode = config.get("mode", "simulated")
    if mode not in ("simulated", "live"):
        raise ValidationError(f"{label}.mode 非法", error_code=ERROR_CONFIG_INVALID)
    prices: dict[str, float] = {}
    for key in ("price_per_1k_input", "price_per_1k_output"):
        value = config.get(key, 0.0)
        if not isinstance(value, (int, float)) or isinstance(value, bool):
            raise ValidationError(f"{label}.{key} 非法", error_code=ERROR_CONFIG_INVALID)
        value = float(value)
        if not 0.0 <= value <= 1000.0:
            raise ValidationError(f"{label}.{key} 超出范围", error_code=ERROR_CONFIG_INVALID)
        prices[key] = value
    return {
        "retriever": retriever,
        "rerank": rerank,
        "prompt": prompt,
        "model": model,
        "mode": mode,
        **prices,
    }


def _experiment_visible_clause(organization_id: int, user_id: int, is_admin: bool):
    base = EvalExperiment.organization_id == organization_id
    if is_admin:
        return base
    return base & (EvalExperiment.created_by == user_id)


async def create_experiment(
    db: AsyncSession,
    *,
    organization_id: int,
    user_id: int,
    is_admin: bool,
    name: str,
    dataset_id: int,
    config_a: dict[str, Any],
    config_b: dict[str, Any],
) -> dict[str, Any]:
    await get_dataset(
        db,
        organization_id=organization_id,
        dataset_id=dataset_id,
        user_id=user_id,
        is_admin=is_admin,
    )
    name = name.strip()
    if not name or len(name) > 200:
        raise ValidationError("实验名称长度必须在 1-200 之间")
    normalized_a = _validate_experiment_config(config_a, "配置 A")
    normalized_b = _validate_experiment_config(config_b, "配置 B")
    if normalized_a == normalized_b:
        raise ValidationError("配置 A 与配置 B 必须不同", error_code=ERROR_CONFIG_INVALID)
    row = EvalExperiment(
        organization_id=organization_id,
        dataset_id=dataset_id,
        name=name,
        config_a_json=normalized_a,
        config_b_json=normalized_b,
        status="draft",
        created_by=user_id,
        created_at=_now(),
        updated_at=_now(),
    )
    db.add(row)
    await db.commit()
    await db.refresh(row)
    return _experiment_to_dict(row, 0)


async def list_experiments(
    db: AsyncSession,
    *,
    organization_id: int,
    user_id: int,
    is_admin: bool,
    status: str | None = None,
    page: int = 1,
    page_size: int = 20,
) -> dict[str, Any]:
    conditions = [_experiment_visible_clause(organization_id, user_id, is_admin)]
    if status in EXPERIMENT_STATUSES:
        conditions.append(EvalExperiment.status == status)
    total = int(
        (await db.execute(select(func.count(EvalExperiment.id)).where(*conditions))).scalar_one()
        or 0
    )
    rows = (
        (
            await db.execute(
                select(EvalExperiment)
                .where(*conditions)
                .order_by(EvalExperiment.created_at.desc(), EvalExperiment.id.desc())
                .offset((page - 1) * page_size)
                .limit(page_size)
            )
        )
        .scalars()
        .all()
    )
    counts: dict[int, int] = {}
    if rows:
        for experiment_id, count in (
            await db.execute(
                select(EvalExperimentRun.experiment_id, func.count(EvalExperimentRun.id))
                .where(EvalExperimentRun.experiment_id.in_([row.id for row in rows]))
                .group_by(EvalExperimentRun.experiment_id)
            )
        ).all():
            counts[int(experiment_id)] = int(count)
    return {
        "items": [_experiment_to_dict(row, counts.get(row.id, 0)) for row in rows],
        "page": page,
        "page_size": page_size,
        "total": total,
    }


async def get_experiment(
    db: AsyncSession,
    *,
    organization_id: int,
    experiment_id: int,
    user_id: int,
    is_admin: bool,
) -> EvalExperiment:
    row = (
        await db.execute(
            select(EvalExperiment).where(
                EvalExperiment.id == experiment_id,
                _experiment_visible_clause(organization_id, user_id, is_admin),
            )
        )
    ).scalar_one_or_none()
    if row is None:
        raise NotFoundError("实验不存在", error_code=ERROR_EXPERIMENT_NOT_FOUND)
    return row


async def get_experiment_detail(
    db: AsyncSession,
    *,
    organization_id: int,
    experiment_id: int,
    user_id: int,
    is_admin: bool,
) -> dict[str, Any]:
    row = await get_experiment(
        db,
        organization_id=organization_id,
        experiment_id=experiment_id,
        user_id=user_id,
        is_admin=is_admin,
    )
    runs = (
        (
            await db.execute(
                select(EvalExperimentRun)
                .where(EvalExperimentRun.experiment_id == row.id)
                .order_by(EvalExperimentRun.case_id, EvalExperimentRun.variant)
            )
        )
        .scalars()
        .all()
    )
    data = _experiment_to_dict(row, len(runs))
    data["runs"] = [_run_to_dict(run) for run in runs]
    data["comparison"] = row.comparison_json or _aggregate_comparison(row, runs)
    return data


def _completion_parts(completion: Any) -> tuple[str, int, int]:
    if isinstance(completion, str):
        return completion, 0, 0
    choices = None
    usage = None
    if isinstance(completion, dict):
        choices = completion.get("choices")
        usage = completion.get("usage")
    else:
        choices = getattr(completion, "choices", None)
        usage = getattr(completion, "usage", None)
    content = ""
    if choices:
        first = choices[0]
        message = (
            first.get("message") if isinstance(first, dict) else getattr(first, "message", None)
        )
        if isinstance(message, dict):
            content = message.get("content") or ""
        elif message is not None:
            content = getattr(message, "content", "") or ""
        if not content and isinstance(first, dict):
            content = first.get("text") or ""
    tokens_in = tokens_out = 0
    if usage is not None:
        if isinstance(usage, dict):
            tokens_in = int(usage.get("prompt_tokens") or usage.get("input_tokens") or 0)
            tokens_out = int(usage.get("completion_tokens") or usage.get("output_tokens") or 0)
        else:
            tokens_in = int(
                getattr(usage, "prompt_tokens", 0) or getattr(usage, "input_tokens", 0) or 0
            )
            tokens_out = int(
                getattr(usage, "completion_tokens", 0) or getattr(usage, "output_tokens", 0) or 0
            )
    return str(content), tokens_in, tokens_out


_CONTEXT_TOKEN_RE = re.compile(r"[0-9A-Za-z_\u4e00-\u9fff]+")


def _context_text(item: Any) -> str:
    if isinstance(item, str):
        return item
    try:
        return json.dumps(item, ensure_ascii=False, sort_keys=True)
    except (TypeError, ValueError):
        return str(item)


def _context_items(context: Any) -> list[Any]:
    if context is None:
        return []
    if isinstance(context, list):
        return list(context)
    if isinstance(context, dict):
        for key in ("items", "docs", "documents", "chunks"):
            nested = context.get(key)
            if isinstance(nested, list):
                return list(nested)
    return [context]


def _overlap_score(text: str, query: str) -> int:
    tokens = {token.casefold() for token in _CONTEXT_TOKEN_RE.findall(text)}
    needle = {token.casefold() for token in _CONTEXT_TOKEN_RE.findall(query)}
    return len(tokens & needle)


def _retrieve_context(config: dict[str, Any], case: EvalDatasetCase) -> list[tuple[int, Any]]:
    """确定性模拟 retriever/rerank：把配置真实作用到被测 prompt 的上下文。

    - ``none``：不注入上下文；
    - ``keyword``：只保留与输入有词面重叠的 context 条目；
    - ``vector``：保留全部条目（模拟稠密检索的召回集合）；
    - ``hybrid``：关键词命中条目优先、其余随后（确定性融合）；
    - ``rerank=true``：按与输入的重叠度降序、同分保持原顺序。
    这是可复现的轻量替身，不代表真实向量库/重排模型的质量；但它保证 A/B 的
    retriever/rerank 配置确实改变输入，而不是只在 UI 里展示。
    """
    retriever = str(config.get("retriever") or "vector")
    if retriever == "none":
        return []
    items = _context_items(case.context_json)
    if not items:
        return []
    scored = [
        (index, item, _overlap_score(_context_text(item), case.input_text))
        for index, item in enumerate(items)
    ]
    if retriever == "keyword":
        scored = [entry for entry in scored if entry[2] > 0]
    elif retriever == "hybrid" and not config.get("rerank"):
        hits = [entry for entry in scored if entry[2] > 0]
        misses = [entry for entry in scored if entry[2] <= 0]
        scored = hits + misses
    if config.get("rerank"):
        scored.sort(key=lambda entry: (-entry[2], entry[0]))
    return [(index, item) for index, item, _score in scored]


def _render_prompt(
    config: dict[str, Any], case: EvalDatasetCase, retrieved: list[tuple[int, Any]]
) -> str:
    template = config.get("prompt") or "请根据以下输入作答：\n{input}"
    context = [item for _index, item in retrieved]
    context_text = json.dumps(context, ensure_ascii=False) if context else ""
    return (
        template.replace("{input}", case.input_text)
        .replace("{expected_output}", case.expected_output or "")
        .replace("{context}", context_text)
    )


def _case_metrics(case: EvalDatasetCase, output: str) -> dict[str, Any]:
    has_expected = case.expected_output is not None
    expected_norm = _normalize_space(case.expected_output)
    output_norm = _normalize_space(output)
    exact = bool(has_expected and expected_norm == output_norm)
    contains = bool(has_expected and expected_norm and expected_norm in output_norm)
    return {
        "has_expected": has_expected,
        "exact_match": exact,
        "contains_expected": contains,
        "output_chars": len(output),
    }


def _estimate_cost(config: dict[str, Any], tokens_in: int, tokens_out: int) -> float:
    return round(
        (tokens_in / 1000.0) * float(config.get("price_per_1k_input", 0.0))
        + (tokens_out / 1000.0) * float(config.get("price_per_1k_output", 0.0)),
        8,
    )


async def _record_experiment_usage(
    *,
    organization_id: int,
    user_id: int,
    experiment_id: int,
    config: dict[str, Any],
    tokens_in: int,
    tokens_out: int,
) -> None:
    """H-06：live 实验的 provider 用量按 org/user/experiment 入账。

    记账是旁路：失败只 warning，绝不影响实验行与结果。使用
    ``record_token_usage`` 的独立 session，因此运行中的取消/回滚不会让已经
    发生的 provider 成本消失；同时增量更新组织预算快照，让同一次运行内后续
    case 的月度闸门能看到最新花费。
    """
    if int(tokens_in or 0) <= 0 and int(tokens_out or 0) <= 0:
        return
    try:
        from app.api.v1.endpoints.token_usage import record_token_usage

        await record_token_usage(
            db=None,  # type: ignore[arg-type] — 独立 session
            user_id=user_id,
            organization_id=organization_id,
            model=str(config.get("model") or "unknown"),
            source=EVAL_USAGE_SOURCE,
            input_tokens=max(0, int(tokens_in or 0)),
            output_tokens=max(0, int(tokens_out or 0)),
            feature=f"{EVAL_USAGE_FEATURE_PREFIX}{experiment_id}",
        )
    except Exception as exc:  # noqa: BLE001 — 记账旁路
        logger.warning("评测实验 provider 用量记账失败（不影响实验结果）: %s", type(exc).__name__)


async def _execute_variant(
    *,
    config: dict[str, Any],
    case: EvalDatasetCase,
    llm_completer: Callable[[list[dict[str, str]], str], Awaitable[Any]] | None,
) -> dict[str, Any]:
    retrieved = _retrieve_context(config, case)
    prompt = _render_prompt(config, case, retrieved)
    started = time.monotonic()
    if config.get("mode") == "live":
        if llm_completer is None:
            raise ValidationError("live 模式缺少 LLM 调用器", error_code=ERROR_CONFIG_INVALID)
        completion = await asyncio.wait_for(
            llm_completer(
                [
                    {"role": "system", "content": "你是评测实验的被测模型，请直接作答。"},
                    {"role": "user", "content": prompt},
                ],
                config.get("model") or "",
            ),
            timeout=MAX_EXPERIMENT_CALL_SECONDS,
        )
        output, tokens_in, tokens_out = _completion_parts(completion)
    else:
        # 确定性模拟：有金标回放金标，否则回放输入；只验证链路/聚合，
        # 不代表模型质量。延迟按真实墙钟记录（通常接近 0）。
        output = case.expected_output if case.expected_output is not None else case.input_text
        tokens_in = max(1, len(prompt) // 4)
        tokens_out = max(1, len(output) // 4)
    latency_ms = int((time.monotonic() - started) * 1000)
    metrics = _case_metrics(case, output)
    metrics.update(
        {
            "retriever": str(config.get("retriever") or "vector"),
            "rerank": bool(config.get("rerank")),
            "context_items": len(retrieved),
            "context_order": [index for index, _item in retrieved],
        }
    )
    return {
        "output": output,
        "latency_ms": latency_ms,
        "tokens_in": tokens_in,
        "tokens_out": tokens_out,
        "cost_usd": _estimate_cost(config, tokens_in, tokens_out),
        "metrics": metrics,
    }


def _aggregate_variant(rows: list[EvalExperimentRun]) -> dict[str, Any]:
    completed = [row for row in rows if row.status == "completed"]
    failed = [row for row in rows if row.status == "failed"]
    budget = [row for row in rows if row.status == "budget_exceeded"]
    with_expected = [
        row
        for row in completed
        if isinstance(row.metrics_json, dict) and row.metrics_json.get("has_expected")
    ]
    exact = sum(
        1
        for row in with_expected
        if isinstance(row.metrics_json, dict) and row.metrics_json.get("exact_match")
    )
    contains = sum(
        1
        for row in with_expected
        if isinstance(row.metrics_json, dict) and row.metrics_json.get("contains_expected")
    )
    latencies = sorted(int(row.latency_ms) for row in completed if row.latency_ms is not None)
    avg_latency = round(sum(latencies) / len(latencies), 1) if latencies else None
    p50_latency = latencies[len(latencies) // 2] if latencies else None
    total_cost = round(sum(float(row.cost_usd or 0.0) for row in completed), 8)
    total_tokens_in = sum(int(row.tokens_in or 0) for row in completed)
    total_tokens_out = sum(int(row.tokens_out or 0) for row in completed)
    return {
        "total": len(rows),
        "completed": len(completed),
        "failed": len(failed),
        "budget_exceeded": len(budget),
        "with_expected": len(with_expected),
        "exact_match_count": exact,
        "exact_match_rate": round(exact / len(with_expected), 4) if with_expected else None,
        "contains_expected_count": contains,
        "contains_expected_rate": round(contains / len(with_expected), 4)
        if with_expected
        else None,
        "avg_latency_ms": avg_latency,
        "p50_latency_ms": p50_latency,
        "total_cost_usd": total_cost,
        "total_tokens_in": total_tokens_in,
        "total_tokens_out": total_tokens_out,
    }


def _aggregate_comparison(
    experiment: EvalExperiment, rows: list[EvalExperimentRun]
) -> dict[str, Any]:
    by_variant: dict[str, list[EvalExperimentRun]] = {
        variant: [] for variant in EXPERIMENT_VARIANTS
    }
    for row in rows:
        by_variant.setdefault(row.variant, []).append(row)
    variants = {
        variant: _aggregate_variant(by_variant.get(variant, [])) for variant in EXPERIMENT_VARIANTS
    }
    a, b = variants["a"], variants["b"]
    delta: dict[str, Any] = {}
    for key in ("exact_match_rate", "contains_expected_rate", "avg_latency_ms", "total_cost_usd"):
        left, right = a.get(key), b.get(key)
        delta[key] = (
            round(float(left) - float(right), 8) if left is not None and right is not None else None
        )
    return {
        "experiment_id": experiment.id,
        "dataset_id": experiment.dataset_id,
        "case_count": a["total"] or b["total"],
        "variants": variants,
        "delta_a_minus_b": delta,
        "significance": {
            "evaluated": False,
            "reason": "本平台仅提供描述统计，不做统计显著性检验，也不承诺结果可外推",
        },
        "disclaimer": "指标为本次运行的描述统计；样本量与分布可能不足以支撑统计结论。",
    }


async def run_experiment(
    db: AsyncSession,
    *,
    organization_id: int,
    experiment_id: int,
    user_id: int,
    is_admin: bool,
    llm_completer: Callable[[list[dict[str, str]], str], Awaitable[Any]] | None = None,
) -> dict[str, Any]:
    experiment = await get_experiment(
        db,
        organization_id=organization_id,
        experiment_id=experiment_id,
        user_id=user_id,
        is_admin=is_admin,
    )
    if experiment.status == "running":
        raise ConflictError("实验正在运行", error_code=ERROR_EXPERIMENT_RUNNING)
    # 预算闸门：每个 LLM 入口复用的单一评估器；超限 429 且不产生半截运行。
    await organization_settings_service.ensure_monthly_quota(db, organization_id)
    configs = {
        "a": dict(experiment.config_a_json or {}),
        "b": dict(experiment.config_b_json or {}),
    }
    dataset_id = experiment.dataset_id
    cases = (
        (
            await db.execute(
                select(EvalDatasetCase)
                .where(EvalDatasetCase.dataset_id == dataset_id)
                .order_by(EvalDatasetCase.id)
                .limit(MAX_EXPERIMENT_CASES)
            )
        )
        .scalars()
        .all()
    )
    if not cases:
        raise ConflictError("数据集没有用例，无法运行实验", error_code=ERROR_EXPERIMENT_EMPTY)
    experiment.status = "running"
    experiment.started_at = _now()
    experiment.finished_at = None
    experiment.error_code = None
    experiment.comparison_json = None
    experiment.updated_at = _now()
    await db.commit()
    await db.refresh(experiment)
    existing_rows = (
        (
            await db.execute(
                select(EvalExperimentRun).where(EvalExperimentRun.experiment_id == experiment.id)
            )
        )
        .scalars()
        .all()
    )
    existing = {(row.case_id, row.variant): row for row in existing_rows}
    stop_event = asyncio.Event()
    budget_error: str | None = None
    run_started = time.monotonic()
    run_tokens = 0
    run_budget_seconds = float(getattr(settings, "EVAL_EXPERIMENT_MAX_RUN_SECONDS", 120.0))
    semaphore = asyncio.Semaphore(MAX_EXPERIMENT_CONCURRENCY)
    live_enabled = any(str(config.get("mode")) == "live" for config in configs.values())

    async def _run_case_variant(case: EvalDatasetCase, variant: str) -> dict[str, Any]:
        nonlocal budget_error, run_tokens
        row = existing.get((case.id, variant))
        if row is None:
            row = EvalExperimentRun(
                experiment_id=experiment.id,
                case_id=case.id,
                variant=variant,
                status="completed",
                created_at=_now(),
            )
            db.add(row)
            existing[(case.id, variant)] = row
        if stop_event.is_set():
            row.status = "budget_exceeded"
            row.error_code = budget_error or ERROR_BUDGET
            row.output = None
            row.metrics_json = None
            row.cost_usd = None
            row.latency_ms = None
            return {"row": row, "status": "budget_exceeded"}
        async with semaphore:
            if stop_event.is_set():
                row.status = "budget_exceeded"
                row.error_code = budget_error or ERROR_BUDGET
                row.output = None
                row.metrics_json = None
                row.cost_usd = None
                row.latency_ms = None
                return {"row": row, "status": "budget_exceeded"}
            try:
                result = await _execute_variant(
                    config=configs[variant], case=case, llm_completer=llm_completer
                )
            except QuotaExceededError as exc:
                budget_error = getattr(exc, "error_code", ERROR_BUDGET)
                stop_event.set()
                row.status = "budget_exceeded"
                row.error_code = budget_error
                row.output = None
                row.metrics_json = None
                row.cost_usd = None
                row.latency_ms = None
                return {"row": row, "status": "budget_exceeded"}
            except TimeoutError:
                row.status = "failed"
                row.error_code = ERROR_RUNNER_TIMEOUT
                row.output = None
                row.metrics_json = None
                row.cost_usd = None
                row.latency_ms = None
                return {"row": row, "status": "failed"}
            except Exception as exc:  # noqa: BLE001 - 单条失败隔离，绝不中断整批
                logger.warning("评测实验单条失败（隔离）: %s", type(exc).__name__)
                row.status = "failed"
                row.error_code = ERROR_RUNNER
                row.output = None
                row.metrics_json = None
                row.cost_usd = None
                row.latency_ms = None
                return {"row": row, "status": "failed"}
            row.status = "completed"
            row.output = result["output"]
            row.metrics_json = result["metrics"]
            row.cost_usd = result["cost_usd"]
            row.latency_ms = result["latency_ms"]
            row.tokens_in = result["tokens_in"]
            row.tokens_out = result["tokens_out"]
            row.error_code = None
            if configs[variant].get("mode") == "live":
                # H-06：真实 provider 调用必须入账；单次运行 token 预算在
                # 运行中复核，超出后剩余行标记 budget_exceeded。
                await _record_experiment_usage(
                    organization_id=organization_id,
                    user_id=user_id,
                    experiment_id=experiment.id,
                    config=configs[variant],
                    tokens_in=result["tokens_in"],
                    tokens_out=result["tokens_out"],
                )
                run_tokens += max(0, int(result["tokens_in"] or 0)) + max(
                    0, int(result["tokens_out"] or 0)
                )
                if run_tokens > MAX_EXPERIMENT_RUN_TOKENS and budget_error is None:
                    budget_error = EXPERIMENT_TOKEN_BUDGET_ERROR
                    stop_event.set()
            return {"row": row, "status": "completed"}

    try:
        for case in cases:
            # 批次七十七：墙钟预算——超时后停止发起新调用；剩余
            # (case, variant) 仍以 budget_exceeded 落行（诚实终态）。
            if budget_error is None and time.monotonic() - run_started >= run_budget_seconds:
                budget_error = EXPERIMENT_TIME_BUDGET_ERROR
                stop_event.set()
            # H-06：live 实验在每个 case 前复核组织月度配额（包含本运行刚写入
            # 的用量）；超限后不再发起 provider 调用，剩余行如实标记。
            if budget_error is None and live_enabled:
                try:
                    await organization_settings_service.ensure_monthly_quota(db, organization_id)
                except QuotaExceededError as exc:
                    budget_error = getattr(exc, "error_code", ERROR_BUDGET)
                    stop_event.set()
            # 预算终止后仍继续遍历：未执行的 (case, variant) 会以
            # budget_exceeded 落行，而不是从记录里消失（诚实终态）。
            await asyncio.gather(
                *[_run_case_variant(case, variant) for variant in EXPERIMENT_VARIANTS]
            )
            await db.commit()
        final_status = "failed" if budget_error else "completed"
        experiment.status = final_status
        experiment.error_code = budget_error
        experiment.finished_at = _now()
        experiment.updated_at = _now()
        # flush 后聚合读取包含本次写入。
        await db.flush()
        rows = (
            (
                await db.execute(
                    select(EvalExperimentRun).where(
                        EvalExperimentRun.experiment_id == experiment.id
                    )
                )
            )
            .scalars()
            .all()
        )
        await db.refresh(experiment)
        experiment.comparison_json = _aggregate_comparison(experiment, rows)
        await db.commit()
    except Exception:
        await db.rollback()
        experiment = (
            await db.execute(select(EvalExperiment).where(EvalExperiment.id == experiment_id))
        ).scalar_one_or_none()
        if experiment is not None:
            experiment.status = "failed"
            experiment.error_code = ERROR_RUNNER
            experiment.finished_at = _now()
            experiment.updated_at = _now()
            await db.commit()
        raise
    await db.refresh(experiment)
    rows = (
        (
            await db.execute(
                select(EvalExperimentRun).where(EvalExperimentRun.experiment_id == experiment.id)
            )
        )
        .scalars()
        .all()
    )
    data = _experiment_to_dict(experiment, len(rows))
    data["comparison"] = experiment.comparison_json
    data["runs"] = [_run_to_dict(row) for row in rows]
    return data


async def compare_experiment(
    db: AsyncSession,
    *,
    organization_id: int,
    experiment_id: int,
    user_id: int,
    is_admin: bool,
) -> dict[str, Any]:
    row = await get_experiment(
        db,
        organization_id=organization_id,
        experiment_id=experiment_id,
        user_id=user_id,
        is_admin=is_admin,
    )
    runs = (
        (
            await db.execute(
                select(EvalExperimentRun).where(EvalExperimentRun.experiment_id == row.id)
            )
        )
        .scalars()
        .all()
    )
    comparison = row.comparison_json or _aggregate_comparison(row, runs)
    return {
        "experiment": _experiment_to_dict(row, len(runs)),
        "comparison": comparison,
        "no_statistical_claims": True,
    }

"""Prompt Playground 服务：实验创建、后台运行、评分、对比、导出、提升。

架构要点（ARCHITECTURE_CHARTER §5）：

- **状态机**：实验 ``draft → running → completed``，``archived`` 只读终态。
  ``running`` 由条件 UPDATE 声明（单一写者）；进程崩溃后 ``reset`` /
  启动对账把遗留 ``running`` 行如实标成 ``failed(INTERRUPTED)``，实验回到
  ``draft``，再次运行只补跑 missing/failed 的 (variant, case) 组合。
- **执行所有权**：运行是进程内后台任务（呼应既有 local_processing 模式），
  控制面请求只做条件认领并立即返回；逐条结果落库后终局由本服务写。
- **幂等**：``(variant_id, case_id)`` 唯一；已完成行不再调度，重复运行是
  幂等续跑；提升以 ``change_note`` 标记幂等回放，绝不重复追加版本。
- **失败隔离**：单条模型调用失败只落该行 ``failed + error_code``，不中断
  其他变体/用例；预算闸门在**每次 LLM 调用前**执行，超限后停止发起新调用
  （未执行条目记 ``BUDGET_EXCEEDED``），不做无限重试。
- **租户/ACL**：所有读写带组织过滤，跨组织 404；成员只读**自己创建**的
  实验，组织管理员可读全组织。写操作由端点层要求组织管理员。
- **版本不可变**：变体创建后不更新/删除；提升只追加新 ``PromptTemplateVersion``
  或新建组织模板，绝不覆盖历史版本行。
- **隐私**：prompt/答案不写日志；CSV 只导出结构化指标。

数据集语义（显式范围）：``custom`` 用例可内联 ``context``，运行即「提示词 +
问题 + 参考上下文」的 RAG 形态并可用于 faithfulness 等自动指标；``golden``
与 ``retrieval_eval`` 用例只取问题与金标（条款/文档 id）作为**提示词质量**
对比输入，不在本服务内触发检索——它们的金标语料不属于组织知识库，强行用
组织检索会把「检索基准」与「提示词生成」混为一谈。clause_hit 仍按答案是否
命中金标条款计算；需要在组织知识库上做带引用评测时，用 custom 内联 context。
"""

from __future__ import annotations

import asyncio
import csv
import hashlib
import io
import json
import logging
import os
import socket
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Awaitable, Callable, Sequence

from sqlalchemy import func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.exceptions import (
    AuthorizationError,
    ConflictError,
    NotFoundError,
    QuotaExceededError,
    ValidationError,
)
from app.models.prompt import PromptTemplate
from app.models.prompt_playground import (
    EXPERIMENT_STATUSES,
    PromptExperiment,
    PromptExperimentPromotion,
    PromptVariant,
    PromptVariantRun,
)
from app.models.prompt_version import PromptTemplateVersion
from app.models.retrieval_eval import RetrievalEvalCase
from evals.clauses import clause_mentions, normalize_clause_ref
from evals.golden import load_golden_set

logger = logging.getLogger(__name__)

MAX_VARIANTS = 5
MIN_VARIANTS = 2
MAX_CASES = 100
MAX_CASE_ID_CHARS = 64
MAX_PROMPT_CHARS = 20_000
MAX_CONTEXT_ITEMS = 20
MAX_GOLD_CLAUSES = 20

MAX_CONCURRENCY = 3
"""同进程内同时在途的模型调用上限（背压；预算闸门在每次调用前执行）。"""

CALL_TIMEOUT_SECONDS = 60.0
"""单次模型调用超时（含 failover 链内的有界重试）。"""

CALL_READ_TIMEOUT_SECONDS = 20.0
"""单次 provider 读超时；给 failover 链/有限重试留出外层预算余量。"""

HEARTBEAT_INTERVAL_SECONDS = 15.0
"""运行心跳续期间隔；多副本启动对账据此判断租约是否仍活着。"""

STALE_HEARTBEAT_SECONDS = 600.0
"""心跳超过该阈值的 running 实验才可被启动对账回收（避免误杀其它副本）。"""

PERSIST_BATCH_SIZE = 5
"""逐条结果落库的批量大小（崩溃最多损失一批，进度可查）。"""

AUTO_SCORE_ITEM_TIMEOUT_SECONDS = 60.0
"""单条自动评分（三次评委调用）的外层超时；超时按失败计数，不写 0 分。"""

AUTO_SCORE_TOTAL_TIMEOUT_SECONDS = 240.0
"""一次自动评分请求的总预算；超出后停止继续调用（已评分结果已提交）。"""

GOLDEN_PATH = Path(__file__).resolve().parents[2] / "evals" / "golden_set" / "clause_set_v1_5.json"

RUN_STATUS_RUNNING = "running"
RUN_STATUS_COMPLETED = "completed"
RUN_STATUS_FAILED = "failed"

ERROR_LLM_TIMEOUT = "LLM_TIMEOUT"
ERROR_LLM = "LLM_ERROR"
ERROR_EMPTY_ANSWER = "EMPTY_ANSWER"
ERROR_BUDGET_SKIPPED = "BUDGET_EXCEEDED"
ERROR_INTERRUPTED = "INTERRUPTED"

PROMOTE_NOTE_PREFIX = "prompt_playground"

DEFAULT_PARAMS = {"temperature": 0.7, "top_p": 1.0, "max_tokens": 1024}


def _now() -> datetime:
    return datetime.now(UTC)


def _canonical_json(payload: Any) -> str:
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _audit_hash(value: str | None) -> str | None:
    if not isinstance(value, str) or not value:
        return None
    return _sha256(value)[:12]


# ── 数据集 ────────────────────────────────────────────────────────────────


def golden_dataset_metadata() -> dict[str, Any]:
    """内置 golden 数据集元信息（80 条；缺失/损坏是部署错误，明确抛出）。"""
    golden = load_golden_set(GOLDEN_PATH)
    return {
        "dataset_id": golden.dataset_id,
        "version": golden.version,
        "description": golden.description,
        "case_count": len(golden.items),
    }


def _golden_cases(limit: int) -> list[dict[str, Any]]:
    golden = load_golden_set(GOLDEN_PATH)
    cases: list[dict[str, Any]] = []
    for item in list(golden.items)[:limit]:
        cases.append(
            {
                "case_id": item.id,
                "question": item.query,
                "context": [],
                "gold_clauses": [locator.clause for locator in item.gold],
                "expected_document_ids": [],
            }
        )
    if not cases:
        raise ValidationError("golden 数据集中没有可用用例", field="dataset")
    return cases


async def list_retrieval_eval_cases(
    session: AsyncSession, *, organization_id: int, limit: int = 200
) -> list[dict[str, Any]]:
    rows = (
        (
            await session.execute(
                select(RetrievalEvalCase)
                .where(RetrievalEvalCase.organization_id == organization_id)
                .order_by(RetrievalEvalCase.created_at.desc())
                .limit(limit)
            )
        )
        .scalars()
        .all()
    )
    return [
        {
            "id": row.id,
            "name": row.name,
            "query": row.query,
            "tags": list(row.tags or []),
        }
        for row in rows
    ]


async def dataset_catalog(session: AsyncSession, *, organization_id: int) -> dict[str, Any]:
    """创建实验的数据集目录：内置 golden + 本组织已保存检索评测用例。"""
    return {
        "golden": golden_dataset_metadata(),
        "retrieval_eval_cases": await list_retrieval_eval_cases(
            session, organization_id=organization_id
        ),
    }


async def _resolve_retrieval_eval_cases(
    session: AsyncSession, *, organization_id: int, case_ids: Sequence[str]
) -> list[dict[str, Any]]:
    unique_ids = list(dict.fromkeys(str(case_id) for case_id in case_ids if case_id))
    if not unique_ids:
        raise ValidationError("retrieval_eval 数据集至少需要一个 case_id", field="dataset")
    if len(unique_ids) > MAX_CASES:
        raise ValidationError(
            f"单次实验最多 {MAX_CASES} 条用例",
            field="dataset",
            expected=MAX_CASES,
            found=len(unique_ids),
        )
    rows = (
        (
            await session.execute(
                select(RetrievalEvalCase).where(
                    RetrievalEvalCase.organization_id == organization_id,
                    RetrievalEvalCase.id.in_(unique_ids),
                )
            )
        )
        .scalars()
        .all()
    )
    by_id = {row.id: row for row in rows}
    missing = [case_id for case_id in unique_ids if case_id not in by_id]
    if missing:
        # 跨组织/不存在一律同一文案，不泄露存在性。
        raise ValidationError(
            "部分检索评测用例不存在或不属于当前组织",
            field="dataset.case_ids",
            expected=len(unique_ids),
            found=len(unique_ids) - len(missing),
        )
    cases: list[dict[str, Any]] = []
    for case_id in unique_ids:
        row = by_id[case_id]
        cases.append(
            {
                "case_id": row.id,
                "question": row.query,
                "context": [],
                "gold_clauses": [],
                "expected_document_ids": [str(doc) for doc in (row.expected_document_ids or [])],
            }
        )
    return cases


def _normalize_custom_cases(raw_cases: Sequence[Any]) -> list[dict[str, Any]]:
    if not raw_cases:
        raise ValidationError("custom 数据集至少需要一条用例", field="dataset")
    if len(raw_cases) > MAX_CASES:
        raise ValidationError(
            f"单次实验最多 {MAX_CASES} 条用例",
            field="dataset",
            expected=MAX_CASES,
            found=len(raw_cases),
        )
    cases: list[dict[str, Any]] = []
    seen: set[str] = set()
    for index, entry in enumerate(raw_cases):
        if hasattr(entry, "model_dump"):
            entry = entry.model_dump()
        if not isinstance(entry, dict):
            raise ValidationError("评测用例必须是对象", field="dataset.cases")
        case_id = str(entry.get("case_id") or f"case-{index + 1}").strip()
        if not case_id or len(case_id) > MAX_CASE_ID_CHARS:
            raise ValidationError(
                f"case_id 不能超过 {MAX_CASE_ID_CHARS} 字符", field="dataset.cases.case_id"
            )
        # 与 MySQL *_ci 唯一键一致：按大小写不敏感口径预检重复。
        folded_case_id = case_id.casefold()
        if folded_case_id in seen:
            raise ValidationError(f"case_id 重复: {case_id!r}", field="dataset.cases.case_id")
        seen.add(folded_case_id)
        question = entry.get("question")
        if not isinstance(question, str) or not question.strip():
            raise ValidationError("question 不能为空", field="dataset.cases.question")
        if len(question) > 2000:
            raise ValidationError("question 不能超过 2000 字符", field="dataset.cases.question")
        raw_context = entry.get("context") or []
        if not isinstance(raw_context, list) or len(raw_context) > MAX_CONTEXT_ITEMS:
            raise ValidationError(
                f"context 最多 {MAX_CONTEXT_ITEMS} 条", field="dataset.cases.context"
            )
        context: list[dict[str, str]] = []
        for item in raw_context:
            if not isinstance(item, dict):
                raise ValidationError("context 条目必须是对象", field="dataset.cases.context")
            normalized_item: dict[str, str] = {}
            for key, value in item.items():
                if isinstance(value, (dict, list)):
                    raise ValidationError(
                        f"context 字段必须是字符串或数字: {key}", field="dataset.cases.context"
                    )
                normalized_item[str(key)] = "" if value is None else str(value)
            context.append(normalized_item)
        raw_gold = entry.get("gold_clauses") or []
        if not isinstance(raw_gold, list) or len(raw_gold) > MAX_GOLD_CLAUSES:
            raise ValidationError(
                f"gold_clauses 最多 {MAX_GOLD_CLAUSES} 条", field="dataset.cases.gold_clauses"
            )
        gold_clauses: list[str] = []
        for raw in raw_gold:
            normalized = normalize_clause_ref(raw) if isinstance(raw, str) else None
            if normalized is None:
                raise ValidationError(
                    f"无法解析的条款引用: {raw!r}（示例：第7条 / §2.3）",
                    field="dataset.cases.gold_clauses",
                )
            if normalized not in gold_clauses:
                gold_clauses.append(normalized)
        raw_expected = entry.get("expected_document_ids") or []
        if not isinstance(raw_expected, list) or len(raw_expected) > 50:
            raise ValidationError(
                "expected_document_ids 必须是数组且最多 50 条",
                field="dataset.cases.expected_document_ids",
            )
        cases.append(
            {
                "case_id": case_id,
                "question": question,
                "context": context,
                "gold_clauses": gold_clauses,
                "expected_document_ids": [str(doc) for doc in raw_expected if doc],
            }
        )
    return cases


async def resolve_dataset(
    session: AsyncSession, *, organization_id: int, dataset: Any
) -> dict[str, Any]:
    """把请求里的数据集选择解析成**固化快照**（运行期间不再读源表）。"""
    data = dataset.model_dump() if hasattr(dataset, "model_dump") else dict(dataset)
    kind = data.get("kind")
    if kind == "golden":
        limit = int(data.get("limit") or MAX_CASES)
        if not 1 <= limit <= MAX_CASES:
            raise ValidationError(f"limit 必须在 1..{MAX_CASES}", field="dataset.limit")
        cases = _golden_cases(limit)
        meta = golden_dataset_metadata()
        source = {
            "dataset_id": meta["dataset_id"],
            "version": meta["version"],
            "description": meta["description"],
        }
    elif kind == "retrieval_eval":
        cases = await _resolve_retrieval_eval_cases(
            session, organization_id=organization_id, case_ids=data.get("case_ids") or []
        )
        source = {"case_ids": [case["case_id"] for case in cases]}
    elif kind == "custom":
        cases = _normalize_custom_cases(data.get("cases") or [])
        source = {}
    else:
        raise ValidationError(f"未知数据集类型: {kind!r}", field="dataset.kind")
    snapshot = {"kind": kind, "source": source, "cases": cases}
    snapshot["case_count"] = len(cases)
    snapshot["dataset_hash"] = _sha256(_canonical_json(snapshot["cases"]))
    return snapshot


# ── 变体 / 模板快照 ────────────────────────────────────────────────────────


async def _load_visible_template(
    session: AsyncSession,
    *,
    organization_id: int,
    user_id: int,
    template_id: int,
    version: int | None,
) -> tuple[str, int, str]:
    """加载创建者可见的模板版本正文（系统模板或本组织组织/个人模板）。

    返回 ``(content, version, scope)``；scope 用于序列化时保护个人模板正文
    （仅创建者可见，其它组织管理员也不得读取快照）。
    """
    template = (
        await session.execute(select(PromptTemplate).where(PromptTemplate.id == template_id))
    ).scalar_one_or_none()
    if template is None:
        raise NotFoundError(
            "提示词模板不存在", resource="prompt_template", resource_id=str(template_id)
        )
    visible = (template.is_system and template.organization_id is None) or (
        template.organization_id == organization_id
        and (
            template.scope == "organization"
            or (template.scope == "personal" and template.creator_id == user_id)
        )
    )
    if not visible:
        raise NotFoundError(
            "提示词模板不存在", resource="prompt_template", resource_id=str(template_id)
        )
    scope = "system" if template.is_system else template.scope
    if version is not None:
        row = (
            await session.execute(
                select(PromptTemplateVersion).where(
                    PromptTemplateVersion.prompt_id == template.id,
                    PromptTemplateVersion.version == version,
                )
            )
        ).scalar_one_or_none()
        if row is None:
            raise ValidationError("提示词模板版本不存在", field="prompt_template_version")
        return row.content, row.version, scope
    return template.content, template.version, scope


def _normalize_params(params: Any) -> dict[str, Any]:
    if hasattr(params, "model_dump"):
        params = params.model_dump()
    if params is None:
        params = {}
    if not isinstance(params, dict):
        raise ValidationError("params 必须是对象", field="variants.params")
    allowed = {"temperature", "top_p", "max_tokens"}
    unknown = sorted(set(params) - allowed)
    if unknown:
        raise ValidationError(f"params 包含未知键: {unknown}", field="variants.params")
    merged = dict(DEFAULT_PARAMS)
    merged.update(params)
    temperature = merged["temperature"]
    if isinstance(temperature, bool) or not isinstance(temperature, (int, float)):
        raise ValidationError("temperature 必须是数值", field="variants.params.temperature")
    if not 0.0 <= float(temperature) <= 2.0:
        raise ValidationError("temperature 必须在 0..2", field="variants.params.temperature")
    top_p = merged["top_p"]
    if isinstance(top_p, bool) or not isinstance(top_p, (int, float)):
        raise ValidationError("top_p 必须是数值", field="variants.params.top_p")
    if not 0.0 <= float(top_p) <= 1.0:
        raise ValidationError("top_p 必须在 0..1", field="variants.params.top_p")
    max_tokens = merged["max_tokens"]
    if isinstance(max_tokens, bool) or not isinstance(max_tokens, int):
        raise ValidationError("max_tokens 必须是整数", field="variants.params.max_tokens")
    if not 1 <= max_tokens <= 8192:
        raise ValidationError("max_tokens 必须在 1..8192", field="variants.params.max_tokens")
    return {
        "temperature": float(temperature),
        "top_p": float(top_p),
        "max_tokens": int(max_tokens),
    }


# ── 创建 / 查询 ────────────────────────────────────────────────────────────


async def create_experiment(
    session: AsyncSession,
    *,
    organization_id: int,
    user_id: int,
    payload: Any,
) -> PromptExperiment:
    """创建实验 + 2–5 个不可变变体（同一事务）。"""
    name = str(getattr(payload, "name", "") or "").strip()
    if not name:
        raise ValidationError("实验名称不能为空", field="name")
    variants_raw = list(getattr(payload, "variants", []) or [])
    if not MIN_VARIANTS <= len(variants_raw) <= MAX_VARIANTS:
        raise ValidationError(
            f"变体数量必须在 {MIN_VARIANTS}–{MAX_VARIANTS} 之间",
            field="variants",
            expected=MAX_VARIANTS,
            found=len(variants_raw),
        )
    names: list[str] = []
    folded_names: set[str] = set()
    resolved_variants: list[dict[str, Any]] = []
    for raw in variants_raw:
        data = raw.model_dump() if hasattr(raw, "model_dump") else dict(raw)
        variant_name = str(data.get("name") or "").strip()
        if not variant_name or len(variant_name) > 100:
            raise ValidationError("变体名称不能为空且不超过 100 字符", field="variants.name")
        # MySQL 默认 *_ci 排序规则：按大小写不敏感口径预检，避免 DB 唯一键 500。
        folded = variant_name.casefold()
        if folded in folded_names:
            raise ValidationError("变体名称不能重复", field="variants.name")
        folded_names.add(folded)
        names.append(variant_name)
        model = str(data.get("model") or "").strip()
        if not model or len(model) > 128:
            raise ValidationError("model 不能为空且不超过 128 字符", field="variants.model")
        prompt_text = data.get("prompt")
        template_id = data.get("prompt_template_id")
        template_version = data.get("prompt_template_version")
        if bool(prompt_text) == bool(template_id):
            raise ValidationError(
                "prompt 与 prompt_template_id 必须二选一", field="variants.prompt"
            )
        if prompt_text is not None:
            prompt_text = str(prompt_text)
            if not prompt_text.strip() or len(prompt_text) > MAX_PROMPT_CHARS:
                raise ValidationError(
                    f"prompt 不能为空且不超过 {MAX_PROMPT_CHARS} 字符", field="variants.prompt"
                )
            snapshot_version = None
            template_scope = "inline"
        else:
            prompt_text, snapshot_version, template_scope = await _load_visible_template(
                session,
                organization_id=organization_id,
                user_id=user_id,
                template_id=int(template_id),
                version=int(template_version) if template_version is not None else None,
            )
            if not prompt_text.strip() or len(prompt_text) > MAX_PROMPT_CHARS:
                raise ValidationError(
                    f"模板正文不能为空且不超过 {MAX_PROMPT_CHARS} 字符",
                    field="variants.prompt",
                )
            template_id = int(template_id)
        resolved_variants.append(
            {
                "name": variant_name,
                "prompt_text": prompt_text,
                "prompt_template_id": template_id,
                "prompt_template_version": snapshot_version,
                "prompt_template_scope": template_scope,
                "model": model,
                "params": _normalize_params(data.get("params")),
            }
        )
    snapshot = await resolve_dataset(
        session, organization_id=organization_id, dataset=payload.dataset
    )
    experiment = PromptExperiment(
        id=str(uuid.uuid4()),
        organization_id=organization_id,
        name=name,
        description=getattr(payload, "description", None),
        dataset_json=snapshot,
        dataset_hash=snapshot["dataset_hash"],
        dataset_case_count=snapshot["case_count"],
        status="draft",
        created_by=user_id,
    )
    session.add(experiment)
    await session.flush()
    for data in resolved_variants:
        session.add(
            PromptVariant(
                id=str(uuid.uuid4()),
                experiment_id=experiment.id,
                organization_id=organization_id,
                name=data["name"],
                prompt_text=data["prompt_text"],
                prompt_template_id=data["prompt_template_id"],
                prompt_template_version=data["prompt_template_version"],
                prompt_template_scope=data["prompt_template_scope"],
                model=data["model"],
                params=data["params"],
                created_by=user_id,
            )
        )
    await session.commit()
    await session.refresh(experiment)
    return experiment


def _read_conditions(
    *, organization_id: int, viewer_user_id: int | None, viewer_is_admin: bool
) -> list[Any]:
    conditions: list[Any] = [PromptExperiment.organization_id == organization_id]
    if not viewer_is_admin:
        conditions.append(PromptExperiment.created_by == viewer_user_id)
    return conditions


async def get_experiment(
    session: AsyncSession,
    *,
    organization_id: int,
    experiment_id: str,
    viewer_user_id: int | None = None,
    viewer_is_admin: bool = True,
) -> PromptExperiment:
    row = (
        await session.execute(
            select(PromptExperiment).where(
                PromptExperiment.id == experiment_id,
                *_read_conditions(
                    organization_id=organization_id,
                    viewer_user_id=viewer_user_id,
                    viewer_is_admin=viewer_is_admin,
                ),
            )
        )
    ).scalar_one_or_none()
    if row is None:
        raise NotFoundError("实验不存在", resource="prompt_experiment", resource_id=experiment_id)
    return row


async def get_experiment_for_admin(
    session: AsyncSession, *, organization_id: int, experiment_id: str
) -> PromptExperiment:
    """写路径加载：只做组织隔离（管理员权限由端点层校验）。"""
    return await get_experiment(
        session,
        organization_id=organization_id,
        experiment_id=experiment_id,
        viewer_user_id=None,
        viewer_is_admin=True,
    )


async def _variant_run_counts(
    session: AsyncSession, experiment_ids: Sequence[str]
) -> dict[str, dict[str, int]]:
    """一次分组查询返回每个实验的变体数 / 运行计数（列表 P95 关键路径）。"""
    counts: dict[str, dict[str, int]] = {
        experiment_id: {"variant_count": 0, "total": 0, "running": 0, "completed": 0, "failed": 0}
        for experiment_id in experiment_ids
    }
    if not experiment_ids:
        return counts
    variant_rows = (
        await session.execute(
            select(PromptVariant.experiment_id, func.count(PromptVariant.id))
            .where(PromptVariant.experiment_id.in_(list(experiment_ids)))
            .group_by(PromptVariant.experiment_id)
        )
    ).all()
    for experiment_id, value in variant_rows:
        counts[str(experiment_id)]["variant_count"] = int(value or 0)
    run_rows = (
        await session.execute(
            select(PromptVariant.experiment_id, PromptVariantRun.status, func.count())
            .join(PromptVariant, PromptVariant.id == PromptVariantRun.variant_id)
            .where(PromptVariant.experiment_id.in_(list(experiment_ids)))
            .group_by(PromptVariant.experiment_id, PromptVariantRun.status)
        )
    ).all()
    for experiment_id, status, value in run_rows:
        bucket = counts[str(experiment_id)]
        amount = int(value or 0)
        bucket["total"] += amount
        if status in bucket:
            bucket[status] = amount
    return counts


def experiment_summary_dict(
    row: PromptExperiment, counts: dict[str, int] | None = None
) -> dict[str, Any]:
    counts = counts or {}
    return {
        "id": row.id,
        "organization_id": row.organization_id,
        "name": row.name,
        "description": row.description,
        "status": row.status,
        "dataset_kind": (row.dataset_json or {}).get("kind"),
        "dataset_case_count": int(row.dataset_case_count or 0),
        "dataset_hash": row.dataset_hash,
        "variant_count": int(counts.get("variant_count", 0)),
        "run_counts": {
            "total": int(counts.get("total", 0)),
            "running": int(counts.get("running", 0)),
            "completed": int(counts.get("completed", 0)),
            "failed": int(counts.get("failed", 0)),
        },
        "created_by": row.created_by,
        "created_at": row.created_at.isoformat() if row.created_at else None,
        "updated_at": row.updated_at.isoformat() if row.updated_at else None,
        "started_at": row.started_at.isoformat() if row.started_at else None,
        "completed_at": row.completed_at.isoformat() if row.completed_at else None,
        "archived_at": row.archived_at.isoformat() if row.archived_at else None,
    }


async def list_experiments(
    session: AsyncSession,
    *,
    organization_id: int,
    viewer_user_id: int | None = None,
    viewer_is_admin: bool = True,
    status: str | None = None,
    page: int = 1,
    page_size: int = 20,
) -> dict[str, Any]:
    conditions = _read_conditions(
        organization_id=organization_id,
        viewer_user_id=viewer_user_id,
        viewer_is_admin=viewer_is_admin,
    )
    if status not in (None, "all"):
        if status not in EXPERIMENT_STATUSES:
            raise ValidationError(f"未知实验状态: {status!r}", field="status")
        conditions.append(PromptExperiment.status == status)
    total = int(
        (await session.execute(select(func.count(PromptExperiment.id)).where(*conditions))).scalar()
        or 0
    )
    rows = (
        (
            await session.execute(
                select(PromptExperiment)
                .where(*conditions)
                .order_by(PromptExperiment.created_at.desc(), PromptExperiment.id.desc())
                .offset((page - 1) * page_size)
                .limit(page_size)
            )
        )
        .scalars()
        .all()
    )
    counts = await _variant_run_counts(session, [row.id for row in rows])
    return {
        "items": [experiment_summary_dict(row, counts.get(row.id)) for row in rows],
        "total": total,
        "page": page,
        "page_size": page_size,
    }


# ── 评分聚合 / 序列化 ──────────────────────────────────────────────────────


def _score_sections(score: Any) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    score = score if isinstance(score, dict) else {}
    clause = score.get("clause_hit")
    auto = score.get("auto")
    manual = score.get("manual")
    return (
        clause if isinstance(clause, dict) else {},
        auto if isinstance(auto, dict) else {},
        manual if isinstance(manual, dict) else {},
    )


AUTO_METRICS = ("faithfulness", "relevancy", "context_precision")


def _manual_score(score: Any) -> int | None:
    _, _, manual = _score_sections(score)
    value = manual.get("score")
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value if 1 <= value <= 5 else None


def _float_or_none(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return round(float(value), 4)


def run_to_dict(
    run: PromptVariantRun, *, variant_name: str | None = None, case_question: str | None = None
) -> dict[str, Any]:
    clause, auto, manual = _score_sections(run.score_json)
    return {
        "id": run.id,
        "organization_id": run.organization_id,
        "variant_id": run.variant_id,
        "variant_name": variant_name,
        "case_id": run.case_id,
        "case_index": int(run.case_index or 0),
        "case_question": case_question,
        "status": run.status,
        "answer": run.answer,
        "citations": run.citations if isinstance(run.citations, list) else [],
        "latency_ms": int(run.latency_ms) if run.latency_ms is not None else None,
        "tokens_in": int(run.tokens_in) if run.tokens_in is not None else None,
        "tokens_out": int(run.tokens_out) if run.tokens_out is not None else None,
        "cost_usd": round(float(run.cost_usd), 6) if run.cost_usd is not None else None,
        "score_json": run.score_json if isinstance(run.score_json, dict) else None,
        "manual_score": _manual_score(run.score_json),
        "clause_hit": clause.get("hit") if isinstance(clause.get("hit"), bool) else None,
        "auto_metrics": {metric: _float_or_none(auto.get(metric)) for metric in AUTO_METRICS},
        "error_code": run.error_code,
        "created_at": run.created_at.isoformat() if run.created_at else None,
        "completed_at": run.completed_at.isoformat() if run.completed_at else None,
    }


def _variant_metrics(
    variant: PromptVariant,
    runs: Sequence[PromptVariantRun],
    *,
    include_prompt_text: bool = True,
) -> dict[str, Any]:
    completed = [run for run in runs if run.status == RUN_STATUS_COMPLETED]
    failed = [run for run in runs if run.status == RUN_STATUS_FAILED]
    running = [run for run in runs if run.status == RUN_STATUS_RUNNING]
    latency_values = [int(run.latency_ms) for run in completed if run.latency_ms is not None]
    tokens_in_total = sum(int(run.tokens_in or 0) for run in completed)
    tokens_out_total = sum(int(run.tokens_out or 0) for run in completed)
    cost_total = sum(float(run.cost_usd or 0) for run in completed)
    manual_values = [
        value for value in (_manual_score(run.score_json) for run in completed) if value is not None
    ]
    clause_values = [
        bool((_score_sections(run.score_json)[0] or {}).get("hit"))
        for run in completed
        if isinstance((_score_sections(run.score_json)[0] or {}).get("hit"), bool)
    ]
    metric_sums = {metric: 0.0 for metric in AUTO_METRICS}
    metric_counts = {metric: 0 for metric in AUTO_METRICS}
    for run in completed:
        _, auto, _ = _score_sections(run.score_json)
        for metric in AUTO_METRICS:
            value = _float_or_none(auto.get(metric))
            if value is not None:
                metric_sums[metric] += value
                metric_counts[metric] += 1
    error_codes: dict[str, int] = {}
    for run in failed:
        code = run.error_code or "UNKNOWN"
        error_codes[code] = error_codes.get(code, 0) + 1
    return {
        "id": variant.id,
        "name": variant.name,
        "model": variant.model,
        "params": variant.params if isinstance(variant.params, dict) else {},
        # 个人模板正文只对实验创建者可见；其它组织管理员读快照时脱敏。
        "prompt_text": variant.prompt_text if include_prompt_text else None,
        "prompt_template_id": variant.prompt_template_id,
        "prompt_template_version": variant.prompt_template_version,
        "prompt_template_scope": variant.prompt_template_scope,
        "run_counts": {
            "total": len(runs),
            "running": len(running),
            "completed": len(completed),
            "failed": len(failed),
        },
        "latency_ms_avg": (
            round(sum(latency_values) / len(latency_values), 1) if latency_values else None
        ),
        "tokens_in_total": tokens_in_total,
        "tokens_out_total": tokens_out_total,
        "cost_usd_total": round(cost_total, 6),
        "cost_usd_avg": round(cost_total / len(completed), 6) if completed else None,
        "manual_score_avg": (
            round(sum(manual_values) / len(manual_values), 2) if manual_values else None
        ),
        "manual_scored": len(manual_values),
        "clause_hit_rate": (
            round(sum(1 for hit in clause_values if hit) / len(clause_values), 4)
            if clause_values
            else None
        ),
        "clause_evaluated": len(clause_values),
        "metrics": {
            metric: (
                round(metric_sums[metric] / metric_counts[metric], 4)
                if metric_counts[metric]
                else None
            )
            for metric in AUTO_METRICS
        },
        "error_codes": error_codes,
    }


async def experiment_detail(
    session: AsyncSession,
    *,
    organization_id: int,
    experiment_id: str,
    viewer_user_id: int | None = None,
    viewer_is_admin: bool = True,
) -> dict[str, Any]:
    experiment = await get_experiment(
        session,
        organization_id=organization_id,
        experiment_id=experiment_id,
        viewer_user_id=viewer_user_id,
        viewer_is_admin=viewer_is_admin,
    )
    variants = (
        (
            await session.execute(
                select(PromptVariant)
                .where(PromptVariant.experiment_id == experiment.id)
                .order_by(PromptVariant.created_at, PromptVariant.name)
            )
        )
        .scalars()
        .all()
    )
    run_conditions: list[Any] = [PromptVariantRun.organization_id == organization_id]
    if variants:
        run_conditions.append(PromptVariantRun.variant_id.in_([variant.id for variant in variants]))
        runs = (
            (await session.execute(select(PromptVariantRun).where(*run_conditions))).scalars().all()
        )
    else:
        runs = []
    runs_by_variant: dict[str, list[PromptVariantRun]] = {variant.id: [] for variant in variants}
    for run in runs:
        runs_by_variant.setdefault(run.variant_id, []).append(run)
    dataset = experiment.dataset_json if isinstance(experiment.dataset_json, dict) else {}
    counts = await _variant_run_counts(session, [experiment.id])
    data = experiment_summary_dict(experiment, counts.get(experiment.id))
    data.update(
        {
            "dataset": {
                "kind": dataset.get("kind"),
                "case_count": int(experiment.dataset_case_count or 0),
                "dataset_hash": experiment.dataset_hash,
                "case_ids": [
                    case.get("case_id")
                    for case in dataset.get("cases", [])
                    if isinstance(case, dict)
                ],
            },
            "variants": [
                _variant_metrics(
                    variant,
                    runs_by_variant.get(variant.id, []),
                    include_prompt_text=(
                        viewer_user_id is not None
                        and int(viewer_user_id) == int(experiment.created_by)
                    )
                    or variant.prompt_template_scope != "personal",
                )
                for variant in variants
            ],
        }
    )
    data["variant_count"] = len(variants)
    data["run_counts"] = {
        "total": len(runs),
        "running": sum(1 for run in runs if run.status == RUN_STATUS_RUNNING),
        "completed": sum(1 for run in runs if run.status == RUN_STATUS_COMPLETED),
        "failed": sum(1 for run in runs if run.status == RUN_STATUS_FAILED),
    }
    return data


async def experiment_progress(
    session: AsyncSession,
    *,
    organization_id: int,
    experiment_id: str,
    viewer_user_id: int | None = None,
    viewer_is_admin: bool = True,
) -> dict[str, Any]:
    """轻量进度（批次七十七）：只做状态 + 分组计数，不加载 runs/指标。

    前端轮询该端点（5–10s、隐藏页暂停），只有状态转终态时才拉完整
    detail/compare/runs，避免每 3s 重复两个 ≤500-run 的重读。
    """
    experiment = await get_experiment(
        session,
        organization_id=organization_id,
        experiment_id=experiment_id,
        viewer_user_id=viewer_user_id,
        viewer_is_admin=viewer_is_admin,
    )
    counts = (await _variant_run_counts(session, [experiment.id])).get(experiment.id, {})
    return {
        "id": experiment.id,
        "status": experiment.status,
        "variant_count": int(counts.get("variant_count") or 0),
        "run_counts": {
            "total": int(counts.get("total") or 0),
            "running": int(counts.get("running") or 0),
            "completed": int(counts.get("completed") or 0),
            "failed": int(counts.get("failed") or 0),
        },
        "updated_at": (experiment.updated_at.isoformat() if experiment.updated_at else None),
    }


async def list_runs(
    session: AsyncSession,
    *,
    organization_id: int,
    experiment_id: str,
    viewer_user_id: int | None = None,
    viewer_is_admin: bool = True,
    variant_id: str | None = None,
    status: str | None = None,
    page: int = 1,
    page_size: int = 20,
) -> dict[str, Any]:
    experiment = await get_experiment(
        session,
        organization_id=organization_id,
        experiment_id=experiment_id,
        viewer_user_id=viewer_user_id,
        viewer_is_admin=viewer_is_admin,
    )
    conditions: list[Any] = [
        PromptVariantRun.organization_id == organization_id,
        PromptVariant.experiment_id == experiment.id,
    ]
    if variant_id is not None:
        conditions.append(PromptVariantRun.variant_id == variant_id)
    if status not in (None, "all"):
        if status not in ("running", "completed", "failed"):
            raise ValidationError(f"未知运行状态: {status!r}", field="status")
        conditions.append(PromptVariantRun.status == status)
    total = int(
        (
            await session.execute(
                select(func.count(PromptVariantRun.id))
                .join(PromptVariant, PromptVariant.id == PromptVariantRun.variant_id)
                .where(*conditions)
            )
        ).scalar()
        or 0
    )
    rows = (
        await session.execute(
            select(PromptVariantRun, PromptVariant.name)
            .join(PromptVariant, PromptVariant.id == PromptVariantRun.variant_id)
            .where(*conditions)
            .order_by(
                PromptVariant.created_at,
                PromptVariantRun.case_index,
                PromptVariantRun.case_id,
            )
            .offset((page - 1) * page_size)
            .limit(page_size)
        )
    ).all()
    dataset = experiment.dataset_json if isinstance(experiment.dataset_json, dict) else {}
    questions = {
        case.get("case_id"): case.get("question")
        for case in dataset.get("cases", [])
        if isinstance(case, dict)
    }
    return {
        "items": [
            run_to_dict(run, variant_name=name, case_question=questions.get(run.case_id))
            for run, name in rows
        ],
        "total": total,
        "page": page,
        "page_size": page_size,
    }


async def compare_experiment(
    session: AsyncSession,
    *,
    organization_id: int,
    experiment_id: str,
    viewer_user_id: int | None = None,
    viewer_is_admin: bool = True,
) -> dict[str, Any]:
    detail = await experiment_detail(
        session,
        organization_id=organization_id,
        experiment_id=experiment_id,
        viewer_user_id=viewer_user_id,
        viewer_is_admin=viewer_is_admin,
    )
    return {
        "experiment": {
            "id": detail["id"],
            "name": detail["name"],
            "status": detail["status"],
            "dataset_kind": detail["dataset_kind"],
            "dataset_case_count": detail["dataset_case_count"],
            "run_counts": detail["run_counts"],
        },
        "variants": detail["variants"],
    }


# ── 运行（后台执行核心）────────────────────────────────────────────────────


def _build_messages(variant: PromptVariant, case: dict[str, Any]) -> list[dict[str, str]]:
    question = str(case.get("question") or "")
    context = case.get("context") or []
    if context:
        blocks: list[str] = []
        for index, item in enumerate(context, start=1):
            label = (
                item.get("title")
                or item.get("doc_id")
                or item.get("document_id")
                or item.get("chunk_id")
                or f"资料{index}"
            )
            text = item.get("text") or item.get("content") or ""
            blocks.append(f"[{index}] {label}\n{text}")
        question = f"{question}\n\n参考资料：\n" + "\n\n".join(blocks)
    return [
        {"role": "system", "content": variant.prompt_text},
        {"role": "user", "content": question},
    ]


def _build_citations(case: dict[str, Any]) -> list[dict[str, Any]]:
    citations: list[dict[str, Any]] = []
    for index, item in enumerate(case.get("context") or [], start=1):
        citation: dict[str, Any] = {"index": index}
        for key in ("doc_id", "document_id", "chunk_id", "id", "title"):
            value = item.get(key)
            if value not in (None, ""):
                citation[key] = str(value)[:200]
        citations.append(citation)
    return citations


def _completion_parts(completion: Any) -> tuple[str, int, int]:
    """从 OpenAI 兼容响应中提取答案与 token；缺字段按 0 处理（不猜）。"""
    if isinstance(completion, dict):
        choices = completion.get("choices")
        usage = completion.get("usage")
    else:
        choices = getattr(completion, "choices", None)
        usage = getattr(completion, "usage", None)
    if not choices:
        return "", 0, 0
    first = choices[0]
    if isinstance(first, dict):
        message = first.get("message")
    else:
        message = getattr(first, "message", None)
    if isinstance(message, dict):
        content = message.get("content")
    else:
        content = getattr(message, "content", None)
    answer = content if isinstance(content, str) else ""
    if isinstance(usage, dict):
        tokens_in = usage.get("prompt_tokens", 0)
        tokens_out = usage.get("completion_tokens", 0)
    else:
        tokens_in = getattr(usage, "prompt_tokens", 0) if usage is not None else 0
        tokens_out = getattr(usage, "completion_tokens", 0) if usage is not None else 0
    if isinstance(tokens_in, bool) or not isinstance(tokens_in, int):
        tokens_in = 0
    if isinstance(tokens_out, bool) or not isinstance(tokens_out, int):
        tokens_out = 0
    return answer, max(0, tokens_in), max(0, tokens_out)


def _estimate_cost(model: str, tokens_in: int, tokens_out: int) -> float:
    """复用 token_usage 端点的配置化费率（默认值与配置化前一致）。"""
    try:
        from app.api.v1.endpoints.token_usage import _estimate_cost as estimator

        return float(estimator(model, tokens_in, tokens_out))
    except Exception:  # noqa: BLE001 - 成本估算失败不阻断运行
        return 0.0


async def _default_record_usage(
    *,
    user_id: int,
    organization_id: int,
    model: str,
    tokens_in: int,
    tokens_out: int,
    prompt_version: str | None,
) -> None:
    """旁路写入组织用量事实源；失败只 warning（不影响运行结果）。"""
    try:
        from app.api.v1.endpoints.token_usage import record_token_usage

        await record_token_usage(
            db=None,  # type: ignore[arg-type] - record_token_usage 使用独立 session
            user_id=user_id,
            organization_id=organization_id,
            model=model,
            source="prompt_playground",
            input_tokens=tokens_in,
            output_tokens=tokens_out,
            feature="prompt_playground",
            prompt_version=prompt_version,
        )
    except Exception:  # noqa: BLE001 - 记账旁路
        logger.warning("Prompt Playground token 记账失败（不影响运行结果）")


def _clause_hit(case: dict[str, Any], answer: str) -> dict[str, Any] | None:
    gold = {
        normalized
        for normalized in (normalize_clause_ref(raw) for raw in case.get("gold_clauses") or [])
        if normalized
    }
    if not gold:
        return None
    mentions = clause_mentions(answer)
    matched = sorted(gold & mentions)
    return {"hit": bool(matched), "gold": sorted(gold), "matched": matched}


async def claim_run(
    session: AsyncSession, *, organization_id: int, experiment_id: str
) -> tuple[PromptExperiment, int]:
    """条件认领一次运行（draft/completed → running）；返回实验与待跑条目数估计。"""
    experiment = await get_experiment_for_admin(
        session, organization_id=organization_id, experiment_id=experiment_id
    )
    now = _now()
    run_token = str(uuid.uuid4())
    result = await session.execute(
        update(PromptExperiment)
        .where(
            PromptExperiment.id == experiment.id,
            PromptExperiment.organization_id == organization_id,
            PromptExperiment.status.in_(("draft", "completed")),
        )
        .values(
            status="running",
            started_at=now,
            completed_at=None,
            updated_at=now,
            run_owner=f"{socket.gethostname()}:{os.getpid()}"[:128],
            run_token=run_token,
            heartbeat_at=now,
        )
    )
    if result.rowcount != 1:
        await session.rollback()
        raise ConflictError(
            "实验正在运行或已归档，不能重复启动", error_code="EXPERIMENT_NOT_RUNNABLE"
        )
    await session.commit()
    await session.refresh(experiment)
    variants = (
        (
            await session.execute(
                select(PromptVariant).where(PromptVariant.experiment_id == experiment.id)
            )
        )
        .scalars()
        .all()
    )
    variant_ids = [variant.id for variant in variants]
    completed_count = 0
    if variant_ids:
        completed_count = int(
            (
                await session.execute(
                    select(func.count(PromptVariantRun.id)).where(
                        PromptVariantRun.organization_id == organization_id,
                        PromptVariantRun.variant_id.in_(variant_ids),
                        PromptVariantRun.status == RUN_STATUS_COMPLETED,
                    )
                )
            ).scalar()
            or 0
        )
    scheduled = max(0, len(variants) * int(experiment.dataset_case_count or 0) - completed_count)
    return experiment, scheduled


async def _run_is_current(
    session: AsyncSession, *, organization_id: int, experiment_id: str, run_token: str
) -> bool:
    """租约围栏：当前行仍是 running 且 token 匹配（reset/他副本接管即失效）。"""
    row = (
        await session.execute(
            select(PromptExperiment.status, PromptExperiment.run_token).where(
                PromptExperiment.id == experiment_id,
                PromptExperiment.organization_id == organization_id,
            )
        )
    ).one_or_none()
    return bool(row is not None and row[0] == "running" and row[1] == run_token)


async def _finalize_if_done(
    session: AsyncSession,
    *,
    organization_id: int,
    experiment_id: str,
    run_token: str,
) -> bool:
    running = int(
        (
            await session.execute(
                select(func.count(PromptVariantRun.id))
                .join(PromptVariant, PromptVariant.id == PromptVariantRun.variant_id)
                .where(
                    PromptVariantRun.organization_id == organization_id,
                    PromptVariant.experiment_id == experiment_id,
                    PromptVariantRun.status == RUN_STATUS_RUNNING,
                )
            )
        ).scalar()
        or 0
    )
    if running:
        return False
    now = _now()
    # 条件 UPDATE：reset/归档/新租约在 gather 期间发生时，旧执行者不得把
    # 状态改回 completed（rowcount=0 即已失去所有权）。
    result = await session.execute(
        update(PromptExperiment)
        .where(
            PromptExperiment.id == experiment_id,
            PromptExperiment.organization_id == organization_id,
            PromptExperiment.status == "running",
            PromptExperiment.run_token == run_token,
        )
        .values(
            status="completed",
            completed_at=now,
            updated_at=now,
            run_token=None,
            heartbeat_at=None,
        )
    )
    await session.commit()
    return int(result.rowcount or 0) == 1


async def _mark_running_rows_failed(
    session: AsyncSession, *, organization_id: int, experiment_id: str, error_code: str
) -> int:
    variant_ids = (
        (
            await session.execute(
                select(PromptVariant.id).where(PromptVariant.experiment_id == experiment_id)
            )
        )
        .scalars()
        .all()
    )
    if not variant_ids:
        return 0
    result = await session.execute(
        update(PromptVariantRun)
        .where(
            PromptVariantRun.organization_id == organization_id,
            PromptVariantRun.variant_id.in_(list(variant_ids)),
            PromptVariantRun.status == RUN_STATUS_RUNNING,
        )
        .values(status=RUN_STATUS_FAILED, error_code=error_code, completed_at=_now())
    )
    return int(result.rowcount or 0)


async def _reset_lease_if_token(
    session: AsyncSession,
    *,
    organization_id: int,
    experiment_id: str,
    expected_run_token: str,
) -> bool:
    """条件复位：只清掉**观察到的那个**租约，避免误杀更新的租约。

    场景：reset 读出 token A；执行者完成（status=completed/token NULL）后
    管理员又启动了一次（status=running/token B）。不带 token 的 UPDATE 会把
    B 也复位成 draft。这里把 A 固定进 WHERE，行数不符即视为并发冲突。
    """
    result = await session.execute(
        update(PromptExperiment)
        .where(
            PromptExperiment.id == experiment_id,
            PromptExperiment.organization_id == organization_id,
            PromptExperiment.status == "running",
            PromptExperiment.run_token == expected_run_token,
        )
        .values(
            status="draft",
            run_token=None,
            heartbeat_at=None,
            updated_at=_now(),
        )
    )
    return int(result.rowcount or 0) == 1


async def reset_experiment(
    session: AsyncSession, *, organization_id: int, experiment_id: str
) -> PromptExperiment:
    """对账复位：running → draft，遗留 running 行如实标 failed(INTERRUPTED)。

    先按**观察到的 run_token** 条件 UPDATE 把租约置空（旧执行者立即失去写权；
    更新的租约不会被误杀），再标记遗留 running 行；行数不符视为并发冲突。
    """
    experiment = await get_experiment_for_admin(
        session, organization_id=organization_id, experiment_id=experiment_id
    )
    observed_token = experiment.run_token
    if experiment.status != "running" or not observed_token:
        raise ConflictError("只有运行中的实验可以复位", error_code="EXPERIMENT_NOT_RUNNING")
    if not await _reset_lease_if_token(
        session,
        organization_id=organization_id,
        experiment_id=experiment.id,
        expected_run_token=observed_token,
    ):
        await session.rollback()
        raise ConflictError("实验租约已变化，请刷新后重试", error_code="EXPERIMENT_LEASE_CHANGED")
    await _mark_running_rows_failed(
        session,
        organization_id=organization_id,
        experiment_id=experiment.id,
        error_code=ERROR_INTERRUPTED,
    )
    await session.commit()
    await session.refresh(experiment)
    return experiment


async def reconcile_interrupted_experiments(
    session_factory: Callable[[], Any], *, limit: int = 50
) -> int:
    """启动对账：只回收心跳超龄的 running 实验（多副本下不误杀活租约）。"""
    recovered = 0
    cutoff = _now().timestamp() - STALE_HEARTBEAT_SECONDS
    cutoff_dt = datetime.fromtimestamp(cutoff, tz=UTC)
    async with session_factory() as session:
        rows = (
            (
                await session.execute(
                    select(PromptExperiment)
                    .where(
                        PromptExperiment.status == "running",
                        or_(
                            PromptExperiment.heartbeat_at.is_(None),
                            PromptExperiment.heartbeat_at < cutoff_dt,
                        ),
                    )
                    .order_by(PromptExperiment.heartbeat_at, PromptExperiment.created_at)
                    .limit(limit)
                )
            )
            .scalars()
            .all()
        )
        for experiment in rows:
            try:
                await reset_experiment(
                    session,
                    organization_id=experiment.organization_id,
                    experiment_id=experiment.id,
                )
                recovered += 1
            except ConflictError:
                await session.rollback()
            except Exception:  # noqa: BLE001 - 单条对账失败不阻断其它实验
                await session.rollback()
                logger.warning("Prompt Playground 实验对账失败（单条跳过）")
    return recovered


async def _fail_owned_run(
    session: AsyncSession,
    *,
    organization_id: int,
    experiment_id: str,
    run_token: str,
) -> None:
    """持有租约时把本次执行的 running 行如实标失败并复位为 draft。

    先条件 UPDATE 实验行拿到 E 锁（与 reset 相同的 E→R 锁序），再标记行。
    旧 token 不匹配时整段回滚，绝不覆盖 reset/新租约。
    """
    fence = await session.execute(
        update(PromptExperiment)
        .where(
            PromptExperiment.id == experiment_id,
            PromptExperiment.organization_id == organization_id,
            PromptExperiment.status == "running",
            PromptExperiment.run_token == run_token,
        )
        .values(
            status="draft",
            run_token=None,
            heartbeat_at=None,
            updated_at=_now(),
        )
    )
    if int(fence.rowcount or 0) == 1:
        await _mark_running_rows_failed(
            session,
            organization_id=organization_id,
            experiment_id=experiment_id,
            error_code=ERROR_INTERRUPTED,
        )
        await session.commit()
    else:
        await session.rollback()


async def execute_experiment(
    session_factory: Callable[[], Any],
    *,
    organization_id: int,
    experiment_id: str,
    llm_completer: Callable[[list[dict[str, str]], str, dict[str, Any]], Awaitable[Any]],
    timeout_seconds: float = CALL_TIMEOUT_SECONDS,
    max_concurrency: int = MAX_CONCURRENCY,
    run_token: str | None = None,
    quota_check: Callable[[], Awaitable[None]] | None = None,
    record_usage: Callable[..., Awaitable[None]] | None = None,
) -> None:
    """执行一次已认领的实验（后台任务入口）。

    评审修复后的语义：

    - **租约围栏**：``run_token`` 来自条件认领；心跳任务周期性续期；每批结果
      落库与终局都先校验 token，reset/归档/他副本接管后旧执行者立即停止写入。
    - **增量落库**：每完成 ``PERSIST_BATCH_SIZE`` 条就提交一次，崩溃最多丢失
      一批，进度可查；已完成行不会重跑。
    - **失败隔离**：每条调用由安全包装隔离；超时/异常只落该行失败码。
    - **预算闸门**：每次 LLM 调用前用**独立 session** 检查组织月度配额，
      避免 REPEATABLE READ 快照看不到本运行已产生的用量；超限后停止发起新调用。
    """
    default_quota = quota_check is None
    usage_recorder = record_usage or _default_record_usage
    session = session_factory()
    heartbeat_stop = asyncio.Event()
    heartbeat_task: asyncio.Task | None = None
    try:
        experiment = (
            await session.execute(
                select(PromptExperiment).where(
                    PromptExperiment.id == experiment_id,
                    PromptExperiment.organization_id == organization_id,
                )
            )
        ).scalar_one_or_none()
        if experiment is None or experiment.status != "running":
            return
        token = run_token or experiment.run_token
        if not token or experiment.run_token != token:
            # 认领凭据不匹配 = 已失去所有权，绝不写入。
            return
        variants = (
            (
                await session.execute(
                    select(PromptVariant)
                    .where(PromptVariant.experiment_id == experiment.id)
                    .order_by(PromptVariant.created_at, PromptVariant.name)
                )
            )
            .scalars()
            .all()
        )
        dataset = experiment.dataset_json if isinstance(experiment.dataset_json, dict) else {}
        cases = [case for case in dataset.get("cases", []) if isinstance(case, dict)]
        if not variants or not cases:
            await _finalize_if_done(
                session,
                organization_id=organization_id,
                experiment_id=experiment_id,
                run_token=token,
            )
            return
        existing = (
            (
                await session.execute(
                    select(PromptVariantRun).where(
                        PromptVariantRun.organization_id == organization_id,
                        PromptVariantRun.variant_id.in_([variant.id for variant in variants]),
                    )
                )
            )
            .scalars()
            .all()
        )
        existing_by_key = {(run.variant_id, run.case_id): run for run in existing}
        target_cases = {str(case.get("case_id")): case for case in cases}
        # 预建 running 行的写入必须与 reset/归档互斥：先持有实验行锁（E→R
        # 锁序），再插/改行并提交。否则 reset 已标 failed 的行可能被旧执行者
        # 覆盖回 running，或 reset 后凭空插入新的 running 行。
        lease = await session.execute(
            select(PromptExperiment.id)
            .where(
                PromptExperiment.id == experiment_id,
                PromptExperiment.organization_id == organization_id,
                PromptExperiment.status == "running",
                PromptExperiment.run_token == token,
            )
            .with_for_update()
        )
        if lease.first() is None:
            await session.rollback()
            return
        pending: list[tuple[PromptVariant, dict[str, Any], PromptVariantRun]] = []
        for variant in variants:
            for index, case in enumerate(cases):
                case_id = str(case.get("case_id"))
                run = existing_by_key.get((variant.id, case_id))
                if run is not None and run.status == RUN_STATUS_COMPLETED:
                    continue
                if run is None:
                    run = PromptVariantRun(
                        id=str(uuid.uuid4()),
                        organization_id=organization_id,
                        variant_id=variant.id,
                        case_id=case_id,
                        case_index=index,
                        status=RUN_STATUS_RUNNING,
                    )
                    session.add(run)
                else:
                    # 重试失败行：清空旧结果/评分，绝不把旧答案混进新一次执行。
                    run.status = RUN_STATUS_RUNNING
                    run.answer = None
                    run.citations = None
                    run.latency_ms = None
                    run.tokens_in = None
                    run.tokens_out = None
                    run.cost_usd = None
                    run.score_json = None
                    run.error_code = None
                    run.completed_at = None
                pending.append((variant, target_cases[case_id], run))
        await session.commit()

        async def _fresh_quota() -> None:
            from app.services.organization_settings_service import (
                organization_settings_service as settings_service,
            )

            # 批次六十七：预算快照命中时零 DB 查询；未命中才开短会话刷新。
            # 每次调用不再做 settings SELECT + 月度 SUM + 告警键查询。
            await settings_service.ensure_monthly_quota_cached(session_factory, organization_id)

        quota = quota_check or _fresh_quota

        async def _heartbeat_loop() -> None:
            while not heartbeat_stop.is_set():
                try:
                    await asyncio.wait_for(
                        heartbeat_stop.wait(), timeout=HEARTBEAT_INTERVAL_SECONDS
                    )
                    return
                except TimeoutError:
                    pass
                try:
                    async with session_factory() as heartbeat_session:
                        result = await heartbeat_session.execute(
                            update(PromptExperiment)
                            .where(
                                PromptExperiment.id == experiment_id,
                                PromptExperiment.organization_id == organization_id,
                                PromptExperiment.status == "running",
                                PromptExperiment.run_token == token,
                            )
                            .values(heartbeat_at=_now())
                        )
                        await heartbeat_session.commit()
                        if int(result.rowcount or 0) != 1:
                            return
                except Exception:  # noqa: BLE001 - 心跳失败不终止运行
                    logger.warning("Prompt Playground 心跳更新失败（continue）")

        heartbeat_task = asyncio.create_task(_heartbeat_loop())
        stop_event = asyncio.Event()
        # 批次六十七：不再持有全局 gate_lock 串行化闸门。预算检查走进程内
        # 快照（未命中时服务内部按组织加锁），并发槽位可同时评估；v1 本就
        # 不预扣，允许短暂并发超限。stop_event 仍保证首个超限后停止调度。
        semaphore = asyncio.Semaphore(max(1, int(max_concurrency)))
        run_owner_id = int(experiment.created_by)

        async def run_one(
            variant: PromptVariant, case: dict[str, Any], run: PromptVariantRun
        ) -> dict[str, Any]:
            async with semaphore:
                # 预算闸门紧贴 LLM 调用：拿到执行槽后再检查，超限后等待中的
                # 条目直接记 BUDGET_EXCEEDED，不触达模型、不做无限重试。
                if stop_event.is_set():
                    return {"run": run, "error_code": ERROR_BUDGET_SKIPPED}
                try:
                    await quota()
                except QuotaExceededError as exc:
                    stop_event.set()
                    return {
                        "run": run,
                        "error_code": getattr(exc, "error_code", "ORG_TOKEN_QUOTA_EXCEEDED"),
                    }
                started = time.monotonic()
                try:
                    completion = await asyncio.wait_for(
                        llm_completer(
                            _build_messages(variant, case),
                            variant.model,
                            dict(variant.params or {}),
                        ),
                        timeout=max(0.01, float(timeout_seconds)),
                    )
                except TimeoutError:
                    return {
                        "run": run,
                        "error_code": ERROR_LLM_TIMEOUT,
                        "latency_ms": int((time.monotonic() - started) * 1000),
                    }
                except QuotaExceededError as exc:  # 防御：调用层自报预算
                    stop_event.set()
                    return {
                        "run": run,
                        "error_code": getattr(exc, "error_code", "ORG_TOKEN_QUOTA_EXCEEDED"),
                    }
                except Exception as exc:  # noqa: BLE001 - 单条失败隔离
                    # 只记录异常类型名，绝不记录可能含 prompt/答案的上游文本。
                    logger.warning("Prompt Playground 模型调用失败: %s", type(exc).__name__)
                    return {
                        "run": run,
                        "error_code": ERROR_LLM,
                        "latency_ms": int((time.monotonic() - started) * 1000),
                    }
                latency_ms = int((time.monotonic() - started) * 1000)
                answer, tokens_in, tokens_out = _completion_parts(completion)
                try:
                    await usage_recorder(
                        user_id=run_owner_id,
                        organization_id=organization_id,
                        model=variant.model,
                        tokens_in=tokens_in,
                        tokens_out=tokens_out,
                        prompt_version=f"playground-{variant.id[:8]}",
                    )
                except Exception:  # noqa: BLE001 - 记账旁路
                    logger.warning("Prompt Playground token 记账失败（不影响运行结果）")
                if not answer.strip():
                    return {
                        "run": run,
                        "error_code": ERROR_EMPTY_ANSWER,
                        "latency_ms": latency_ms,
                        "tokens_in": tokens_in,
                        "tokens_out": tokens_out,
                    }
                cost = _estimate_cost(variant.model, tokens_in, tokens_out)
                return {
                    "run": run,
                    "status": RUN_STATUS_COMPLETED,
                    "answer": answer,
                    "citations": _build_citations(case),
                    "latency_ms": latency_ms,
                    "tokens_in": tokens_in,
                    "tokens_out": tokens_out,
                    "cost_usd": cost,
                    "score_json": (
                        {"clause_hit": hit}
                        if (hit := _clause_hit(case, answer)) is not None
                        else None
                    ),
                }

        async def safe_run_one(
            variant: PromptVariant, case: dict[str, Any], run: PromptVariantRun
        ) -> dict[str, Any]:
            try:
                return await run_one(variant, case, run)
            except Exception as exc:  # noqa: BLE001 - 单条异常不得终止整批
                logger.warning("Prompt Playground 运行条目异常: %s", type(exc).__name__)
                return {"run": run, "error_code": ERROR_LLM}

        def _result_values(result: dict[str, Any]) -> dict[str, Any]:
            error_code = result.get("error_code")
            values: dict[str, Any] = {
                "completed_at": _now(),
                "latency_ms": result.get("latency_ms"),
                "tokens_in": result.get("tokens_in"),
                "tokens_out": result.get("tokens_out"),
            }
            if error_code is None:
                values.update(
                    {
                        "status": RUN_STATUS_COMPLETED,
                        "answer": result.get("answer"),
                        "citations": result.get("citations"),
                        "cost_usd": result.get("cost_usd"),
                        "score_json": result.get("score_json"),
                        "error_code": None,
                    }
                )
            else:
                values.update(
                    {
                        "status": RUN_STATUS_FAILED,
                        "answer": None,
                        "citations": None,
                        "cost_usd": None,
                        "score_json": None,
                        "error_code": error_code,
                    }
                )
            return values

        async def _persist_batch(batch: list[dict[str, Any]]) -> bool:
            """租约围栏 + 条件 UPDATE：reset 后旧执行者既写不了实验也写不了行。

            先对实验行做锁定读（与 reset 的 E→R 锁序一致）；拿不到租约则整批
            回滚，不写入任何结果。
            """
            lease = await session.execute(
                select(PromptExperiment.id)
                .where(
                    PromptExperiment.id == experiment_id,
                    PromptExperiment.organization_id == organization_id,
                    PromptExperiment.status == "running",
                    PromptExperiment.run_token == token,
                )
                .with_for_update()
            )
            if lease.first() is None:
                await session.rollback()
                return False
            for result in batch:
                await session.execute(
                    update(PromptVariantRun)
                    .where(
                        PromptVariantRun.id == result["run"].id,
                        PromptVariantRun.organization_id == organization_id,
                        PromptVariantRun.status == RUN_STATUS_RUNNING,
                    )
                    .values(**_result_values(result))
                )
            await session.commit()
            return True

        tasks = [
            asyncio.create_task(safe_run_one(variant, case, run)) for variant, case, run in pending
        ]
        batch: list[dict[str, Any]] = []
        try:
            for future in asyncio.as_completed(tasks):
                batch.append(await future)
                if len(batch) >= PERSIST_BATCH_SIZE:
                    # 租约围栏由 _persist_batch 的锁定读承担：reset/归档/他副本
                    # 接管后整批拒绝写入。
                    if not await _persist_batch(batch):
                        for task in tasks:
                            task.cancel()
                        await asyncio.gather(*tasks, return_exceptions=True)
                        return
                    batch = []
            if batch:
                if not await _persist_batch(batch):
                    return
                batch = []
        except Exception:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            raise
        await _finalize_if_done(
            session,
            organization_id=organization_id,
            experiment_id=experiment_id,
            run_token=token,
        )
    except asyncio.CancelledError:
        # 进程关停/任务取消：先取消未完成的子调用，再尽力按租约对账，
        # 避免遗留永久 running 行或孤儿模型调用。
        logger.warning("Prompt Playground 运行被取消，尝试按租约对账")
        try:
            pending_tasks = list(locals().get("tasks") or [])
            for pending in pending_tasks:
                pending.cancel()
            if pending_tasks:
                await asyncio.gather(*pending_tasks, return_exceptions=True)
            await session.rollback()
            cancel_token = run_token or (
                experiment.run_token if "experiment" in locals() and experiment else None
            )
            if cancel_token:
                await _fail_owned_run(
                    session,
                    organization_id=organization_id,
                    experiment_id=experiment_id,
                    run_token=cancel_token,
                )
        except BaseException:  # noqa: BLE001 - 取消清理不得吞掉 CancelledError
            logger.warning("Prompt Playground 取消后的租约对账失败")
        raise
    except Exception as exc:  # noqa: BLE001 - 后台任务不得抛出进程外
        logger.error("Prompt Playground 运行异常: %s", type(exc).__name__)
        try:
            await session.rollback()
            # 只在仍持有租约时把本次运行的 running 行如实标失败（旧 token
            # 写不得覆盖 reset/新租约的状态）。_fail_owned_run 使用 E→R 锁序。
            reset_token = run_token or (
                experiment.run_token if "experiment" in locals() and experiment else None
            )
            if reset_token:
                await _fail_owned_run(
                    session,
                    organization_id=organization_id,
                    experiment_id=experiment_id,
                    run_token=reset_token,
                )
        except Exception:  # noqa: BLE001 - 对账失败只保留日志
            logger.error("Prompt Playground 运行异常后的对账失败")
    finally:
        heartbeat_stop.set()
        if heartbeat_task is not None:
            try:
                await heartbeat_task
            except Exception:  # noqa: BLE001 - 心跳任务收尾
                pass
        await session.close()


async def _default_quota_check(session: AsyncSession, organization_id: int) -> None:
    from app.services.organization_settings_service import organization_settings_service

    await organization_settings_service.ensure_monthly_quota(session, organization_id)


# ── 人工 / 自动评分 ────────────────────────────────────────────────────────


async def score_run_manually(
    session: AsyncSession,
    *,
    organization_id: int,
    experiment_id: str,
    run_id: str,
    score: int,
    note: str | None,
    user_id: int,
) -> PromptVariantRun:
    # E→R 锁序：先锁实验行（归档/重置互斥），再锁运行行；合并 score_json
    # 必须在锁内读取最新值，避免与并发自动评分互相覆盖。
    experiment = (
        await session.execute(
            select(PromptExperiment)
            .where(
                PromptExperiment.id == experiment_id,
                PromptExperiment.organization_id == organization_id,
            )
            .with_for_update()
        )
    ).scalar_one_or_none()
    if experiment is None:
        raise NotFoundError("实验不存在", resource="prompt_experiment", resource_id=experiment_id)
    if experiment.status == "archived":
        raise ConflictError("已归档实验不可评分", error_code="EXPERIMENT_ARCHIVED")
    run = (
        await session.execute(
            select(PromptVariantRun)
            .join(PromptVariant, PromptVariant.id == PromptVariantRun.variant_id)
            .where(
                PromptVariantRun.id == run_id,
                PromptVariantRun.organization_id == organization_id,
                PromptVariant.experiment_id == experiment.id,
            )
            .with_for_update()
        )
    ).scalar_one_or_none()
    if run is None:
        raise NotFoundError("运行结果不存在", resource="prompt_variant_run", resource_id=run_id)
    if run.status != RUN_STATUS_COMPLETED or not run.answer:
        raise ConflictError("只有已完成的运行结果可以人工评分", error_code="RUN_NOT_SCORABLE")
    if isinstance(score, bool) or not isinstance(score, int) or not 1 <= score <= 5:
        raise ValidationError("score 必须是 1–5 的整数", field="score")
    if note is not None and (not isinstance(note, str) or len(note) > 300):
        raise ValidationError("note 不能超过 300 字符", field="note")
    payload = dict(run.score_json) if isinstance(run.score_json, dict) else {}
    payload["manual"] = {
        "score": int(score),
        "by": int(user_id),
        "at": _now().isoformat(),
        "note": note,
    }
    run.score_json = payload
    await session.commit()
    await session.refresh(run)
    return run


async def auto_score_experiment(
    session: AsyncSession,
    *,
    organization_id: int,
    experiment_id: str,
    run_ids: Sequence[str],
    limit: int,
    evaluator: Any,
    judge_model: str,
    quota_check: Callable[[AsyncSession], Awaitable[None]] | None = None,
    record_usage: Callable[..., Awaitable[None]] | None = None,
) -> dict[str, Any]:
    """用既有 RAGEvaluator 对已完成答案做三维连续分（复用评分核心）。

    只对快照里带 context 的 completed 行评分；无 context 跳过（不伪造 0 分）。
    评委失败/契约违规只记失败计数，不写任何分数；预算超限在**每次**调用前
    检查，超限立即停止并抛出 429（已评分结果已逐条提交）。
    """
    from app.exceptions import ExternalServiceError
    from app.rag.errors import EvalJudgeContractError, EvalJudgeUnavailableError
    from app.services.answer_quality_eval_service import evaluate_single

    experiment = await get_experiment_for_admin(
        session, organization_id=organization_id, experiment_id=experiment_id
    )
    if experiment.status == "archived":
        raise ConflictError("已归档实验不可评分", error_code="EXPERIMENT_ARCHIVED")
    dataset = experiment.dataset_json if isinstance(experiment.dataset_json, dict) else {}
    cases = {
        str(case.get("case_id")): case
        for case in dataset.get("cases", [])
        if isinstance(case, dict)
    }
    conditions: list[Any] = [
        PromptVariantRun.organization_id == organization_id,
        PromptVariantRun.status == RUN_STATUS_COMPLETED,
    ]
    if run_ids:
        conditions.append(PromptVariantRun.id.in_(list(run_ids)))
    # 候选多取一些再按「有 context」过滤：若前 N 条都无 context，默认调用
    # 仍能扫到后面的可评分行（而不是永远返回 scored=0）。
    fetch_limit = min(200, max(int(limit), int(limit) * 5))
    candidates = (
        (
            await session.execute(
                select(PromptVariantRun)
                .join(PromptVariant, PromptVariant.id == PromptVariantRun.variant_id)
                .where(*conditions, PromptVariant.experiment_id == experiment.id)
                .order_by(PromptVariantRun.created_at)
                .limit(fetch_limit)
            )
        )
        .scalars()
        .all()
    )
    quota = quota_check or (
        lambda s: _default_quota_check(s, organization_id)  # noqa: E731
    )
    usage_recorder = record_usage or _default_record_usage
    recorded_usage: dict[str, tuple[int, int]] = {}

    async def _drain_usage() -> None:
        """把评委累计 usage 的**增量**写入组织用量事实源（失败只 warning）。"""
        usage = getattr(evaluator, "usage_by_model", None)
        if not isinstance(usage, dict):
            return
        for model, counts in usage.items():
            if not isinstance(model, str) or not model:
                continue
            try:
                tokens_in, tokens_out = counts
            except (TypeError, ValueError):
                continue
            if type(tokens_in) is not int or type(tokens_out) is not int:
                continue
            previous_in, previous_out = recorded_usage.get(model, (0, 0))
            delta_in = max(0, tokens_in - previous_in)
            delta_out = max(0, tokens_out - previous_out)
            recorded_usage[model] = (tokens_in, tokens_out)
            if delta_in <= 0 and delta_out <= 0:
                continue
            try:
                await usage_recorder(
                    user_id=experiment.created_by,
                    organization_id=organization_id,
                    model=model,
                    tokens_in=delta_in,
                    tokens_out=delta_out,
                    prompt_version="answer-quality-judge",
                )
            except Exception:  # noqa: BLE001 - 记账旁路
                logger.warning("Prompt Playground 评委 usage 记账失败（continue）")

    scored = 0
    skipped_no_context = 0
    failed = 0
    attempts = 0
    error_codes: dict[str, int] = {}
    deadline = time.monotonic() + AUTO_SCORE_TOTAL_TIMEOUT_SECONDS
    try:
        for run in candidates:
            if attempts >= int(limit):
                break
            if time.monotonic() > deadline:
                error_codes["AUTO_SCORE_TIMEOUT"] = 1
                break
            case = cases.get(run.case_id)
            if not run.answer or case is None or not (case.get("context") or []):
                skipped_no_context += 1
                continue
            attempts += 1
            await quota(session)
            # 关闭读事务，让下一次闸门能看到此前已提交的本批用量
            # （MySQL REPEATABLE READ 下同一事务会固定快照）。
            await session.commit()
            try:
                result = await asyncio.wait_for(
                    evaluate_single(
                        evaluator,
                        question=str(case.get("question") or ""),
                        answer=run.answer,
                        context=list(case.get("context") or []),
                    ),
                    timeout=AUTO_SCORE_ITEM_TIMEOUT_SECONDS,
                )
            except TimeoutError:
                failed += 1
                error_codes["JUDGE_TIMEOUT"] = error_codes.get("JUDGE_TIMEOUT", 0) + 1
                await _drain_usage()
                continue
            except EvalJudgeContractError:
                failed += 1
                # 失败不写分数；只记录固定机器码计数供 UI 解释。
                error_codes["JUDGE_CONTRACT_VIOLATION"] = (
                    error_codes.get("JUDGE_CONTRACT_VIOLATION", 0) + 1
                )
                await _drain_usage()
                continue
            except EvalJudgeUnavailableError:
                failed += 1
                error_codes["JUDGE_UNAVAILABLE"] = error_codes.get("JUDGE_UNAVAILABLE", 0) + 1
                await _drain_usage()
                continue
            except Exception as exc:  # noqa: BLE001 - 单条失败隔离
                logger.warning("Prompt Playground 自动评分失败: %s", type(exc).__name__)
                failed += 1
                error_codes["JUDGE_ERROR"] = error_codes.get("JUDGE_ERROR", 0) + 1
                await _drain_usage()
                continue
            await _drain_usage()
            # E→R 锁序 + 重新读取最新 score_json：人工评分可能在本条评委调用
            # 期间提交，整列覆盖会丢失；同时再次确认实验未被归档。
            exp_status = (
                await session.execute(
                    select(PromptExperiment.status)
                    .where(
                        PromptExperiment.id == experiment.id,
                        PromptExperiment.organization_id == organization_id,
                    )
                    .with_for_update()
                )
            ).scalar_one_or_none()
            if exp_status is None:
                await session.rollback()
                break
            if exp_status == "archived":
                await session.rollback()
                error_codes["EXPERIMENT_ARCHIVED"] = error_codes.get("EXPERIMENT_ARCHIVED", 0) + 1
                break
            fresh = (
                await session.execute(
                    select(PromptVariantRun.score_json)
                    .where(
                        PromptVariantRun.id == run.id,
                        PromptVariantRun.organization_id == organization_id,
                        PromptVariantRun.status == RUN_STATUS_COMPLETED,
                    )
                    .with_for_update()
                )
            ).first()
            if fresh is None:
                await session.rollback()
                failed += 1
                error_codes["SCORE_TARGET_CHANGED"] = error_codes.get("SCORE_TARGET_CHANGED", 0) + 1
                continue
            payload = dict(fresh[0]) if isinstance(fresh[0], dict) else {}
            payload["auto"] = {
                metric: _float_or_none(result.get(metric)) for metric in AUTO_METRICS
            }
            payload["auto"]["judge_model"] = judge_model
            payload["auto"]["at"] = _now().isoformat()
            try:
                await session.execute(
                    update(PromptVariantRun)
                    .where(
                        PromptVariantRun.id == run.id,
                        PromptVariantRun.organization_id == organization_id,
                        PromptVariantRun.status == RUN_STATUS_COMPLETED,
                    )
                    .values(score_json=payload)
                )
                await session.commit()
                scored += 1
            except Exception:  # noqa: BLE001 - 单条提交失败不丢整批
                await session.rollback()
                failed += 1
                error_codes["SCORE_COMMIT_FAILED"] = error_codes.get("SCORE_COMMIT_FAILED", 0) + 1
                logger.warning("Prompt Playground 自动评分提交失败（单条跳过）")
    finally:
        await _drain_usage()
    if failed and not scored and error_codes.get("JUDGE_UNAVAILABLE"):
        raise ExternalServiceError(
            "答案质量评委不可用，本次自动评分未产生分数",
            error_code="JUDGE_UNAVAILABLE",
        )
    return {
        "scored": scored,
        "skipped_no_context": skipped_no_context,
        "failed": failed,
        "error_codes": error_codes,
    }


# ── 提升为组织 PromptTemplate（新版本，不覆盖历史）──────────────────────────


async def _unique_template_name(session: AsyncSession, *, organization_id: int, base: str) -> str:
    base = (base or "Prompt Playground")[:100]
    candidate = base
    suffix = 2
    while (
        await session.execute(
            select(PromptTemplate.id).where(
                PromptTemplate.organization_id == organization_id,
                PromptTemplate.name == candidate,
            )
        )
    ).first() is not None:
        tail = f" ({suffix})"
        candidate = f"{base[: max(1, 100 - len(tail))]}{tail}"
        suffix += 1
    return candidate


async def _promotion_result(
    session: AsyncSession, promotion: PromptExperimentPromotion
) -> dict[str, Any]:
    template = (
        await session.get(PromptTemplate, promotion.template_id)
        if promotion.template_id is not None
        else None
    )
    return {
        "template_id": promotion.template_id,
        "template_name": template.name if template else None,
        "version": promotion.version,
        "created_new_template": bool(promotion.created_new_template),
        "idempotent": True,
    }


async def _resolve_promotion_conflict(
    session: AsyncSession, *, experiment_id: str, variant_id: str
) -> dict[str, Any] | None:
    """唯一台账冲突后回读已提交的提升记录（并发第二请求按幂等成功返回）。"""
    await session.rollback()
    promotion = (
        await session.execute(
            select(PromptExperimentPromotion)
            .where(
                PromptExperimentPromotion.experiment_id == experiment_id,
                PromptExperimentPromotion.variant_id == variant_id,
            )
            .limit(1)
        )
    ).scalar_one_or_none()
    if promotion is None:
        return None
    return await _promotion_result(session, promotion)


async def promote_variant(
    session: AsyncSession,
    *,
    organization_id: int,
    experiment_id: str,
    variant_id: str,
    user_id: int,
) -> dict[str, Any]:
    """把选中变体提升为组织 PromptTemplate 的新版本（幂等、不覆盖历史）。"""
    # 先锁实验行：同一实验的并发提升串行化（MySQL）；SQLite 无行锁，
    # 由下方 (experiment_id, variant_id) 唯一提升台账兜底。
    experiment = (
        await session.execute(
            select(PromptExperiment)
            .where(
                PromptExperiment.id == experiment_id,
                PromptExperiment.organization_id == organization_id,
            )
            .with_for_update()
        )
    ).scalar_one_or_none()
    if experiment is None:
        raise NotFoundError("实验不存在", resource="prompt_experiment", resource_id=experiment_id)
    if experiment.status != "completed":
        raise ConflictError("只有已完成的实验可以提升", error_code="EXPERIMENT_NOT_COMPLETED")
    variant = (
        await session.execute(
            select(PromptVariant).where(
                PromptVariant.id == variant_id,
                PromptVariant.experiment_id == experiment.id,
                PromptVariant.organization_id == organization_id,
            )
        )
    ).scalar_one_or_none()
    if variant is None:
        raise NotFoundError("变体不存在", resource="prompt_variant", resource_id=variant_id)
    # 提交失败会 rollback 并过期所有 ORM 属性；except 里只能用普通字符串。
    experiment_pk = experiment.id
    variant_pk = variant.id
    if (
        variant.prompt_template_scope == "personal"
        and int(variant.created_by) != int(user_id)
        and int(experiment.created_by) != int(user_id)
    ):
        # 个人模板正文只属于创建者：其它组织管理员即使能读实验，也不得借
        # 「提升」把正文复制到组织模板后读取。
        raise AuthorizationError("个人模板变体仅创建者可提升")
    # 锁内再查幂等台账：并发第二请求在实验行锁释放后就能看到已提交的台账。
    promotion = (
        await session.execute(
            select(PromptExperimentPromotion)
            .where(
                PromptExperimentPromotion.experiment_id == experiment.id,
                PromptExperimentPromotion.variant_id == variant.id,
            )
            .limit(1)
        )
    ).scalar_one_or_none()
    if promotion is not None:
        return await _promotion_result(session, promotion)
    marker = f"{PROMOTE_NOTE_PREFIX}:{experiment.id}:{variant.id}"
    # 兼容本迁移前的历史提升行：limit(1) 防止历史重复 marker 触发
    # MultipleResultsFound 500（台账是此后的唯一真源）。
    existing_version = (
        (
            await session.execute(
                select(PromptTemplateVersion)
                .join(PromptTemplate, PromptTemplate.id == PromptTemplateVersion.prompt_id)
                .where(
                    PromptTemplate.organization_id == organization_id,
                    PromptTemplateVersion.change_note == marker,
                )
                .order_by(PromptTemplateVersion.created_at, PromptTemplateVersion.id)
                .limit(1)
            )
        )
        .scalars()
        .first()
    )
    if existing_version is not None:
        template = await session.get(PromptTemplate, existing_version.prompt_id)
        return {
            "template_id": existing_version.prompt_id,
            "template_name": template.name if template else None,
            "version": existing_version.version,
            "created_new_template": False,
            "idempotent": True,
        }
    source: PromptTemplate | None = None
    if variant.prompt_template_id is not None:
        # 行锁串行化并发提升/编辑（SQLite 忽略 FOR UPDATE，MySQL 生效）。
        source = (
            await session.execute(
                select(PromptTemplate)
                .where(PromptTemplate.id == variant.prompt_template_id)
                .with_for_update()
            )
        ).scalar_one_or_none()
        is_org_owned = (
            source is not None
            and not source.is_system
            and source.organization_id == organization_id
            and source.scope == "organization"
        )
        if not is_org_owned:
            source = None
        elif source.is_active:
            # 已激活模板即线上配置：提升不得静默改内容；改为新建组织草稿模板，
            # 由管理员显式激活（与新建分支同一策略）。
            source = None
    if source is not None:
        template = source
        current_version = int(template.version or 1)
        max_recorded = int(
            (
                await session.execute(
                    select(func.max(PromptTemplateVersion.version)).where(
                        PromptTemplateVersion.prompt_id == template.id
                    )
                )
            ).scalar()
            or 0
        )
        # 版本号必须追加在历史最大版本之后：回滚只移动指针，当前指针可能
        # 小于已记录的最大版本；按「指针 + 1」会复用已存在的版本号。
        new_version = max(current_version, max_recorded) + 1
        # 既有编辑路径在「内容只在主表、未写入历史」时可能留下未固化内容；
        # 提升前先把它固化为一个版本行，保证任何历史内容都可回滚。
        current_recorded = (
            await session.execute(
                select(PromptTemplateVersion.id).where(
                    PromptTemplateVersion.prompt_id == template.id,
                    PromptTemplateVersion.version == current_version,
                    PromptTemplateVersion.content == template.content,
                )
            )
        ).first() is not None
        if not current_recorded:
            session.add(
                PromptTemplateVersion(
                    prompt_id=template.id,
                    version=new_version,
                    name=template.name,
                    content=template.content,
                    description=template.description,
                    change_note=f"{PROMOTE_NOTE_PREFIX}:snapshot:{experiment.id}",
                    creator_id=user_id,
                )
            )
            new_version += 1
        template.content = variant.prompt_text
        template.version = new_version
        template.updated_at = _now()
        session.add(
            PromptTemplateVersion(
                prompt_id=template.id,
                version=new_version,
                name=template.name,
                content=variant.prompt_text,
                description=template.description,
                change_note=marker,
                creator_id=user_id,
            )
        )
        session.add(
            PromptExperimentPromotion(
                id=str(uuid.uuid4()),
                organization_id=organization_id,
                experiment_id=experiment.id,
                variant_id=variant.id,
                template_id=template.id,
                version=new_version,
                created_new_template=False,
                created_by=user_id,
            )
        )
        try:
            await session.commit()
        except IntegrityError as exc:
            await session.rollback()
            resolved = await _resolve_promotion_conflict(
                session, experiment_id=experiment_pk, variant_id=variant_pk
            )
            if resolved is not None:
                return resolved
            raise ConflictError(
                "提升发生并发冲突，请刷新后重试", error_code="PROMOTE_CONFLICT"
            ) from exc
        await session.refresh(template)
        return {
            "template_id": template.id,
            "template_name": template.name,
            "version": new_version,
            "created_new_template": False,
            "idempotent": False,
        }
    name = await _unique_template_name(
        session,
        organization_id=organization_id,
        base=f"{experiment.name} · {variant.name}",
    )
    template = PromptTemplate(
        name=name,
        content=variant.prompt_text,
        description=f"由 Prompt Playground 实验《{experiment.name}》变体《{variant.name}》提升",
        is_active=False,
        is_system=False,
        scope="organization",
        organization_id=organization_id,
        category="general",
        version=1,
        creator_id=user_id,
    )
    session.add(template)
    await session.flush()
    session.add(
        PromptTemplateVersion(
            prompt_id=template.id,
            version=1,
            name=name,
            content=variant.prompt_text,
            description=template.description,
            change_note=marker,
            creator_id=user_id,
        )
    )
    session.add(
        PromptExperimentPromotion(
            id=str(uuid.uuid4()),
            organization_id=organization_id,
            experiment_id=experiment.id,
            variant_id=variant.id,
            template_id=template.id,
            version=1,
            created_new_template=True,
            created_by=user_id,
        )
    )
    try:
        await session.commit()
    except IntegrityError as exc:
        await session.rollback()
        resolved = await _resolve_promotion_conflict(
            session, experiment_id=experiment_pk, variant_id=variant_pk
        )
        if resolved is not None:
            return resolved
        raise ConflictError(
            "提升发生并发冲突，请刷新后重试", error_code="PROMOTE_CONFLICT"
        ) from exc
    await session.refresh(template)
    return {
        "template_id": template.id,
        "template_name": template.name,
        "version": 1,
        "created_new_template": True,
        "idempotent": False,
    }


# ── 归档 / CSV 导出 ────────────────────────────────────────────────────────


async def archive_experiment(
    session: AsyncSession, *, organization_id: int, experiment_id: str, user_id: int
) -> PromptExperiment:
    experiment = await get_experiment_for_admin(
        session, organization_id=organization_id, experiment_id=experiment_id
    )
    if experiment.status == "archived":
        raise ConflictError("实验已归档", error_code="EXPERIMENT_ARCHIVED")
    now = _now()
    result = await session.execute(
        update(PromptExperiment)
        .where(
            PromptExperiment.id == experiment.id,
            PromptExperiment.organization_id == organization_id,
            PromptExperiment.status.in_(("draft", "completed")),
        )
        .values(
            status="archived",
            archived_at=now,
            archived_by=user_id,
            updated_at=now,
            run_token=None,
            heartbeat_at=None,
        )
    )
    if result.rowcount != 1:
        await session.rollback()
        raise ConflictError("运行中的实验不能归档", error_code="EXPERIMENT_RUNNING")
    await session.commit()
    await session.refresh(experiment)
    return experiment


def _csv_cell(value: Any) -> str:
    """CSV 单元格：None → 空；防公式注入（Excel 公式前缀）。"""
    if value is None:
        return ""
    text = str(value)
    if text and text[0] in ("=", "+", "-", "@", "\t", "\r"):
        text = "'" + text
    return text


EXPORT_COLUMNS = (
    "experiment_id",
    "experiment_name",
    "variant_id",
    "variant_name",
    "model",
    "case_id",
    "status",
    "latency_ms",
    "tokens_in",
    "tokens_out",
    "cost_usd",
    "clause_hit",
    "manual_score",
    "faithfulness",
    "relevancy",
    "context_precision",
    "error_code",
)
"""CSV 列：只有结构化元数据/指标；**不含 prompt、答案、密钥或上下文正文**。"""


async def experiment_csv(
    session: AsyncSession,
    *,
    organization_id: int,
    experiment_id: str,
    viewer_user_id: int | None = None,
    viewer_is_admin: bool = True,
) -> tuple[PromptExperiment, str]:
    experiment = await get_experiment(
        session,
        organization_id=organization_id,
        experiment_id=experiment_id,
        viewer_user_id=viewer_user_id,
        viewer_is_admin=viewer_is_admin,
    )
    rows = (
        await session.execute(
            select(PromptVariantRun, PromptVariant)
            .join(PromptVariant, PromptVariant.id == PromptVariantRun.variant_id)
            .where(
                PromptVariantRun.organization_id == organization_id,
                PromptVariant.experiment_id == experiment.id,
            )
            .order_by(PromptVariant.created_at, PromptVariantRun.case_index)
        )
    ).all()
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(EXPORT_COLUMNS)
    for run, variant in rows:
        clause, auto, _ = _score_sections(run.score_json)
        writer.writerow(
            [
                _csv_cell(experiment.id),
                _csv_cell(experiment.name),
                _csv_cell(variant.id),
                _csv_cell(variant.name),
                _csv_cell(variant.model),
                _csv_cell(run.case_id),
                _csv_cell(run.status),
                _csv_cell(run.latency_ms),
                _csv_cell(run.tokens_in),
                _csv_cell(run.tokens_out),
                _csv_cell(round(float(run.cost_usd), 6) if run.cost_usd is not None else None),
                _csv_cell(clause.get("hit") if isinstance(clause.get("hit"), bool) else None),
                _csv_cell(_manual_score(run.score_json)),
                _csv_cell(_float_or_none(auto.get("faithfulness"))),
                _csv_cell(_float_or_none(auto.get("relevancy"))),
                _csv_cell(_float_or_none(auto.get("context_precision"))),
                _csv_cell(run.error_code),
            ]
        )
    return experiment, buffer.getvalue()

"""Prompt Playground API（批次六十三）：实验/变体/运行/评分/对比/导出/提升。

权限（显式策略）：
- 读：组织成员可读**自己创建**的实验（列表/详情/运行行/对比/导出）；
  组织管理员可读本组织全部实验。跨组织一律 404（不回显存在性）。
- 写（创建/运行/reset/归档/人工评分/自动评分/提升）：仅组织管理员。
- 所有端点在 ``require_organization`` 解析出的组织内工作；API Key scope
  与既有评测端点同口径（读 ``knowledge:read``、写 ``knowledge:write``）。

运行模型：``POST /run`` 先做预算预检（超限 → 429）并条件认领
（draft/completed → running），随后进程内后台任务执行；请求立即返回 202，
前端轮询实验详情查看进度。逐条失败隔离、单次超时、每次调用前预算闸门，
预算超限后不再发起新调用（未执行条目记 ``BUDGET_EXCEEDED``，无无限重试）。

持久性边界（批次八十二明示）：后台运行是**进程内 asyncio 任务**，不进入
Agent Runtime 队列；进程重启/崩溃会丢失未完成的运行。运行响应显式携带
``durability``（``execution="in_process"``、``restart_safe=false``、
``recovery_endpoint=.../reset``）；``/reset`` 会把遗留 running 行标记为
failed(INTERRUPTED)，需要重跑请重新发起 ``/run``。

隐私：prompt/答案不写日志；审计只记 org/user/实验/变体/模板/版本与计数；
CSV 只导出结构化指标（不含 prompt/答案/密钥）。
"""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any, Callable

from fastapi import APIRouter, Depends, Query, Request, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import AsyncSessionLocal, get_db
from app.core.security import (
    get_current_user,
    is_org_admin,
    permission_required,
    require_organization,
    require_scope,
)
from app.exceptions import (
    AppError,
    AuthorizationError,
    ServiceUnavailableError,
)
from app.models.rbac import PermissionType
from app.models.user import User
from app.rag import evaluator as rag_evaluator
from app.schemas.prompt_playground import (
    AutoScoreRequest,
    ExperimentCreate,
    ManualScoreRequest,
    PromoteRequest,
)
from app.services import prompt_playground_service as playground_service
from app.services.audit_service import audit_service
from app.services.llm_settings_service import LLMResolution, resolve_for_user
from app.services.organization_settings_service import organization_settings_service

router = APIRouter()
logger = logging.getLogger(__name__)

_READ_DEPS = [
    Depends(require_scope("knowledge:read")),
    Depends(permission_required([PermissionType.SEARCH_KNOWLEDGE_BASE])),
]
_WRITE_DEPS = [
    Depends(require_scope("knowledge:write")),
    Depends(permission_required([PermissionType.SEARCH_KNOWLEDGE_BASE])),
]

# 持有后台任务引用，避免 asyncio 在任务完成前将其回收（同 local_processing）。
_background_tasks: set[asyncio.Task] = set()


def _audit_detail(organization_id: int, user_id: int, **extra: Any) -> str:
    """审计 detail：只记元数据，绝不写 prompt/答案/上下文。"""
    return json.dumps(
        {"organization_id": organization_id, "user_id": user_id, **extra},
        ensure_ascii=False,
        sort_keys=True,
    )


async def _read_context(current_user: User, db: AsyncSession) -> tuple[int, bool]:
    org_id = await require_organization(current_user, db)
    admin = await is_org_admin(db, current_user, org_id)
    return org_id, admin


async def _write_admin_context(current_user: User, db: AsyncSession) -> int:
    org_id = await require_organization(current_user, db)
    if not await is_org_admin(db, current_user, org_id):
        raise AuthorizationError("Prompt Playground 的写操作需要组织管理员权限")
    return org_id


def _make_completer(
    resolution: LLMResolution,
) -> Callable[[list[dict[str, str]], str, dict[str, Any]], Any]:
    """构造调用器：复用既有 fast-fail / 可选 failover 与有界重试。"""
    from app.core.llm_failfast import create_chat_completion

    client = resolution.client
    allow_failover = resolution.source != "user"

    async def _completer(messages: list[dict[str, str]], model: str, params: dict[str, Any]) -> Any:
        return await create_chat_completion(
            client,
            read_timeout=playground_service.CALL_READ_TIMEOUT_SECONDS,
            allow_failover=allow_failover,
            model=model,
            messages=messages,
            **params,
        )

    return _completer


def schedule_experiment_run(
    *,
    organization_id: int,
    experiment_id: str,
    run_token: str,
    user: User,
    resolution: LLMResolution,
) -> None:
    """调度后台运行（测试替换此函数以只验证认领/响应）。"""
    coro = playground_service.execute_experiment(
        AsyncSessionLocal,
        organization_id=organization_id,
        experiment_id=experiment_id,
        run_token=run_token,
        llm_completer=_make_completer(resolution),
    )
    try:
        task = asyncio.create_task(coro)
    except Exception:
        coro.close()
        raise
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)
    logger.info(
        "[PROMPT_PLAYGROUND] 后台运行已调度 org_id=%s experiment_id=%s user_id=%s",
        organization_id,
        experiment_id,
        user.id,
    )


# ── 数据集目录 ─────────────────────────────────────────────────────────────


@router.get("/datasets", response_model=dict, dependencies=_READ_DEPS)
async def get_datasets(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """可选数据集：内置 golden 80 + 本组织已保存的检索评测用例。"""
    try:
        org_id, _ = await _read_context(current_user, db)
        data = await playground_service.dataset_catalog(db, organization_id=org_id)
        return {"success": True, "data": data}
    except AppError:
        raise
    except Exception as e:
        logger.error("List prompt playground datasets failed: %s", type(e).__name__)
        raise AppError("获取数据集目录失败") from e


# ── 实验列表 / 创建 / 详情 ─────────────────────────────────────────────────


@router.get("/experiments", response_model=dict, dependencies=_READ_DEPS)
async def list_experiments(
    status: str | None = Query("all", description="draft/running/completed/archived/all"),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """实验列表：管理员看全组织；成员只看自己创建的实验。"""
    try:
        org_id, admin = await _read_context(current_user, db)
        data = await playground_service.list_experiments(
            db,
            organization_id=org_id,
            viewer_user_id=current_user.id,
            viewer_is_admin=admin,
            status=status,
            page=page,
            page_size=page_size,
        )
        return {"success": True, "data": data}
    except AppError:
        raise
    except Exception as e:
        logger.error("List prompt experiments failed: %s", type(e).__name__)
        raise AppError("获取实验列表失败") from e


@router.post("/experiments", response_model=dict, dependencies=[*_WRITE_DEPS])
async def create_experiment(
    payload: ExperimentCreate,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """创建实验（数据集快照 + 2–5 个不可变变体）。"""
    try:
        org_id = await _write_admin_context(current_user, db)
        experiment = await playground_service.create_experiment(
            db, organization_id=org_id, user_id=current_user.id, payload=payload
        )
        await audit_service.log_activity(
            user_id=current_user.id,
            action="create_prompt_experiment",
            target_type="prompt_experiment",
            target_id=experiment.id,
            detail=_audit_detail(
                org_id,
                current_user.id,
                experiment_id=experiment.id,
                dataset_kind=(experiment.dataset_json or {}).get("kind"),
                case_count=experiment.dataset_case_count,
                variants=len(payload.variants),
            ),
            request=request,
            db=db,
        )
        detail = await playground_service.experiment_detail(
            db,
            organization_id=org_id,
            experiment_id=experiment.id,
            viewer_user_id=current_user.id,
            viewer_is_admin=True,
        )
        return {"success": True, "data": detail}
    except AppError:
        raise
    except Exception as e:
        logger.error("Create prompt experiment failed: %s", type(e).__name__)
        raise AppError("创建提示词实验失败") from e


@router.get("/experiments/{experiment_id}", response_model=dict, dependencies=_READ_DEPS)
async def get_experiment(
    experiment_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """实验详情（含变体指标；成员只能读自己的实验，跨组织/他人一律 404）。"""
    try:
        org_id, admin = await _read_context(current_user, db)
        data = await playground_service.experiment_detail(
            db,
            organization_id=org_id,
            experiment_id=experiment_id,
            viewer_user_id=current_user.id,
            viewer_is_admin=admin,
        )
        return {"success": True, "data": data}
    except AppError:
        raise
    except Exception as e:
        logger.error("Get prompt experiment failed: %s", type(e).__name__)
        raise AppError("获取实验详情失败") from e


@router.get(
    "/experiments/{experiment_id}/progress",
    response_model=dict,
    dependencies=_READ_DEPS,
)
async def get_experiment_progress(
    experiment_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """轻量进度：status + 分组运行计数（轮询专用，不加载 runs/指标）。"""
    try:
        org_id, admin = await _read_context(current_user, db)
        data = await playground_service.experiment_progress(
            db,
            organization_id=org_id,
            experiment_id=experiment_id,
            viewer_user_id=current_user.id,
            viewer_is_admin=admin,
        )
        return {"success": True, "data": data}
    except AppError:
        raise
    except Exception as e:
        logger.error("Get prompt experiment progress failed: %s", type(e).__name__)
        raise AppError("获取实验进度失败") from e


@router.get("/experiments/{experiment_id}/runs", response_model=dict, dependencies=_READ_DEPS)
async def list_experiment_runs(
    experiment_id: str,
    variant_id: str | None = Query(None),
    status: str | None = Query("all", description="running/completed/failed/all"),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=200),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """逐条运行结果（答案/引用/用量/评分/错误码）。"""
    try:
        org_id, admin = await _read_context(current_user, db)
        data = await playground_service.list_runs(
            db,
            organization_id=org_id,
            experiment_id=experiment_id,
            viewer_user_id=current_user.id,
            viewer_is_admin=admin,
            variant_id=variant_id,
            status=status,
            page=page,
            page_size=page_size,
        )
        return {"success": True, "data": data}
    except AppError:
        raise
    except Exception as e:
        logger.error("List prompt variant runs failed: %s", type(e).__name__)
        raise AppError("获取运行结果失败") from e


@router.get("/experiments/{experiment_id}/compare", response_model=dict, dependencies=_READ_DEPS)
async def compare_experiment(
    experiment_id: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """变体对比：延迟/成本/tokens/人工分/clause_hit/三维自动指标/错误码。"""
    try:
        org_id, admin = await _read_context(current_user, db)
        data = await playground_service.compare_experiment(
            db,
            organization_id=org_id,
            experiment_id=experiment_id,
            viewer_user_id=current_user.id,
            viewer_is_admin=admin,
        )
        return {"success": True, "data": data}
    except AppError:
        raise
    except Exception as e:
        logger.error("Compare prompt experiment failed: %s", type(e).__name__)
        raise AppError("获取实验对比失败") from e


# ── 运行 / 复位 / 归档 ─────────────────────────────────────────────────────


@router.post(
    "/experiments/{experiment_id}/run",
    response_model=dict,
    dependencies=[*_WRITE_DEPS],
    status_code=202,
)
async def run_experiment(
    experiment_id: str,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """启动运行：预算预检（429）→ 条件认领 → 后台执行，立即返回 202。"""
    try:
        org_id = await _write_admin_context(current_user, db)
        experiment = await playground_service.get_experiment_for_admin(
            db, organization_id=org_id, experiment_id=experiment_id
        )
        if experiment.status not in ("draft", "completed"):
            from app.exceptions import ConflictError

            raise ConflictError(
                "实验正在运行或已归档，不能重复启动", error_code="EXPERIMENT_NOT_RUNNABLE"
            )
        resolution = await resolve_for_user(db, current_user)
        if resolution.client is None:
            raise ServiceUnavailableError(
                "LLM 服务未配置，无法运行提示词实验", error_code="LLM_NOT_CONFIGURED"
            )
        # 预检：进入后台前先给调用方一个真正的 429（不产生半截运行）。
        # 实验属于组织资源：即使平台超管也按组织配额硬停，不启用超管旁路。
        await organization_settings_service.ensure_monthly_quota(db, org_id)
        experiment, scheduled = await playground_service.claim_run(
            db, organization_id=org_id, experiment_id=experiment_id
        )
        run_token = experiment.run_token
        if not run_token:
            from app.exceptions import ConflictError

            raise ConflictError("运行租约获取失败", error_code="EXPERIMENT_NOT_RUNNABLE")
        schedule_experiment_run(
            organization_id=org_id,
            experiment_id=experiment.id,
            run_token=run_token,
            user=current_user,
            resolution=resolution,
        )
        await audit_service.log_activity(
            user_id=current_user.id,
            action="run_prompt_experiment",
            target_type="prompt_experiment",
            target_id=experiment.id,
            detail=_audit_detail(
                org_id,
                current_user.id,
                experiment_id=experiment.id,
                scheduled_runs=int(scheduled),
            ),
            request=request,
            db=db,
        )
        return {
            "success": True,
            "data": {
                "experiment_id": experiment.id,
                "status": experiment.status,
                "scheduled_runs": int(scheduled),
                # 批次八十二：进程内后台运行不会跨进程重启存活。把边界显式
                # 暴露给 API 消费者（前端可提示；运维可据 reset 端点收口）。
                "durability": {
                    "execution": "in_process",
                    "restart_safe": False,
                    "recovery_endpoint": (
                        f"/api/v1/prompt-playground/experiments/{experiment.id}/reset"
                    ),
                    "note": "进程重启会中断未完成的运行；reset 会将其标记为 failed(INTERRUPTED)",
                },
            },
        }
    except AppError:
        raise
    except Exception as e:
        logger.error("Run prompt experiment failed: %s", type(e).__name__)
        raise AppError("启动提示词实验失败") from e


@router.post(
    "/experiments/{experiment_id}/reset",
    response_model=dict,
    dependencies=[*_WRITE_DEPS],
)
async def reset_experiment(
    experiment_id: str,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """崩溃/卡死对账：running → draft，遗留 running 行标 failed(INTERRUPTED)。"""
    try:
        org_id = await _write_admin_context(current_user, db)
        experiment = await playground_service.reset_experiment(
            db, organization_id=org_id, experiment_id=experiment_id
        )
        await audit_service.log_activity(
            user_id=current_user.id,
            action="reset_prompt_experiment",
            target_type="prompt_experiment",
            target_id=experiment.id,
            detail=_audit_detail(org_id, current_user.id, experiment_id=experiment.id),
            request=request,
            db=db,
        )
        return {"success": True, "data": {"id": experiment.id, "status": experiment.status}}
    except AppError:
        raise
    except Exception as e:
        logger.error("Reset prompt experiment failed: %s", type(e).__name__)
        raise AppError("复位提示词实验失败") from e


@router.post(
    "/experiments/{experiment_id}/archive",
    response_model=dict,
    dependencies=[*_WRITE_DEPS],
)
async def archive_experiment(
    experiment_id: str,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """归档为只读终态（运行中不可归档）。"""
    try:
        org_id = await _write_admin_context(current_user, db)
        experiment = await playground_service.archive_experiment(
            db, organization_id=org_id, experiment_id=experiment_id, user_id=current_user.id
        )
        await audit_service.log_activity(
            user_id=current_user.id,
            action="archive_prompt_experiment",
            target_type="prompt_experiment",
            target_id=experiment.id,
            detail=_audit_detail(org_id, current_user.id, experiment_id=experiment.id),
            request=request,
            db=db,
        )
        return {"success": True, "data": {"id": experiment.id, "status": experiment.status}}
    except AppError:
        raise
    except Exception as e:
        logger.error("Archive prompt experiment failed: %s", type(e).__name__)
        raise AppError("归档提示词实验失败") from e


# ── 人工 / 自动评分 ────────────────────────────────────────────────────────


@router.patch(
    "/experiments/{experiment_id}/runs/{run_id}",
    response_model=dict,
    dependencies=[*_WRITE_DEPS],
)
async def score_run_manually(
    experiment_id: str,
    run_id: str,
    payload: ManualScoreRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """人工 1–5 分（管理员）；只允许对已完成答案评分。"""
    try:
        org_id = await _write_admin_context(current_user, db)
        run = await playground_service.score_run_manually(
            db,
            organization_id=org_id,
            experiment_id=experiment_id,
            run_id=run_id,
            score=payload.score,
            note=payload.note,
            user_id=current_user.id,
        )
        await audit_service.log_activity(
            user_id=current_user.id,
            action="score_prompt_variant_run",
            target_type="prompt_variant_run",
            target_id=run.id,
            detail=_audit_detail(
                org_id,
                current_user.id,
                experiment_id=experiment_id,
                run_id=run.id,
                score=int(payload.score),
            ),
            request=request,
            db=db,
        )
        return {"success": True, "data": playground_service.run_to_dict(run)}
    except AppError:
        raise
    except Exception as e:
        logger.error("Manual score prompt run failed: %s", type(e).__name__)
        raise AppError("保存人工评分失败") from e


@router.post(
    "/experiments/{experiment_id}/auto-score",
    response_model=dict,
    dependencies=[*_WRITE_DEPS],
)
async def auto_score_experiment(
    experiment_id: str,
    payload: AutoScoreRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """复用 RAGEvaluator 三维评委做自动评分（每次调用前预算闸门）。"""
    try:
        org_id = await _write_admin_context(current_user, db)
        resolution = await resolve_for_user(db, current_user)
        if resolution.client is None:
            raise ServiceUnavailableError(
                "LLM 服务未配置，无法执行自动评分", error_code="LLM_NOT_CONFIGURED"
            )
        evaluator = rag_evaluator.RAGEvaluator(client=resolution.client, model=resolution.model)
        data = await playground_service.auto_score_experiment(
            db,
            organization_id=org_id,
            experiment_id=experiment_id,
            run_ids=payload.run_ids,
            limit=payload.limit,
            evaluator=evaluator,
            judge_model=resolution.model,
        )
        await audit_service.log_activity(
            user_id=current_user.id,
            action="auto_score_prompt_experiment",
            target_type="prompt_experiment",
            target_id=experiment_id,
            detail=_audit_detail(
                org_id,
                current_user.id,
                experiment_id=experiment_id,
                scored=data.get("scored", 0),
                failed=data.get("failed", 0),
            ),
            request=request,
            db=db,
        )
        return {"success": True, "data": data}
    except AppError:
        raise
    except Exception as e:
        logger.error("Auto score prompt experiment failed: %s", type(e).__name__)
        raise AppError("自动评分失败") from e


# ── 提升 / 导出 ────────────────────────────────────────────────────────────


@router.post(
    "/experiments/{experiment_id}/variants/{variant_id}/promote",
    response_model=dict,
    dependencies=[*_WRITE_DEPS],
)
async def promote_variant(
    experiment_id: str,
    variant_id: str,
    payload: PromoteRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """把变体提升为组织 PromptTemplate 的新版本（不覆盖历史，审计）。"""
    try:
        org_id = await _write_admin_context(current_user, db)
        data = await playground_service.promote_variant(
            db,
            organization_id=org_id,
            experiment_id=experiment_id,
            variant_id=variant_id,
            user_id=current_user.id,
        )
        await audit_service.log_activity(
            user_id=current_user.id,
            action="promote_prompt_variant",
            target_type="prompt_experiment",
            target_id=experiment_id,
            detail=_audit_detail(
                org_id,
                current_user.id,
                experiment_id=experiment_id,
                variant_id=variant_id,
                template_id=data.get("template_id"),
                version=data.get("version"),
                created_new_template=data.get("created_new_template"),
                idempotent=data.get("idempotent"),
            ),
            request=request,
            db=db,
        )
        return {"success": True, "data": data}
    except AppError:
        raise
    except Exception as e:
        logger.error("Promote prompt variant failed: %s", type(e).__name__)
        raise AppError("提升提示词变体失败") from e


@router.get(
    "/experiments/{experiment_id}/export.csv",
    response_class=Response,
    dependencies=_READ_DEPS,
)
async def export_experiment_csv(
    experiment_id: str,
    request: Request,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """CSV 导出（只含结构化指标；不含 prompt/答案/密钥/上下文正文）。"""
    try:
        org_id, admin = await _read_context(current_user, db)
        experiment, content = await playground_service.experiment_csv(
            db,
            organization_id=org_id,
            experiment_id=experiment_id,
            viewer_user_id=current_user.id,
            viewer_is_admin=admin,
        )
        await audit_service.log_activity(
            user_id=current_user.id,
            action="export_prompt_experiment",
            target_type="prompt_experiment",
            target_id=experiment.id,
            detail=_audit_detail(
                org_id, current_user.id, experiment_id=experiment.id, format="csv"
            ),
            request=request,
            db=db,
        )
        return Response(
            content="\ufeff" + content,
            media_type="text/csv; charset=utf-8",
            headers={
                "Content-Disposition": (
                    f'attachment; filename="prompt-experiment-{experiment.id}.csv"'
                )
            },
        )
    except AppError:
        raise
    except Exception as e:
        logger.error("Export prompt experiment failed: %s", type(e).__name__)
        raise AppError("导出提示词实验失败") from e

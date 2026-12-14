"""工作流执行/节点运行的持久化辅助（批次七十一）。

API 端点只做编排；本模块集中处理：

- 暂停 checkpoint 的原因/超时提取；
- 节点运行记录写入（``(execution,node,attempt)`` 唯一，重复插入容忍）；
- 恢复时加载已完成节点增量（副作用幂等：恢复不再重跑这些节点）；
- 暂停执行的超时判定与终态收口。
"""

from __future__ import annotations

import json
import logging
from datetime import UTC, date, datetime
from typing import Any

from sqlalchemy import insert, literal, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.time_utils import utcnow
from app.models.workflow import WorkflowExecution, WorkflowNodeRun

logger = logging.getLogger(__name__)

TERMINAL_STATUSES = frozenset({"completed", "failed", "cancelled", "rejected", "timed_out"})
RESUMABLE_STATUSES = frozenset({"paused", "running"})


def _as_datetime(value: Any) -> datetime | None:
    """DB DateTime 列口径：naive UTC（node run 的 started_at/completed_at）。"""
    parsed = _as_utc_datetime(value)
    return parsed.replace(tzinfo=None) if parsed is not None else None


def _as_utc_datetime(value: Any) -> datetime | None:
    """时区感知 UTC：审批超时比较必须与引擎 `_utcnow_aware()` 同口径。

    naive 时间按 UTC 解释；历史 checkpoint 的本地墙钟错误不再放大成 +8h。
    """
    parsed: datetime | None = None
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str) and value:
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    if parsed is None:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def session_factory_for(db: AsyncSession) -> async_sessionmaker[AsyncSession]:
    """独立会话工厂（绑定调用方同一 engine），供执行回调旁路写入。

    流式请求的 ``db`` 会话在执行期间可能被事件泵占用/关闭；节点运行与
    checkpoint 落库必须用独立会话，失败也不影响工作流结果。
    """
    bind = db.bind
    if bind is None:
        raise RuntimeError("数据库会话未绑定 engine，无法创建独立会话")
    return async_sessionmaker(bind, expire_on_commit=False)


def _json_default(value: Any) -> str:
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    raise TypeError(f"Object of type {type(value).__name__} is not JSON serializable")


def is_jsonable(value: Any) -> bool:
    """观测载荷是否可 JSON 化（datetime 视为可，消息对象视为不可）。

    序列化毒化场景（上游 regress 把规整函数还原成恒等）下，落库旁路必须先
    自检：宁可跳过观测写入，也不让一次失败 flush 把请求会话打成
    PendingRollback，进而吞掉真正的执行终态收口。
    """
    try:
        json.dumps(value, default=_json_default)
    except (TypeError, ValueError):
        return False
    return True


async def record_node_run(
    session_factory: async_sessionmaker[AsyncSession], payload: dict[str, Any]
) -> None:
    """插入单次节点运行；唯一键冲突（恢复重放）视为已记录，不报错。"""
    if not payload.get("execution_id"):
        return
    async with session_factory() as session:
        await record_node_run_on_session(session, payload)


def _node_run_row(payload: dict[str, Any]) -> WorkflowNodeRun | None:
    if not payload.get("execution_id"):
        return None
    return WorkflowNodeRun(
        execution_id=int(payload["execution_id"]),
        workflow_id=payload.get("workflow_id"),
        node_id=str(payload.get("node_id")),
        node_type=str(payload.get("node_type") or "unknown"),
        attempt=int(payload.get("attempt") or 1),
        status=str(payload.get("status") or "running"),
        idempotency_key=payload.get("idempotency_key"),
        output_json=payload.get("output_json"),
        state_updates_json=payload.get("state_updates_json"),
        error_message=payload.get("error_message"),
        started_at=_as_datetime(payload.get("started_at")),
        completed_at=_as_datetime(payload.get("completed_at")),
        duration_ms=payload.get("duration_ms"),
    )


async def _insert_node_run_lease_guarded(
    db: AsyncSession, row: WorkflowNodeRun, lease_token: str
) -> bool:
    """原子条件插入：仅当执行行仍由 ``lease_token`` 持有且 running 时写入。

    单条 ``INSERT ... SELECT ... FROM workflow_executions WHERE id=? AND
    status='running' AND resume_token=?``：租约判定与插入在同一 SQL 语句内
    完成，不存在「先读后写」的 TOCTOU 窗口。rowcount=0 表示租约已易主（或
    执行已终态），旧引擎的节点运行写入被拒绝。
    """
    table = WorkflowNodeRun.__table__
    columns = [col for col in table.columns if col.name != "id"]
    values: list[Any] = []
    for col in columns:
        value = getattr(row, col.key)
        if col.name == "created_at" and value is None:
            value = utcnow()
        values.append(literal(value, type_=col.type))
    stmt = insert(WorkflowNodeRun).from_select(
        columns,
        select(*values)
        .select_from(WorkflowExecution)
        .where(
            WorkflowExecution.id == row.execution_id,
            WorkflowExecution.status == "running",
            WorkflowExecution.resume_token == lease_token,
        ),
    )
    try:
        result = await db.execute(stmt)
        await db.commit()
    except IntegrityError:
        await db.rollback()
        return False
    except Exception:
        await db.rollback()
        raise
    return result.rowcount == 1


async def record_node_run_on_session(
    db: AsyncSession, payload: dict[str, Any], *, lease_token: str | None = None
) -> bool:
    """在调用方会话内插入节点运行（流式请求复用同一连接，避免 SQLite 抢连接）。

    ``lease_token`` 非空时走原子条件插入（见 ``_insert_node_run_lease_guarded``）：
    租约被新 resume 接管后，旧引擎的迟到节点运行写入 rowcount=0，不会污染新执行。
    """
    if not is_jsonable(payload):
        logger.warning("节点运行载荷不可 JSON 化，跳过持久化（不影响执行）")
        return False
    row = _node_run_row(payload)
    if row is None:
        return False
    if lease_token is not None:
        return await _insert_node_run_lease_guarded(db, row, lease_token)
    db.add(row)
    try:
        await db.commit()
    except IntegrityError:
        # 唯一 (execution,node,attempt) 已存在：恢复/重放路径，幂等。
        await db.rollback()
        return False
    except Exception:
        # 任何落库失败都必须回滚，避免污染请求会话（终态收口依赖它）。
        await db.rollback()
        raise
    return True


async def load_completed_node_outputs(db: AsyncSession, execution_id: int) -> dict[str, Any]:
    """恢复用：每个节点取最新一次 completed 运行的 state 增量。"""
    result = await db.execute(
        select(WorkflowNodeRun)
        .where(
            WorkflowNodeRun.execution_id == execution_id,
            WorkflowNodeRun.status == "completed",
        )
        .order_by(WorkflowNodeRun.node_id, WorkflowNodeRun.attempt)
    )
    outputs: dict[str, Any] = {}
    for row in result.scalars().all():
        if isinstance(row.state_updates_json, dict):
            outputs[row.node_id] = row.state_updates_json
        elif isinstance(row.output_json, dict):
            outputs[row.node_id] = row.output_json
    return outputs


def checkpoint_pause_info(execution: WorkflowExecution) -> dict[str, Any] | None:
    """从 checkpoint 提取待审批信息（不含 state，避免列表接口泄露上下文）。"""
    checkpoint = execution.checkpoint_json
    if not isinstance(checkpoint, dict):
        return None
    pending = checkpoint.get("pending_approval")
    if not isinstance(pending, dict):
        return None
    return {
        "node_id": pending.get("node_id"),
        "node_type": pending.get("node_type") or "approval",
        "reason": pending.get("reason"),
        "expires_at": pending.get("expires_at"),
        "workflow_id": checkpoint.get("workflow_id"),
    }


def approval_expired(execution: WorkflowExecution) -> bool:
    info = checkpoint_pause_info(execution)
    if not info:
        return False
    expires_at = _as_utc_datetime(info.get("expires_at"))
    return expires_at is not None and datetime.now(UTC) > expires_at


async def expire_overdue_paused(db: AsyncSession, execution: WorkflowExecution) -> bool:
    """暂停超时收口为 timed_out（终态、清令牌）；返回是否发生了迁移。"""
    if execution.status != "paused" or not approval_expired(execution):
        return False
    execution.status = "timed_out"
    execution.error_message = "审批超时，执行已终止"
    execution.completed_at = utcnow()
    execution.resume_token = None
    await db.commit()
    return True


def checkpoint_resume_token(checkpoint: Any) -> str | None:
    if not isinstance(checkpoint, dict):
        return None
    pending = checkpoint.get("pending_approval")
    if isinstance(pending, dict) and isinstance(pending.get("resume_token"), str):
        return pending["resume_token"]
    return None

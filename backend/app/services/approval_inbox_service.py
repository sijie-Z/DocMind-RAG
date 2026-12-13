"""统一审批收件箱（批次五十六）——跨会话/跨 Run 的 **只读投影**。

数据真源仍是批次五十三的 durable HITL 状态机，本模块**不新建审批状态表**、
**不复制决策逻辑**：

- 待审批：``agent_tasks.status == waiting_approval`` 且快照
  ``run.pending_approval`` 为 dict；``expires_at`` 已过 → ``expired``；
- 已决策：批次五十三写入的 append-only 账本 ``run.approval_decisions``
  （approve → ``approved`` / deny → ``rejected``）。批次五十六起账本额外冻结
  ``requested_at/expires_at/risk_level/reason_code/args_summary/args_redacted``，
  历史记录缺失这些字段时如实降级（摘要不可用、按 decided_at 排序）；
- 取消/超时：取消只在任务行落终态、**不清快照**，因此终态任务上残留的
  pending 映射为 ``cancelled``（审批等待超时 ``approval_timeout`` → ``expired``）。

隔离与脱敏：
- 所有查询强制 ``organization_id``；组织级可见性由调用方（端点）用
  ``is_org_approval_supervisor`` 判定，普通用户只查 ``user_id = self``；
- 返回体只含工具名、**脱敏/截断后的参数摘要**（``approval.summarize_tool_args``）、
  请求人/决定人、状态与时间；**绝不返回 query/回答/prompt/完整参数**。

性能（20k 行口径见批次报告）：
- pending 列表按 ``(organization_id, status, created_at)`` 复合索引收敛，
  ``requested_at``/expiry 走 JSON 表达式（SQLite JSON1 / MySQL JSON）；
- 批次六十七：decided/all 的决定账本在 SQLite/MySQL 上用 JSON 展开 SQL
  （``json_each`` / ``JSON_TABLE``）排序 + ``LIMIT/OFFSET``；pending 侧
  （含 expired/cancelled/all）同样把「排序键 + 状态分类 + 去重 + 时间窗」
  下推到 SQL，并以 ``COUNT`` 求 total——任何列表路径都不再把整组织行拉回
  Python 排序。仅未知方言保留有界回落扫描（``FALLBACK_SCAN_LIMIT``）。
"""

from __future__ import annotations

import base64
import hashlib
import heapq
import json
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal

from sqlalchemy import Double, String, and_, case, cast, func, or_, select, text, true
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.approval import approval_expired, summarize_tool_args
from app.core.security import is_org_admin, is_platform_admin
from app.models.agent_task import AgentTask, AgentTaskApprovalDecision, TaskStatus
from app.models.rbac import PermissionType
from app.models.user import User
from app.services.permission_service import permission_service

APPROVAL_STATUS_PENDING = "pending"
APPROVAL_STATUS_APPROVED = "approved"
APPROVAL_STATUS_REJECTED = "rejected"
APPROVAL_STATUS_EXPIRED = "expired"
APPROVAL_STATUS_CANCELLED = "cancelled"

ApprovalStatusFilter = Literal[
    "pending", "approved", "rejected", "decided", "expired", "cancelled", "all"
]

STATUS_FILTERS: frozenset[str] = frozenset(
    {"pending", "approved", "rejected", "decided", "expired", "cancelled", "all"}
)

DEFAULT_PAGE_SIZE = 50
MAX_PAGE_SIZE = 200
# 批次六十七评审：页码 API 保留，但 offset 必须有界——深层翻页请用 cursor。
# 5,000 行 offset 上限（page_size=50 时第 100 页）避免 page=400 的线性扫描。
MAX_OFFSET_ROWS = 5_000

# 仅非 SQLite/MySQL/MariaDB 方言会走 Python 侧全量扫描回落路径。回落路径
# 必须先过滤再分页（SQL LIMIT 会截断未过滤候选行，产生假阴性）；该路径只在
# 未知方言下可达，生产不使用。

# 终态任务上残留的 pending：审批已不可能再被应答。
_TERMINAL_STATUSES = (
    TaskStatus.COMPLETED,
    TaskStatus.FAILED,
    TaskStatus.CANCELLED,
    TaskStatus.REJECTED,
    TaskStatus.ABANDONED,
)


@dataclass(frozen=True)
class ApprovalScope:
    """可见范围：``user_id=None`` = 组织级（supervisor）；否则只看本人请求。"""

    organization_id: int
    user_id: int | None

    @property
    def org_wide(self) -> bool:
        return self.user_id is None


async def is_org_approval_supervisor(db: AsyncSession, user: User, organization_id: int) -> bool:
    """组织级审批可见性：平台管理员，或「组织管理员 + VIEW_ORGANIZATION」。

    与既有组织控制台双门口径一致（只读权限与管理员身份缺一不可）；普通成员
    即使被授予 organization:read 也只看自己的审批。
    """
    if is_platform_admin(user):
        return True
    if not await is_org_admin(db, user, organization_id):
        return False
    permissions = await permission_service.get_user_permissions(db, user, organization_id)
    return PermissionType.VIEW_ORGANIZATION.value in permissions


def resolve_scope(user: User, organization_id: int, *, org_wide: bool) -> ApprovalScope:
    return ApprovalScope(
        organization_id=organization_id,
        user_id=None if org_wide else getattr(user, "id", None),
    )


# ── 时间/JSON 归一 ──────────────────────────────────────────────────────────


def _parse_fragment(raw: Any) -> Any:
    """JSON 片段归一：SQLite 返回文本、MySQL 可能返回 dict/str；损坏 → None。"""
    if raw is None:
        return None
    if isinstance(raw, (dict, list)):
        return raw
    if isinstance(raw, (str, bytes, bytearray)):
        try:
            return json.loads(raw)
        except (TypeError, ValueError):
            return None
    return None


def _to_naive_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value
    return value.astimezone(UTC).replace(tzinfo=None)


def _coerce_datetime(value: Any) -> datetime | None:
    """原生 SQL 的 DATETIME 在不同驱动下可能是 datetime 或 ISO 字符串。"""
    if isinstance(value, datetime):
        return _to_naive_utc(value)
    if isinstance(value, str):
        return _iso_to_naive_utc(value)
    return None


def _epoch_to_naive_utc(value: Any) -> datetime | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        return datetime.fromtimestamp(float(value), UTC).replace(tzinfo=None)
    except (OverflowError, OSError, ValueError):
        return None


def _iso_to_naive_utc(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    return _to_naive_utc(parsed)


def _iso_out(value: datetime | None) -> str | None:
    if value is None:
        return None
    return value.replace(tzinfo=UTC).isoformat().replace("+00:00", "Z")


def _approval_created_at(
    requested_at: Any, decided_at: Any, fallback: datetime | None
) -> datetime | None:
    """审批行时间：请求时间优先，历史账本缺 requested_at 时退 decided_at。"""
    return (
        _epoch_to_naive_utc(requested_at)
        or _iso_to_naive_utc(decided_at)
        or _coerce_datetime(fallback)
    )


def _approval_id(task_id: str, args_hash: str) -> str:
    return f"{task_id}:{args_hash}"


def split_approval_id(approval_id: str) -> tuple[str, str] | None:
    """解析 ``<task_id>:<args_hash>``；形状非法 → None（端点 404，不扫全表）。"""
    if not isinstance(approval_id, str) or ":" not in approval_id:
        return None
    task_id, args_hash = approval_id.split(":", 1)
    if not task_id or not args_hash or len(task_id) > 64 or len(args_hash) > 64:
        return None
    if any(
        ch not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_"
        for ch in task_id
    ):
        return None
    if any(
        ch not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_"
        for ch in args_hash
    ):
        return None
    return task_id, args_hash


# ── 游标分页（keyset）──────────────────────────────────────────────────────
#
# 稳定排序键 = (sort_epoch, task_id, args_hash) 倒序；它与 SQL 的
# ORDER BY sort_epoch DESC, t.id DESC, args_hash DESC 完全一致。游标只携带
# 上一页最后一行的键，下一页用 (key) < cursor 的键集条件读取——并发插入新行
# （键更大）不会把后续页整体后移造成重复行。页码 API 保留，但 offset 有界
# （MAX_OFFSET_ROWS）；深层翻页走 cursor。


def _encode_cursor(
    row: dict[str, Any],
    *,
    total: int | None = None,
    fingerprint: str | None = None,
) -> str | None:
    """把一行的稳定键编码为不透明游标（base64url JSON）。

    批次七十七：游标同时携带首页已计算的 ``total`` 与过滤条件指纹——后续
    游标页直接复用 total，**不再对同一过滤条件重复 COUNT**；过滤条件变化
    时指纹不匹配（端点 400），避免把旧 total 误当成新条件的结果。
    """
    epoch = row.get("_sort_epoch")
    task_id = row.get("task_id")
    args_hash = row.get("args_hash")
    if epoch is None or task_id is None or args_hash is None:
        return None
    payload = {
        "v": 2,
        "e": float(epoch),
        "t": str(task_id),
        "h": str(args_hash),
    }
    if total is not None:
        payload["n"] = int(total)
    if fingerprint is not None:
        payload["f"] = str(fingerprint)
    raw = json.dumps(payload, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _decode_cursor(value: str | None) -> tuple[float, str, str, int | None, str | None] | None:
    """解析游标；形状非法 → ValueError（端点映射 400）。

    返回 ``(sort_epoch, task_id, args_hash, total, fingerprint)``；v1 游标
    （无 total/fingerprint）仍可解析，调用方会回退到一次 COUNT。
    """
    if not value:
        return None
    try:
        padded = value + "=" * (-len(value) % 4)
        payload = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8"))
        epoch = float(payload["e"])
        task_id = str(payload["t"])
        args_hash = str(payload["h"])
        raw_total = payload.get("n")
        total = int(raw_total) if raw_total is not None else None
        raw_fp = payload.get("f")
        fingerprint = str(raw_fp) if raw_fp is not None else None
    except Exception as exc:  # noqa: BLE001 — 任何损坏游标都是 400
        raise ValueError("无效的分页游标") from exc
    if not task_id or not args_hash:
        raise ValueError("无效的分页游标")
    return epoch, task_id, args_hash, total, fingerprint


def _cursor_fingerprint(
    scope: ApprovalScope,
    *,
    status_filter: str,
    tool_name: str | None,
    requester_id: int | None,
    task_id: str | None,
    session_id: str | None,
    created_after: datetime | None,
    created_before: datetime | None,
) -> str:
    """过滤条件指纹（不含 page/page_size）：游标页必须与首页同条件。"""
    payload = json.dumps(
        [
            int(scope.organization_id),
            scope.user_id,
            status_filter,
            tool_name,
            requester_id,
            task_id,
            session_id,
            _iso_out(_to_naive_utc(created_after)),
            _iso_out(_to_naive_utc(created_before)),
        ],
        separators=(",", ":"),
        ensure_ascii=True,
        default=str,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def _row_sort_key(item: dict[str, Any]) -> tuple[float, str, str]:
    """页面合并/回落路径的统一排序键（与 SQL 键集游标一致）。"""
    epoch = item.get("_sort_epoch")
    if epoch is None:
        sort_dt = item.get("_sort_dt")
        epoch = sort_dt.replace(tzinfo=UTC).timestamp() if sort_dt is not None else 0.0
    return (
        float(epoch),
        str(item.get("task_id") or ""),
        str(item.get("args_hash") or ""),
    )


def _after_cursor(item: dict[str, Any], cursor: tuple[float, str, str] | None) -> bool:
    """回落路径的 Python 键集过滤：(key) < cursor 才属于下一页。"""
    return cursor is None or _row_sort_key(item) < cursor


def _pending_cursor_condition(
    sort_expr: Any, hash_expr: Any, cursor: tuple[float, str, str, int | None, str | None]
) -> Any:
    """pending 侧 SQL 键集条件（sort_epoch, task_id, args_hash 倒序的下一页）。"""
    epoch, task_id, args_hash = cursor[0], cursor[1], cursor[2]
    return or_(
        sort_expr < epoch,
        and_(
            sort_expr == epoch,
            or_(
                AgentTask.id < task_id,
                and_(AgentTask.id == task_id, hash_expr < args_hash),
            ),
        ),
    )


# ── 纯行提取（可单测，不依赖 DB）────────────────────────────────────────────


def _pending_status(
    run_status: str,
    last_error_type: str | None,
    pending: dict[str, Any],
    now: float,
) -> str | None:
    """pending 行的收件箱状态；非等待且非终态的残留快照 → None（不展示）。"""
    if run_status == TaskStatus.WAITING_APPROVAL.value:
        return (
            APPROVAL_STATUS_EXPIRED
            if approval_expired(pending, now=now)
            else APPROVAL_STATUS_PENDING
        )
    if run_status == TaskStatus.CANCELLED.value:
        return APPROVAL_STATUS_CANCELLED
    if run_status in {item.value for item in _TERMINAL_STATUSES}:
        expired = last_error_type == "approval_timeout" or approval_expired(pending, now=now)
        return APPROVAL_STATUS_EXPIRED if expired else APPROVAL_STATUS_CANCELLED
    return None


def approval_rows_for_task(
    *,
    task_id: str,
    requester_id: int,
    session_id: str | None,
    run_status: str,
    task_created_at: datetime | None,
    last_error_type: str | None,
    pending_raw: Any,
    decisions_raw: Any,
    now: float | None = None,
) -> list[dict[str, Any]]:
    """从一个任务的快照片段提取审批行（排序：created_at desc, approval_id desc）。

    纯函数：不查库、不脱敏以外的 IO。规则：
    - 每个 decision 一条 approve/reject 行；同一 approval_id 重复只留最新；
    - 待审批只在 ``run_status == waiting_approval`` 时是 ``pending``；
      expires_at 已过 → ``expired``；
    - 已决且同 args_hash 的 pending 不再重复列 pending（防重复）；
    - 终态残留 pending：approval_timeout/已过期 → ``expired``，其余 → ``cancelled``。
    """
    now = time.time() if now is None else now
    now_dt = _epoch_to_naive_utc(now)
    pending = _parse_fragment(pending_raw)
    decisions = _parse_fragment(decisions_raw)
    rows: list[dict[str, Any]] = []
    seen: dict[str, dict[str, Any]] = {}
    decided_hashes: set[str] = set()

    if isinstance(decisions, list):
        for record in decisions:
            if not isinstance(record, dict):
                continue
            tool_name = record.get("tool_name")
            args_hash = record.get("args_hash")
            decision = record.get("decision")
            if not tool_name or not args_hash or decision not in ("approve", "deny"):
                continue
            args_hash = str(args_hash)
            decided_hashes.add(args_hash)
            approval_id = _approval_id(task_id, args_hash)
            created_at = _approval_created_at(
                record.get("requested_at"), record.get("decided_at"), task_created_at
            )
            summary = record.get("args_summary")
            if not isinstance(summary, list):
                summary = []
            summary = [str(item)[:200] for item in summary[:12]]
            row = {
                "approval_id": approval_id,
                "args_hash": args_hash,
                "task_id": task_id,
                "session_id": session_id,
                "tool_name": str(tool_name),
                "risk_level": record.get("risk_level"),
                "reason_code": record.get("reason_code"),
                "args_summary": summary,
                "args_summary_available": bool(summary),
                "args_redacted": bool(record.get("args_redacted", True)),
                "requester_id": requester_id,
                "status": (
                    APPROVAL_STATUS_APPROVED if decision == "approve" else APPROVAL_STATUS_REJECTED
                ),
                "decision": decision,
                "decision_by_id": record.get("decided_by"),
                "decided_at": _iso_to_naive_utc(record.get("decided_at")),
                "expires_at": _epoch_to_naive_utc(record.get("expires_at")),
                "run_status": run_status,
                "more_pending": 0,
                "_sort_dt": created_at or task_created_at,
            }
            existing = seen.get(approval_id)
            if existing is None or (row["decided_at"] or now_dt) >= (
                existing["decided_at"] or now_dt
            ):
                seen[approval_id] = row
            continue

    rows.extend(seen.values())

    if isinstance(pending, dict) and pending.get("args_hash"):
        args_hash = str(pending["args_hash"])
        if args_hash not in decided_hashes:
            created_at = _approval_created_at(pending.get("requested_at"), None, task_created_at)
            status = _pending_status(run_status, last_error_type, pending, now)
            if status is not None:
                summary = summarize_tool_args(pending.get("tool_args"))
                rows.append(
                    {
                        "approval_id": _approval_id(task_id, args_hash),
                        "args_hash": args_hash,
                        "task_id": task_id,
                        "session_id": session_id,
                        "tool_name": str(pending.get("tool_name") or ""),
                        "risk_level": pending.get("risk_level"),
                        "reason_code": pending.get("reason_code"),
                        "args_summary": summary["args_summary"],
                        "args_summary_available": True,
                        "args_redacted": summary["args_redacted"],
                        "requester_id": requester_id,
                        "status": status,
                        "decision": None,
                        "decision_by_id": None,
                        "decided_at": None,
                        "expires_at": _epoch_to_naive_utc(pending.get("expires_at")),
                        "run_status": run_status,
                        "more_pending": int(pending.get("more_pending") or 0),
                        "_sort_dt": created_at or task_created_at,
                    }
                )

    rows.sort(
        key=lambda row: (
            row.get("_sort_dt") or datetime.min,
            row.get("approval_id") or "",
        ),
        reverse=True,
    )
    return rows


# ── 查询条件 ────────────────────────────────────────────────────────────────


def _json_valid(column: Any) -> Any:
    return func.json_valid(column) == 1


def _json_fragment(column: Any, path: str) -> Any:
    """JSON 片段：对非法 JSON 行返回 NULL（SQLite 毒丸快照不得炸列表）。"""
    valid = _json_valid(column)
    return case((valid, func.json_extract(column, path)), else_=None)


def _pending_expr() -> Any:
    return _json_fragment(AgentTask.context_snapshot, "$.run.pending_approval")


def _pending_presence_condition(columns_available: bool) -> Any:
    """pending 存在性：维护列（索引）优先，历史/测试夹具回落 JSON。"""
    if columns_available:
        return AgentTask.approval_sort_epoch.isnot(None)
    return _pending_expr().isnot(None)


def _pending_hash_expr() -> Any:
    return _json_fragment(AgentTask.context_snapshot, "$.run.pending_approval.args_hash")


def _pending_hash_value_expr(columns_available: bool) -> Any:
    if columns_available:
        return AgentTask.approval_args_hash
    return _pending_hash_expr()


def _pending_hash_condition(columns_available: bool) -> Any:
    """pending 必须具备非空 args_hash。

    否则 SQL 把该行计入 total，而 ``approval_rows_for_task``（``if
    pending.get("args_hash")``）不会产出任何行 → total=1/rows=0。计数与行
    两侧必须使用同一资格判定。
    """
    if columns_available:
        return AgentTask.approval_args_hash.isnot(None)
    return func.coalesce(cast(_pending_hash_expr(), String), "") != ""


def _decisions_expr() -> Any:
    return _json_fragment(AgentTask.context_snapshot, "$.run.approval_decisions")


def _scope_conditions(scope: ApprovalScope) -> list[Any]:
    conditions: list[Any] = [AgentTask.organization_id == scope.organization_id]
    if scope.user_id is not None:
        conditions.append(AgentTask.user_id == scope.user_id)
    return conditions


def _pending_expiry_condition(now_epoch: float, columns_available: bool = False) -> Any:
    if columns_available:
        expires_column = AgentTask.approval_expires_epoch
        return or_(expires_column.is_(None), expires_column > now_epoch)
    expires = _json_fragment(AgentTask.context_snapshot, "$.run.pending_approval.expires_at")
    # NULL / JSON null = 无限等待；其余按数值比较。lower 兼容 MySQL 大写类型名。
    return or_(
        expires.is_(None),
        func.lower(func.json_type(expires)) == "null",
        cast(expires, Double) > now_epoch,
    )


def _pending_not_already_decided(
    db: AsyncSession, *, ledger_available: bool, columns_available: bool = False
) -> Any:
    """pending 的 (task, args_hash) 尚未出现在决定账本中。

    批次五十三的粘滞决定保证正常流不会重复请求同一动作；这里是防御性去重：
    历史/带外写入若留下"已决 + pending 同指纹"，收件箱不得把它再列成 pending
    （任务本就不该再被应答）。

    批次七十七：规范化账本可用时用单表 ``NOT EXISTS``（``(task_id,
    args_hash)`` 唯一索引），不再对每个 pending 行展开 JSON 决策数组；仅在
    账本尚未回填（旧库/测试夹具只有 JSON 快照）时保留原 JSON 谓词。
    """
    if columns_available:
        # 维护列由 checkpoint 写路径/迁移 085 回填：同一 pending 的 args_hash
        # 已决时会清空三列（迁移回填也按决策账本去重）。因此列路径无需再做
        # 每行相关子查询；否则 12k pending 行 × 20k 账本索引探测约 100–150ms。
        return true()
    ctx = AgentTask.context_snapshot
    pending_hash = _pending_hash_value_expr(columns_available)
    if ledger_available:
        already = (
            select(1)
            .select_from(AgentTaskApprovalDecision)
            .where(
                AgentTaskApprovalDecision.task_id == AgentTask.id,
                AgentTaskApprovalDecision.args_hash == pending_hash,
            )
            .exists()
        )
        return ~already
    decisions = _json_fragment(ctx, "$.run.approval_decisions")
    dialect = db.get_bind().dialect.name
    if dialect == "sqlite":
        # CASE 已对非法 JSON 返回 NULL；json_each(NULL) 无行（毒丸快照不炸）。
        each = func.json_each(decisions).table_valued("value").alias("dec")
        already = (
            select(1)
            .select_from(each)
            .where(func.json_extract(each.c.value, "$.args_hash") == pending_hash)
            .exists()
        )
        # 无 decisions 的绝大多数 pending 行走 NULL 短路，不执行 json_each。
        return or_(decisions.is_(None), ~already)
    return or_(
        decisions.is_(None),
        func.lower(func.json_type(decisions)) == "null",
        ~func.json_contains(decisions, func.json_object("args_hash", pending_hash)),
    )


async def _ledger_available(db: AsyncSession, scope: ApprovalScope) -> bool:
    """该可见范围是否已有规范化决定行（旧库/测试夹具可能只有 JSON 快照）。

    只查索引前缀 LIMIT 1；有行 → 读路径走规范化表；无行 → 回落 JSON 展开，
    保证迁移前的历史数据与测试夹具行为不变。
    """
    conditions: list[Any] = [AgentTaskApprovalDecision.organization_id == scope.organization_id]
    if scope.user_id is not None:
        conditions.append(AgentTaskApprovalDecision.user_id == scope.user_id)
    found = (
        await db.execute(select(AgentTaskApprovalDecision.id).where(*conditions).limit(1))
    ).scalar_one_or_none()
    return found is not None


async def _approval_columns_available(db: AsyncSession, scope: ApprovalScope) -> bool:
    """该可见范围是否已有维护的 pending 键（迁移 085 回填 / 新写入）。

    旧库/测试夹具直接写 JSON 快照时三列全 NULL；此时读路径回落 JSON 表达式，
    行为与迁移前一致。生产迁移后 LIMIT 1 命中 ``(org, approval_sort_epoch)``
    索引，后续 pending 查询全部走普通列。
    """
    conditions: list[Any] = [
        AgentTask.organization_id == scope.organization_id,
        AgentTask.approval_sort_epoch.isnot(None),
    ]
    if scope.user_id is not None:
        conditions.append(AgentTask.user_id == scope.user_id)
    found = (
        await db.execute(select(AgentTask.id).where(*conditions).limit(1))
    ).scalar_one_or_none()
    return found is not None


async def record_approval_decision(
    db: AsyncSession, *, task: AgentTask, record: dict[str, Any]
) -> None:
    """把一次 CAS 成功的决定写入规范化账本（同一事务）。

    只做投影，不改变 JSON 真源；``(task_id, args_hash)`` 唯一，重复决定
    （异常路径/重放）更新为最新一条而不是新增。任务缺少组织/用户时跳过
    （该行本来也无法进入组织/本人收件箱）。
    """
    organization_id = task.organization_id
    user_id = task.user_id
    args_hash = str(record.get("args_hash") or "")[:64]
    decision = str(record.get("decision") or "")
    if organization_id is None or user_id is None or not args_hash:
        return
    if decision not in ("approve", "deny"):
        return
    existing = (
        await db.execute(
            select(AgentTaskApprovalDecision).where(
                AgentTaskApprovalDecision.task_id == str(task.id),
                AgentTaskApprovalDecision.args_hash == args_hash,
            )
        )
    ).scalar_one_or_none()
    requested_epoch = _epoch_value(record.get("requested_at"))
    decided_at = _iso_to_naive_utc(record.get("decided_at"))
    summary = record.get("args_summary")
    if not isinstance(summary, list):
        summary = []
    summary = [str(item)[:200] for item in summary[:12]]
    decided_by = record.get("decided_by")
    if isinstance(decided_by, bool) or not isinstance(decided_by, int):
        decided_by = None
    values = {
        "organization_id": int(organization_id),
        "user_id": int(user_id),
        "session_id": task.session_id,
        "task_id": str(task.id),
        "args_hash": args_hash,
        "tool_name": str(record.get("tool_name") or "")[:128],
        "decision": decision,
        "requested_at_epoch": (int(requested_epoch) if requested_epoch is not None else None),
        "sort_epoch": int(
            _sort_epoch(record.get("requested_at"), record.get("decided_at"), task.created_at)
        ),
        "decided_at": decided_at,
        "decided_by": decided_by,
        "risk_level": (
            str(record["risk_level"])[:16] if record.get("risk_level") is not None else None
        ),
        "reason_code": (
            str(record["reason_code"])[:64] if record.get("reason_code") is not None else None
        ),
        "args_summary": summary,
        "args_redacted": bool(record.get("args_redacted", True)),
        "expires_at_epoch": (
            int(expires)
            if (expires := _epoch_value(record.get("expires_at"))) is not None
            else None
        ),
    }
    if existing is None:
        db.add(AgentTaskApprovalDecision(**values))
    else:
        for key, value in values.items():
            setattr(existing, key, value)


def _pending_base_conditions(
    db: AsyncSession,
    scope: ApprovalScope,
    now_epoch: float,
    *,
    ledger_available: bool,
    columns_available: bool = False,
) -> list[Any]:
    return [
        *_scope_conditions(scope),
        AgentTask.status == TaskStatus.WAITING_APPROVAL,
        _pending_presence_condition(columns_available),
        _pending_hash_condition(columns_available),
        _pending_expiry_condition(now_epoch, columns_available),
        _pending_not_already_decided(
            db,
            ledger_available=ledger_available,
            columns_available=columns_available,
        ),
    ]


def _apply_common_filters(
    conditions: list[Any],
    *,
    task_id: str | None,
    session_id: str | None,
    requester_id: int | None,
    created_before: datetime | None,
) -> list[Any]:
    if task_id:
        conditions.append(AgentTask.id == task_id)
    if session_id:
        conditions.append(AgentTask.session_id == session_id)
    if requester_id is not None:
        conditions.append(AgentTask.user_id == int(requester_id))
    created_before = _to_naive_utc(created_before)
    if created_before is not None:
        # 审批请求时间 >= 任务创建时间，因此该上界对审批行同样成立。
        conditions.append(AgentTask.created_at <= created_before)
    return conditions


# ── 列表 / 计数 / 详情 ──────────────────────────────────────────────────────


def _status_allowed(status_filter: str) -> set[str] | None:
    if status_filter == "all":
        return None
    if status_filter == "decided":
        return {APPROVAL_STATUS_APPROVED, APPROVAL_STATUS_REJECTED}
    return {status_filter}


async def _username_map(db: AsyncSession, user_ids: set[int]) -> dict[int, str]:
    ids = {uid for uid in user_ids if isinstance(uid, int) and not isinstance(uid, bool)}
    if not ids:
        return {}
    rows = (await db.execute(select(User.id, User.username).where(User.id.in_(sorted(ids))))).all()
    return {
        int(uid): str(username)
        for uid, username in rows
        if uid is not None and username is not None
    }


def _decorate_row(
    row: dict[str, Any],
    names: dict[int, str],
    *,
    actor_id: int | None,
    scope: ApprovalScope,
) -> dict[str, Any]:
    requester_id = row.pop("requester_id", None)
    decision_by_id = row.pop("decision_by_id", None)
    sort_dt = row.pop("_sort_dt", None)
    row.pop("_sort_epoch", None)
    row["created_at"] = _iso_out(sort_dt)
    row["expires_at"] = _iso_out(row.get("expires_at"))
    row["decided_at"] = _iso_out(row.get("decided_at"))
    row["requester"] = {
        "user_id": requester_id,
        "username": names.get(requester_id) if requester_id is not None else None,
    }
    row["decision_by"] = (
        {
            "user_id": decision_by_id,
            "username": (names.get(decision_by_id) if isinstance(decision_by_id, int) else None),
        }
        if decision_by_id is not None
        else None
    )
    row["can_decide"] = bool(
        row["status"] == APPROVAL_STATUS_PENDING
        and actor_id is not None
        and (scope.org_wide or requester_id == actor_id)
    )
    return row


async def _query_pending_page(
    db: AsyncSession,
    scope: ApprovalScope,
    *,
    page: int,
    page_size: int,
    tool_name: str | None,
    task_id: str | None,
    session_id: str | None,
    requester_id: int | None,
    created_after: datetime | None,
    created_before: datetime | None,
    now_epoch: float,
    ledger_available: bool,
    columns_available: bool = False,
    cursor: tuple[float, str, str, int | None, str | None] | None = None,
    skip_count: bool = False,
) -> tuple[int | None, list[dict[str, Any]]]:
    """pending 原始页（未装饰用户名）；``total`` 为同过滤条件下的精确计数。

    ``skip_count``（游标页）：跳过 COUNT，调用方使用游标携带的总数。
    """
    conditions = _pending_base_conditions(
        db,
        scope,
        now_epoch,
        ledger_available=ledger_available,
        columns_available=columns_available,
    )
    conditions = _apply_common_filters(
        conditions,
        task_id=task_id,
        session_id=session_id,
        requester_id=requester_id,
        created_before=created_before,
    )
    pending_hash = _pending_hash_value_expr(columns_available)
    sort_expr = _pending_sort_expr(db, columns_available)
    if tool_name:
        conditions.append(
            _json_fragment(AgentTask.context_snapshot, "$.run.pending_approval.tool_name")
            == tool_name
        )
    after = _to_naive_utc(created_after)
    if after is not None:
        conditions.append(sort_expr >= after.replace(tzinfo=UTC).timestamp())
    before = _to_naive_utc(created_before)
    if before is not None:
        # created_before 过滤的是**审批请求时间**（requested_at），不是任务创建
        # 时间；后者只是任务级粗上界，不能替代审批时间语义。
        conditions.append(sort_expr <= before.replace(tzinfo=UTC).timestamp())
    if cursor is not None:
        page_conditions = [
            *conditions,
            _pending_cursor_condition(sort_expr, pending_hash, cursor),
        ]
    else:
        page_conditions = conditions

    # total 与游标无关：COUNT 始终覆盖全部过滤命中行（游标只收窄行/页）。
    # 批次七十七：游标页复用首页写入游标的 total，不再重复 COUNT。
    if skip_count:
        total: int | None = None
    else:
        total = int(
            (await db.execute(select(func.count(AgentTask.id)).where(*conditions))).scalar_one()
            or 0
        )
    rows_query = (
        select(
            AgentTask.id,
            AgentTask.user_id,
            AgentTask.session_id,
            AgentTask.status,
            AgentTask.created_at,
            AgentTask.last_error_type,
            _pending_expr().label("pending_fragment"),
            _decisions_expr().label("decisions_fragment"),
            sort_expr.label("sort_epoch"),
            pending_hash.label("pending_hash"),
        )
        .where(*page_conditions)
        .order_by(
            sort_expr.desc(),
            AgentTask.id.desc(),
            pending_hash.desc(),
        )
        .offset(0 if cursor is not None else (page - 1) * page_size)
        .limit(page_size)
    )
    raw_rows = (await db.execute(rows_query)).all()
    items: list[dict[str, Any]] = []
    for row in raw_rows:
        extracted = approval_rows_for_task(
            task_id=row.id,
            requester_id=row.user_id,
            session_id=row.session_id,
            run_status=row.status.value,
            task_created_at=row.created_at,
            last_error_type=row.last_error_type,
            pending_raw=row.pending_fragment,
            decisions_raw=row.decisions_fragment,
            now=now_epoch,
        )
        pending_rows = [item for item in extracted if item["status"] == APPROVAL_STATUS_PENDING]
        if pending_rows:
            item = pending_rows[0]
            item["_sort_epoch"] = float(row.sort_epoch) if row.sort_epoch is not None else None
            items.append(item)
    return total, items


async def _fetch_pending_page(
    db: AsyncSession,
    scope: ApprovalScope,
    *,
    page: int,
    page_size: int,
    tool_name: str | None,
    task_id: str | None,
    session_id: str | None,
    requester_id: int | None,
    created_after: datetime | None,
    created_before: datetime | None,
    now_epoch: float,
    ledger_available: bool,
    columns_available: bool = False,
    cursor: tuple[float, str, str, int | None, str | None] | None = None,
    skip_count: bool = False,
) -> tuple[int | None, list[dict[str, Any]]]:
    """pending 原始页（未装饰）；装饰与游标编码由 ``list_approvals`` 统一做。"""
    return await _query_pending_page(
        db,
        scope,
        page=page,
        page_size=page_size,
        tool_name=tool_name,
        task_id=task_id,
        session_id=session_id,
        requester_id=requester_id,
        created_after=created_after,
        created_before=created_before,
        now_epoch=now_epoch,
        ledger_available=ledger_available,
        columns_available=columns_available,
        cursor=cursor,
        skip_count=skip_count,
    )


def _epoch_value(value: Any) -> float | None:
    """排序用的 epoch 秒：只接受真实数字（bool 不算）。"""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value)


def _sort_epoch(requested_at: Any, decided_at: Any, task_created_at: datetime | None) -> float:
    """审批行排序键（epoch 秒）：请求时间 > 决定时间 > 任务创建时间。

    与 ``_approval_created_at`` 同优先级，但快路径不做 datetime 构造——20k 行
    扫描时逐行 fromtimestamp 是主要开销之一；只有入选页的任务才规范化时间。
    """
    value = _epoch_value(requested_at)
    if value is not None:
        return value
    decided = _iso_to_naive_utc(decided_at)
    if decided is not None:
        return decided.replace(tzinfo=UTC).timestamp()
    task_created = _coerce_datetime(task_created_at)
    if task_created is not None:
        return task_created.replace(tzinfo=UTC).timestamp()
    return 0.0


async def _scan_non_pending(
    db: AsyncSession,
    scope: ApprovalScope,
    *,
    status_filter: str,
    tool_name: str | None,
    requester_id: int | None,
    task_id: str | None,
    session_id: str | None,
    created_after: datetime | None,
    created_before: datetime | None,
    now_epoch: float,
    offset: int,
    page_size: int,
    cursor: tuple[float, str, str, int | None, str | None] | None = None,
) -> tuple[int, list[dict[str, Any]]]:
    """扫描决定账本/残留 pending，返回 (total, 当前页行)。

    20k 行口径的优化：原生 SQL 只取 JSON 片段（绕过 ORM 实例化），用
    ``heapq.nlargest`` 维护全局 Top-K；只有入选页的任务才走
    ``approval_rows_for_task`` 规范化。total 仍精确覆盖全部匹配行。

    批次六十七：SQLite/MySQL/MariaDB 的 expired/cancelled/all 已走
    ``_scan_pending_rows``（SQL 排序 + LIMIT + COUNT），本函数只剩未知方言的
    兜底。回落路径的 tool/时间/状态过滤依赖 JSON 解析，只能在 Python 侧做；
    **必须先过滤再截断**——在 SQL 上加 LIMIT 会截断尚未过滤的候选行，产生
    假阴性。该路径仅在未知方言下可达，生产不使用。
    """
    need_pending = status_filter in ("expired", "cancelled", "all")
    ctx = "context_snapshot"
    valid = f"json_valid({ctx}) = 1"
    pending_frag = f"CASE WHEN {valid} THEN json_extract({ctx}, '$.run.pending_approval') END"
    decisions_frag = f"CASE WHEN {valid} THEN json_extract({ctx}, '$.run.approval_decisions') END"
    where = ["organization_id = :org_id"]
    params: dict[str, Any] = {"org_id": scope.organization_id}
    if scope.user_id is not None:
        where.append("user_id = :user_id")
        params["user_id"] = scope.user_id
    if task_id:
        where.append("id = :task_id")
        params["task_id"] = task_id
    if session_id:
        where.append("session_id = :session_id")
        params["session_id"] = session_id
    if requester_id is not None:
        where.append("user_id = :requester_id")
        params["requester_id"] = int(requester_id)
    before = _to_naive_utc(created_before)
    if before is not None:
        where.append("created_at <= :before")
        params["before"] = before
    if status_filter in ("approved", "rejected", "decided"):
        where.append(f"{decisions_frag} IS NOT NULL")
    elif status_filter in ("expired", "cancelled"):
        where.append(f"{pending_frag} IS NOT NULL")
    else:
        where.append(f"({decisions_frag} IS NOT NULL OR {pending_frag} IS NOT NULL)")
    select_pending = pending_frag if need_pending else "NULL"
    raw_sql = (
        "SELECT id, user_id, session_id, status, created_at, last_error_type, "  # nosec B608 - static SQL fragments; all user values bound via params
        f"{select_pending} AS pending_fragment, "
        f"{decisions_frag} AS decisions_fragment "
        "FROM agent_tasks WHERE " + " AND ".join(where) + " "
        "ORDER BY created_at DESC, id DESC"
    )
    raw_rows = (await db.execute(text(raw_sql), params)).all()
    after = _to_naive_utc(created_after)
    before = _to_naive_utc(created_before)
    after_epoch = after.replace(tzinfo=UTC).timestamp() if after is not None else None
    before_epoch = before.replace(tzinfo=UTC).timestamp() if before is not None else None
    allowed = _status_allowed(status_filter)
    matches: list[tuple[float, str, str, int]] = []
    want_tool = tool_name is not None
    want_requester = requester_id is not None
    has_after = after_epoch is not None
    has_before = before_epoch is not None

    for row_index, (
        task_id_value,
        user_id_value,
        _session_id_value,
        status_value,
        created_at_value,
        last_error_type_value,
        pending_fragment,
        decisions_fragment,
    ) in enumerate(raw_rows):
        run_status = (
            status_value.value
            if isinstance(status_value, TaskStatus)
            else str(status_value).lower()
        )
        decisions = _parse_fragment(decisions_fragment)
        pending = _parse_fragment(pending_fragment) if need_pending else None
        decided_hashes: set[str] = set()
        seen_ids: set[str] = set()
        if isinstance(decisions, list):
            for record in decisions:
                if not isinstance(record, dict):
                    continue
                tool = record.get("tool_name")
                args_hash = record.get("args_hash")
                decision = record.get("decision")
                if not tool or not args_hash or decision not in ("approve", "deny"):
                    continue
                args_hash = str(args_hash)
                decided_hashes.add(args_hash)
                approval_id = f"{task_id_value}:{args_hash}"
                if approval_id in seen_ids:
                    continue
                seen_ids.add(approval_id)
                status = (
                    APPROVAL_STATUS_APPROVED if decision == "approve" else APPROVAL_STATUS_REJECTED
                )
                if allowed is not None and status not in allowed:
                    continue
                if want_tool and str(tool) != tool_name:
                    continue
                if want_requester and user_id_value != requester_id:
                    continue
                created_epoch = _sort_epoch(
                    record.get("requested_at"), record.get("decided_at"), created_at_value
                )
                if has_after and created_epoch < after_epoch:
                    continue
                if has_before and created_epoch > before_epoch:
                    continue
                matches.append((created_epoch, str(task_id_value), args_hash, row_index))
        if isinstance(pending, dict) and pending.get("args_hash"):
            args_hash = str(pending["args_hash"])
            if args_hash not in decided_hashes:
                status = _pending_status(run_status, last_error_type_value, pending, now_epoch)
                if status is not None:
                    if allowed is not None and status not in allowed:
                        continue
                    pending_tool = str(pending.get("tool_name") or "")
                    if want_tool and pending_tool != tool_name:
                        continue
                    if want_requester and user_id_value != requester_id:
                        continue
                    created_epoch = _sort_epoch(pending.get("requested_at"), None, created_at_value)
                    if has_after and created_epoch < after_epoch:
                        continue
                    if has_before and created_epoch > before_epoch:
                        continue
                    matches.append((created_epoch, str(task_id_value), args_hash, row_index))

    total = len(matches)
    # total 与游标无关；先按游标收敛候选，再取 Top-K/页。
    if cursor is not None:
        cursor_key = cursor[:3]
        matches = [match for match in matches if (match[0], match[1], match[2]) < cursor_key]
    keep = page_size if cursor is not None else max(0, offset) + page_size
    top = heapq.nlargest(keep, matches) if keep > 0 else []
    ordered = sorted(top, reverse=True)
    selected = ordered[:page_size] if cursor is not None else ordered[offset : offset + page_size]
    cache: dict[int, dict[str, dict[str, Any]]] = {}
    page_items: list[dict[str, Any]] = []
    for _created_epoch, task_id_value, args_hash, row_index in selected:
        approval_id = _approval_id(task_id_value, args_hash)
        if row_index not in cache:
            (
                task_id_value,
                user_id_value,
                session_id_value,
                status_value,
                created_at_value,
                last_error_type_value,
                pending_fragment,
                decisions_fragment,
            ) = raw_rows[row_index]
            cache[row_index] = {
                item["approval_id"]: item
                for item in approval_rows_for_task(
                    task_id=task_id_value,
                    requester_id=user_id_value,
                    session_id=session_id_value,
                    run_status=(
                        status_value.value
                        if isinstance(status_value, TaskStatus)
                        else str(status_value).lower()
                    ),
                    task_created_at=_coerce_datetime(created_at_value),
                    last_error_type=last_error_type_value,
                    pending_raw=pending_fragment,
                    decisions_raw=decisions_fragment,
                    now=now_epoch,
                )
            }
        item = cache[row_index].get(approval_id)
        if item is not None:
            item["_sort_epoch"] = _created_epoch
            page_items.append(item)
    return total, page_items


_MYSQL_DECISION_COLUMNS = """tool_name VARCHAR(128) PATH '$.tool_name',
        args_hash VARCHAR(64) PATH '$.args_hash',
        decision VARCHAR(16) PATH '$.decision',
        requested_at DOUBLE PATH '$.requested_at',
        decided_at VARCHAR(64) PATH '$.decided_at',
        decided_by INT PATH '$.decided_by',
        risk_level VARCHAR(16) PATH '$.risk_level',
        reason_code VARCHAR(64) PATH '$.reason_code',
        args_summary JSON PATH '$.args_summary',
        args_redacted TINYINT PATH '$.args_redacted',
        expires_at DOUBLE PATH '$.expires_at'"""


def _supports_json_pending_sql(db: AsyncSession) -> bool:
    """pending 侧 SQL 分类/排序所需的 JSON1 / JSON 函数是否可用。"""
    return db.get_bind().dialect.name in ("sqlite", "mysql", "mariadb")


def _decision_source(db: AsyncSession) -> tuple[str, dict[str, str], str] | None:
    """决定账本的 SQL 展开源（SQLite JSON1 / MySQL 8 JSON_TABLE）。

    20k 行时把 JSON 解析/排序交给数据库（C 实现），避免 Python 逐行构造
    20k 投影。其它方言返回 None，调用方回落到 ``_scan_non_pending``。
    """
    dialect = db.get_bind().dialect.name
    if dialect in ("mysql", "mariadb"):
        from_clause = (
            "agent_tasks t JOIN JSON_TABLE(t.context_snapshot, "
            "'$.run.approval_decisions[*]' COLUMNS (" + _MYSQL_DECISION_COLUMNS + ")) jt"
        )
        exprs = {
            "tool_name": "jt.tool_name",
            "args_hash": "jt.args_hash",
            "decision": "jt.decision",
            "requested_at": "jt.requested_at",
            "decided_at": "jt.decided_at",
            "decided_by": "jt.decided_by",
            "risk_level": "jt.risk_level",
            "reason_code": "jt.reason_code",
            "args_summary": "jt.args_summary",
            "args_redacted": "jt.args_redacted",
            "expires_at": "jt.expires_at",
        }
        sort_epoch = (
            "COALESCE(jt.requested_at, "
            "UNIX_TIMESTAMP(STR_TO_DATE(SUBSTRING_INDEX(REPLACE(jt.decided_at,'Z',''),'.',1), "
            "'%Y-%m-%dT%H:%i:%s')), UNIX_TIMESTAMP(t.created_at))"
        )
        return from_clause, exprs, sort_epoch
    if dialect == "sqlite":
        from_clause = (
            "agent_tasks t, json_each(CASE WHEN json_valid(t.context_snapshot) "
            "THEN t.context_snapshot END, '$.run.approval_decisions') j"
        )
        exprs = {
            "tool_name": "json_extract(j.value, '$.tool_name')",
            "args_hash": "json_extract(j.value, '$.args_hash')",
            "decision": "json_extract(j.value, '$.decision')",
            "requested_at": "json_extract(j.value, '$.requested_at')",
            "decided_at": "json_extract(j.value, '$.decided_at')",
            "decided_by": "json_extract(j.value, '$.decided_by')",
            "risk_level": "json_extract(j.value, '$.risk_level')",
            "reason_code": "json_extract(j.value, '$.reason_code')",
            "args_summary": "json_extract(j.value, '$.args_summary')",
            "args_redacted": "json_extract(j.value, '$.args_redacted')",
            "expires_at": "json_extract(j.value, '$.expires_at')",
        }
        sort_epoch = (
            "COALESCE(CAST(json_extract(j.value, '$.requested_at') AS REAL), "
            "CAST(strftime('%s', replace(json_extract(j.value, '$.decided_at'), 'Z', '')) AS REAL), "
            "CAST(strftime('%s', t.created_at) AS REAL))"
        )
        return from_clause, exprs, sort_epoch
    return None


def _decision_cursor_fragment(
    dialect: str,
    args_hash_sql: str,
    sort_epoch_sql: str,
    cursor: tuple[float, str, str, int | None, str | None],
) -> tuple[str, dict[str, Any]]:
    """决定账本的键集游标条件；与 ORDER BY (sort_epoch, t.id, args_hash) 对齐。"""
    epoch, task_id, args_hash = cursor[0], cursor[1], cursor[2]
    if dialect in ("mysql", "mariadb"):
        epoch_expr = f"CAST({sort_epoch_sql} AS DOUBLE)"
        key_cmp = (
            "(CAST(t.id AS BINARY) < CAST(:cursor_t AS BINARY) OR "
            "(CAST(t.id AS BINARY) = CAST(:cursor_t AS BINARY) AND "
            f"CAST({args_hash_sql} AS BINARY) < CAST(:cursor_h AS BINARY)))"
        )
    else:
        epoch_expr = f"CAST({sort_epoch_sql} AS REAL)"
        key_cmp = f"(t.id < :cursor_t OR (t.id = :cursor_t AND {args_hash_sql} < :cursor_h))"
    fragment = f"({epoch_expr} < :cursor_e OR ({epoch_expr} = :cursor_e AND {key_cmp}))"
    return fragment, {"cursor_e": float(epoch), "cursor_t": task_id, "cursor_h": args_hash}


def _decision_where(
    scope: ApprovalScope,
    *,
    status_filter: str,
    tool_name: str | None,
    requester_id: int | None,
    task_id: str | None,
    session_id: str | None,
    created_after: datetime | None,
    created_before: datetime | None,
    exprs: dict[str, str],
    sort_epoch: str,
) -> tuple[list[str], dict[str, Any]]:
    where = ["t.organization_id = :org_id"]
    params: dict[str, Any] = {"org_id": scope.organization_id}
    if scope.user_id is not None:
        where.append("t.user_id = :scope_user_id")
        params["scope_user_id"] = scope.user_id
    if task_id:
        where.append("t.id = :task_id")
        params["task_id"] = task_id
    if session_id:
        where.append("t.session_id = :session_id")
        params["session_id"] = session_id
    if requester_id is not None:
        where.append("t.user_id = :requester_id")
        params["requester_id"] = int(requester_id)
    before = _to_naive_utc(created_before)
    if before is not None:
        where.append("t.created_at <= :before")
        params["before"] = before
    decision_expr = f"({exprs['decision']})"
    if status_filter == "approved":
        where.append(f"{decision_expr} = 'approve'")
    elif status_filter == "rejected":
        where.append(f"{decision_expr} = 'deny'")
    else:
        where.append(f"{decision_expr} IN ('approve', 'deny')")
    if tool_name:
        where.append(f"({exprs['tool_name']}) = :tool_name")
        params["tool_name"] = tool_name
    after = _to_naive_utc(created_after)
    if after is not None:
        where.append(f"({sort_epoch}) >= :after_epoch")
        params["after_epoch"] = after.replace(tzinfo=UTC).timestamp()
    if before is not None:
        where.append(f"({sort_epoch}) <= :before_epoch")
        params["before_epoch"] = before.replace(tzinfo=UTC).timestamp()
    return where, params


def _decision_row_from_raw(row: Any) -> dict[str, Any]:
    m = row._mapping
    args_hash = str(m["args_hash"])
    task_id = str(m["task_id"])
    decision = str(m["decision"])
    summary_raw = _parse_fragment(m["args_summary"])
    summary = (
        [str(item)[:200] for item in summary_raw[:12]] if isinstance(summary_raw, list) else []
    )
    sort_epoch = m["sort_epoch"]
    sort_dt = _epoch_to_naive_utc(sort_epoch) if sort_epoch is not None else None
    return {
        "approval_id": _approval_id(task_id, args_hash),
        "args_hash": args_hash,
        "task_id": task_id,
        "session_id": m["session_id"],
        "tool_name": str(m["tool_name"] or ""),
        "risk_level": m["risk_level"],
        "reason_code": m["reason_code"],
        "args_summary": summary,
        "args_summary_available": bool(summary),
        "args_redacted": bool(int(m["args_redacted"] or 0)),
        "requester_id": int(m["user_id"]),
        "status": (APPROVAL_STATUS_APPROVED if decision == "approve" else APPROVAL_STATUS_REJECTED),
        "decision": decision,
        "decision_by_id": (int(m["decided_by"]) if m["decided_by"] is not None else None),
        "decided_at": _iso_to_naive_utc(m["decided_at"]),
        "expires_at": _epoch_to_naive_utc(m["expires_at"]),
        "run_status": str(m["run_status"]).lower(),
        "more_pending": 0,
        "_sort_dt": sort_dt,
        "_sort_epoch": float(sort_epoch) if sort_epoch is not None else None,
    }


def _normalized_decision_row(row: Any) -> dict[str, Any]:
    """规范化账本行 → 收件箱行（与 JSON 展开路径同一返回形状）。"""
    decision_obj, run_status = row[0], row[1]
    decision = str(decision_obj.decision)
    summary_raw = _parse_fragment(decision_obj.args_summary)
    summary = (
        [str(item)[:200] for item in summary_raw[:12]] if isinstance(summary_raw, list) else []
    )
    sort_epoch = float(decision_obj.sort_epoch)
    return {
        "approval_id": _approval_id(str(decision_obj.task_id), str(decision_obj.args_hash)),
        "args_hash": str(decision_obj.args_hash),
        "task_id": str(decision_obj.task_id),
        "session_id": decision_obj.session_id,
        "tool_name": str(decision_obj.tool_name or ""),
        "risk_level": decision_obj.risk_level,
        "reason_code": decision_obj.reason_code,
        "args_summary": summary,
        "args_summary_available": bool(summary),
        "args_redacted": bool(decision_obj.args_redacted),
        "requester_id": int(decision_obj.user_id),
        "status": (APPROVAL_STATUS_APPROVED if decision == "approve" else APPROVAL_STATUS_REJECTED),
        "decision": decision,
        "decision_by_id": (
            int(decision_obj.decided_by) if decision_obj.decided_by is not None else None
        ),
        "decided_at": decision_obj.decided_at,
        "expires_at": _epoch_to_naive_utc(decision_obj.expires_at_epoch),
        "run_status": (
            run_status.value if isinstance(run_status, TaskStatus) else str(run_status).lower()
        ),
        "more_pending": 0,
        "_sort_dt": _epoch_to_naive_utc(sort_epoch),
        "_sort_epoch": sort_epoch,
    }


def _normalized_decision_conditions(
    scope: ApprovalScope,
    *,
    status_filter: str,
    tool_name: str | None,
    requester_id: int | None,
    task_id: str | None,
    session_id: str | None,
    created_after: datetime | None,
    created_before: datetime | None,
) -> list[Any]:
    ledger = AgentTaskApprovalDecision
    conditions: list[Any] = [ledger.organization_id == scope.organization_id]
    if scope.user_id is not None:
        conditions.append(ledger.user_id == scope.user_id)
    if task_id:
        conditions.append(ledger.task_id == task_id)
    if session_id:
        conditions.append(ledger.session_id == session_id)
    if requester_id is not None:
        conditions.append(ledger.user_id == int(requester_id))
    if status_filter == "approved":
        conditions.append(ledger.decision == "approve")
    elif status_filter == "rejected":
        conditions.append(ledger.decision == "deny")
    else:
        conditions.append(ledger.decision.in_(("approve", "deny")))
    if tool_name:
        conditions.append(ledger.tool_name == tool_name)
    after = _to_naive_utc(created_after)
    if after is not None:
        conditions.append(ledger.sort_epoch >= after.replace(tzinfo=UTC).timestamp())
    before = _to_naive_utc(created_before)
    if before is not None:
        conditions.append(ledger.sort_epoch <= before.replace(tzinfo=UTC).timestamp())
    return conditions


async def _scan_decisions_normalized(
    db: AsyncSession,
    scope: ApprovalScope,
    *,
    status_filter: str,
    tool_name: str | None,
    requester_id: int | None,
    task_id: str | None,
    session_id: str | None,
    created_after: datetime | None,
    created_before: datetime | None,
    offset: int,
    page_size: int,
    cursor: tuple[float, str, str, int | None, str | None] | None = None,
    skip_count: bool = False,
) -> tuple[int | None, list[dict[str, Any]]]:
    """规范化决定账本的单表 COUNT + 索引分页（批次七十七）。

    不展开任何 JSON：COUNT 走 ``(organization_id, decision, sort_epoch, …)``
    索引；页面按 ``(sort_epoch, task_id, args_hash)`` 倒序索引读取，再按主键
    join ``agent_tasks`` 取实时运行状态（只 join 本页 <= page_size 行）。
    游标页复用游标携带的 total，不执行 COUNT。
    """
    ledger = AgentTaskApprovalDecision
    conditions = _normalized_decision_conditions(
        scope,
        status_filter=status_filter,
        tool_name=tool_name,
        requester_id=requester_id,
        task_id=task_id,
        session_id=session_id,
        created_after=created_after,
        created_before=created_before,
    )
    total: int | None
    if skip_count:
        total = None
    else:
        # 计数不需要 join agent_tasks（task_id 外键 1:1）：单表索引计数
        # 比 20k 次主键回表快约一半（实测 48.5ms → 25.7ms）。
        total = int(
            (
                await db.execute(
                    select(func.count(ledger.id)).select_from(ledger).where(*conditions)
                )
            ).scalar_one()
            or 0
        )
    page_conditions = list(conditions)
    if cursor is not None:
        epoch, cursor_task, cursor_hash = cursor[0], cursor[1], cursor[2]
        page_conditions.append(
            or_(
                ledger.sort_epoch < epoch,
                and_(
                    ledger.sort_epoch == epoch,
                    or_(
                        ledger.task_id < cursor_task,
                        and_(
                            ledger.task_id == cursor_task,
                            ledger.args_hash < cursor_hash,
                        ),
                    ),
                ),
            )
        )
    rows_query = (
        select(ledger, AgentTask.status.label("run_status"))
        .join(AgentTask, AgentTask.id == ledger.task_id)
        .where(*page_conditions)
        .order_by(ledger.sort_epoch.desc(), ledger.task_id.desc(), ledger.args_hash.desc())
        .offset(0 if cursor is not None else max(0, int(offset)))
        .limit(max(1, int(page_size)))
    )
    rows = (await db.execute(rows_query)).all()
    return total, [_normalized_decision_row(row) for row in rows]


async def _scan_decisions(
    db: AsyncSession,
    scope: ApprovalScope,
    *,
    status_filter: str,
    tool_name: str | None,
    requester_id: int | None,
    task_id: str | None,
    session_id: str | None,
    created_after: datetime | None,
    created_before: datetime | None,
    offset: int,
    page_size: int,
    cursor: tuple[float, str, str, int | None, str | None] | None = None,
    skip_count: bool = False,
) -> tuple[int | None, list[dict[str, Any]]] | None:
    """SQL 展开决定账本；不支持的方言返回 None（调用方回落）。"""
    source = _decision_source(db)
    if source is None:
        return None
    from_clause, exprs, sort_epoch = source
    where, params = _decision_where(
        scope,
        status_filter=status_filter,
        tool_name=tool_name,
        requester_id=requester_id,
        task_id=task_id,
        session_id=session_id,
        created_after=created_after,
        created_before=created_before,
        exprs=exprs,
        sort_epoch=sort_epoch,
    )
    where_sql = " AND ".join(where)
    # total 与游标无关，且按 approval_id=(task_id, args_hash) 去重——页面同样按
    # approval_id 去重；同一行动被重复记账不得把 total 撑大（审查 REVIEW-4）。
    # 批次七十七：游标页复用首页 total，不再执行这次 JSON_TABLE 去重 COUNT。
    total: int | None
    if skip_count:
        total = None
    else:
        count_sql = (
            "SELECT COUNT(*) AS total FROM ("  # nosec B608 - static SQL fragments; all user values bound via params
            "SELECT DISTINCT t.id AS task_id, "
            f"COALESCE(CAST({exprs['args_hash']} AS CHAR), '') AS args_hash "
            f"FROM {from_clause} WHERE {where_sql}"
            ") AS decision_rows"
        )
        total = int((await db.execute(text(count_sql), params)).scalar_one() or 0)

    page_where_sql = where_sql
    page_params = dict(params)
    if cursor is not None:
        fragment, cursor_params = _decision_cursor_fragment(
            db.get_bind().dialect.name, exprs["args_hash"], sort_epoch, cursor
        )
        page_where_sql = f"{where_sql} AND {fragment}"
        page_params.update(cursor_params)

    select_params = dict(page_params)
    select_params["limit"] = int(page_size)
    select_params["offset"] = int(offset)
    page_sql = (
        "SELECT t.id AS task_id, t.user_id AS user_id, t.session_id AS session_id, "  # nosec B608 - static SQL fragments; all user values bound via params
        "t.status AS run_status, t.created_at AS task_created_at, "
        "t.last_error_type AS last_error_type, "
        f"{exprs['tool_name']} AS tool_name, {exprs['args_hash']} AS args_hash, "
        f"{exprs['decision']} AS decision, {exprs['requested_at']} AS requested_at, "
        f"{exprs['decided_at']} AS decided_at, {exprs['decided_by']} AS decided_by, "
        f"{exprs['risk_level']} AS risk_level, {exprs['reason_code']} AS reason_code, "
        f"{exprs['args_summary']} AS args_summary, "
        f"{exprs['args_redacted']} AS args_redacted, "
        f"{exprs['expires_at']} AS expires_at, {sort_epoch} AS sort_epoch "
        f"FROM {from_clause} WHERE {page_where_sql} "
        f"ORDER BY sort_epoch DESC, t.id DESC, {exprs['args_hash']} DESC "
        "LIMIT :limit OFFSET :offset"
    )
    rows = (await db.execute(text(page_sql), select_params)).all()
    items: list[dict[str, Any]] = []
    seen: set[str] = set()
    for row in rows:
        item = _decision_row_from_raw(row)
        if item["approval_id"] in seen:
            continue
        seen.add(item["approval_id"])
        items.append(item)
    return total, items


# pending 候选状态（批次六十七评审修正）：
# - ``all`` 沿用历史口径：COMPLETED 已完成即弹 pending，不进入 all；
# - expired/cancelled 必须覆盖 COMPLETED 的残留快照（旧 _scan_non_pending 没有
#   status 过滤，COMPLETED 行会按 _pending_status 归为 expired/cancelled），
#   否则修复后这些行会从两个视图消失（base 1 -> 0）。
_PENDING_TERMINAL_RUN_STATUSES = (
    TaskStatus.FAILED,
    TaskStatus.REJECTED,
    TaskStatus.ABANDONED,
    TaskStatus.COMPLETED,
)
_PENDING_ALL_RUN_STATUSES = (
    TaskStatus.WAITING_APPROVAL,
    TaskStatus.CANCELLED,
    TaskStatus.FAILED,
    TaskStatus.REJECTED,
    TaskStatus.ABANDONED,
)
_PENDING_CLASSIFY_RUN_STATUSES = (
    TaskStatus.WAITING_APPROVAL,
    TaskStatus.CANCELLED,
    *_PENDING_TERMINAL_RUN_STATUSES,
)
_JSON_NUMERIC_TYPES = ("integer", "real", "double", "decimal")


def _pending_sort_expr(db: AsyncSession, columns_available: bool = False) -> Any:
    """pending 行排序键（epoch 秒）：requested_at 优先，回退任务创建时间。

    与纯函数 ``_sort_epoch`` 同优先级。SQL 侧排序让 ``LIMIT/OFFSET`` 能拿到
    真正的全局 Top-K，而不是先按 created_at 截断再在 Python 里重排（
    requested_at 可能晚于其它任务创建时间，两者顺序并不一致）。

    批次七十七：维护列可用时直接读 ``approval_sort_epoch``（可走复合索引），
    仅在旧库/测试夹具回落 JSON 表达式。
    """
    if columns_available:
        return AgentTask.approval_sort_epoch
    requested_at = _json_fragment(AgentTask.context_snapshot, "$.run.pending_approval.requested_at")
    if db.get_bind().dialect.name in ("mysql", "mariadb"):
        created_epoch = func.unix_timestamp(AgentTask.created_at)
    else:
        created_epoch = cast(func.strftime("%s", AgentTask.created_at), Double)
    return func.coalesce(cast(requested_at, Double), created_epoch)


def _pending_expires_at_expr() -> Any:
    return _json_fragment(AgentTask.context_snapshot, "$.run.pending_approval.expires_at")


def _pending_expired_expr(now_epoch: float, columns_available: bool = False) -> Any:
    """与 ``approval_expired`` 同义：expires_at 为数值且 now 已严格超过它。"""
    if columns_available:
        expires_column = AgentTask.approval_expires_epoch
        return and_(expires_column.isnot(None), expires_column < float(now_epoch))
    expires_at = _pending_expires_at_expr()
    numeric = func.lower(func.json_type(expires_at)).in_(_JSON_NUMERIC_TYPES)
    return and_(numeric, cast(expires_at, Double) < float(now_epoch))


def _pending_status_class_condition(
    status_filter: str, now_epoch: float, columns_available: bool = False
) -> Any:
    """expired / cancelled 的 SQL 状态分类，与 ``_pending_status`` 同义。

    - expired：waiting_approval 且已超时；或 FAILED/REJECTED/ABANDONED 且
      ``approval_timeout`` / 已超时；
    - cancelled：run 已取消；或终态残留但既非审批超时也未过期。
    """
    expired = _pending_expired_expr(now_epoch, columns_available)
    if status_filter == "expired":
        return or_(
            and_(AgentTask.status == TaskStatus.WAITING_APPROVAL, expired),
            and_(
                AgentTask.status.in_(_PENDING_TERMINAL_RUN_STATUSES),
                or_(AgentTask.last_error_type == "approval_timeout", expired),
            ),
        )
    # cancelled：显式取反时对 NULL 做 coalesce，避免 SQL 三值逻辑吞掉行。
    if columns_available:
        expires_column = AgentTask.approval_expires_epoch
        not_expired = or_(expires_column.is_(None), expires_column >= float(now_epoch))
    else:
        expires_at = _pending_expires_at_expr()
        json_type_lower = func.lower(func.coalesce(func.json_type(expires_at), "null"))
        not_expired = or_(
            json_type_lower.notin_(_JSON_NUMERIC_TYPES),
            cast(expires_at, Double) >= float(now_epoch),
        )
    not_timeout = func.coalesce(AgentTask.last_error_type, "") != "approval_timeout"
    return or_(
        AgentTask.status == TaskStatus.CANCELLED,
        and_(
            AgentTask.status.in_(_PENDING_TERMINAL_RUN_STATUSES),
            not_timeout,
            not_expired,
        ),
    )


async def _scan_pending_rows(
    db: AsyncSession,
    scope: ApprovalScope,
    *,
    status_filter: str = "all",
    tool_name: str | None,
    requester_id: int | None,
    task_id: str | None,
    session_id: str | None,
    created_after: datetime | None,
    created_before: datetime | None,
    now_epoch: float,
    ledger_available: bool,
    columns_available: bool = False,
    offset: int = 0,
    page_size: int = 50,
    cursor: tuple[float, str, str, int | None, str | None] | None = None,
    skip_count: bool = False,
    sort_epoch_floor: float | None = None,
    total_override: int | None = None,
) -> tuple[int | None, list[dict[str, Any]]]:
    """``all`` / ``expired`` / ``cancelled`` 的 pending 侧——SQL 排序 + LIMIT。

    批次六十七前：先 ``SELECT`` 全部候选任务（20k 组织可返回上万行 JSON 片段），
    再在 Python 里逐行 ``approval_rows_for_task`` + heapq 排序。现在排序键
    （requested_at → 任务创建时间）、状态分类（expired/cancelled）、同指纹已决
    去重、工具/时间窗过滤全部下推 SQL；total 用 ``COUNT``，单页只取
    ``page_size`` 行。``run.pending_approval`` 每个任务至多一条，故 total 与
    行数一一对应。深层翻页用键集游标 ``(sort_epoch, id, args_hash)``。
    """
    if status_filter in ("expired", "cancelled"):
        candidate_statuses = _PENDING_CLASSIFY_RUN_STATUSES
    else:
        candidate_statuses = _PENDING_ALL_RUN_STATUSES
    conditions: list[Any] = [
        AgentTask.organization_id == scope.organization_id,
        AgentTask.status.in_(candidate_statuses),
        _pending_presence_condition(columns_available),
        _pending_hash_condition(columns_available),
        _pending_not_already_decided(
            db,
            ledger_available=ledger_available,
            columns_available=columns_available,
        ),
    ]
    if scope.user_id is not None:
        conditions.append(AgentTask.user_id == scope.user_id)
    if task_id:
        conditions.append(AgentTask.id == task_id)
    if session_id:
        conditions.append(AgentTask.session_id == session_id)
    if requester_id is not None:
        conditions.append(AgentTask.user_id == int(requester_id))
    if tool_name:
        conditions.append(
            _json_fragment(AgentTask.context_snapshot, "$.run.pending_approval.tool_name")
            == tool_name
        )
    sort_expr = _pending_sort_expr(db, columns_available)
    pending_hash = _pending_hash_value_expr(columns_available)
    after = _to_naive_utc(created_after)
    if after is not None:
        conditions.append(sort_expr >= after.replace(tzinfo=UTC).timestamp())
    before = _to_naive_utc(created_before)
    if before is not None:
        conditions.append(sort_expr <= before.replace(tzinfo=UTC).timestamp())
    if status_filter in ("expired", "cancelled"):
        conditions.append(
            _pending_status_class_condition(status_filter, now_epoch, columns_available)
        )
    page_conditions = list(conditions)
    if sort_epoch_floor is not None:
        # ``all`` 合并窗口下界：决策侧已填满请求窗口时，比窗口最后一条更
        # 旧的 pending 不可能进入 Top-K，无需参与排序（大幅收窄 filesort）。
        page_conditions.append(sort_expr >= float(sort_epoch_floor))
    if cursor is not None:
        page_conditions.append(_pending_cursor_condition(sort_expr, pending_hash, cursor))

    # total 与游标无关：COUNT 始终覆盖全部过滤命中行（游标只收窄行/页）。
    # 批次七十七：游标页复用首页写入游标的 total；``all`` 快路径用合并聚合
    # 得到的 pending 总数覆盖，不再单独 COUNT。
    if total_override is not None:
        total: int | None = int(total_override)
    elif skip_count:
        total = None
    else:
        total = int(
            (await db.execute(select(func.count(AgentTask.id)).where(*conditions))).scalar_one()
            or 0
        )
    rows_query = (
        select(
            AgentTask.id,
            AgentTask.user_id,
            AgentTask.session_id,
            AgentTask.status,
            AgentTask.created_at,
            AgentTask.last_error_type,
            _pending_expr().label("pending_fragment"),
            _decisions_expr().label("decisions_fragment"),
            sort_expr.label("sort_epoch"),
            pending_hash.label("pending_hash"),
        )
        .where(*page_conditions)
        .order_by(sort_expr.desc(), AgentTask.id.desc(), pending_hash.desc())
        .offset(0 if cursor is not None else max(0, int(offset)))
        .limit(max(1, int(page_size)))
    )
    rows = (await db.execute(rows_query)).all()
    allowed = _status_allowed(status_filter)
    items: list[dict[str, Any]] = []
    for row in rows:
        run_status = (
            row.status.value if isinstance(row.status, TaskStatus) else str(row.status).lower()
        )
        extracted = approval_rows_for_task(
            task_id=row.id,
            requester_id=row.user_id,
            session_id=row.session_id,
            run_status=run_status,
            task_created_at=_coerce_datetime(row.created_at),
            last_error_type=row.last_error_type,
            pending_raw=row.pending_fragment,
            decisions_raw=row.decisions_fragment,
            now=now_epoch,
        )
        for item in extracted:
            if item.get("decision") is not None:
                continue
            if allowed is not None and item["status"] not in allowed:
                continue
            item["_sort_epoch"] = float(row.sort_epoch) if row.sort_epoch is not None else None
            items.append(item)
    return total, items


async def _all_view_counts(
    db: AsyncSession,
    scope: ApprovalScope,
    *,
    now_epoch: float,
    ledger_available: bool,
    columns_available: bool = False,
) -> tuple[int, int, int]:
    """``all`` 视图的三口径计数：一次扫描返回

    ``(pending_total_for_all, pending_total, pending_count)``：
    - all 视图 pending 侧（含终态残留快照）总数；
    - 角标 pending 总数 / 未过期可操作数。

    此前 all 列表分别执行 pending 侧 COUNT 与 ``pending_counts`` 的两次
    JSON COUNT（同批快照扫描 3 次）；合并为一次条件聚合。
    """
    presence = _pending_presence_condition(columns_available)
    hash_ok = _pending_hash_condition(columns_available)
    not_decided = _pending_not_already_decided(
        db,
        ledger_available=ledger_available,
        columns_available=columns_available,
    )
    expiry = _pending_expiry_condition(now_epoch, columns_available)
    all_pending = and_(
        AgentTask.status.in_(_PENDING_ALL_RUN_STATUSES),
        presence,
        hash_ok,
        not_decided,
    )
    badge = and_(
        AgentTask.status == TaskStatus.WAITING_APPROVAL,
        presence,
        hash_ok,
        not_decided,
    )
    row = (
        await db.execute(
            select(
                func.coalesce(func.sum(case((all_pending, 1), else_=0)), 0),
                func.coalesce(func.sum(case((badge, 1), else_=0)), 0),
                func.coalesce(func.sum(case((and_(badge, expiry), 1), else_=0)), 0),
            ).where(
                AgentTask.organization_id == scope.organization_id,
                *([AgentTask.user_id == scope.user_id] if scope.user_id is not None else []),
                AgentTask.status.in_(_PENDING_ALL_RUN_STATUSES),
            )
        )
    ).one()
    pending_all = int(row[0] or 0)
    pending_total = int(row[1] or 0)
    pending_count = int(row[2] or 0)
    return pending_all, pending_total, max(0, min(pending_count, pending_total))


async def _decorate_items(
    db: AsyncSession,
    items: list[dict[str, Any]],
    *,
    actor_id: int | None,
    scope: ApprovalScope,
) -> list[dict[str, Any]]:
    names = await _username_map(
        db,
        {
            uid
            for item in items
            for uid in (item.get("requester_id"), item.get("decision_by_id"))
            if isinstance(uid, int)
        },
    )
    return [_decorate_row(item, names, actor_id=actor_id, scope=scope) for item in items]


async def list_approvals(
    db: AsyncSession,
    scope: ApprovalScope,
    *,
    actor_id: int | None,
    status_filter: str = "pending",
    page: int = 1,
    page_size: int = DEFAULT_PAGE_SIZE,
    tool_name: str | None = None,
    requester_id: int | None = None,
    task_id: str | None = None,
    session_id: str | None = None,
    created_after: datetime | None = None,
    created_before: datetime | None = None,
    cursor: str | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """列表 + 分页 + ``pending_count``（同一可见范围内的待处理总数）。

    分页有两种模式：页码（``page``/``page_size``，offset 有界到
    ``MAX_OFFSET_ROWS``）与键集游标（``cursor``，取自上一页 ``next_cursor``）。
    游标使用稳定键 ``(sort_epoch, task_id, args_hash)``，并发插入不会造成
    重复/跳页。
    """
    if status_filter not in STATUS_FILTERS:
        raise ValueError(f"非法审批状态过滤: {status_filter!r}")
    page_size = max(1, min(int(page_size), MAX_PAGE_SIZE))
    page = max(1, int(page))
    decoded_cursor = _decode_cursor(cursor)
    cursor_total = decoded_cursor[3] if decoded_cursor is not None else None
    # 页码 API 保留，但 offset 有界；超过上限必须显式 400 并用 cursor 继续，
    # 不能静默 clamp（否则 page101 == page100，UI 永远无法前进）。
    max_page = max(1, MAX_OFFSET_ROWS // page_size)
    if decoded_cursor is None and page > max_page:
        raise ValueError(
            f"页码超过上限（最多 {max_page} 页，每页 {page_size} 条）；"
            "请使用 cursor/next_cursor 继续翻页"
        )
    now_epoch = time.time() if now is None else now
    if created_after is not None and created_before is not None:
        after_naive = _to_naive_utc(created_after)
        before_naive = _to_naive_utc(created_before)
        if after_naive and before_naive and after_naive > before_naive:
            raise ValueError("时间范围无效：created_after 不能晚于 created_before")

    if requester_id is not None and not scope.org_wide:
        # 普通用户不能借 requester 过滤查看他人审批：仍以本人为准。
        requester_id = scope.user_id

    fingerprint = _cursor_fingerprint(
        scope,
        status_filter=status_filter,
        tool_name=tool_name,
        requester_id=requester_id,
        task_id=task_id,
        session_id=session_id,
        created_after=created_after,
        created_before=created_before,
    )
    if (
        decoded_cursor is not None
        and decoded_cursor[4] is not None
        and decoded_cursor[4] != fingerprint
    ):
        raise ValueError("分页游标与当前过滤条件不匹配，请从第一页重新获取")
    # 游标页携带首页 total：不再重复 COUNT（批次七十七 P1）。
    skip_count = decoded_cursor is not None and cursor_total is not None
    # 规范化决定账本 / pending 维护列是否已回填（旧库/测试夹具只有 JSON
    # 快照时保留原表达式路径，保证行为不变）。
    ledger_available = await _ledger_available(db, scope)
    columns_available = await _approval_columns_available(db, scope)

    offset = 0 if decoded_cursor is not None else (page - 1) * page_size
    # 游标模式多取一行用于判断 has_more；页码模式用 total 判断。
    fetch_size = page_size + 1 if decoded_cursor is not None else page_size
    next_cursor: str | None = None
    # ``all`` 快路径的一次聚合结果复用为响应角标（避免再次 JSON COUNT）。
    precomputed_pending_counts: list[int | None] = [None, None]

    def _finish_page(
        rows: list[dict[str, Any]], total_rows: int | None
    ) -> tuple[list[dict[str, Any]], bool]:
        nonlocal next_cursor
        if decoded_cursor is not None:
            more = len(rows) > page_size
            page_rows = rows[:page_size]
        else:
            more = page * page_size < int(total_rows or 0)
            page_rows = rows
        if page_rows:
            carried_total = cursor_total if skip_count else total_rows
            next_cursor = (
                _encode_cursor(page_rows[-1], total=carried_total, fingerprint=fingerprint)
                if more
                else None
            )
        return page_rows, more

    if status_filter == "pending":
        total, page_rows = await _fetch_pending_page(
            db,
            scope,
            page=page,
            page_size=fetch_size,
            tool_name=tool_name,
            task_id=task_id,
            session_id=session_id,
            requester_id=requester_id,
            created_after=created_after,
            created_before=created_before,
            now_epoch=now_epoch,
            ledger_available=ledger_available,
            columns_available=columns_available,
            cursor=decoded_cursor,
            skip_count=skip_count,
        )
        page_rows, has_more = _finish_page(page_rows, total)
        items = await _decorate_items(db, page_rows, actor_id=actor_id, scope=scope)
    elif status_filter in ("approved", "rejected", "decided"):
        if ledger_available:
            total, page_rows = await _scan_decisions_normalized(
                db,
                scope,
                status_filter=status_filter,
                tool_name=tool_name,
                requester_id=requester_id,
                task_id=task_id,
                session_id=session_id,
                created_after=created_after,
                created_before=created_before,
                offset=offset,
                page_size=fetch_size,
                cursor=decoded_cursor,
                skip_count=skip_count,
            )
        else:
            scanned = await _scan_decisions(
                db,
                scope,
                status_filter=status_filter,
                tool_name=tool_name,
                requester_id=requester_id,
                task_id=task_id,
                session_id=session_id,
                created_after=created_after,
                created_before=created_before,
                offset=offset,
                page_size=fetch_size,
                cursor=decoded_cursor,
                skip_count=skip_count,
            )
            if scanned is not None:
                total, page_rows = scanned
            else:
                total, page_rows = await _scan_non_pending(
                    db,
                    scope,
                    status_filter=status_filter,
                    tool_name=tool_name,
                    requester_id=requester_id,
                    task_id=task_id,
                    session_id=session_id,
                    created_after=created_after,
                    created_before=created_before,
                    now_epoch=now_epoch,
                    offset=offset,
                    page_size=fetch_size,
                    cursor=decoded_cursor,
                )
        page_rows, has_more = _finish_page(page_rows, total)
        items = await _decorate_items(db, page_rows, actor_id=actor_id, scope=scope)
    elif status_filter == "all":
        if ledger_available:
            decision_window = fetch_size if decoded_cursor is not None else offset + page_size
            decisions_total, decision_rows = await _scan_decisions_normalized(
                db,
                scope,
                status_filter="all",
                tool_name=tool_name,
                requester_id=requester_id,
                task_id=task_id,
                session_id=session_id,
                created_after=created_after,
                created_before=created_before,
                offset=0,
                page_size=decision_window,
                cursor=decoded_cursor,
                skip_count=skip_count,
            )
            # 决策侧已填满合并窗口时，比窗口最后一条更旧的 pending 不可能
            # 进入 Top-K；给 pending 扫描加下界，避免 10k 行全量 filesort。
            sort_floor: float | None = None
            if len(decision_rows) == decision_window and decision_rows:
                sort_floor = float(min(_row_sort_key(row)[0] for row in decision_rows))
            unfiltered = all(
                value is None
                for value in (
                    tool_name,
                    requester_id,
                    task_id,
                    session_id,
                    created_after,
                    created_before,
                )
            )
            pending_all_total: int | None = None
            if not skip_count and unfiltered:
                # 首页兜底计数一次扫描给出 all pending 总数 + 角标两口径。
                (
                    pending_all_total,
                    precomputed_pending_counts[0],
                    precomputed_pending_counts[1],
                ) = await _all_view_counts(
                    db,
                    scope,
                    now_epoch=now_epoch,
                    ledger_available=ledger_available,
                    columns_available=columns_available,
                )
            pending_filtered_total, pending_rows = await _scan_pending_rows(
                db,
                scope,
                status_filter="all",
                tool_name=tool_name,
                requester_id=requester_id,
                task_id=task_id,
                session_id=session_id,
                created_after=created_after,
                created_before=created_before,
                now_epoch=now_epoch,
                ledger_available=ledger_available,
                columns_available=columns_available,
                offset=0,
                page_size=decision_window,
                cursor=decoded_cursor,
                skip_count=skip_count or pending_all_total is not None,
                sort_epoch_floor=sort_floor,
                total_override=pending_all_total,
            )
            total = (
                cursor_total
                if skip_count
                else int(decisions_total or 0) + int(pending_filtered_total or 0)
            )
            merged = decision_rows + pending_rows
            merged.sort(key=_row_sort_key, reverse=True)
            if decoded_cursor is not None:
                has_more = len(merged) > page_size
                page_rows = merged[:page_size]
            else:
                page_rows = merged[offset : offset + page_size]
                has_more = page * page_size < int(total or 0)
            if page_rows:
                next_cursor = (
                    _encode_cursor(
                        page_rows[-1],
                        total=total,
                        fingerprint=fingerprint,
                    )
                    if has_more
                    else None
                )
            items = await _decorate_items(db, page_rows, actor_id=actor_id, scope=scope)
        else:
            scanned = await _scan_decisions(
                db,
                scope,
                status_filter="all",
                tool_name=tool_name,
                requester_id=requester_id,
                task_id=task_id,
                session_id=session_id,
                created_after=created_after,
                created_before=created_before,
                offset=0,
                page_size=fetch_size if decoded_cursor is not None else offset + page_size,
                cursor=decoded_cursor,
                skip_count=skip_count,
            )
            if scanned is None:
                total, page_rows = await _scan_non_pending(
                    db,
                    scope,
                    status_filter="all",
                    tool_name=tool_name,
                    requester_id=requester_id,
                    task_id=task_id,
                    session_id=session_id,
                    created_after=created_after,
                    created_before=created_before,
                    now_epoch=now_epoch,
                    offset=offset,
                    page_size=fetch_size if decoded_cursor is not None else page_size,
                    cursor=decoded_cursor,
                )
                if skip_count:
                    total = cursor_total
                page_rows, has_more = _finish_page(page_rows, total)
                items = await _decorate_items(db, page_rows, actor_id=actor_id, scope=scope)
            else:
                decisions_total, decision_rows = scanned
                pending_filtered_total, pending_rows = await _scan_pending_rows(
                    db,
                    scope,
                    status_filter="all",
                    tool_name=tool_name,
                    requester_id=requester_id,
                    task_id=task_id,
                    session_id=session_id,
                    created_after=created_after,
                    created_before=created_before,
                    now_epoch=now_epoch,
                    ledger_available=ledger_available,
                    columns_available=columns_available,
                    offset=0,
                    page_size=fetch_size if decoded_cursor is not None else offset + page_size,
                    cursor=decoded_cursor,
                    skip_count=skip_count,
                )
                total = (
                    cursor_total
                    if skip_count
                    else int(decisions_total or 0) + int(pending_filtered_total or 0)
                )
                merged = decision_rows + pending_rows
                merged.sort(key=_row_sort_key, reverse=True)
                if decoded_cursor is not None:
                    has_more = len(merged) > page_size
                    page_rows = merged[:page_size]
                else:
                    page_rows = merged[offset : offset + page_size]
                    has_more = page * page_size < int(total or 0)
                if page_rows:
                    next_cursor = (
                        _encode_cursor(page_rows[-1], total=total, fingerprint=fingerprint)
                        if has_more
                        else None
                    )
                items = await _decorate_items(db, page_rows, actor_id=actor_id, scope=scope)
    elif status_filter in ("expired", "cancelled") and _supports_json_pending_sql(db):
        # 批次六十七：expired/cancelled 不再全量扫描 + Python 排序；状态分类、
        # 排序键与去重条件全部下推 SQL，单页只取 page_size 行。
        total, page_rows = await _scan_pending_rows(
            db,
            scope,
            status_filter=status_filter,
            tool_name=tool_name,
            requester_id=requester_id,
            task_id=task_id,
            session_id=session_id,
            created_after=created_after,
            created_before=created_before,
            now_epoch=now_epoch,
            ledger_available=ledger_available,
            columns_available=columns_available,
            offset=offset,
            page_size=fetch_size,
            cursor=decoded_cursor,
            skip_count=skip_count,
        )
        page_rows, has_more = _finish_page(page_rows, total)
        items = await _decorate_items(db, page_rows, actor_id=actor_id, scope=scope)
    else:
        total, page_rows = await _scan_non_pending(
            db,
            scope,
            status_filter=status_filter,
            tool_name=tool_name,
            requester_id=requester_id,
            task_id=task_id,
            session_id=session_id,
            created_after=created_after,
            created_before=created_before,
            now_epoch=now_epoch,
            offset=offset,
            page_size=fetch_size,
            cursor=decoded_cursor,
        )
        if skip_count:
            total = cursor_total
        page_rows, has_more = _finish_page(page_rows, total)
        items = await _decorate_items(db, page_rows, actor_id=actor_id, scope=scope)

    if skip_count and cursor_total is not None:
        # 游标页不执行 COUNT；响应复用首页写入游标的全量 total。
        total = cursor_total

    if precomputed_pending_counts[0] is not None and precomputed_pending_counts[1] is not None:
        pending_total = int(precomputed_pending_counts[0])
        pending_count = int(precomputed_pending_counts[1])
    else:
        pending_total, pending_count = await pending_counts(
            db,
            scope,
            now=now_epoch,
            ledger_available=ledger_available,
            columns_available=columns_available,
        )
    return {
        "approvals": items,
        "total": total,
        "page": page,
        "page_size": page_size,
        "has_more": has_more,
        "next_cursor": next_cursor,
        "pending_count": pending_count,
        "pending_total": pending_total,
        "scope": "organization" if scope.org_wide else "self",
    }


async def pending_counts(
    db: AsyncSession,
    scope: ApprovalScope,
    *,
    now: float | None = None,
    ledger_available: bool | None = None,
    columns_available: bool | None = None,
) -> tuple[int, int]:
    """(pending_total, pending_count)：总 pending 行 vs 未过期的可操作行。

    批次七十七：两个口径合并为一次条件聚合（``SUM(CASE ...)``），不再对同一
    批 pending 快照执行两次 JSON COUNT。
    """
    now_epoch = time.time() if now is None else now
    if ledger_available is None:
        ledger_available = await _ledger_available(db, scope)
    if columns_available is None:
        columns_available = await _approval_columns_available(db, scope)
    base = [
        *_scope_conditions(scope),
        AgentTask.status == TaskStatus.WAITING_APPROVAL,
        _pending_presence_condition(columns_available),
        # 与列表/total 同一资格：缺 args_hash 的畸形 snapshot 不得计入角标，
        # 否则 pending_total/expired_count 会出现无对应行的幽灵计数。
        _pending_hash_condition(columns_available),
        _pending_not_already_decided(
            db,
            ledger_available=ledger_available,
            columns_available=columns_available,
        ),
    ]
    expired = _pending_expiry_condition(now_epoch, columns_available)
    total_value, actionable_value = (
        await db.execute(
            select(
                func.count(AgentTask.id),
                func.coalesce(
                    func.sum(case((expired, 1), else_=0)),
                    0,
                ),
            ).where(*base)
        )
    ).one()
    pending_total = int(total_value or 0)
    pending_count = int(actionable_value or 0)
    return pending_total, max(0, min(pending_count, pending_total))


async def get_approval(
    db: AsyncSession,
    scope: ApprovalScope,
    approval_id: str,
    *,
    actor_id: int | None,
    now: float | None = None,
) -> dict[str, Any] | None:
    """按 ``<task_id>:<args_hash>`` 取一行；不可见/不存在统一 None（端点 404）。"""
    parsed = split_approval_id(approval_id)
    if parsed is None:
        return None
    task_id, _args_hash = parsed
    conditions = [
        AgentTask.id == task_id,
        AgentTask.organization_id == scope.organization_id,
    ]
    if scope.user_id is not None:
        conditions.append(AgentTask.user_id == scope.user_id)
    row = (
        await db.execute(
            select(
                AgentTask.id,
                AgentTask.user_id,
                AgentTask.session_id,
                AgentTask.status,
                AgentTask.created_at,
                AgentTask.last_error_type,
                _pending_expr().label("pending_fragment"),
                _decisions_expr().label("decisions_fragment"),
            ).where(*conditions)
        )
    ).first()
    if row is None:
        return None
    now_epoch = time.time() if now is None else now
    extracted = approval_rows_for_task(
        task_id=row.id,
        requester_id=row.user_id,
        session_id=row.session_id,
        run_status=row.status.value,
        task_created_at=row.created_at,
        last_error_type=row.last_error_type,
        pending_raw=row.pending_fragment,
        decisions_raw=row.decisions_fragment,
        now=now_epoch,
    )
    for item in extracted:
        if item["approval_id"] == approval_id:
            names = await _username_map(
                db,
                {
                    uid
                    for uid in (item.get("requester_id"), item.get("decision_by_id"))
                    if isinstance(uid, int)
                },
            )
            return _decorate_row(item, names, actor_id=actor_id, scope=scope)
    return None
